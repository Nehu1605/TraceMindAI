"""Failure-injection catalogue + proxy to the DEMO services' /admin/fault endpoint. Lab use only; disabled by default.
Never points at anything except configured targets, and only accepts catalogued modes."""
from __future__ import annotations
import httpx

MODES = {
    "none": {"label": "Healthy (clear fault)", "params": [], "expect": "No fault."},
    "latency": {"label": "Latency spike", "params": ["delay_ms"], "expect": "Slow responses; latency_spike incident; cause = latency in that service's own code."},
    "error500": {"label": "Unhandled exception (HTTP 500)", "params": [], "expect": "5xx spike; unhandled_exception with a KeyError log (payment-service implements the code path)."},
    "flaky": {"label": "Intermittent failures", "params": ["rate"], "expect": "A fraction of requests fail with 500 - error rate rises gradually (early warning may fire first)."},
    "db_down": {"label": "Database connection refused", "params": [], "expect": "database-service returns 500 'Connection refused'; cause = database_connection_failure."},
    "pool_exhaustion": {"label": "DB connection pool exhausted", "params": ["rate"], "expect": "'too many connections' errors from the database."},
    "timeout": {"label": "Hung dependency (timeouts)", "params": [], "expect": "Calls hang beyond the caller timeout; callers log timeouts (HTTP 504)."},
    "cpu_burn": {"label": "CPU saturation", "params": ["delay_ms"], "expect": "Busy-loops per request; latency + CPU metric rise."},
    "memory_leak": {"label": "Memory leak", "params": [], "expect": "Memory grows each request; early warning on memory trend; eventually out-of-memory 500s."},
    "bad_deploy": {"label": "Bad deployment (new version breaks)", "params": ["rate"], "expect": "Records a deployment event, then ~60% of requests fail with a NullPointer-style error; deployment is associated with the cause."},
}


def _targets(spec: str) -> dict[str, str]:
    out = {}
    for part in (spec or "").split(","):
        if "=" in part:
            k, v = part.split("=", 1)
            out[k.strip()] = v.strip().rstrip("/")
    return out


def state(settings) -> dict:
    res = []
    for svc, url in _targets(settings.chaos_targets).items():
        try:
            r = httpx.get(f"{url}/admin/fault", timeout=1.5)
            r.raise_for_status()
            f = r.json()
            if not isinstance(f, dict) or f.get("mode") not in MODES or not {"delay_ms", "rate"} <= f.keys():
                raise ValueError("invalid demo service response")
            res.append({"service": svc, "url": url, "reachable": True, "fault": f})
        except Exception as e:  # noqa: BLE001
            res.append({"service": svc, "url": url, "reachable": False, "error": type(e).__name__})
    return {"enabled": settings.chaos_enabled, "modes": MODES, "targets": res}


def apply(settings, service: str, mode: str, delay_ms: int | None, rate: float | None) -> dict:
    targets = _targets(settings.chaos_targets)
    if service not in targets:
        raise KeyError(f"unknown chaos target {service!r}")
    if mode not in MODES:
        raise ValueError(f"unknown mode {mode!r}")
    body = {"mode": mode}
    if delay_ms is not None:
        body["delay_ms"] = max(0, min(int(delay_ms), 30000))
    if rate is not None:
        body["rate"] = max(0.0, min(float(rate), 1.0))
    r = httpx.post(f"{targets[service]}/admin/fault", json=body, timeout=3)
    r.raise_for_status()
    return {"service": service, "fault": r.json()}
