"""SOAK test: steady traffic for hours with periodic health/memory/DB-size sampling to find leaks, slowdowns and growth. Not run
in the build sandbox. Run alongside the server:
  python scripts/soak_test.py --base http://127.0.0.1:8000 --hours 4 --rps 20 --pid <tracemind pid> --db tracemind.db
Samples every minute to docs/soak_samples.csv. Judge: RSS flat after warm-up, p95 latency flat, DB growth matches expectation (use RETENTION_DAYS)."""
import argparse, csv, json, os, threading, time, uuid, urllib.request
ap = argparse.ArgumentParser(); ap.add_argument("--base", default="http://127.0.0.1:8000"); ap.add_argument("--hours", type=float, default=1); ap.add_argument("--rps", type=int, default=20)
ap.add_argument("--pid", type=int, default=0); ap.add_argument("--db", default=""); ap.add_argument("--key", default=os.getenv("API_KEY", "")); a = ap.parse_args()
try: import psutil
except ImportError: psutil = None
stop = threading.Event(); lat = []
def emit():
    while not stop.is_set():
        t0 = time.time(); n = max(1, a.rps)
        sp = [{"traceId": uuid.uuid4().hex, "spanId": uuid.uuid4().hex[:16], "name": "GET /soak", "kind": 2, "startTimeUnixNano": str(time.time_ns()), "endTimeUnixNano": str(time.time_ns() + 4_000_000), "status": {"code": 1}} for _ in range(n)]
        body = json.dumps({"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "soak-svc"}}]}, "scopeSpans": [{"spans": sp}]}]}).encode()
        req = urllib.request.Request(a.base + "/v1/traces", data=body, method="POST", headers={"Content-Type": "application/json", **({"X-API-Key": a.key} if a.key else {})})
        try: urllib.request.urlopen(req, timeout=15).read()
        except Exception: pass
        lat.append((time.time() - t0) * 1000); time.sleep(max(0, 1 - (time.time() - t0)))
threading.Thread(target=emit, daemon=True).start()
path = os.path.join(os.path.dirname(__file__), "..", "docs", "soak_samples.csv"); end = time.time() + a.hours * 3600
with open(path, "w", newline="") as f:
    w = csv.writer(f); w.writerow(["minute", "ingest_ms_p95", "health_ms", "rss_mb", "db_mb", "incidents"])
    m = 0
    while time.time() < end:
        time.sleep(60); m += 1; t = time.time()
        try: urllib.request.urlopen(a.base + "/api/health", timeout=10).read(); h = (time.time() - t) * 1000
        except Exception: h = -1
        try: inc = json.loads(urllib.request.urlopen(a.base + "/api/incidents", timeout=10).read())["count"]
        except Exception: inc = -1
        rss = round(psutil.Process(a.pid).memory_info().rss / 1e6, 1) if psutil and a.pid else ""
        db = round(os.path.getsize(a.db) / 1e6, 1) if a.db and os.path.exists(a.db) else ""
        p95 = round(sorted(lat[-60:])[int(len(lat[-60:]) * .95) - 1], 1) if len(lat) >= 5 else ""
        w.writerow([m, p95, round(h, 1), rss, db, inc]); f.flush(); print(m, p95, round(h, 1), rss, db, inc)
stop.set()
