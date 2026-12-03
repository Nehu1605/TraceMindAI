"""Connect a REAL application (examples/real_app, real SQLite, NOT flagged simulated) and verify the full path:
real OTel spans + real logs + real metrics -> detection -> RCA, then a real DB lock as the failure. ~60 s."""
import os, subprocess, sys, tempfile, time
from pathlib import Path
import httpx

ROOT = Path(__file__).resolve().parent.parent
sys.path.insert(0, str(ROOT / "examples" / "real_app"))
from traffic import run  # noqa: E402

PORT, APP = 8011, 8200
BASE = f"http://127.0.0.1:{PORT}"
res = []
def check(d, ok, detail=""):
    res.append(ok); print(f"  [{'PASS' if ok else 'FAIL'}] {d}" + (f"  ({detail})" if detail and not ok else ""))

tmp = tempfile.mkdtemp()
env = {**os.environ, "DB_PATH": f"{tmp}/t.db", "PORT": str(PORT), "GRAPH_BACKEND": "memory", "DETECTOR_INTERVAL_S": "0", "DETECT_WINDOW_S": "12",
       "DETECT_BASELINE_S": "36", "DETECT_MIN_REQUESTS": "8", "WINDOW_BEFORE_S": "30", "LLM_AUTO_DETECT": "false", "AUTO_RESOLVE_S": "0"}
tm = subprocess.Popen([sys.executable, "-m", "tracemind.app"], cwd=ROOT, env=env)
app = None
try:
    for _ in range(60):
        try: httpx.get(f"{BASE}/api/health", timeout=1); break
        except Exception: time.sleep(0.5)
    app = subprocess.Popen([sys.executable, str(ROOT / "examples/real_app/app.py")], cwd=ROOT,
                           env={**os.environ, "TRACEMIND_ENDPOINT": BASE, "BOOKSTORE_DB": f"{tmp}/bookstore.db", "PORT": str(APP)})
    for _ in range(60):
        try: httpx.get(f"http://127.0.0.1:{APP}/books", timeout=1); break
        except Exception: time.sleep(0.5)
    print("real app + TraceMind up; sending REAL traffic"); run(f"http://127.0.0.1:{APP}", 4, 6)   # warm-up
    httpx.post(f"{BASE}/api/admin/reset") if env.get("ALLOW_RESET") else None
    t_base = time.time(); st = run(f"http://127.0.0.1:{APP}", 6, 26); time.sleep(2.5)
    print("  healthy traffic:", st)
    d = httpx.post(f"{BASE}/api/detect", timeout=60).json()
    check("healthy real traffic raises no incident", d["anomalies_detected"] == 0, d)
    live = httpx.get(f"{BASE}/api/live").json()
    svc = next((s for s in live["services"] if s["service"] == "bookstore"), None)
    check("service 'bookstore' discovered automatically", svc is not None)
    check("telemetry is labelled LIVE (not simulated)", svc and svc["origin"] == "live", svc)
    check("live narrative describes real telemetry", any("bookstore" in x and "Healthy" in x for x in live["narrative"]), live["narrative"])
    check("real process metrics arrived (CPU/memory)", httpx.get(f"{BASE}/api/health").json()["components"]["otlp_metrics_ingestion"]["status"] == "ok")
    httpx.post(f"http://127.0.0.1:{APP}/admin/lock", params={"seconds": 9})       # REAL failure: DB lock
    st = run(f"http://127.0.0.1:{APP}", 6, 7); time.sleep(2.5)
    print("  traffic during real DB lock:", st)
    d = httpx.post(f"{BASE}/api/detect", timeout=60).json()
    inc = (httpx.get(f"{BASE}/api/incidents").json()["items"] or [None])[0]
    check("incident created from REAL failures", inc is not None and inc["service"] == "bookstore", d)
    if inc:
        rep = httpx.get(f"{BASE}/api/incidents/{inc['id']}/rca").json()
        c = rep["candidates"][0] if rep["candidates"] else {}
        check("root cause = bookstore database error", c.get("service") == "bookstore" and c.get("cause_type") == "database_error", (c.get("service"), c.get("cause_type")))
        check("evidence cites the real error text 'database is locked'",
              any("locked" in (e["text"] or "") for e in rep["evidence_index"].values()), "")
        check("runbook steps include SQLite guidance", any("WAL" in " ".join(r.get("steps", [])) for r in rep["recommendations"]))
        ch = httpx.get(f"{BASE}/api/churn").json()
        check("churn risk computed from real customer attribute", ch["status"] == "ok" and ch["summary"]["at_risk_by_root_cause_service"].get("bookstore", 0) >= 1, ch.get("summary"))
finally:
    for p in (app, tm):
        if p: p.terminate()
    time.sleep(1)
print("\nSUMMARY:", f"{sum(res)}/{len(res)} checks passed"); sys.exit(0 if all(res) else 1)
