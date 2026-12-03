"""Graph-RAG + LLM handling. The 'LLM' here is a local STUB that speaks the OpenAI chat-completions protocol:
these tests prove contract handling and anti-hallucination validation, NOT the quality of any real model."""
import json
import threading
from http.server import BaseHTTPRequestHandler, HTTPServer

import pytest

from tests.conftest import S, T0, make_settings
from tests.test_rca_scenarios import scenario
from tracemind.graph import MemoryGraphStore
from tracemind.llm import LLMClient, parse_json_object, validate_llm_output
from tracemind.pipeline import Pipeline
from tests.synth import load


class Stub(BaseHTTPRequestHandler):
    mode = "good"; seen_contexts: list = []

    def log_message(self, *a): pass

    def _send(self, code, obj):
        b = json.dumps(obj).encode(); self.send_response(code); self.send_header("Content-Type", "application/json")
        self.send_header("Content-Length", str(len(b))); self.end_headers(); self.wfile.write(b)

    def do_GET(self):
        self._send(200, {"data": [{"id": "stub-model"}]})

    def do_POST(self):
        body = json.loads(self.rfile.read(int(self.headers["Content-Length"])))
        ctx = json.loads(body["messages"][1]["content"].split("Context JSON:\n", 1)[1])
        Stub.seen_contexts.append(ctx)
        ids = list(ctx["evidence"].keys())[:2]
        m = Stub.mode
        if m == "http500":
            return self._send(500, {"error": "boom"})
        if m == "garbage":
            content = "I think the database is broken, trust me."
        elif m == "hallucinate":
            content = json.dumps({"summary": "Commit deadbeefcafe broke it", "what_happened": "see span:" + "f" * 32 + ":" + "e" * 16,
                                  "root_cause": "payment-service is definitely the confirmed root cause", "confidence_statement": "high",
                                  "claims": [{"text": "fake", "evidence_ids": ["span:" + "1" * 32 + ":" + "2" * 16]},
                                             {"text": "real", "evidence_ids": ids + ["log:ffffffffffffffffffff"]}],
                                  "sequence_of_events": [{"text": "no evidence", "evidence_ids": []}], "next_steps": ["look"]})
        else:
            content = "```json\n" + json.dumps({"summary": "ok", "what_happened": "failure", "root_cause": "suspected: " + ctx["engine_verdict"],
                                                 "confidence_statement": "moderate", "claims": [{"text": "c", "evidence_ids": ids}],
                                                 "sequence_of_events": [], "impacted_services": [], "next_steps": ["n"]}) + "\n```"
        self._send(200, {"choices": [{"message": {"content": content}}]})


@pytest.fixture
def stub():
    srv = HTTPServer(("127.0.0.1", 0), Stub); threading.Thread(target=srv.serve_forever, daemon=True).start()
    Stub.mode = "good"; Stub.seen_contexts = []
    yield f"http://127.0.0.1:{srv.server_port}/v1"
    srv.shutdown()


def run(url, fault="db_down", model="stub-model"):
    p = Pipeline(make_settings(llm_base_url=url, llm_model=model), graph=MemoryGraphStore())
    load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 5, fault=fault)
    p.detect_and_investigate(T0 + 70 * S)
    return p, p.store.get_report(p.store.list_incidents()[0]["id"])


def test_llm_ping_and_model_is_configuration(stub):
    assert LLMClient(stub, "stub-model").ping()[0]
    ok, msg = LLMClient(stub, "other-model").ping(); assert not ok and "not served" in msg
    assert not LLMClient("http://127.0.0.1:1", "m").ping()[0]
    ok, msg = LLMClient(stub, "").ping(); assert not ok and msg.startswith("not configured")
    auto = LLMClient(stub, "", auto_detect=True)                       # Ollama-style discovery of a served model
    assert auto.configured and auto.model == "stub-model" and auto.model_source == "auto-detected"
    c = LLMClient(stub, "x"); c.set_model("stub-model"); assert c.ping()[0] and c.model_source == "selected in dashboard"


def test_good_llm_output_used_and_context_is_graph_evidence_only(stub):
    p, rep = run(stub)
    ex = rep["explanation"]
    assert ex["source"] == "llm" and ex["model"] == "stub-model" and ex["rejected_claims"] == []
    ctx = Stub.seen_contexts[0]
    assert ctx["engine_verdict"] == "suspected" and ctx["graph"]["nodes"] > 10
    allowed = set(rep["evidence_index"])
    assert set(ctx["evidence"]) <= allowed                              # nothing the engine didn't retrieve
    assert all(c["service"] for c in ctx["ranked_candidates"]) and ctx["ranked_candidates"][0]["service"] == "database-service"
    assert p.health()["components"]["llm"]["status"] == "ok"


def test_hallucinated_ids_are_rejected_and_overconfidence_is_corrected(stub):
    Stub.mode = "hallucinate"
    _, rep = run(stub)
    ex = rep["explanation"]
    assert ex["source"] == "llm"
    reasons = " | ".join(r["reason"] for r in ex["rejected_claims"])
    assert "no valid evidence ids" in reasons and "unknown evidence ids removed" in reasons
    out = ex["explanation"]
    assert all(c["evidence_ids"] and set(c["evidence_ids"]) <= set(rep["evidence_index"]) for c in out["claims"])
    assert "f" * 32 not in out["what_happened"] and "unverified-id-removed" in out["what_happened"]
    assert out["sequence_of_events"] == []


def test_llm_garbage_or_http_error_falls_back_visibly(stub):
    for mode in ("garbage", "http500"):
        Stub.mode = mode
        _, rep = run(stub)
        ex = rep["explanation"]
        assert ex["source"] == "deterministic_template" and ex["llm_status"].startswith("failed")
        assert "database-service" in ex["explanation"]["root_cause"]          # still evidence-based


def test_llm_unreachable_never_breaks_investigation():
    p, rep = run("http://127.0.0.1:1/v1")
    assert rep["verdict"] == "suspected" and rep["explanation"]["source"] == "deterministic_template"
    assert p.health()["components"]["llm"]["status"] == "down"


def test_inconclusive_verdict_overrides_overconfident_llm():
    ids = {"a"}
    out, rej = validate_llm_output({"root_cause": "This is definitely the root cause", "summary": "s"}, ids, "inconclusive")
    assert "could not be determined" in out["root_cause"] and rej
    p = Pipeline(make_settings(), graph=MemoryGraphStore())
    load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 25)
    p.detect_and_investigate(T0 + 70 * S)
    rep = p.store.get_report(p.store.list_incidents()[0]["id"])
    ctx_verdict = rep["explanation"]["explanation"]["confidence_statement"]
    assert ctx_verdict == "Inconclusive."


def test_graph_unavailable_degrades_visibly():
    class Broken(MemoryGraphStore):
        def merge_node(self, *a, **k): raise RuntimeError("neo4j down")
    p = Pipeline(make_settings(), graph=Broken())
    load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 5, fault="db_down")
    p.detect_and_investigate(T0 + 70 * S)
    rep = p.store.get_report(p.store.list_incidents()[0]["id"])
    steps = {s["step"]: s["status"] for s in rep["pipeline"]}
    assert steps["graph_build"] == "failed" and rep["graph"]["status"] == "error"
    assert rep["verdict"] == "suspected" and rep["graph"]["topology_source"] == "correlation_edges"   # RCA survives, says so
    assert p.runtime["graph_rag"]["failed"] == 1


def test_parse_json_object_variants():
    assert parse_json_object('```json\n{"a":1}\n```') == {"a": 1}
    assert parse_json_object('Sure! {"a": {"b": 2}} done') == {"a": {"b": 2}}
    for bad in ("no json", "[1,2]", ""):
        with pytest.raises(Exception):
            parse_json_object(bad)
