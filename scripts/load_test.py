"""Ingestion LOAD test: concurrent OTLP/JSON span batches against a running TraceMind; reports throughput and latency
percentiles, and (with --probe) checks that /api/health stays responsive while ingesting. Not run in the build sandbox.
  python scripts/load_test.py --base http://127.0.0.1:8000 --workers 8 --seconds 30 --batch 50 [--key tmk_...]"""
import argparse, json, os, statistics, threading, time, uuid, urllib.request
ap = argparse.ArgumentParser(); ap.add_argument("--base", default="http://127.0.0.1:8000"); ap.add_argument("--workers", type=int, default=8)
ap.add_argument("--seconds", type=float, default=30); ap.add_argument("--batch", type=int, default=50); ap.add_argument("--key", default=os.getenv("API_KEY", ""))
ap.add_argument("--probe", action="store_true"); a = ap.parse_args()
def batch(n):
    t = time.time_ns(); sp = []
    for _ in range(n):
        tid, sid = uuid.uuid4().hex, uuid.uuid4().hex[:16]
        sp.append({"traceId": tid, "spanId": sid, "name": "GET /load", "kind": 2, "startTimeUnixNano": str(t), "endTimeUnixNano": str(t + 5_000_000), "status": {"code": 1}, "attributes": []})
    return json.dumps({"resourceSpans": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": "load-svc"}}]}, "scopeSpans": [{"spans": sp}]}]}).encode()
lat, sent, errs, codes, lock, stop = [], [0], [0], {}, threading.Lock(), threading.Event()
def worker():
    while not stop.is_set():
        body = batch(a.batch); req = urllib.request.Request(a.base + "/v1/traces", data=body, method="POST", headers={"Content-Type": "application/json", **({"X-API-Key": a.key} if a.key else {})})
        t = time.time()
        try:
            with urllib.request.urlopen(req, timeout=15) as r: code = r.status
        except urllib.error.HTTPError as e: code = e.code
        except Exception: code = 0
        d = (time.time() - t) * 1000
        with lock:
            lat.append(d); codes[code] = codes.get(code, 0) + 1
            if code == 200: sent[0] += a.batch
            else: errs[0] += 1
probe_lat = []
def prober():
    while not stop.is_set():
        t = time.time()
        try: urllib.request.urlopen(a.base + "/api/health", timeout=10).read()
        except Exception: pass
        probe_lat.append((time.time() - t) * 1000); time.sleep(0.5)
ts = [threading.Thread(target=worker) for _ in range(a.workers)] + ([threading.Thread(target=prober)] if a.probe else [])
t0 = time.time(); [t.start() for t in ts]; time.sleep(a.seconds); stop.set(); [t.join() for t in ts]; el = time.time() - t0
q = lambda v, p: round(statistics.quantiles(v, n=100)[p - 1], 1) if len(v) >= 100 else (round(max(v), 1) if v else None)
print(json.dumps({"seconds": round(el, 1), "workers": a.workers, "batch": a.batch, "spans_accepted": sent[0], "spans_per_s": round(sent[0] / el, 1), "http_codes": codes,
                  "request_ms": {"p50": q(lat, 50), "p95": q(lat, 95), "p99": q(lat, 99)}, "health_probe_ms": {"p50": q(probe_lat, 50), "p95": q(probe_lat, 95), "n": len(probe_lat)} if a.probe else None,
                  "note": "503 + Retry-After means backpressure engaged (MAX_INFLIGHT_INGEST); 429 means a rate limit"}, indent=1))
