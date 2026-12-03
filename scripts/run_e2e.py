"""LIVE end-to-end scenarios: real OpenTelemetry-instrumented demo microservices -> OTLP -> TraceMind.

Starts TraceMind (own sqlite DB + chosen graph backend) and the four demo services, runs the 7 required
scenarios, prints PASS/FAIL per check and writes docs/e2e_results.json. Demo traffic is SIMULATED.

  python scripts/run_e2e.py                 # in-memory graph
  E2E_GRAPH=neo4j NEO4J_PASSWORD=... python scripts/run_e2e.py   # real Neo4j (if you have one)
"""
from __future__ import annotations
import json
import os
import sqlite3
import subprocess
import sys
import tempfile
import threading
import time
from pathlib import Path

import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "demo"))
from loadgen import run_load  # noqa: E402
from run_demo import SERVICES, start_services, wait_ready  # noqa: E402

PORT = int(os.getenv("E2E_PORT", "8010"))
BASE = f"http://127.0.0.1:{PORT}"
DB = os.path.join(tempfile.mkdtemp(), "e2e.db")
RESULTS: list[dict] = []
cur: dict = {}


def check(desc: str, ok: bool, detail: str = ""):
    cur["checks"].append({"check": desc, "status": "PASS" if ok else "FAIL", "detail": str(detail)[:300]})
    print(f"    [{'PASS' if ok else 'FAIL'}] {desc}" + (f"  ({detail})" if detail and not ok else ""))
    return ok


def scenario(name):
    def deco(fn):
        def run():
            global cur
            cur = {"scenario": name, "checks": []}
            print(f"\n=== {name}")
            t = time.time()
            try:
                fn()
            except Exception as e:  # noqa: BLE001
                import traceback; traceback.print_exc()
                check("scenario ran without exception", False, repr(e))
            cur["status"] = "PASS" if cur["checks"] and all(c["status"] == "PASS" for c in cur["checks"]) else "FAIL"
            cur["seconds"] = round(time.time() - t, 1)
            RESULTS.append(cur)
        run.__name__ = fn.__name__
        return run
    return deco


api = httpx.Client(base_url=BASE, timeout=60)


def fault(service, mode, delay=1500):
    port = dict(SERVICES)[service]
    httpx.post(f"http://127.0.0.1:{port}/admin/fault", json={"mode": mode, "delay_ms": delay}, timeout=5).raise_for_status()


def clear_faults():
    for s, _ in SERVICES:
        fault(s, "none")


def fresh(baseline_s=26, rps=8):
    api.post("/api/admin/reset").raise_for_status()
    clear_faults()
    run_load(rps, baseline_s)
    time.sleep(2.5)


def fault_phase(seconds=6, rps=8):
    run_load(rps, seconds)
    time.sleep(2.5)  # let batch exporters flush; keeps the faulty traffic inside the detection window


def detect():
    r = api.post("/api/detect"); r.raise_for_status()
    print("    detect ->", r.json())
    if os.getenv("E2E_DEBUG"):
        con = sqlite3.connect(DB, timeout=30); now = time.time_ns()
        for lo, hi, nm in ((now - 12_000_000_000, now, "window"), (now - 48_000_000_000, now - 12_000_000_000, "baseline")):
            rows = con.execute("SELECT service,count(*),round(avg(duration_ms)),round(max(duration_ms)) FROM spans WHERE kind='SERVER' AND start_ns>=? AND start_ns<? GROUP BY 1", (lo, hi)).fetchall()
            print("    ", nm, rows)
        print("     kinds", con.execute("SELECT kind,count(*) FROM spans GROUP BY 1").fetchall()); con.close()
    return r.json()


def top_incident():
    items = api.get("/api/incidents").json()["items"]
    return items[0] if items else None


# --------------------------------------------------------------------------------------------
@scenario("1. Normal operation")
def s1():
    fresh(26)
    d = detect()
    check("no anomalies detected", d["anomalies_detected"] == 0, d)
    check("no incidents created", api.get("/api/incidents").json()["count"] == 0)
    ov = api.get("/api/overview").json()
    check("dashboard overview shows 4 services", len(ov["services"]) == 4, [s["service"] for s in ov["services"]])
    check("all services healthy", all(s["status"] == "healthy" for s in ov["services"]), [(s["service"], s["status"]) for s in ov["services"]])
    h = api.get("/api/health").json()["components"]
    check("trace + log ingestion report real data", h["otlp_traces_ingestion"]["status"] == "ok" and h["log_ingestion"]["status"] == "ok",
          (h["otlp_traces_ingestion"], h["log_ingestion"]))


def common_incident_checks(expect_type, expect_service):
    inc = top_incident()
    check("incident auto-created by detector", inc is not None)
    if not inc:
        return None, None
    check(f"anomaly type {expect_type} on {expect_service}",
          any(a["type"] == expect_type and a["service"] == expect_service for a in inc["anomalies"]),
          [(a["service"], a["type"]) for a in inc["anomalies"]])
    check("incident has id, severity, window, status", all(inc.get(k) for k in ("id", "severity", "window_start_ns", "status")))
    check("investigation triggered automatically (status rca_complete)", inc["status"] == "rca_complete", inc["status"])
    rep = api.get(f"/api/incidents/{inc['id']}/rca").json()
    check("pipeline steps all ok", all(s["status"] == "ok" for s in rep["pipeline"]), rep["pipeline"])
    return inc, rep


def graph_checks(inc, rep, svc):
    g = api.get(f"/api/incidents/{inc['id']}/graph").json()
    labels = {n["label"] for n in g["nodes"]}
    types = {e["type"] for e in g["edges"]}
    check("graph has Service/Span/Trace/LogEvent/Anomaly/Incident nodes", {"Service", "Span", "Trace", "LogEvent", "Anomaly", "Incident"} <= labels, labels)
    check("graph has SERVICE_CALLS, PRODUCED_SPAN, CHILD_OF, DETECTED_ANOMALY, ASSOCIATED_WITH_INCIDENT",
          {"SERVICE_CALLS", "PRODUCED_SPAN", "CHILD_OF", "DETECTED_ANOMALY", "ASSOCIATED_WITH_INCIDENT"} <= types, types)
    check("graph has node 'service:%s'" % svc, any(n["id"] == f"service:{svc}" for n in g["nodes"]))
    ts_ok = all("ts_ns" in n["props"] for n in g["nodes"] if n["label"] in ("Span", "LogEvent", "Anomaly"))
    check("temporal nodes carry ts_ns timestamps", ts_ok)
    unv = (rep["graph"]["retrieval"] or {}).get("unverified_evidence_ids", ["?"])
    check("Graph-RAG: every cited evidence id exists in the graph", unv == [], unv)


@scenario("2. Latency spike (payment-service +1500ms)")
def s2():
    fresh(); fault("payment-service", "latency"); fault_phase(); detect()
    inc, rep = common_incident_checks("latency_spike", "payment-service")
    if not rep: return
    c = rep["candidates"][0]
    check("RCA verdict suspected, top cause payment-service", rep["verdict"] == "suspected" and c["service"] == "payment-service", (rep["verdict"], c["service"]))
    check("cause classified as latency_regression", c["cause_type"] == "latency_regression", c["cause_type"])
    check("supporting span evidence present", len(c["supporting_spans"]) > 0)
    check("callers ranked lower (checkout/user not top)", all(x["confidence"] < c["confidence"] for x in rep["candidates"][1:]))
    check("candidate status is 'suspected' (never confirmed)", c["status"] == "suspected")
    graph_checks(inc, rep, "payment-service")
    tr = api.get(f"/api/incidents/{inc['id']}/traces").json()
    check("traces API returns slow traces with spans", tr["count"] > 0 and tr["items"][0]["spans"], tr["count"])
    check("metrics API returns anomalies + dependency edges", len(api.get(f"/api/incidents/{inc['id']}/metrics").json()["dependency_edges"]) >= 3)


@scenario("3. HTTP 500 failure (payment-service)")
def s3():
    fresh(); fault("payment-service", "error500"); fault_phase(); detect()
    inc, rep = common_incident_checks("http_5xx_spike", "payment-service")
    if not rep: return
    c = rep["candidates"][0]
    check("top cause payment-service", c["service"] == "payment-service", c["service"])
    check("cause = unhandled_exception", c["cause_type"] == "unhandled_exception", c["cause_type"])
    check("log evidence cites the KeyError log", any("KeyError" in l["body"] for l in c["supporting_logs"]))
    check("log linked by exact trace_id+span_id", any(l["link_method"] == "trace_id+span_id" for l in c["supporting_logs"]),
          [l["link_method"] for l in c["supporting_logs"]])
    check("checkout & user listed as impacted", {"checkout-service", "user-service"} <= {i["service"] for i in rep["impacted_services"]})
    graph_checks(inc, rep, "payment-service")


@scenario("4. Database connection failure")
def s4():
    fresh(); fault("database-service", "db_down"); fault_phase(); detect()
    inc, rep = common_incident_checks("http_5xx_spike", "database-service")
    if not rep: return
    if os.getenv("E2E_DEBUG"):
        for x in rep["candidates"]: print("    SIG", x["service"], x["confidence"], x["signals"], "quality", rep["correlation"]["quality"])
    c = rep["candidates"][0]
    check("top cause is database-service (not the callers that error later)", c["service"] == "database-service", c["service"])
    check("cause = database_connection_failure", c["cause_type"] == "database_connection_failure", c["cause_type"])
    check("log evidence mentions Connection refused", any("onnection refused" in l["body"] for l in c["supporting_logs"]))
    imp = {i["service"] for i in rep["impacted_services"]}
    check("payment, checkout and user impacted", {"payment-service", "checkout-service", "user-service"} <= imp, imp)
    edges = {(e["caller"], e["callee"]) for e in rep["correlation"]["edges"]}
    check("dependency chain user->checkout->payment->database discovered from traces",
          {("user-service", "checkout-service"), ("checkout-service", "payment-service"), ("payment-service", "database-service")} <= edges, edges)
    check("caller services have much lower evidence strength", all(x["confidence"] < c["confidence"] - 0.3 for x in rep["candidates"][1:]),
          [(x["service"], x["confidence"]) for x in rep["candidates"]])
    check("remediation recommendations exist, all require approval and none executed",
          rep["recommendations"] and all(r["requires_approval"] and r["status"] == "proposed" for r in rep["recommendations"]))
    graph_checks(inc, rep, "database-service")


@scenario("5. Recent deployment (association, not blind blame)")
def s5():
    fresh()
    now = time.time()
    api.post("/api/deployments", json={"service": "payment-service", "version": "v2.4.0", "commit_sha": "a1b2c3d4e5f6a7b8c9d0",
                                      "timestamp": now - 20, "description": "SIMULATED deploy: new currency handling",
                                      "commit_message": "refactor currency conversion", "commit_author": "dev-a", "simulated": True}).raise_for_status()
    api.post("/api/deployments", json={"service": "user-service", "version": "v9.0.1", "timestamp": now - 25,
                                      "description": "SIMULATED unrelated deploy", "simulated": True}).raise_for_status()
    fault("payment-service", "error500"); fault_phase(); detect()
    inc, rep = common_incident_checks("http_5xx_spike", "payment-service")
    if not rep: return
    c = rep["candidates"][0]
    check("payment deployment attached to top cause", any(d["version"] == "v2.4.0" for d in c["deployments"]), c["deployments"])
    check("attachment carries 'association only' caveat", all("does not prove" in d["caveat"] for d in c["deployments"]))
    check("commit evidence attached", any(d["commit_evidence_id"] for d in c["deployments"]))
    by = {d["service"]: d for d in rep["related_deployments"]}
    check("payment deployment marked implicated", by["payment-service"]["implicated"] is True)
    check("unrelated user-service deployment NOT implicated", by["user-service"]["implicated"] is False, by["user-service"]["note"])
    check("a rollback recommendation exists and is NOT executed", any(r["action_type"] == "rollback" and r["status"] == "proposed" for r in rep["recommendations"]))
    # healthy follow-up: deployment alone must not create an incident
    fresh(26)
    api.post("/api/deployments", json={"service": "checkout-service", "version": "v3.0.0", "timestamp": time.time() - 5, "simulated": True})
    run_load(8, 6); time.sleep(2.5)
    detect()
    check("deployment with healthy traffic creates no incident", api.get("/api/incidents").json()["count"] == 0)


@scenario("6. Incomplete telemetry (database-service never exported telemetry, logs lost)")
def s6():
    fresh(); fault("database-service", "db_down"); fault_phase()
    con = sqlite3.connect(DB, timeout=30)
    con.execute("DELETE FROM spans WHERE service='database-service'")
    con.execute("DELETE FROM logs"); con.commit(); con.close()
    detect()
    inc = top_incident()
    check("incident still created from remaining telemetry", inc is not None)
    if not inc: return
    rep = api.get(f"/api/incidents/{inc['id']}/rca").json()
    gaps = {g["type"] for g in rep["correlation"]["gaps"]}
    check("gaps reported (no_logs)", "no_logs" in gaps, gaps)
    c = rep["candidates"][0] if rep["candidates"] else None
    check("does NOT invent database-service as a cause without evidence",
          c is None or c["service"] != "database-service", c and c["service"])
    check("confidence capped (not 'likely') because logs are missing", c is None or c["strength"] != "likely", c and (c["confidence"], c["strength"]))
    check("correlation quality reduced", rep["correlation"]["quality"] < 0.95, rep["correlation"]["quality"])
    check("report is still generated with explanation", bool(rep["explanation"]["explanation"]["root_cause"]))
    # the evidence the report cites must exist in stored telemetry
    idx = rep["evidence_index"]
    sp_ids = [e for e in idx if e.startswith("span:")]
    con = sqlite3.connect(DB, timeout=30)
    missing = [i for i in sp_ids if not con.execute("SELECT 1 FROM spans WHERE trace_id=? AND span_id=?", tuple(i.split(":")[1:])).fetchone()]
    con.close()
    check("every cited span exists in the telemetry store (nothing fabricated)", not missing, missing[:3])


@scenario("7. No identifiable root cause (all traffic stops; no failing telemetry exists)")
def s7():
    fresh(26, rps=8)
    time.sleep(12)  # silence: nothing arrives inside the detection window
    detect()
    inc = top_incident()
    check("service_unavailable anomaly raised an incident", inc is not None and any(a["type"] == "service_unavailable" for a in inc["anomalies"]),
          inc and [a["type"] for a in inc["anomalies"]])
    if not inc: return
    rep = api.get(f"/api/incidents/{inc['id']}/rca").json()
    check("verdict is inconclusive", rep["verdict"] == "inconclusive", rep["verdict"])
    check("no root-cause service asserted", rep["root_cause_service"] is None)
    check("explanation states root cause could not be determined", "could not be determined" in rep["explanation"]["explanation"]["root_cause"].lower())
    check("recommendation is to collect more telemetry", any("more telemetry" in r["title"].lower() for r in rep["recommendations"]))


@scenario("8. Remediation safety + API protection")
def s8():
    fresh(); fault("database-service", "db_down"); fault_phase(); detect()
    inc = top_incident()
    rep = api.get(f"/api/incidents/{inc['id']}/rca").json()
    rem = next(r for r in rep["recommendations"] if r["executable"])
    r = api.post(f"/api/remediations/{rem['id']}/execute", json={"actor": "sre"})
    check("execute WITHOUT approval is refused (409)", r.status_code == 409, r.text[:120])
    check("approve works", api.post(f"/api/remediations/{rem['id']}/approve", json={"actor": "sre", "note": "ok"}).status_code == 200)
    r = api.post(f"/api/remediations/{rem['id']}/execute", json={"actor": "sre"}).json()
    check("approved execute is a DRY RUN (no infrastructure change)", r["status"] == "executed_dry_run" and r["result"]["dry_run"] is True, r.get("result"))


@scenario("9. Intermittent failures (payment-service flaky 50%)")
def s9():
    fresh(); fault("payment-service", "flaky"); fault_phase(); detect()
    inc, rep = common_incident_checks("http_5xx_spike", "payment-service")
    if not rep: return
    c = rep["candidates"][0]
    check("top cause payment-service", c["service"] == "payment-service", [(x["service"], x["confidence"]) for x in rep["candidates"]])
    check("intermittent failure log cited", any("intermittent" in l["body"] for l in c["supporting_logs"]))
    check("runbook steps attached to recommendation", any(r.get("steps") for r in rep["recommendations"]))


@scenario("10. DB connection pool exhaustion")
def s10():
    fresh(); fault("database-service", "pool_exhaustion", 0.6); fault_phase(); detect()
    inc, rep = common_incident_checks("http_5xx_spike", "database-service")
    if not rep: return
    c = rep["candidates"][0]
    check("top cause database-service", c["service"] == "database-service", c["service"])
    check("classified database_connection_failure from 'too many connections'", c["cause_type"] == "database_connection_failure", c["cause_type"])


@scenario("11. Bad deployment (checkout-service v2.3.1) auto-recorded by the release")
def s11():
    fresh(); fault("checkout-service", "bad_deploy", 0.6); fault_phase(); detect()
    inc, rep = common_incident_checks("http_5xx_spike", "checkout-service")
    if not rep: return
    c = rep["candidates"][0]
    check("top cause checkout-service", c["service"] == "checkout-service", [(x["service"], x["confidence"]) for x in rep["candidates"]])
    check("cause = unhandled_exception (NullPointerException log)", c["cause_type"] == "unhandled_exception", c["cause_type"])
    check("deployment v2.3.1 attached + commit evidence", any(d["version"] == "v2.3.1" and d["commit_evidence_id"] for d in c["deployments"]), c["deployments"])
    check("rollback is only a proposal", any(r["action_type"] == "rollback" and r["status"] == "proposed" for r in rep["recommendations"]))
    live = api.get("/api/live").json()
    check("live narrative mentions the deployment", any("Deployment of checkout-service" in x for x in live["narrative"]), live["narrative"][-4:])


@scenario("12. Memory leak (payment-service) -> out-of-memory failures")
def s12():
    fresh(26, 6); fault("payment-service", "memory_leak")
    run_load(6, 20); time.sleep(8)
    pred = api.get("/api/predictions").json()["items"]
    check("early warning: memory growth flagged BEFORE/while failing", any(p["service"] == "payment-service" and "memory" in p["signal"] for p in pred), pred)
    run_load(6, 6); time.sleep(2.5)
    detect(); inc = top_incident()
    check("incident created", inc is not None)
    if not inc: return
    rep = api.get(f"/api/incidents/{inc['id']}/rca").json()
    c = rep["candidates"][0]
    check("top cause payment-service, resource_exhaustion", c["service"] == "payment-service" and c["cause_type"] == "resource_exhaustion", (c["service"], c["cause_type"]))
    fault("payment-service", "none")


@scenario("13. Live view + churn risk + connect info (real telemetry)")
def s13():
    fresh(26, 8)
    live = api.get("/api/live").json()
    check("live snapshot has narrative about telemetry arriving", any("received" in x for x in live["narrative"]), live["narrative"][:2])
    check("live shows 4 services with request counts", len([r for r in live["services"] if r["requests"]]) == 4, [(r["service"], r["requests"]) for r in live["services"]])
    check("origin labelled simulated for demo services", all(r["origin"] == "simulated" for r in live["services"]))
    fault("database-service", "db_down"); run_load(8, 6); time.sleep(2.5)
    ch = api.get("/api/churn").json()
    check("churn: customers identified from real span attribute", ch["status"] == "ok" and ch["summary"]["customers_analysed"] >= 10, ch.get("hint") or ch["summary"])
    check("churn: at-risk customers traced to database-service", ch["summary"]["at_risk_by_root_cause_service"].get("database-service", 0) >= 3, ch["summary"])
    check("churn: disclaimer states it is a heuristic", "not a trained model" in ch["method"])
    cn = api.get("/api/connect").json()
    check("connect lists discovered services with origin", len(cn["services"]) == 4 and cn["services"][0]["origin"] == "simulated")
    check("connect gives python/node/java snippets", all(k in cn["snippets"] for k in ("python_zero_code", "node", "java")))
    fault("database-service", "none")


def main():
    env = {**os.environ, "DB_PATH": DB, "PORT": str(PORT), "DETECTOR_INTERVAL_S": "0", "ALLOW_RESET": "1",
           "GRAPH_BACKEND": os.getenv("E2E_GRAPH", "memory"), "DETECT_WINDOW_S": "12", "DETECT_BASELINE_S": "36",
           "DETECT_MIN_REQUESTS": "8", "WINDOW_BEFORE_S": "30", "WINDOW_AFTER_S": "5", "AUTO_RESOLVE_S": "0",
           "INCIDENT_COOLDOWN_S": "1", "CHAOS_ENABLED": "1"}
    tm = subprocess.Popen([sys.executable, "-m", "tracemind.app"], cwd=ROOT, env=env)
    procs = []
    try:
        for _ in range(60):
            try:
                httpx.get(f"{BASE}/api/health", timeout=1); break
            except Exception:
                time.sleep(0.5)
        procs = start_services(BASE)
        wait_ready()
        run_load(5, 6); time.sleep(2)  # warm-up: cold-start requests would pollute the first baseline
        print("stack up: TraceMind + 4 OpenTelemetry-instrumented demo services (SIMULATED traffic)")
        health = api.get("/api/health").json()
        print("graph backend:", health["components"]["neo4j"])
        only = os.getenv("E2E_ONLY")
        for fn in (s1, s2, s3, s4, s5, s6, s7, s8, s9, s10, s11, s12, s13):
            if not only or fn.__name__ in only.split(","):
                fn()
    finally:
        for p in procs + [tm]:
            p.terminate()
        for p in procs + [tm]:
            try: p.wait(8)
            except Exception: p.kill()
    out = ROOT / "docs" / "e2e_results.json"
    merged = {}
    if out.exists() and os.getenv("E2E_ONLY"):
        merged = {r["scenario"]: r for r in json.loads(out.read_text()).get("results", [])}
    for r in RESULTS:
        merged[r["scenario"]] = r
    out.write_text(json.dumps({"graph_backend": os.getenv("E2E_GRAPH", "memory"),
                               "results": sorted(merged.values(), key=lambda r: r["scenario"])}, indent=2))
    print("\n================ SUMMARY")
    for r in RESULTS:
        n = len(r["checks"]); ok = sum(c["status"] == "PASS" for c in r["checks"])
        print(f"  {r['status']:4}  {r['scenario']}  ({ok}/{n} checks, {r['seconds']}s)")
    sys.exit(0 if all(r["status"] == "PASS" for r in RESULTS) else 1)


if __name__ == "__main__":
    main()
