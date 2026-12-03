"""Live view, early-warning prediction, churn risk, AI solution suggestions (validated), async AI stage, log ingestion,
chaos proxy, Ollama model management, instrumentation helper. LLM = local stub (contract tests only)."""
import json
import threading
import time
from http.server import BaseHTTPRequestHandler, HTTPServer

import httpx
import pytest
from fastapi.testclient import TestClient

from tests.conftest import S, T0, make_settings
from tests.synth import load, shop_trace
from tracemind import ai, churn, live, logtail, predict
from tracemind.app import create_app
from tracemind.graph import MemoryGraphStore
from tracemind.normalize import normalize_span
from tracemind.pipeline import Pipeline
from tracemind.store import Store


def mk(**kw):
    return Pipeline(make_settings(**kw), graph=MemoryGraphStore())


# ------------------------------------------------------------------ live narrative
def test_live_empty_says_nothing_received():
    snap = live.snapshot(mk(), T0)
    assert "Nothing has ever been received" in snap["narrative"][0] and snap["services"] == []


def test_live_describes_failure_and_origin():
    p = mk(live_window_s=10); load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 5, fault="db_down")
    p.detect_and_investigate(T0 + 70 * S)
    snap = live.snapshot(p, T0 + 70 * S)
    text = " ".join(snap["narrative"])
    assert "received" in text and "SIMULATED" not in text and "Simulated demo services" in text
    assert "database-service is FAILING" in text and "100% returned 5xx" in text
    assert "Latest ERROR log" in text and "failed with status 500" in text   # most recent error log quoted from stored logs
    assert "Active incident INC-" in text and "suspected root cause: database-service" in text
    st = {r["service"]: r for r in snap["services"]}
    assert st["database-service"]["state"] == "failing" and st["database-service"]["origin"] == "simulated"
    assert snap["operations"][0]["errors"] > 0 and snap["recent_logs"]


def test_live_origin_live_when_not_simulated():
    st = Store(); sp, _ = shop_trace(T0)
    for x in sp:
        x["simulated"] = False
    st.insert_spans([normalize_span(x) for x in sp])
    assert {v["origin"] for v in st.service_sources().values()} == {"live"}


# ------------------------------------------------------------------ prediction
def test_predict_rising_error_rate_before_threshold():
    st = Store(); s = make_settings(detect_window_s=30)
    start = T0
    for b in range(10):                                   # error rate ramps 0% -> ~10% across 10 buckets of 10 s
        for i in range(40):
            t = start + int((b * 10 + i * 0.25) * S)
            sp, _ = shop_trace(t, "db_down" if i < b * 0.4 else None)
            st.insert_spans([normalize_span(x) for x in sp])
    out = predict.forecast(st, s, start + 100 * S)
    w = [o for o in out if o["signal"] == "error_rate" and o["service"] == "user-service"]
    assert w and w[0]["current"] < s.detect_error_rate and w[0]["eta_s"] is not None and "rising" in w[0]["message"]


def test_predict_quiet_when_stable_or_sparse():
    p = mk(); load(p.store, T0, 100, 5)
    assert predict.forecast(p.store, p.s, T0 + 100 * S) == []
    assert predict.forecast(Store(), p.s, T0) == []


def test_predict_memory_growth_from_metrics():
    st = Store()
    st.insert_metrics([{"ts_ns": T0 + i * 5 * S, "service": "pay", "name": "process.memory.mb", "value": 60 + i * 12,
                        "labels": {}, "source": "otlp", "simulated": True} for i in range(12)])
    out = predict.forecast(st, make_settings(), T0 + 60 * S)
    assert out and out[0]["signal"] == "process.memory.mb" and "possible leak" in out[0]["message"]
    st2 = Store()                                          # flat memory -> no warning
    st2.insert_metrics([{"ts_ns": T0 + i * 5 * S, "service": "pay", "name": "process.memory.mb", "value": 100,
                         "labels": {}, "source": "otlp", "simulated": True} for i in range(12)])
    assert predict.forecast(st2, make_settings(), T0 + 60 * S) == []


# ------------------------------------------------------------------ churn
def with_customer(raw_spans, cust):
    for sp in raw_spans:
        if sp["service"] == "user-service" and sp["kind"] == "SERVER":
            sp["attrs"] = {"app.customer_id": cust}
    return raw_spans


def churn_store():
    st = Store(); t = T0
    plan = {"cust-A": ["ok"] * 8, "cust-B": ["ok"] * 4 + ["db_down"] * 4, "cust-C": ["ok", "db_down"] * 3 + ["ok"] * 2, "cust-D": ["ok", "ok"]}
    for cust, seq in plan.items():
        for i, f in enumerate(seq):
            sp, _ = shop_trace(t + i * S, None if f == "ok" else f)
            st.insert_spans([normalize_span(x) for x in with_customer(sp, cust)])
        t += 20 * S
    return st


def test_churn_ranking_causes_and_min_requests():
    st = churn_store()
    a = churn.analyze(st, make_settings(), T0 + 100 * S, 3600)
    rows = {r["customer_id"]: r for r in a["customers"]}
    assert "cust-D" not in rows                                         # below min requests: not scored
    assert rows["cust-B"]["level"] == "high" and rows["cust-B"]["failure_streak"] == 4 and rows["cust-A"]["level"] == "low"
    assert rows["cust-B"]["risk"] > rows["cust-C"]["risk"] > rows["cust-A"]["risk"]
    assert rows["cust-B"]["top_cause_service"] == "database-service"    # traced to the failing origin, not the entry service
    assert a["summary"]["at_risk_by_root_cause_service"]["database-service"] >= 2
    assert "not a trained model" in a["method"] and a["customers"][0]["customer_id"] == "cust-B"


def test_churn_no_customer_attribute_is_explicit():
    p = mk(); load(p.store, T0, 10, 5)
    a = churn.analyze(p.store, p.s, T0 + 20 * S)
    assert a["status"] == "no_customer_data" and "app.customer_id" in a["hint"] and a["customers"] == []


# ------------------------------------------------------------------ AI validation + async
def test_validate_suggestions_rejects_unsupported():
    raw = {"suggestions": [{"title": "ok", "evidence_ids": ["e1", "bogus"], "risk": "low", "steps": ["a", "b"]},
                           {"title": "no evidence", "evidence_ids": ["bogus"]}, {"title": "", "evidence_ids": ["e1"]}, "junk",
                           {"title": "risk normalised", "evidence_ids": ["e1"], "risk": "apocalyptic"}]}
    out, rej = ai.validate_suggestions(raw, {"e1"})
    assert [o["title"] for o in out] == ["ok", "risk normalised"] and out[0]["evidence_ids"] == ["e1"] and out[1]["risk"] == "medium"
    assert len(rej) == 3 and all(o["source"] == "llm" for o in out)


class FakeLLM:
    configured = True; model = "stub"
    def __init__(self, fail=False, delay=0): self.fail, self.delay, self.calls = fail, delay, 0
    def ping(self): return True, "ok"
    def complete_json(self, ctx, system=None, label="Context JSON"):
        self.calls += 1; time.sleep(self.delay)
        if self.fail: raise RuntimeError("model crashed")
        ids = list((ctx.get("evidence") or {}).keys())[:2]
        if system and "SRE advising" in system:
            return {"suggestions": [{"title": "Check pool", "description": "d", "steps": ["s1"], "risk": "low", "evidence_ids": ids},
                                    {"title": "Invented", "evidence_ids": ["span:" + "9" * 32 + ":" + "9" * 16]}]}
        if system and "churn" in system.lower():
            return {"summary": "x", "at_risk_insights": [{"customer_id": "cust-B", "insight": "bad"}, {"customer_id": "ghost", "insight": "no"}],
                    "retention_actions": ["call them"], "engineering_actions": ["fix db"]}
        return {"summary": "AI summary", "what_happened": "w", "root_cause": "suspected db", "confidence_statement": "c",
                "claims": [{"text": "t", "evidence_ids": ids}], "sequence_of_events": [], "impacted_services": [], "next_steps": ["n"]}
    def complete_text(self, system, user): return "All good except database-service."


def run_inc(p):
    load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 5, fault="db_down")
    p.detect_and_investigate(T0 + 70 * S)
    return p.store.list_incidents()[0]["id"]


def test_ai_stage_sync_adds_validated_suggestions_as_approval_gated_recs():
    p = Pipeline(make_settings(), graph=MemoryGraphStore(), llm=FakeLLM())
    iid = run_inc(p); rep = p.store.get_report(iid)
    assert rep["explanation"]["source"] == "llm" and rep["ai"]["status"] == "done"
    assert [x["title"] for x in rep["ai_suggestions"]] == ["Check pool"]                 # invented one rejected
    assert len(rep["ai"]["suggestions_rejected"]) == 1
    ai_recs = [r for r in p.store.list_remediations(iid) if r["source"] == "llm"]
    assert len(ai_recs) == 1 and ai_recs[0]["executable"] is False and ai_recs[0]["requires_approval"] and ai_recs[0]["status"] == "proposed"
    rb = [r for r in p.store.list_remediations(iid) if r["source"] == "rules"]
    assert rb and all(r["steps"] for r in rb[:1])                                        # runbook steps present without any LLM


def test_ai_stage_async_report_available_immediately_then_enriched():
    llm = FakeLLM(delay=0.6)
    p = Pipeline(make_settings(llm_async=True), graph=MemoryGraphStore(), llm=llm)
    t = time.time(); iid = run_inc(p)
    rep = p.store.get_report(iid)
    assert rep["verdict"] == "suspected" and rep["ai"]["status"] in ("pending", "running") and rep["explanation"]["source"] == "deterministic_template"
    assert "pending" in rep["explanation"]["llm_status"]
    for _ in range(60):
        rep = p.store.get_report(iid)
        if rep["ai"]["status"] == "done": break
        time.sleep(0.1)
    assert rep["ai"]["status"] == "done" and rep["explanation"]["source"] == "llm" and rep["ai_suggestions"]


def test_ai_failure_never_breaks_report():
    p = Pipeline(make_settings(), graph=MemoryGraphStore(), llm=FakeLLM(fail=True))
    iid = run_inc(p); rep = p.store.get_report(iid)
    assert rep["verdict"] == "suspected" and rep["explanation"]["source"] == "deterministic_template" and rep["ai"]["status"] == "fallback"
    assert "failed" in rep["explanation"]["llm_status"] and rep["ai_suggestions"] == []


def test_churn_ai_only_keeps_known_customers():
    out = ai.churn_insights(FakeLLM(), {"customers": [{"customer_id": "cust-B", "level": "high"}], "summary": {}, "disclaimer": "d"})
    assert out["status"] == "ok" and [i["customer_id"] for i in out["at_risk_insights"]] == ["cust-B"] and out["rejected_unknown_customers"]


# ------------------------------------------------------------------ API
@pytest.fixture
def api():
    p = Pipeline(make_settings(), graph=MemoryGraphStore(), llm=FakeLLM())
    with TestClient(create_app(p.s, p)) as c:
        c.pipe = p; yield c


def test_live_predictions_churn_endpoints(api):
    assert api.get("/api/live").status_code == 200 and api.get("/api/predictions").json()["items"] == []
    ch = api.get("/api/churn").json(); assert ch["status"] == "no_customer_data"
    assert api.get("/api/churn?window_s=1").status_code == 422
    assert api.post("/api/churn/ai").status_code == 409                       # no customer data -> explicit
    assert api.post("/api/live/ai").json()["text"].startswith("All good")


def test_ai_endpoints_conflict_without_llm():
    p = mk()
    with TestClient(create_app(p.s, p)) as c:
        assert c.post("/api/live/ai").status_code == 409 and c.post("/api/churn/ai").status_code == 409
        assert c.get("/api/llm").json()["configured"] is False


class Models(BaseHTTPRequestHandler):
    def log_message(self, *a): pass
    def do_GET(self):
        b = json.dumps({"data": [{"id": "llama3.1:8b"}, {"id": "nomic-embed-text"}, {"id": "qwen2.5"}]}).encode()
        self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)


def test_llm_model_listing_and_selection():
    srv = HTTPServer(("127.0.0.1", 0), Models); threading.Thread(target=srv.serve_forever, daemon=True).start()
    p = Pipeline(make_settings(llm_base_url=f"http://127.0.0.1:{srv.server_port}/v1", llm_auto_detect=True), graph=MemoryGraphStore())
    with TestClient(create_app(p.s, p)) as c:
        info = c.get("/api/llm").json()
        assert info["models"] == ["llama3.1:8b", "nomic-embed-text", "qwen2.5"]
        assert info["model"] == "llama3.1:8b" and info["model_source"] == "auto-detected" and info["reachable"]   # embed model skipped
        assert c.post("/api/llm/model", json={"model": "qwen2.5"}).json()["model"] == "qwen2.5"
        assert c.get("/api/llm").json()["model_source"] == "selected in dashboard"
        assert c.post("/api/llm/model", json={"model": "nope"}).status_code == 422
    srv.shutdown()


def test_ingest_plain_logs_endpoint(api):
    r = api.post("/api/ingest/logs", json={"service": "legacy", "logs": [
        {"timestamp": "2030-03-17T17:46:40Z", "level": "error", "message": "boom", "trace_id": "a" * 32, "span_id": "b" * 16},
        {"level": "info", "message": "no ts is stamped now"}, {"timestamp": "garbage", "message": "bad ts"}, {"level": "x"}]}).json()
    assert r["accepted"] == 2 and r["rejected"] == 2
    got = api.pipe.store.logs_in_window(1_899_999_999 * S, 1_900_000_001 * S)
    assert got[0]["service"] == "legacy" and got[0]["trace_id"] == "a" * 32 and got[0]["severity"] == "ERROR"
    assert api.post("/api/ingest/logs", json={"service": "", "logs": []}).status_code == 422


def test_connect_info(api):
    c = api.get("/api/connect").json()
    assert c["traces_url"].endswith("/v1/traces") and "OTEL_EXPORTER_OTLP_ENDPOINT" in c["snippets"]["python_zero_code"]
    assert "javaagent" in c["snippets"]["java"] and c["api_key_required"] is False


class Target(BaseHTTPRequestHandler):
    state = {"mode": "none", "delay_ms": 1500, "rate": 0.5}
    def log_message(self, *a): pass
    def _j(self, o):
        b = json.dumps(o).encode(); self.send_response(200); self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)
    def do_GET(self): self._j(Target.state)
    def do_POST(self):
        Target.state.update(json.loads(self.rfile.read(int(self.headers["Content-Length"])))); self._j(Target.state)


def test_chaos_lab_gated_validated_and_proxied():
    srv = HTTPServer(("127.0.0.1", 0), Target); threading.Thread(target=srv.serve_forever, daemon=True).start()
    tgt = f"payment-service=http://127.0.0.1:{srv.server_port}"
    off = mk(chaos_targets=tgt)
    with TestClient(create_app(off.s, off)) as c:
        assert c.post("/api/chaos", json={"service": "payment-service", "mode": "flaky"}).status_code == 403
        assert c.get("/api/chaos").json()["enabled"] is False
    on = mk(chaos_enabled=True, chaos_targets=tgt)
    with TestClient(create_app(on.s, on)) as c:
        st = c.get("/api/chaos").json()
        assert st["targets"][0]["reachable"] and "bad_deploy" in st["modes"]
        assert c.post("/api/chaos", json={"service": "payment-service", "mode": "flaky", "rate": 7}).json()["fault"]["rate"] == 1.0   # clamped
        assert Target.state["mode"] == "flaky"
        assert c.post("/api/chaos", json={"service": "evil.com", "mode": "flaky"}).status_code == 404       # only configured targets
        assert c.post("/api/chaos", json={"service": "payment-service", "mode": "rm -rf"}).status_code == 422
    dead = mk(chaos_enabled=True, chaos_targets="x=http://127.0.0.1:1")
    with TestClient(create_app(dead.s, dead)) as c:
        assert c.post("/api/chaos", json={"service": "x", "mode": "flaky"}).status_code == 502
        assert c.get("/api/chaos").json()["targets"][0]["reachable"] is False
    srv.shutdown()


# ------------------------------------------------------------------ log parsing + instrumentation
def test_logtail_parsing():
    j = logtail.parse_line('{"time":"2030-03-17T17:46:40Z","level":"ERROR","message":"db down","trace_id":"%s","span_id":"%s"}' % ("a" * 32, "b" * 16))
    assert j["level"] == "ERROR" and j["trace_id"] == "a" * 32 and j["message"] == "db down"
    t = logtail.parse_line("2030-03-17 17:46:40,123 WARNING payment slow trace_id=%s span_id=%s" % ("c" * 32, "d" * 16))
    assert t["level"] == "WARNING" and t["trace_id"] == "c" * 32 and t["timestamp"].startswith("2030-03-17T17:46:40.123")
    plain = logtail.parse_line("something happened with no structure")
    assert plain["trace_id"] is None and plain["level"] == "INFO"
    assert logtail.parse_line("   \n") is None and logtail.parse_line("{broken json")["message"] == "{broken json"


def test_instrument_init_exports_real_otlp_to_endpoint(tmp_path):
    """tracemind.instrument.init() really exports spans+logs (protobuf) that a separate TraceMind process decodes over HTTP.
    (TraceMind must run in its own process: instrumenting it in-process would trace its own SQLite writes.)"""
    import logging, os, socket, subprocess, sys
    from tracemind.instrument import init
    with socket.socket() as so:
        so.bind(("127.0.0.1", 0)); port = so.getsockname()[1]
    db = str(tmp_path / "ingest.db")
    srv = subprocess.Popen([sys.executable, "-m", "tracemind.app"], env={**os.environ, "DB_PATH": db, "PORT": str(port), "GRAPH_BACKEND": "memory",
                                                                          "DETECTOR_INTERVAL_S": "0", "LLM_AUTO_DETECT": "false"})
    try:
        for _ in range(100):
            try:
                httpx.get(f"http://127.0.0.1:{port}/api/health", timeout=1); break
            except Exception:
                time.sleep(0.1)
        h = init("unit-real-app", endpoint=f"http://127.0.0.1:{port}", metrics=False)
        from opentelemetry import trace
        with trace.get_tracer("t").start_as_current_span("work", kind=trace.SpanKind.SERVER) as sp:
            sp.set_attribute("app.customer_id", "c1")
            logging.getLogger("unit").error("real log inside span")
        h.flush(); time.sleep(1.0); h.shutdown()
        conn = httpx.get(f"http://127.0.0.1:{port}/api/connect").json()
    finally:
        srv.terminate(); srv.wait(10)
    st = Store(db)
    spans = [s for s in st.spans_in_window(0, 2**62) if s["service"] == "unit-real-app"]
    logs = [l for l in st.logs_in_window(0, 2**62) if "real log inside span" in l["body"]]
    assert len(spans) == 1 and spans[0]["simulated"] is False and spans[0]["attrs"]["app.customer_id"] == "c1"
    assert logs and logs[0]["severity"] == "ERROR" and logs[0]["trace_id"] == spans[0]["trace_id"] and logs[0]["span_id"] == spans[0]["span_id"]
    assert conn["services"][0]["service"] == "unit-real-app" and conn["services"][0]["origin"] == "live"
