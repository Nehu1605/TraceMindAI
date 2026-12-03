"""HTTP-level tests for the roadmap endpoints (explanation, graph analysis, lifecycle, jobs, auth/RBAC/workspace isolation,
ingest masking, rate limiting). NOTE: these need the full requirements (FastAPI TestClient). They were written together with the
feature but could NOT be executed in the build sandbox (no FastAPI installed there); run `pytest tests/test_roadmap_api.py -v`."""
import json

from fastapi.testclient import TestClient

from tests.rm_helpers import S, T0, incident_pipe, make_settings
from tests.synth import load
from tracemind.app import create_app


def _client():
    p, inc, rep = incident_pipe()
    return TestClient(create_app(p.s, p)), p, inc["id"]


def test_rca_explanation_and_graph_analysis_endpoints():
    with _client()[0] as c:
        iid = c.get("/api/incidents").json()["items"][0]["id"]
        ex = c.get(f"/api/incidents/{iid}/rca/explanation").json()
        assert ex["all_reproduce_engine_score"] is True and "not a probability" in ex["label"]
        a = c.get(f"/api/incidents/{iid}/graph/analysis?q=database").json()
        assert a["propagation"]["origin"] == "database-service" and a["search"] and a["sampling"]["graph_trace_limit"] == 25
        assert len(a["timeline"]) == 12
        assert c.get("/api/incidents/INC-nope/rca/explanation").status_code == 404


def test_lifecycle_endpoints_validate_and_audit():
    c, p, iid = _client()
    with c:
        base = f"/api/incidents/{iid}/lifecycle"
        assert c.get(base).json()["state"] == "investigating"
        assert c.post(base + "/transition", json={"to": "resolved", "actor": "a"}).status_code == 409          # illegal jump
        assert c.post(base + "/transition", json={"to": "assigned", "actor": "a"}).status_code == 409          # no owner yet
        assert c.post(base + "/assign", json={"owner": "alice", "actor": "bob"}).status_code == 200
        assert c.post(base + "/transition", json={"to": "assigned", "actor": "bob"}).json()["state"] == "assigned"
        assert c.post(base + "/transition", json={"to": "mitigation_proposed", "actor": "bob"}).status_code == 200
        v = c.post(base + "/verify-recovery").json()
        assert v["result"]["verified"] is False and v["lifecycle"]["state"] == "mitigation_proposed"       # fault still active in last windows
        assert c.post(base + "/transition", json={"to": "recovery_verified", "actor": "bob"}).status_code == 409
        assert c.post(base + "/transition", json={"to": "recovery_verified", "actor": "bob", "override": True, "note": "manual"}).status_code == 409
        assert c.get(base).json()["state"] == "mitigation_proposed"
        assert c.get(f"/api/incidents/{iid}/postmortem").json()["requires_human_review"] is True
        assert any(a["action"] == "lifecycle_transition" for a in p.store.audit_for(iid))
        m = c.get("/api/metrics/incidents").json()
        assert "MTTD" in m["definitions"]


def test_background_investigation_job():
    c, p, iid = _client()
    with c:
        r = c.post(f"/api/incidents/{iid}/investigate?background=true")
        assert r.status_code == 202
        j1 = r.json()
        j2 = c.post(f"/api/incidents/{iid}/investigate?background=true").json()
        assert j2["id"] == j1["id"] or j2["status"] in ("succeeded", "queued", "running")
        import time
        for _ in range(100):
            if c.get(f"/api/jobs/{j1['id']}").json()["status"] == "succeeded": break
            time.sleep(0.05)
        assert c.get(f"/api/jobs/{j1['id']}").json()["status"] == "succeeded"
        assert c.get("/api/jobs").json()["stats"]["workers"] == p.s.jobs_workers


def test_ingest_masks_secrets_and_never_stores_them():
    c, p, iid = _client()
    with c:
        body = {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "x-service"}}]},
                "scopeLogs": [{"logRecords": [{"timeUnixNano": str(T0), "severityText": "ERROR",
                                               "body": {"stringValue": "login failed password=hunter2hunter2"}}]}]}]}
        assert c.post("/v1/logs", json=body).status_code == 200
        rows = p.store.query("SELECT body FROM logs WHERE service='x-service'")
        assert rows and "hunter2hunter2" not in rows[0]["body"]


def test_customer_impact_alias_and_label():
    c, p, iid = _client()
    with c:
        j = c.get("/api/customer-impact").json()
        assert j["module"] == "Customer Impact & Risk Analysis" and j["churn_probability"] is None


def _auth_client(tmp_path):
    s = make_settings(auth_enabled=True, auth_db_path=str(tmp_path / "auth.db"), auth_secret="s" * 32, admin_username="root",
                      admin_password="correct-horse-battery", workspace_db_dir=str(tmp_path / "ws"), rate_limit_per_min=10_000)
    return TestClient(create_app(s))


def test_auth_required_rbac_and_workspace_isolation(tmp_path):
    with _auth_client(tmp_path) as c:
        assert c.get("/api/incidents").status_code == 401
        assert c.get("/api/health").status_code == 200
        tok = c.post("/api/auth/login", json={"username": "root", "password": "correct-horse-battery"}).json()["token"]
        H = {"Authorization": f"Bearer {tok}"}
        assert c.post("/api/auth/login", json={"username": "root", "password": "wrong"}).status_code == 401
        assert c.get("/api/auth/me", headers=H).json()["role"] == "admin"
        # a second workspace with its own viewer and ingestion key
        c.post("/api/auth/workspaces", json={"name": "Acme", "id": "acme"}, headers=H)
        # admin of 'default' creates users only inside 'default'; build acme's admin through the service directly
        svc = c.app.state.auth
        svc.create_user("acme-admin", "acme-password-1", "admin", "acme")
        atok = c.post("/api/auth/login", json={"username": "acme-admin", "password": "acme-password-1"}).json()["token"]
        AH = {"Authorization": f"Bearer {atok}"}
        key = c.post("/api/auth/ingest-keys", json={"name": "col"}, headers=AH).json()["key"]
        body = {"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "acme-svc"}}]},
                "scopeLogs": [{"logRecords": [{"timeUnixNano": str(T0), "severityText": "INFO", "body": {"stringValue": "hello acme"}}]}]}]}
        assert c.post("/v1/logs", json=body).status_code == 401                                          # no key
        assert c.post("/v1/logs", json=body, headers={"X-API-Key": key}).status_code == 200
        # services are discovered per workspace store: acme sees its own service, the default workspace must not
        assert "acme-svc" in json.dumps(c.get("/api/services", headers=AH).json())
        assert "acme-svc" not in json.dumps(c.get("/api/services", headers=H).json())                    # cross-workspace isolation
        # an ingestion key cannot read the API
        assert c.get("/api/incidents", headers={"X-API-Key": key}).status_code == 403
        # viewer cannot mutate
        svc.create_user("viewer", "viewer-password-1", "viewer", "default")
        vt = c.post("/api/auth/login", json={"username": "viewer", "password": "viewer-password-1"}).json()["token"]
        VH = {"Authorization": f"Bearer {vt}"}
        assert c.get("/api/incidents", headers=VH).status_code == 200
        assert c.post("/api/retention/run", headers=VH).status_code == 403
        assert c.get("/api/auth/users", headers=VH).status_code == 403
        assert c.get("/api/audit", headers=H).status_code == 200


def test_rate_limit_returns_429_with_retry_after(tmp_path):
    s = make_settings(auth_enabled=True, auth_db_path=str(tmp_path / "a.db"), auth_secret="s" * 32, admin_username="root",
                      admin_password="correct-horse-battery", workspace_db_dir=str(tmp_path / "w"), rate_limit_per_min=3)
    with TestClient(create_app(s)) as c:
        tok = c.post("/api/auth/login", json={"username": "root", "password": "correct-horse-battery"}).json()["token"]
        codes = [c.get("/api/incidents", headers={"Authorization": f"Bearer {tok}"}).status_code for _ in range(8)]
        assert 429 in codes and codes[0] == 200
