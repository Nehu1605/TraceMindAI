"""Tests for file upload ingestion & automatic anomaly detection / RCA."""
import gzip
import json
import time

from fastapi.testclient import TestClient
from google.protobuf.json_format import ParseDict
from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest

from tests.rm_helpers import make_settings
from tests.synth import shop_trace
from tracemind.app import create_app
from tracemind.graph import MemoryGraphStore
from tracemind.pipeline import Pipeline


def _client(**kw):
    s = make_settings(detector_interval_s=0, **kw)
    p = Pipeline(s, graph=MemoryGraphStore())
    return TestClient(create_app(s, p)), p


def _otlp_traces_from_shop(n_ok: int, n_fail: int, start_ns: int):
    by_svc = {}
    for i in range(n_ok + n_fail):
        fault = "db_down" if i >= n_ok else None
        spans, _ = shop_trace(start_ns + i * 1_000_000_000, fault=fault)
        for sp in spans:
            otlp_sp = {
                "traceId": sp["trace_id"],
                "spanId": sp["span_id"],
                "parentSpanId": sp["parent_span_id"],
                "name": sp["name"],
                "kind": f"SPAN_KIND_{sp['kind']}",
                "startTimeUnixNano": str(sp["start_ns"]),
                "endTimeUnixNano": str(sp["end_ns"]),
                "status": {"code": 2 if sp["status_code"] == "ERROR" else 0, "message": sp["status_message"]},
                "attributes": [{"key": "http.status_code", "value": {"intValue": str(sp["http_status"])}}],
            }
            by_svc.setdefault(sp["service"], []).append(otlp_sp)
    return {
        "resourceSpans": [
            {
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": svc}}]},
                "scopeSpans": [{"spans": sps}],
            }
            for svc, sps in by_svc.items()
        ]
    }


def test_upload_otlp_json_detects_fault_and_runs_rca():
    c, p = _client()
    # Use historical timestamps (2 days ago) to verify upload detection is not tied to wall-clock now()
    t0 = (int(time.time()) - 2 * 86400) * 10**9
    payload = _otlp_traces_from_shop(n_ok=10, n_fail=5, start_ns=t0)
    raw = json.dumps(payload).encode("utf-8")
    with c:
        r = c.post("/api/ingest/file?filename=incident-traces.json", content=raw,
                   headers={"Content-Type": "application/octet-stream"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["format"] == "otlp_json"
        assert d["status"] == "incident_detected"
        assert d["accepted"]["spans"] == 15 * 7
        assert "database-service" in d["services"]
        assert len(d["incidents"]) == 1
        inc = d["incidents"][0]
        assert inc["verdict"] == "suspected"
        assert inc["root_cause_service"] == "database-service"
        rca = c.get(f"/api/incidents/{inc['id']}/rca").json()
        assert rca["root_cause_service"] == "database-service"


def test_upload_healthy_otlp_json_creates_no_incident():
    c, p = _client()
    t0 = (int(time.time()) - 3600) * 10**9
    payload = _otlp_traces_from_shop(n_ok=10, n_fail=0, start_ns=t0)
    with c:
        r = c.post("/api/ingest/file?filename=healthy.json", content=json.dumps(payload).encode("utf-8"))
        assert r.status_code == 200
        d = r.json()
        assert d["status"] == "healthy"
        assert d["incidents"] == []
        assert d["accepted"]["spans"] == 70
        assert c.get("/api/incidents").json()["count"] == 0


def test_upload_small_failing_otlp_file_below_streaming_threshold():
    c, p = _client()
    t0 = 1_700_000_000_000_000_000
    payload = _otlp_traces_from_shop(n_ok=0, n_fail=2, start_ns=t0)
    with c:
        r = c.post("/api/ingest/file?filename=small-fault.json", content=json.dumps(payload).encode("utf-8"))
        assert r.status_code == 200
        d = r.json()
        assert d["status"] == "incident_detected"
        assert len(d["incidents"]) == 1
        assert d["incidents"][0]["root_cause_service"] == "database-service"


def test_upload_plain_text_log_file_multipart_and_masking():
    c, p = _client()
    log_text = "\n".join([
        "2026-01-10T10:00:00Z INFO Server started on port 8080",
        "2026-01-10T10:00:02Z ERROR Database connection refused password=supersecretvalue",
        "2026-01-10T10:00:03Z FATAL Out of retries, aborting",
    ])
    with c:
        r = c.post("/api/ingest/file", files={"file": ("billing.log", log_text.encode("utf-8"), "text/plain")},
                   data={"service": "billing-api"})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d["accepted"]["logs"] == 3
        assert d["services"] == ["billing-api"]
        assert d["status"] == "incident_detected"
        assert len(d["incidents"]) == 1
        rows = p.store.query("SELECT body FROM logs WHERE service='billing-api'")
        assert all("supersecretvalue" not in row["body"] for row in rows)


def test_upload_healthy_log_file_no_incident():
    c, p = _client()
    log_text = "2026-01-10T10:00:00Z INFO Everything is healthy\n2026-01-10T10:00:01Z DEBUG Heartbeat ok\n"
    with c:
        r = c.post("/api/ingest/file?filename=healthy.log", content=log_text.encode("utf-8"))
        assert r.status_code == 200
        d = r.json()
        assert d["status"] == "healthy"
        assert d["services"] == ["healthy"]
        assert d["incidents"] == []


def test_upload_jsonl_and_gzip_and_protobuf():
    c, p = _client()
    # 1. JSONL logs
    jsonl = "\n".join([
        json.dumps({"timestamp": "2026-02-01T00:00:01Z", "level": "ERROR", "message": "timeout calling db", "service": "orders"}),
        json.dumps({"timestamp": "2026-02-01T00:00:02Z", "level": "INFO", "message": "retry queued", "service": "orders"}),
    ])
    with c:
        r1 = c.post("/api/ingest/file?filename=orders.jsonl", content=jsonl.encode("utf-8"))
        assert r1.status_code == 200 and r1.json()["accepted"]["logs"] == 2
        assert r1.json()["status"] == "incident_detected"

        # 2. Gzipped OTLP JSON
        gz = gzip.compress(json.dumps(_otlp_traces_from_shop(0, 2, 1_710_000_000_000_000_000)).encode("utf-8"))
        r2 = c.post("/api/ingest/file?filename=trace.json.gz", content=gz)
        assert r2.status_code == 200 and r2.json()["accepted"]["spans"] == 14

        # 3. OTLP Protobuf
        msg = ExportTraceServiceRequest()
        ParseDict({
            "resourceSpans": [{
                "resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "pb-svc"}}]},
                "scopeSpans": [{"spans": [{
                    "traceId": "CvdlGRbNQ92ES+shHIAxnA==",
                    "spanId": "t61rcWkgMzE=",
                    "name": "GET /fail",
                    "kind": 2,
                    "startTimeUnixNano": "1900000000000000000",
                    "endTimeUnixNano": "1900000000050000000",
                    "status": {"code": 2, "message": "boom"},
                }]}],
            }]
        }, msg)
        r3 = c.post("/api/ingest/file?filename=traces.pb", content=msg.SerializeToString())
        assert r3.status_code == 200
        d3 = r3.json()
        assert d3["format"] == "otlp_protobuf_traces"
        assert d3["accepted"]["spans"] == 1
        assert "pb-svc" in d3["services"]


def test_upload_errors_and_api_key_guard():
    c, _ = _client(api_key="secret123")
    with c:
        assert c.post("/api/ingest/file?filename=a.log", content=b"2026-01-01T00:00:00Z INFO hi").status_code == 401
        r_empty = c.post("/api/ingest/file?filename=empty.json", content=b"", headers={"X-API-Key": "secret123"})
        assert r_empty.status_code == 400
        r_bad = c.post("/api/ingest/file?filename=bad.json", content=b'{"foo": "bar"}', headers={"X-API-Key": "secret123"})
        assert r_bad.status_code == 400


def test_healthy_upload_for_other_service_stays_healthy_after_incident():
    c, _ = _client()
    now = int(time.time()) * 10**9
    faulty_log = "2026-12-03T10:00:00Z ERROR database failed\n"
    healthy_log = f"{time.strftime('%Y-%m-%dT%H:%M:%SZ', time.gmtime(now // 10**9))} INFO ok\n"
    with c:
        r1 = c.post("/api/ingest/file?filename=svc-a.log&service=svc-a", content=faulty_log.encode("utf-8"))
        assert r1.status_code == 200 and r1.json()["status"] == "incident_detected"
        r2 = c.post("/api/ingest/file?filename=svc-b.log&service=svc-b", content=healthy_log.encode("utf-8"))
        assert r2.status_code == 200
        assert r2.json()["status"] == "healthy"
        assert r2.json()["incidents"] == []

