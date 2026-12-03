"""GitHub/GitLab/Prometheus: payload parsing with API-shaped fixtures + the real HTTP client code against LOCAL STUB servers.
These do NOT prove compatibility with the live services (see docs/TEST_REPORT.md: NOT TESTED against real GitHub/GitLab/Prometheus)."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tests.conftest import make_settings
from tracemind import prometheus, vcs
from tracemind.store import Store

GH_COMMIT = {"sha": "a1b2c3d4e5f6", "html_url": "https://github.com/o/r/commit/a1b2", "commit": {"message": "fix: x\n\nbody", "author": {"name": "Dev", "date": "2030-03-17T17:46:00Z"}}}
GH_DEP = {"id": 77, "sha": "a1b2c3d4e5f6", "ref": "v1.2", "environment": "production", "created_at": "2030-03-17T17:46:20Z", "description": None}
GL_COMMIT = {"id": "ffee1122", "title": "feat: y", "author_name": "Dev2", "committed_date": "2030-03-17T17:46:00.000+00:00", "web_url": "u"}
GL_DEP = {"id": 5, "ref": "main", "created_at": "2030-03-17T17:46:20.000Z", "environment": {"name": "prod"}, "deployable": {"commit": {"id": "ffee1122"}}}


def test_parsers():
    c = vcs.parse_github_commit(GH_COMMIT, "pay", "o/r"); d = vcs.parse_github_deployment(GH_DEP, "pay")
    assert c["message"] == "fix: x" and c["author"] == "Dev" and c["ts_ns"] == 1_900_000_000 * 10**9 - 40 * 10**9
    assert d["id"] == "gh-77" and d["commit_sha"] == "a1b2c3d4e5f6" and "production" in d["description"]
    assert vcs.parse_gitlab_commit(GL_COMMIT, "pay", "g/p")["message"] == "feat: y"
    assert vcs.parse_gitlab_deployment(GL_DEP, "pay")["commit_sha"] == "ffee1122"
    assert vcs.parse_repo_map("a=o/r, b=o/r2,junk,=x") == {"a": "o/r", "b": "o/r2"}


class Handler(BaseHTTPRequestHandler):
    routes: dict = {}
    auth_seen: list = []

    def log_message(self, *a): pass

    def do_GET(self):
        Handler.auth_seen.append(self.headers.get("Authorization") or self.headers.get("PRIVATE-TOKEN"))
        path = self.path.split("?")[0]
        if path in Handler.routes:
            code, body = Handler.routes[path]
            b = json.dumps(body).encode(); self.send_response(code); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
        else:
            self.send_response(404); self.end_headers()


@pytest.fixture
def srv():
    s = HTTPServer(("127.0.0.1", 0), Handler); threading.Thread(target=s.serve_forever, daemon=True).start()
    Handler.routes = {}; Handler.auth_seen = []
    yield f"http://127.0.0.1:{s.server_port}"
    s.shutdown()


def test_vcs_not_configured_is_reported_honestly():
    c = vcs.VCSClient(make_settings())
    assert not c.configured and c.ping()[0] is False and c.sync(Store(), 0)["status"] == "not_configured"


def test_github_sync_stores_commits_and_deployments(srv):
    Handler.routes = {"/rate_limit": (200, {}), "/repos/o/r/commits": (200, [GH_COMMIT]), "/repos/o/r/deployments": (200, [GH_DEP])}
    c = vcs.VCSClient(make_settings(github_token="tok", github_api_url=srv, vcs_repos="pay=o/r"))
    assert c.ping()[0]
    st = Store(); r = c.sync(st, 0)
    assert r["commits"] == 1 and r["deployments"] == 1 and st.get_commit("a1b2c3d4e5f6")["service"] == "pay"
    assert st.list_deployments()[0]["source"] == "github" and "Bearer tok" in Handler.auth_seen


def test_vcs_http_failure_is_reported_not_raised(srv):
    c = vcs.VCSClient(make_settings(github_token="tok", github_api_url=srv, vcs_repos="pay=o/r"))
    r = c.sync(Store(), 0)                                 # all routes 404
    assert r["status"] == "error" and r["errors"] and r["commits"] == 0
    assert vcs.VCSClient(make_settings(github_token="t", github_api_url="http://127.0.0.1:1", vcs_repos="a=o/r")).ping()[0] is False


def test_gitlab_sync(srv):
    Handler.routes = {"/projects/g%2Fp/repository/commits": (200, [GL_COMMIT]), "/projects/g%2Fp/deployments": (200, [GL_DEP])}
    c = vcs.VCSClient(make_settings(vcs_provider="gitlab", gitlab_token="glt", gitlab_api_url=srv, vcs_repos="pay=g/p"))
    st = Store(); r = c.sync(st, 0)
    assert r["commits"] == 1 and r["deployments"] == 1 and "glt" in Handler.auth_seen


PROM = {"status": "success", "data": {"result": [
    {"metric": {"service": "pay"}, "value": [1900000000, "0.25"]}, {"metric": {"job": "db"}, "value": [1900000000, "7"]},
    {"metric": {"service": "bad"}, "value": [1900000000, "NaN"]}, {"metric": {}, "value": [1900000000, "1"]}, {"metric": {"service": "z"}}]}}


def test_prometheus_parse_and_failure_modes():
    pts = prometheus.parse_vector(PROM, "request_rate")
    assert [(p["service"], p["value"]) for p in pts] == [("pay", 0.25), ("db", 7.0)] and pts[0]["name"] == "prom:request_rate"
    with pytest.raises(ValueError):
        prometheus.parse_vector({"status": "error", "error": "bad query"}, "x")


def test_prometheus_collect_via_http_and_unreachable(srv):
    Handler.routes = {"/-/ready": (200, {}), "/api/v1/query": (200, PROM)}
    c = prometheus.PrometheusClient(srv); st = Store()
    assert c.ping()[0]
    r = c.collect(st); assert r["status"] == "ok" and r["stored"] == 2 * len(prometheus.DEFAULT_QUERIES)
    assert {m["source"] for m in st.metrics_in_window(0, 2**62)} == {"prometheus"}
    dead = prometheus.PrometheusClient("http://127.0.0.1:1")
    assert dead.ping()[0] is False and dead.collect(Store())["status"] == "error"
    assert prometheus.PrometheusClient("").collect(Store())["status"] == "not_configured"
