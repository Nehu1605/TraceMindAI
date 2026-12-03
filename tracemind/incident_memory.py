"""Historical incident intelligence: persist RESOLVED incidents with their confirmed cause and verified resolution,
then retrieve similar past incidents for a new one.

Similarity = semantic (cosine over embeddings) combined with graph structure (shared services, shared dependency
edges, same cause type). It is a ranking aid: the score is NOT a probability and a hit is NEVER presented as a
confirmed match - the UI shows what is similar, what differs, and what fixed the earlier incident.

Embeddings: an Ollama / OpenAI-compatible embedding model when EMBED_MODEL is set, otherwise a deterministic
feature-hashing embedder that needs no model. The embedding method is stored with every vector and vectors of
different methods are never compared. Storage is SQLite + brute-force cosine, which is adequate for thousands of
incidents; FAISS / Qdrant / Neo4j vector index are the scale-up path (same interface: embed -> store -> top-k).
"""
from __future__ import annotations
import hashlib
import json
import math
import re
import urllib.request

from .normalize import now_ns, ns_to_iso

DIM = 384
LABEL = "similarity score (semantic + graph structure); not a probability and not proof of the same cause"


class HashingEmbedder:
    method = "hashing-v1"

    def embed(self, text: str) -> list[float]:
        toks = re.findall(r"[a-z][a-z0-9_]+", text.lower())
        feats = toks + [f"{a}_{b}" for a, b in zip(toks, toks[1:])]
        v = [0.0] * DIM
        for f in feats:
            h = int.from_bytes(hashlib.sha1(f.encode()).digest()[:8], "big")
            v[h % DIM] += 1.0 if (h >> 63) & 1 else -1.0
        return _unit(v)


class OllamaEmbedder:
    """OpenAI-compatible /embeddings endpoint (Ollama serves it at <base>/v1/embeddings)."""

    def __init__(self, base_url: str, model: str, timeout: float = 20.0, api_key: str = ""):
        self.base_url, self.model, self.timeout, self.api_key = base_url.rstrip("/"), model, timeout, api_key
        self.method = f"embed:{model}"

    def embed(self, text: str) -> list[float]:
        req = urllib.request.Request(f"{self.base_url}/embeddings", method="POST",
                                     data=json.dumps({"model": self.model, "input": text}).encode(),
                                     headers={"Content-Type": "application/json",
                                              **({"Authorization": f"Bearer {self.api_key}"} if self.api_key else {})})
        with urllib.request.urlopen(req, timeout=self.timeout) as r:      # noqa: S310 (URL from operator config)
            data = json.loads(r.read())
        return _unit([float(x) for x in data["data"][0]["embedding"]])


class FallbackEmbedder:
    """Try the model; on any failure use hashing and say so (method is recorded per vector)."""

    def __init__(self, primary, fallback=None):
        self.primary, self.fallback = primary, fallback or HashingEmbedder()
        self.method = getattr(primary, "method", self.fallback.method)
        self.last_error = ""

    def embed(self, text: str) -> list[float]:
        try:
            v = self.primary.embed(text)
            self.method = self.primary.method; self.last_error = ""
            return v
        except Exception as e:  # noqa: BLE001
            self.method = self.fallback.method; self.last_error = f"{type(e).__name__}: {e}"[:200]
            return self.fallback.embed(text)


def make_embedder(settings):
    if settings.embed_model:
        return FallbackEmbedder(OllamaEmbedder(settings.embed_base_url or settings.llm_base_url, settings.embed_model,
                                               api_key=settings.llm_api_key))
    return HashingEmbedder()


def _unit(v: list[float]) -> list[float]:
    n = math.sqrt(sum(x * x for x in v)) or 1.0
    return [x / n for x in v]


def cosine(a: list[float], b: list[float]) -> float:
    return sum(x * y for x, y in zip(a, b)) if len(a) == len(b) else 0.0


def _jaccard(a: set, b: set) -> float:
    return len(a & b) / len(a | b) if (a | b) else 0.0


def _norm(text: str) -> str:
    return re.sub(r"\b[0-9a-f]{16,}\b|\d+", "#", text.lower())


def _features(incident: dict, report: dict) -> dict:
    cands = report.get("candidates", [])
    top = cands[0] if cands and report.get("verdict") == "suspected" else None
    services = sorted(set(incident.get("affected_services") or []) | {incident.get("service", "")} - {""})
    symptoms = sorted({a["type"] for a in incident.get("anomalies", [])})
    logs = [l["body"] for c in cands[:2] for l in c.get("supporting_logs", [])][:4]
    edges = sorted({f"{e['caller']}>{e['callee']}" for e in report.get("correlation", {}).get("edges", [])})
    return {"services": services, "symptoms": symptoms, "root_cause_service": top["service"] if top else None,
            "cause_type": top["cause_type"] if top else None, "verdict": report.get("verdict"),
            "log_snippets": [_norm(x)[:200] for x in logs], "edges": edges,
            "evidence_ids": [i for c in cands[:1] for i in c.get("evidence_ids", [])][:12]}


def _text(f: dict) -> str:
    return " ".join([f"symptoms {' '.join(f['symptoms'])}", f"services {' '.join(f['services'])}",
                     f"cause {f['cause_type'] or 'unknown'}", f"origin {f['root_cause_service'] or 'unknown'}",
                     " ".join(f["log_snippets"])])


class IncidentMemory:
    def __init__(self, store, embedder=None):
        self.store, self.embedder = store, embedder or HashingEmbedder()

    # ---- write
    def remember(self, incident: dict, report: dict, resolution: str, confirmed_cause: str = "",
                 verified_by: str = "") -> dict:
        """Persist a resolved incident. `resolution` must be what a human verified fixed it (never an LLM suggestion)."""
        if not resolution.strip():
            raise ValueError("a verified resolution text is required to store an incident in memory")
        f = _features(incident, report)
        vec = self.embedder.embed(_text(f))
        method = self.embedder.method
        rec = {**f, "incident_id": incident["id"], "created_at": incident.get("created_at"),
               "resolved_at": incident.get("resolved_at") or ns_to_iso(now_ns()), "severity": incident.get("severity"),
               "confirmed_cause": confirmed_cause.strip() or None, "resolution": resolution.strip(),
               "verified_by": verified_by or None, "saved_at": ns_to_iso(now_ns())}
        self.store.run("INSERT OR REPLACE INTO incident_memory(incident_id,saved_ns,method,embedding,data) VALUES(?,?,?,?,?)",
                       (incident["id"], now_ns(), method, json.dumps(vec), json.dumps(rec)))
        return {**rec, "embedding_method": method}

    def forget(self, incident_id: str) -> int:
        return self.store.run("DELETE FROM incident_memory WHERE incident_id=?", (incident_id,))

    def list(self, limit: int = 100) -> list[dict]:
        rows = self.store.query("SELECT method,data FROM incident_memory ORDER BY saved_ns DESC LIMIT ?", (limit,))
        return [{**json.loads(r["data"]), "embedding_method": r["method"]} for r in rows]

    # ---- read
    def similar(self, incident: dict, report: dict, k: int = 5, min_score: float = 0.35) -> dict:
        f = _features(incident, report)
        q = self.embedder.embed(_text(f))
        method = self.embedder.method
        rows = self.store.query("SELECT incident_id,method,embedding,data FROM incident_memory WHERE incident_id<>?",
                                (incident["id"],))
        skipped = sum(1 for r in rows if r["method"] != method)
        out = []
        for r in rows:
            if r["method"] != method:           # never compare vectors from different embedding methods
                continue
            rec = json.loads(r["data"])
            sem = max(0.0, cosine(q, json.loads(r["embedding"])))
            svc = _jaccard(set(f["services"]), set(rec["services"]))
            edge = _jaccard(set(f["edges"]), set(rec.get("edges", [])))
            cause = 1.0 if (f["cause_type"] and f["cause_type"] == rec.get("cause_type")) else 0.0
            origin = 1.0 if (f["root_cause_service"] and f["root_cause_service"] == rec.get("root_cause_service")) else 0.0
            score = round(0.45 * sem + 0.20 * svc + 0.15 * edge + 0.10 * cause + 0.10 * origin, 3)
            # not a match without real overlap: share a service/cause, or be strongly similar in text
            if score < min_score or not (svc > 0 or cause > 0 or sem >= 0.6):
                continue
            diffs = []
            if set(f["services"]) != set(rec["services"]):
                diffs.append({"field": "affected_services", "now": f["services"], "then": rec["services"]})
            if f["cause_type"] != rec.get("cause_type"):
                diffs.append({"field": "cause_type", "now": f["cause_type"], "then": rec.get("cause_type")})
            if f["root_cause_service"] != rec.get("root_cause_service"):
                diffs.append({"field": "suspected_origin", "now": f["root_cause_service"], "then": rec.get("root_cause_service")})
            if set(f["symptoms"]) != set(rec.get("symptoms", [])):
                diffs.append({"field": "symptoms", "now": f["symptoms"], "then": rec.get("symptoms")})
            out.append({"incident_id": rec["incident_id"], "similarity": score, "status": "similar (not a confirmed match)",
                        "components": {"semantic": round(sem, 3), "service_overlap": round(svc, 3),
                                       "dependency_edge_overlap": round(edge, 3), "cause_type_match": bool(cause),
                                       "suspected_origin_match": bool(origin)},
                        "prior_confirmed_cause": rec.get("confirmed_cause"), "prior_resolution": rec.get("resolution"),
                        "prior_verified_by": rec.get("verified_by"), "prior_resolved_at": rec.get("resolved_at"),
                        "differences": diffs})
        out.sort(key=lambda x: -x["similarity"])
        return {"label": LABEL, "embedding_method": method, "candidates_compared": len(rows) - skipped,
                "skipped_other_embedding_method": skipped, "matches": out[:k],
                "note": "Review the differences; a prior fix is a lead to check, not an instruction."}
