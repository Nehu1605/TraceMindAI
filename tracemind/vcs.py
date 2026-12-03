"""GitHub / GitLab integration (commits + deployments). Only active when configured via env.
Parsing is separated from HTTP so it can be unit-tested with recorded payload shapes."""
from __future__ import annotations
import httpx

from .normalize import to_ns, ns_to_iso


def parse_repo_map(spec: str) -> dict[str, str]:
    out = {}
    for part in (spec or "").split(","):
        if "=" in part:
            svc, repo = part.split("=", 1)
            if svc.strip() and repo.strip():
                out[svc.strip()] = repo.strip()
    return out


def parse_github_commit(c: dict, service: str, repo: str) -> dict:
    meta = c["commit"]
    return {"sha": c["sha"], "repo": repo, "service": service, "ts_ns": to_ns(meta["author"]["date"]),
            "author": meta["author"].get("name"), "message": (meta.get("message") or "").split("\n")[0],
            "url": c.get("html_url"), "source": "github"}


def parse_github_deployment(d: dict, service: str) -> dict:
    return {"id": f"gh-{d['id']}", "service": service, "ts_ns": to_ns(d["created_at"]), "version": d.get("ref"),
            "commit_sha": d.get("sha"), "description": d.get("description") or f"environment={d.get('environment')}",
            "source": "github"}


def parse_gitlab_commit(c: dict, service: str, repo: str) -> dict:
    return {"sha": c["id"], "repo": repo, "service": service, "ts_ns": to_ns(c.get("committed_date") or c["created_at"]),
            "author": c.get("author_name"), "message": c.get("title") or (c.get("message") or "").split("\n")[0],
            "url": c.get("web_url"), "source": "gitlab"}


def parse_gitlab_deployment(d: dict, service: str) -> dict:
    sha = ((d.get("deployable") or {}).get("commit") or {}).get("id") or d.get("sha")
    return {"id": f"gl-{d['id']}", "service": service, "ts_ns": to_ns(d["created_at"]), "version": d.get("ref"),
            "commit_sha": sha, "description": f"environment={(d.get('environment') or {}).get('name')}", "source": "gitlab"}


class VCSClient:
    def __init__(self, settings):
        self.s = settings
        self.provider = settings.vcs_provider
        self.repos = parse_repo_map(settings.vcs_repos)
        self.token = settings.github_token if self.provider == "github" else settings.gitlab_token
        self.base = (settings.github_api_url if self.provider == "github" else settings.gitlab_api_url).rstrip("/")
        self.last_sync: dict = {}

    @property
    def configured(self) -> bool:
        return bool(self.repos) and bool(self.token)

    def _headers(self):
        if self.provider == "github":
            return {"Authorization": f"Bearer {self.token}", "Accept": "application/vnd.github+json"}
        return {"PRIVATE-TOKEN": self.token}

    def ping(self) -> tuple[bool, str]:
        if not self.configured:
            return False, "not configured (set VCS_REPOS and GITHUB_TOKEN / GITLAB_TOKEN)"
        try:
            url = f"{self.base}/rate_limit" if self.provider == "github" else f"{self.base}/version"
            httpx.get(url, headers=self._headers(), timeout=5).raise_for_status()
            return True, f"{self.provider} API reachable; repos: {', '.join(self.repos.values())}"
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"[:200]

    def sync(self, store, since_ns: int) -> dict:
        if not self.configured:
            return {"status": "not_configured", "commits": 0, "deployments": 0}
        n_c = n_d = 0
        errors = []
        since = ns_to_iso(since_ns)
        for service, repo in self.repos.items():
            try:
                if self.provider == "github":
                    cs = httpx.get(f"{self.base}/repos/{repo}/commits", params={"since": since, "per_page": 50},
                                   headers=self._headers(), timeout=15)
                    cs.raise_for_status()
                    for c in cs.json():
                        store.upsert_commit(parse_github_commit(c, service, repo)); n_c += 1
                    ds = httpx.get(f"{self.base}/repos/{repo}/deployments", params={"per_page": 30},
                                   headers=self._headers(), timeout=15)
                    ds.raise_for_status()
                    for d in ds.json():
                        store.upsert_deployment(parse_github_deployment(d, service)); n_d += 1
                else:
                    pid = repo.replace("/", "%2F")
                    cs = httpx.get(f"{self.base}/projects/{pid}/repository/commits",
                                   params={"since": since, "per_page": 50}, headers=self._headers(), timeout=15)
                    cs.raise_for_status()
                    for c in cs.json():
                        store.upsert_commit(parse_gitlab_commit(c, service, repo)); n_c += 1
                    ds = httpx.get(f"{self.base}/projects/{pid}/deployments", params={"per_page": 30},
                                   headers=self._headers(), timeout=15)
                    ds.raise_for_status()
                    for d in ds.json():
                        store.upsert_deployment(parse_gitlab_deployment(d, service)); n_d += 1
            except Exception as e:  # noqa: BLE001
                errors.append(f"{service}: {type(e).__name__}: {e}"[:200])
        self.last_sync = {"status": "error" if errors and not (n_c or n_d) else "ok", "commits": n_c,
                          "deployments": n_d, "errors": errors}
        return self.last_sync
