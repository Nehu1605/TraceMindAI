import json
import pytest

from tests.conftest import S, T0, make_settings
from tests.synth import load
from tracemind import remediation
from tracemind.app import create_app
from tracemind.graph import MemoryGraphStore
from tracemind.pipeline import Pipeline
from fastapi.testclient import TestClient


@pytest.fixture
def seeded(client):
    p = client.pipe
    load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 5, fault="db_down")
    p.detect_and_investigate(T0 + 70 * S)
    return client, p.store.list_incidents()[0]["id"]


def test_remediation_requires_approval_and_never_touches_infra(seeded):
    c, iid = seeded
    recs = c.get(f"/api/remediations?incident_id={iid}").json()["items"]
    assert recs and all(r["requires_approval"] and r["status"] == "proposed" for r in recs)
    ex = next(r for r in recs if r["executable"])
    assert c.post(f"/api/remediations/{ex['id']}/execute", json={"actor": "a"}).status_code == 409     # not approved
    manual = next(r for r in recs if not r["executable"])
    c.post(f"/api/remediations/{manual['id']}/approve", json={"actor": "a"})
    assert c.post(f"/api/remediations/{manual['id']}/execute", json={"actor": "a"}).status_code == 409  # guidance only
    assert c.post(f"/api/remediations/{ex['id']}/approve", json={"actor": "sre", "note": "ok"}).status_code == 200
    r = c.post(f"/api/remediations/{ex['id']}/execute", json={"actor": "sre"}).json()
    assert r["status"] == "executed_dry_run" and r["result"]["dry_run"] is True
    assert [h["to"] for h in r["history"]] == ["approved", "executed_dry_run"] and r["history"][0]["actor"] == "sre"
    assert c.post(f"/api/remediations/{ex['id']}/execute", json={"actor": "sre"}).status_code == 409   # cannot re-run
    assert c.post(f"/api/remediations/{ex['id']}/reject", json={"actor": "x"}).status_code == 409


def test_rejected_cannot_execute_and_unknown_executor_blocked():
    rem = {"id": "r", "status": "proposed", "executable": True, "history": [], "action_type": "restart", "service": "s"}
    remediation.transition(rem, "rejected", "a")
    with pytest.raises(remediation.RemediationError):
        remediation.execute(rem, "dry_run", "a")
    rem2 = {"id": "r", "status": "approved", "executable": True, "history": [], "action_type": "restart", "service": "s"}
    with pytest.raises(remediation.RemediationError):
        remediation.execute(rem2, "kubectl", "a")          # real executors do not exist in v1


def test_remediation_survives_reinvestigation(seeded):
    c, iid = seeded
    rid = c.get(f"/api/remediations?incident_id={iid}").json()["items"][0]["id"]
    c.post(f"/api/remediations/{rid}/approve", json={"actor": "a"})
    c.post(f"/api/incidents/{iid}/investigate")
    items = c.get(f"/api/remediations?incident_id={iid}").json()["items"]
    assert next(r for r in items if r["id"] == rid)["status"] == "approved" and len({r["title"] for r in items}) == len(items)


def test_api_endpoints_and_formats(seeded):
    c, iid = seeded
    assert c.get("/api/incidents").json()["count"] == 1
    inc = c.get(f"/api/incidents/{iid}").json()
    assert inc["has_report"] and inc["status"] == "rca_complete" and inc["severity"] == "critical"
    assert c.get(f"/api/incidents?severity=low").json()["count"] == 0
    assert c.get(f"/api/incidents?service=database-service").json()["count"] == 1
    rca = c.get(f"/api/incidents/{iid}/rca").json()
    assert rca["verdict"] == "suspected" and rca["candidates"][0]["service"] == "database-service"
    g = c.get(f"/api/incidents/{iid}/graph").json(); assert g["backend"] == "memory" and g["nodes"] and g["edges"]
    assert c.get(f"/api/incidents/{iid}/traces").json()["count"] > 0
    assert c.get(f"/api/incidents/{iid}/logs?severity=ERROR").json()["count"] > 0
    assert c.get(f"/api/incidents/{iid}/metrics").json()["dependency_edges"]
    assert c.get("/api/overview").json()["incidents"]["total"] == 1 and len(c.get("/api/services").json()) == 4
    tid = c.get(f"/api/incidents/{iid}/traces").json()["items"][0]["trace_id"]
    assert len(c.get(f"/api/traces/{tid}").json()["spans"]) >= 7


@pytest.mark.parametrize("method,path,body,code", [
    ("get", "/api/incidents/INC-NONE", None, 404), ("get", "/api/incidents/INC-NONE/rca", None, 404),
    ("get", "/api/incidents/INC-NONE/graph", None, 404), ("post", "/api/incidents/INC-NONE/investigate", None, 404),
    ("get", "/api/traces/deadbeef", None, 404), ("post", "/api/remediations/REM-NONE/approve", {"actor": "a"}, 404),
    ("post", "/api/remediations/REM-NONE/approve", {}, 422), ("post", "/api/deployments", {}, 422),
    ("post", "/api/deployments", {"service": "s", "timestamp": "garbage"}, 422),
    ("post", "/api/incidents/INC-NONE/resolve", {"actor": ""}, 422)])
def test_invalid_requests(client, method, path, body, code):
    r = getattr(client, method)(path, **({"json": body} if body is not None else {}))
    assert r.status_code == code and r.headers["content-type"].startswith("application/json")


def test_ingest_endpoints_bad_input_never_crashes(client):
    assert client.post("/v1/traces", content=b"{not json", headers={"content-type": "application/json"}).status_code == 400
    assert client.post("/v1/traces", content=b"\x00\x01garbage", headers={"content-type": "application/x-protobuf"}).status_code in (200, 400)
    assert client.post("/v1/logs", json=[1, 2]).status_code == 400
    assert client.post("/v1/traces", content=b"abc", headers={"content-encoding": "gzip"}).status_code == 400
    r = client.post("/v1/traces", json={"resourceSpans": [{"scopeSpans": [{"spans": [{"traceId": "x"}]}]}]})
    assert r.status_code == 200 and r.json()["partialSuccess"]["rejected"] == 1
    assert client.post("/v1/metrics", json={}).status_code == 200
    assert client.get("/api/health").json()["components"]["otlp_traces_ingestion"]["status"] in ("ok", "idle")
    assert client.pipe.store.ingest_stats()["traces"]["rejected"] >= 2


def test_ingest_end_to_end_via_http_creates_data_and_dedups(client):
    body = {"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "x"}}]}, "scopeSpans": [{"spans": [
        {"traceId": "a" * 32, "spanId": "b" * 16, "name": "n", "kind": 2, "startTimeUnixNano": "1900000000000000000", "endTimeUnixNano": "1900000000001000000"}]}]}]}
    client.post("/v1/traces", json=body); client.post("/v1/traces", json=body)
    assert len(client.pipe.store.spans_in_window(1_899_999_999 * S, 1_900_000_001 * S)) == 1


def test_deployments_api(client):
    r = client.post("/api/deployments", json={"service": "pay", "version": "v1", "commit_sha": "abc1234", "commit_message": "m",
                                              "timestamp": "2030-03-17T17:46:40Z", "simulated": True})
    assert r.status_code == 201
    d = client.get("/api/deployments").json()["items"][0]
    assert d["service"] == "pay" and d["ts_ns"] == 1_900_000_000 * S and d["simulated"] is True
    assert client.pipe.store.get_commit("abc1234")["message"] == "m"


def test_health_reports_real_states(client):
    h = client.get("/api/health").json()
    comps = h["components"]
    for k in ("backend_api", "otlp_traces_ingestion", "log_ingestion", "prometheus", "neo4j", "correlation_engine", "anomaly_detection",
              "graph_rag", "llm", "vcs", "database"):
        assert k in comps
    assert comps["llm"]["status"] == "not_configured" and comps["prometheus"]["status"] == "not_configured"
    assert comps["otlp_traces_ingestion"]["status"] == "no_data"            # not pretending it works
    assert comps["neo4j"]["backend"] == "memory" and h["status"] == "degraded"


def test_detect_endpoint_and_graph_503_when_store_down(seeded):
    c, iid = seeded
    c.pipe.graph.incident_subgraph = lambda i: (_ for _ in ()).throw(RuntimeError("down"))
    assert c.get(f"/api/incidents/{iid}/graph").status_code == 503
    assert c.post("/api/detect", json={"now": "2030-03-17T17:46:40Z"}).status_code == 200


# ----------------------------------------------------------- security
def test_api_key_enforced_when_configured():
    p = Pipeline(make_settings(api_key="s3cret"), graph=MemoryGraphStore())
    with TestClient(create_app(p.s, p)) as c:
        assert c.get("/api/health").status_code == 200                      # health stays open
        for path in ("/api/incidents", "/api/overview", "/api/config"):
            assert c.get(path).status_code == 401
        assert c.post("/v1/traces", json={}).status_code == 401
        assert c.get("/api/incidents", headers={"X-API-Key": "wrong"}).status_code == 401
        assert c.get("/api/incidents", headers={"X-API-Key": "s3cret"}).status_code == 200
        assert c.get("/").status_code == 200                                # static dashboard shell is public


def test_secrets_are_masked_and_not_in_health(client):
    s = make_settings(api_key="K1", neo4j_password="P1", llm_api_key="L1", github_token="G1", gitlab_token="GL1")
    pub = s.public_dict()
    assert all(pub[k] == "***" for k in ("api_key", "neo4j_password", "llm_api_key", "github_token", "gitlab_token"))
    p = Pipeline(s, graph=MemoryGraphStore())
    with TestClient(create_app(s, p)) as c:
        blob = c.get("/api/health").text + c.get("/api/config", headers={"X-API-Key": "K1"}).text
        assert not any(x in blob for x in ("K1", "P1", "L1", "G1", "GL1"))


def test_no_hardcoded_secrets_in_source():
    import pathlib, re
    pat = re.compile(r"(password|api_key|token|secret)\s*=\s*[\"'][^\"']{6,}[\"']", re.I)
    hits = [f"{f}:{m.group(0)}" for f in pathlib.Path("tracemind").rglob("*.py") for m in pat.finditer(f.read_text())]
    assert hits == []


def test_sql_injection_attempts_are_inert(client):
    p = client.pipe
    load(p.store, T0, 5, 2)
    for evil in ("x' OR '1'='1", "'; DROP TABLE spans;--"):
        assert client.get(f"/api/incidents?service={evil}").json()["count"] == 0
        assert client.get(f"/api/traces/{evil}").status_code == 404
    assert len(p.store.spans_in_window(T0 - S, T0 + 10 * S)) > 0            # table still there


def test_reset_endpoint_disabled_by_default():
    p = Pipeline(make_settings(allow_reset=False), graph=MemoryGraphStore())
    with TestClient(create_app(p.s, p)) as c:
        assert c.post("/api/admin/reset").status_code in (404, 405)


def test_xss_payload_is_stored_verbatim_by_api(client):
    """Telemetry is untrusted: the API stores/returns it as plain JSON text; escaping is verified in the browser-level UI test
    (tests/ui/ui.test.js injects this payload and asserts it renders as inert text)."""
    payload = '<img src=x onerror="window.__xss=1">'
    client.post("/v1/logs", json={"resourceLogs": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "s"}}]},
        "scopeLogs": [{"logRecords": [{"timeUnixNano": "1900000000000000000", "severityText": "ERROR", "body": {"stringValue": payload}}]}]}]})
    got = client.pipe.store.logs_in_window(1_899_999_999 * S, 1_900_000_001 * S)
    assert got[0]["body"] == payload
