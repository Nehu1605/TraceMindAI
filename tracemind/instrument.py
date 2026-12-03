"""One-line OpenTelemetry setup for a REAL Python application so it reports to TraceMind.

    from tracemind.instrument import init
    init("my-app", endpoint="http://localhost:8000")      # call BEFORE creating your FastAPI/Flask app

Sets up trace + log export (OTLP/HTTP protobuf), auto-instruments whatever is installed (FastAPI, Flask, Django, requests,
httpx, sqlite3, psycopg2, SQLAlchemy, redis...), and (optionally) pushes process CPU/memory metrics. Nothing is marked
simulated, so TraceMind shows the service as LIVE. Add business context with:  span.set_attribute("app.customer_id", user_id)"""
from __future__ import annotations
import importlib
import logging
import os
import threading
import time

INSTRUMENTORS = [("opentelemetry.instrumentation.fastapi", "FastAPIInstrumentor"), ("opentelemetry.instrumentation.flask", "FlaskInstrumentor"),
                 ("opentelemetry.instrumentation.django", "DjangoInstrumentor"), ("opentelemetry.instrumentation.requests", "RequestsInstrumentor"),
                 ("opentelemetry.instrumentation.httpx", "HTTPXClientInstrumentor"), ("opentelemetry.instrumentation.sqlite3", "SQLite3Instrumentor"),
                 ("opentelemetry.instrumentation.psycopg2", "Psycopg2Instrumentor"), ("opentelemetry.instrumentation.sqlalchemy", "SQLAlchemyInstrumentor"),
                 ("opentelemetry.instrumentation.redis", "RedisInstrumentor"), ("opentelemetry.instrumentation.aiohttp_client", "AioHttpClientInstrumentor")]


def _rss_mb() -> float | None:
    try:
        import psutil
        return psutil.Process().memory_info().rss / 1e6
    except Exception:  # noqa: BLE001
        try:
            with open("/proc/self/statm") as f:
                return int(f.read().split()[1]) * os.sysconf("SC_PAGE_SIZE") / 1e6
        except Exception:  # noqa: BLE001
            return None


def _metrics_loop(service: str, endpoint: str, headers: dict, interval: float, stop: threading.Event):
    import json
    import urllib.request
    last_cpu, last_wall = time.process_time(), time.time()
    while not stop.wait(interval):
        cpu, wall = time.process_time(), time.time()
        util = max(0.0, (cpu - last_cpu) / max(1e-6, wall - last_wall)); last_cpu, last_wall = cpu, wall
        ts = str(int(wall * 1e9))
        mk = lambda n, v: {"name": n, "gauge": {"dataPoints": [{"asDouble": float(v), "timeUnixNano": ts}]}}  # noqa: E731
        ms = [mk("process.cpu.utilization", util)] + ([mk("process.memory.mb", _rss_mb())] if _rss_mb() is not None else [])
        body = {"resourceMetrics": [{"resource": {"attributes": [{"key": "service.name", "value": {"stringValue": service}}]},
                                     "scopeMetrics": [{"metrics": ms}]}]}
        try:
            req = urllib.request.Request(f"{endpoint}/v1/metrics", json.dumps(body).encode(), {"Content-Type": "application/json", **headers})
            urllib.request.urlopen(req, timeout=3).read()
        except Exception:  # noqa: BLE001
            pass


class Handle:
    def __init__(self, providers, stop, enabled):
        self._providers, self._stop, self.instrumented = providers, stop, enabled

    def flush(self):
        for p in self._providers:
            try: p.force_flush()
            except Exception: pass  # noqa: BLE001,E701

    def shutdown(self):
        self._stop.set()
        for p in self._providers:
            try: p.shutdown()
            except Exception: pass  # noqa: BLE001,E701


def init(service_name: str, endpoint: str | None = None, api_key: str | None = None, version: str = "0.0.0", logs: bool = True,
         metrics: bool = True, log_level: int = logging.INFO, app=None, resource_attributes: dict | None = None) -> Handle:
    from opentelemetry import trace
    from opentelemetry._logs import set_logger_provider
    from opentelemetry.exporter.otlp.proto.http._log_exporter import OTLPLogExporter
    from opentelemetry.exporter.otlp.proto.http.trace_exporter import OTLPSpanExporter
    from opentelemetry.sdk._logs import LoggerProvider, LoggingHandler
    from opentelemetry.sdk._logs.export import BatchLogRecordProcessor
    from opentelemetry.sdk.resources import Resource
    from opentelemetry.sdk.trace import TracerProvider
    from opentelemetry.sdk.trace.export import BatchSpanProcessor

    endpoint = (endpoint or os.getenv("TRACEMIND_ENDPOINT") or os.getenv("OTEL_EXPORTER_OTLP_ENDPOINT") or "http://localhost:8000").rstrip("/")
    api_key = api_key or os.getenv("TRACEMIND_API_KEY")
    headers = {"X-API-Key": api_key} if api_key else {}
    res = Resource.create({"service.name": service_name, "service.version": version, **(resource_attributes or {})})
    tp = TracerProvider(resource=res)
    tp.add_span_processor(BatchSpanProcessor(OTLPSpanExporter(endpoint=f"{endpoint}/v1/traces", headers=headers or None), schedule_delay_millis=1000))
    trace.set_tracer_provider(tp)
    providers = [tp]
    if logs:
        lp = LoggerProvider(resource=res)
        lp.add_log_record_processor(BatchLogRecordProcessor(OTLPLogExporter(endpoint=f"{endpoint}/v1/logs", headers=headers or None), schedule_delay_millis=1000))
        set_logger_provider(lp)
        logging.getLogger().addHandler(LoggingHandler(level=log_level, logger_provider=lp))
        logging.getLogger().setLevel(min(logging.getLogger().level or log_level, log_level) or log_level)
        providers.append(lp)
    enabled = []
    for mod, cls in INSTRUMENTORS:
        try:
            inst = getattr(importlib.import_module(mod), cls)()
            if cls == "FastAPIInstrumentor" and app is not None:
                inst.instrument_app(app, tracer_provider=tp)
            else:
                inst.instrument(tracer_provider=tp)
            enabled.append(cls.replace("Instrumentor", ""))
        except Exception:  # noqa: BLE001  (package not installed / not applicable)
            continue
    stop = threading.Event()
    if metrics:
        threading.Thread(target=_metrics_loop, args=(service_name, endpoint, headers, 5.0, stop), daemon=True).start()
    logging.getLogger("tracemind").info("TraceMind instrumentation active for %s -> %s (%s)", service_name, endpoint, ", ".join(enabled) or "no auto-instrumentation found")
    return Handle(providers, stop, enabled)
