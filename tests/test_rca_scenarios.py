"""The 7 required scenarios on CONTROLLED, SIMULATED telemetry (deterministic, run through the whole pipeline)."""
import pytest

from tests.conftest import S, T0, make_settings
from tests.synth import load, shop_trace
from tracemind.graph import MemoryGraphStore
from tracemind.normalize import normalize_log, normalize_span
from tracemind.pipeline import Pipeline


def scenario(fault, deploys=(), **kw):
    p = Pipeline(make_settings(), graph=MemoryGraphStore())
    load(p.store, T0, 60, 5)
    for i, d in enumerate(deploys):
        p.store.upsert_deployment({"id": f"dep{i}", "ts_ns": T0 + d["at"] * S, "simulated": True, **d})
    load(p.store, T0 + 60 * S, 10, 5, fault=fault, **kw)   # fault=None -> healthy traffic continues
    p.detect_and_investigate(T0 + 70 * S)
    incs = p.store.list_incidents()
    return p, (incs[0] if incs else None), (p.store.get_report(incs[0]["id"]) if incs else None)


def test_s1_normal_operation():
    p, inc, rep = scenario(None)
    assert inc is None and all(s["status"] == "healthy" for s in p.service_health(T0 + 70 * S))
    assert p.overview()["incidents"]["total"] == 0


def test_s2_latency_spike():
    p, inc, rep = scenario("latency")
    assert rep["verdict"] == "suspected" and rep["root_cause_service"] == "payment-service"
    c = rep["candidates"][0]
    assert c["cause_type"] == "latency_regression" and c["status"] == "suspected" and c["supporting_spans"]
    assert all(x["confidence"] < c["confidence"] for x in rep["candidates"][1:])
    assert {"latency_spike"} == {a["type"] for a in inc["anomalies"]}


def test_s3_http_500():
    p, inc, rep = scenario("payment_500")
    c = rep["candidates"][0]
    assert c["service"] == "payment-service" and c["cause_type"] == "unhandled_exception"
    assert any("KeyError" in l["body"] and l["link_method"] == "trace_id+span_id" for l in c["supporting_logs"])
    assert {i["service"] for i in rep["impacted_services"]} >= {"checkout-service", "user-service"}
    assert all(s["status"] == "ok" for s in rep["pipeline"])


def test_s4_db_connection_failure_traced_through_chain():
    p, inc, rep = scenario("db_down")
    c = rep["candidates"][0]
    assert c["service"] == "database-service" and c["cause_type"] == "database_connection_failure" and c["strength"] == "likely"
    assert [x["service"] for x in rep["candidates"][1:]] == ["payment-service", "checkout-service", "user-service"]
    assert c["confidence"] - rep["candidates"][1]["confidence"] > 0.4
    assert rep["graph"]["retrieval"]["unverified_evidence_ids"] == []
    # every evidence id cited anywhere exists in the evidence index
    idx = rep["evidence_index"]
    for cand in rep["candidates"]:
        assert set(cand["evidence_ids"]) <= set(idx)


def test_s5_deployment_association_not_blind_blame():
    deps = [{"service": "payment-service", "at": 55, "version": "v2", "commit_sha": "abc1234def", "description": "x"},
            {"service": "user-service", "at": 56, "version": "v9", "description": "unrelated"},
            {"service": "payment-service", "at": 69, "version": "v3-late", "description": "AFTER failure began"}]
    p, inc, rep = scenario("payment_500", deploys=deps)
    c = rep["candidates"][0]
    assert [d["version"] for d in c["deployments"]] == ["v2"]
    assert [d["evidence_id"] for d in c["late_deployments"]] == ["deployment:dep2"]
    assert c["signals"]["deploy"] > 0 and "does not prove" in c["deployments"][0]["caveat"]
    by = {d["version"]: d for d in rep["related_deployments"]}
    assert by["v2"]["implicated"] and not by["v9"]["implicated"] and not by["v3-late"]["implicated"]
    # same failure without any deployment must score lower (deployment adds evidence, never replaces it)
    _, _, base = scenario("payment_500")
    assert c["confidence"] > base["candidates"][0]["confidence"]
    # deployment with healthy traffic -> no incident at all
    p2, inc2, _ = scenario(None, deploys=[{"service": "payment-service", "at": 65, "version": "v"}])
    assert inc2 is None


def test_s5b_deployment_in_unrelated_service_does_not_change_verdict():
    _, _, with_dep = scenario("db_down", deploys=[{"service": "user-service", "at": 58, "version": "v9"}])
    assert with_dep["root_cause_service"] == "database-service"
    assert all(not d["implicated"] for d in with_dep["related_deployments"])


def test_s6_incomplete_telemetry_missing_logs_and_trace_ids():
    p, inc, rep = scenario("db_down", drop_trace_ids_in_logs=True)
    c = rep["candidates"][0]
    assert c["service"] == "database-service"                              # spans alone still identify the origin
    assert {"logs_without_trace_id"} <= {g["type"] for g in rep["correlation"]["gaps"]}
    assert all(l["link_confidence"] <= 0.4 for l in c["supporting_logs"])
    _, _, full = scenario("db_down")
    assert c["confidence"] < full["candidates"][0]["confidence"]           # uncertainty is reflected in the score
    # no logs at all
    p2 = Pipeline(make_settings(), graph=MemoryGraphStore())
    load(p2.store, T0, 60, 5); load(p2.store, T0 + 60 * S, 10, 5, fault="db_down", with_logs=False)
    p2.detect_and_investigate(T0 + 70 * S)
    rep2 = p2.store.get_report(p2.store.list_incidents()[0]["id"])
    gaps2 = {(g["type"], g.get("service")) for g in rep2["correlation"]["gaps"]}
    assert ("service_without_logs", "database-service") in gaps2 and rep2["candidates"][0]["strength"] != "likely"


def test_s6b_missing_service_telemetry_never_invents_cause():
    p = Pipeline(make_settings(), graph=MemoryGraphStore())
    load(p.store, T0, 60, 5)
    for i in range(50):                       # database-service exports NOTHING (uninstrumented)
        sp, lg = shop_trace(T0 + 60 * S + i * 200_000_000, "db_down")
        p.store.insert_spans([normalize_span(x) for x in sp if x["service"] != "database-service"])
        p.store.insert_logs([normalize_log(x) for x in lg if x["service"] != "database-service"])
    p.detect_and_investigate(T0 + 70 * S)
    rep = p.store.get_report(p.store.list_incidents()[0]["id"])
    assert all(c["service"] != "database-service" for c in rep["candidates"])
    assert "unobserved_callee" in {g["type"] for g in rep["correlation"]["gaps"]}
    assert rep["candidates"][0]["strength"] != "likely"            # unobserved dependency -> never 'likely' for the caller


def test_s7_no_identifiable_root_cause():
    p = Pipeline(make_settings(), graph=MemoryGraphStore())
    load(p.store, T0, 60, 5); load(p.store, T0 + 60 * S, 10, 25)            # surge, all healthy
    p.detect_and_investigate(T0 + 70 * S)
    inc = p.store.list_incidents()[0]
    assert {a["type"] for a in inc["anomalies"]} == {"request_volume_change"}
    rep = p.store.get_report(inc["id"])
    assert rep["verdict"] == "inconclusive" and rep["root_cause_service"] is None and rep["candidates"] == []
    assert "could not be determined" in rep["explanation"]["explanation"]["root_cause"].lower()
    assert "more telemetry" in rep["recommendations"][0]["title"].lower()


def test_s7b_two_independent_failures_are_ambiguous():
    # replicate the verdict logic on two near-equal origins via two disjoint failing services
    p = Pipeline(make_settings(), graph=MemoryGraphStore())
    for svc in ("svc-a", "svc-b"):
        for i in range(30):
            t = T0 + 60 * S + i * 300_000_000
            tid = f"{(1 if svc == 'svc-a' else 2) * 10**6 + i:032x}"; sid = f"{i + 1:016x}"
            p.store.insert_spans([normalize_span({"trace_id": tid, "span_id": sid, "service": svc,
                                 "name": "GET /x", "kind": "SERVER", "start_ns": t, "end_ns": t + 5_000_000, "status_code": "ERROR",
                                 "http_status": 500, "simulated": True})])
            p.store.insert_logs([normalize_log({"service": svc, "ts_ns": t + 4_000_000, "body": "boom", "severity": "ERROR",
                                                "trace_id": tid, "span_id": sid, "simulated": True})])
    p.detect_and_investigate(T0 + 70 * S)
    rep = p.store.get_report(p.store.list_incidents()[0]["id"])
    assert rep["verdict"] == "inconclusive" and "equally plausible" in rep["inconclusive_reason"]
