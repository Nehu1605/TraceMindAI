"""Demo microservice (one file, four roles) instrumented with the real OpenTelemetry SDK.

  SERVICE=user-service      PORT=8101  -> calls checkout-service
  SERVICE=checkout-service  PORT=8102  -> calls payment-service
  SERVICE=payment-service   PORT=8103  -> calls database-service
  SERVICE=database-service  PORT=8104  -> leaf

Everything it emits is SIMULATED demo traffic and is tagged resource attribute tracemind.simulated=true.
Faults are injected via POST /admin/fault {"mode": "none|latency|error500|db_down", "delay_ms": 1500}.
Telemetry: OTLP/HTTP traces + logs to TRACEMIND_OTLP (default http://localhost:8000); Prometheus at /metrics.
"""
from __future__ import annotations
import asyncio
import logging
import os
import random
import time

import httpx
import uvicorn
from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import PlainTextResponse
from prometheus_client import CONTENT_TYPE_LATEST, Counter, Histogram, generate_latest

SERVICE = os.getenv("SERVICE", "user-service")
PORT = int(os.getenv("PORT", "8101"))
OTLP = os.getenv("TRACEMIND_OTLP", "http://localhost:8000").rstrip("/")
VERSION = os.getenv("SERVICE_VERSION", "1.0.0")
DOWNSTREAM = {"user-service": os.getenv("CHECKOUT_URL", "http://localhost:8102"),
              "checkout-service": os.getenv("PAYMENT_URL", "http://localhost:8103"),
              "payment-service": os.getenv("DATABASE_URL", "http://localhost:8104")}.get(SERVICE)
API_KEY = os.getenv("TRACEMIND_API_KEY", os.getenv("API_KEY", ""))

FAULT = {"mode": "none", "delay_ms": 1500, "rate": 0.5}
LEAK: list = []
MODES = ("none", "latency", "error500", "db_down", "flaky", "pool_exhaustion", "timeout", "cpu_burn", "memory_leak", "bad_deploy")
REQS = Counter("http_requests_total", "HTTP requests", ["service", "status"])
LAT = Histogram("http_request_duration_seconds", "HTTP latency", ["service"],
                buckets=(0.005, 0.01, 0.025, 0.05, 0.1, 0.25, 0.5, 1, 2.5, 5))


def setup_otel(app: FastAPI):
    from opentelemetry import trace
    from opentelemetry._logs import set_logger_provider
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor
    from opentelemetry.instrumentation.httpx import HTTPXClientInstrumentor
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    headers = {"X-API-Key": API_KEY} if API_KEY else None
    res = Resource.create({"service.name": SERVICE, "service.version": VERSION, "tracemind.simulated": "true"})
    tp = TracerProvider(resource=res)
    tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{OTLP}/v1/traces", headers=headers),
                                             schedule_delay_millis=500))
    trace.set_tracer_provider(tp)
    lp = LoggerProvider(resource=res)
    lp.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{OTLP}/v1/logs", headers=headers),
                                                        schedule_delay_millis=500))
    set_logger_provider(lp)
    logging.getLogger().addHandler(LoggingHandler(level=logging.INFO, logger_provider=lp))
    FastAPIInstrumentor.instrument_app(app, tracer_provider=tp, excluded_urls="metrics,admin/.*,health")
    HTTPXClientInstrumentor().instrument(tracer_provider=tp)
    return tp, lp


app = FastAPI(title=SERVICE)
log = logging.getLogger(SERVICE)
log.setLevel(logging.INFO)
logging.getLogger().setLevel(logging.INFO)
logging.getLogger("httpx").setLevel(logging.WARNING)
logging.getLogger("opentelemetry").setLevel(logging.ERROR)
_providers = None
_trace = None
if os.getenv("OTEL_DISABLED") != "1":
    _providers = setup_otel(app)
    from opentelemetry import trace as _trace  # noqa: E402


@app.middleware("http")
async def metrics_mw(request: Request, call_next):
    t = time.perf_counter()
    status = 500
    try:
        resp = await call_next(request)
        status = resp.status_code
        return resp
    finally:
        if request.url.path not in ("/metrics", "/health") and not request.url.path.startswith("/admin"):
            REQS.labels(SERVICE, str(status)).inc()
            LAT.labels(SERVICE).observe(time.perf_counter() - t)


@app.get("/health")
def health(): return {"service": SERVICE, "fault": FAULT}


@app.get("/metrics")
def metrics(): return PlainTextResponse(generate_latest(), media_type=CONTENT_TYPE_LATEST)


@app.get("/admin/fault")
def get_fault(): return FAULT


@app.post("/admin/fault")
async def set_fault(request: Request):
    body = await request.json()
    mode = body.get("mode", "none")
    if mode not in MODES:
        raise HTTPException(422, "mode must be one of: " + ", ".join(MODES))
    FAULT["delay_ms"] = int(body.get("delay_ms", 1500))
    FAULT["rate"] = float(body.get("rate", 0.6 if mode == "bad_deploy" else 0.5))
    if mode == "none":
        LEAK.clear()
    if mode == "bad_deploy" and FAULT["mode"] != "bad_deploy":
        await record_deployment()
    FAULT["mode"] = mode
    log.warning("fault mode set to %s", mode) if mode != "none" else log.info("fault cleared")
    return FAULT


async def record_deployment():
    """A bad release is rolled out: tell TraceMind (as a CI/CD system would). SIMULATED."""
    sha = "".join(random.choice("0123456789abcdef") for _ in range(40))
    try:
        async with httpx.AsyncClient(timeout=3) as c:
            await c.post(f"{OTLP}/api/deployments", headers={"X-API-Key": API_KEY} if API_KEY else {},
                         json={"service": SERVICE, "version": "v2.3.1", "commit_sha": sha, "simulated": True,
                               "description": "SIMULATED release: new pricing calculation",
                               "commit_message": "feat: new pricing calculator (v2.3.1)", "commit_author": "dev-demo"})
    except Exception:  # noqa: BLE001
        pass


def burn(ms: int):
    end = time.perf_counter() + ms / 1000
    while time.perf_counter() < end:
        sum(i * i for i in range(2000))


async def inject_generic():
    """Failure modes that apply to whichever service handles the request."""
    m = FAULT["mode"]
    if m == "flaky" and random.random() < FAULT["rate"]:
        log.error("intermittent failure: upstream connection reset by peer while handling request")
        raise HTTPException(500, "intermittent failure")
    if m == "pool_exhaustion" and random.random() < FAULT["rate"]:
        log.error("FATAL: remaining connection slots are reserved - too many connections for role app")
        raise HTTPException(503, "too many connections")
    if m == "timeout":
        log.warning("dependency is not responding; request will hang")
        await asyncio.sleep(12)
    if m == "cpu_burn":
        await asyncio.to_thread(burn, min(FAULT["delay_ms"], 400))
    if m == "memory_leak":
        if len(LEAK) * 3 >= 240:      # hard cap so the demo can never exhaust the host
            log.error("MemoryError: out of memory allocating buffer (%d MB retained)", len(LEAK) * 3)
            raise HTTPException(500, "out of memory")
        LEAK.append(bytearray(3 * 1024 * 1024))
        if len(LEAK) % 10 == 0:
            log.warning("memory usage growing: %d MB retained", len(LEAK) * 3)
    if m == "bad_deploy" and random.random() < FAULT["rate"]:
        log.error("java.lang.NullPointerException: Cannot read field 'price' of null in PricingCalculator.apply (release v2.3.1)")
        raise HTTPException(500, "NullPointerException in v2.3.1")


async def call_downstream(path: str, payload: dict):
    try:
        async with httpx.AsyncClient(timeout=10) as c:
            return await c.post(f"{DOWNSTREAM}{path}", json=payload)
    except httpx.TimeoutException:
        log.error("call to %s%s timed out after 10s", DOWNSTREAM, path)
        raise HTTPException(504, "downstream timeout")
    except httpx.HTTPError as e:
        log.error("call to %s%s failed: %s", DOWNSTREAM, path, type(e).__name__)
        raise HTTPException(502, "downstream unreachable")


@app.post("/order")
async def order(request: Request):          # user-service
    payload = await request.json()
    if _trace is not None:
        _trace.get_current_span().set_attribute("app.customer_id", str(payload.get("customer", "anon")))
    await inject_generic()
    log.info("order received for customer %s", payload.get("customer", "anon"))
    r = await call_downstream("/checkout", payload)
    if r.status_code >= 500:
        log.error("order failed: checkout returned %s", r.status_code)
        raise HTTPException(502, "checkout failed")
    return {"status": "ok"}


@app.post("/checkout")
async def checkout(request: Request):       # checkout-service
    payload = await request.json()
    await inject_generic()
    log.info("checkout started amount=%s", payload.get("amount"))
    r = await call_downstream("/pay", payload)
    if r.status_code >= 500:
        log.error("payment call failed with status %s", r.status_code)
        raise HTTPException(502, "payment failed")
    return {"status": "paid"}


@app.post("/pay")
async def pay(request: Request):            # payment-service
    payload = await request.json()
    await inject_generic()
    log.info("charging amount=%s", payload.get("amount"))
    if FAULT["mode"] == "latency":
        log.warning("charge slow path active (fraud-check)")
        await asyncio.sleep(FAULT["delay_ms"] / 1000)
    r = await call_downstream("/query", {"op": "insert_payment"})
    if r.status_code >= 500:
        log.error("database call failed with status %s", r.status_code)
        raise HTTPException(502, "database failed")
    if FAULT["mode"] == "error500":
        try:
            {}["currency"]  # deliberate simulated bug
        except KeyError as e:
            log.exception("unhandled exception in charge(): KeyError %s", e)
            raise HTTPException(500, "internal error in payment")
    return {"status": "charged"}


@app.post("/query")
async def query(request: Request):         # database-service
    await inject_generic()
    if FAULT["mode"] == "db_down":
        log.error("could not connect to server: Connection refused (postgres:5432)")
        raise HTTPException(500, "database connection refused")
    if FAULT["mode"] == "latency":
        await asyncio.sleep(FAULT["delay_ms"] / 1000)
    await asyncio.sleep(random.uniform(0.004, 0.012))
    return {"rows": 1}


import atexit
import threading


def _rss_mb() -> float:
    try:
        import psutil
        return psutil.Process().memory_info().rss / 1e6
    except Exception:  # noqa: BLE001
        try:
            with open("/proc/self/statm") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
        except Exception:  # noqa: BLE001
            return 50.0 + len(LEAK) * 3.0       # fallback: baseline + leaked buffers


def _push_metrics():
    """Real process metrics (CPU utilisation, resident memory) pushed over OTLP/HTTP JSON every 5 s."""
    last_cpu, last_wall = time.process_time(), time.time()
    while True:
        time.sleep(5)
        cpu, wall = time.process_time(), time.time()
        util = max(0.0, (cpu - last_cpu) / max(1e-6, wall - last_wall)); last_cpu, last_wall = cpu, wall
        ts = str(int(wall * 1e9))
        mk = lambda name, v: {"name": name, "gauge": {"dataPoints": [{"asDouble": float(v), "timeUnixNano": ts}]}}  # noqa: E731
        body = {"resourceMetrics": [{"resource": {"attributes": [
            {"key": "service.name", "value": {"stringValue": SERVICE}}, {"key": "tracemind.simulated", "value": {"stringValue": "true"}}]},
            "scopeMetrics": [{"metrics": [mk("process.cpu.utilization", util), mk("process.memory.mb", _rss_mb())]}]}]}
        try:
            httpx.post(f"{OTLP}/v1/metrics", json=body, timeout=3, headers={"X-API-Key": API_KEY} if API_KEY else {})
        except Exception:  # noqa: BLE001
            pass


if os.getenv("OTEL_DISABLED") != "1":
    threading.Thread(target=_push_metrics, daemon=True).start()


def _flush():
    for p in (_providers or ()):
        try:
            p.shutdown()
        except Exception:  # noqa: BLE001
            pass


atexit.register(_flush)


if __name__ == "__main__":
    uvicorn.run(app, host="127.0.0.1", port=PORT, log_level="warning")
