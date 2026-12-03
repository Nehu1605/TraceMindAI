"""Prometheus HTTP API client. Pulls service-level metrics into the store as evidence."""
from __future__ import annotations
import math

import httpx

from .normalize import now_ns

DEFAULT_QUERIES = {
    "request_rate": 'sum by (service)(rate(http_requests_total[1m]))',
    "http_5xx_rate": 'sum by (service)(rate(http_requests_total{status=~"5.."}[1m]))',
    "latency_p95_seconds": 'histogram_quantile(0.95, sum by (service,le)(rate(http_request_duration_seconds_bucket[1m])))',
    "cpu_seconds_rate": 'sum by (service)(rate(process_cpu_seconds_total[1m]))',
    "memory_resident_bytes": 'sum by (service)(process_resident_memory_bytes)',
    "up": 'up',
}


def parse_vector(payload: dict, name: str) -> list[dict]:
    out = []
    if payload.get("status") != "success":
        raise ValueError(f"prometheus query failed: {payload.get('error', payload.get('status'))}")
    for r in payload.get("data", {}).get("result", []):
        metric = r.get("metric", {})
        svc = metric.get("service") or metric.get("job") or metric.get("instance")
        try:
            ts, val = r["value"]
            v = float(val)
        except (KeyError, ValueError, TypeError):
            continue
        if not svc or math.isnan(v) or math.isinf(v):
            continue
        out.append({"service": svc, "name": f"prom:{name}", "value": v, "ts_ns": int(float(ts) * 1e9),
                    "labels": {k: x for k, x in metric.items() if k not in ("service",)}, "source": "prometheus"})
    return out


class PrometheusClient:
    def __init__(self, url: str):
        self.url = url.rstrip("/")
        self.last: dict = {}

    @property
    def configured(self) -> bool:
        return bool(self.url)

    def ping(self) -> tuple[bool, str]:
        if not self.configured:
            return False, "not configured (set PROMETHEUS_URL)"
        try:
            httpx.get(f"{self.url}/-/ready", timeout=4).raise_for_status()
            return True, f"ready at {self.url}"
        except Exception as e:  # noqa: BLE001
            return False, f"{type(e).__name__}: {e}"[:200]

    def collect(self, store) -> dict:
        if not self.configured:
            return {"status": "not_configured", "stored": 0}
        stored, errors = 0, []
        for name, q in DEFAULT_QUERIES.items():
            try:
                r = httpx.get(f"{self.url}/api/v1/query", params={"query": q}, timeout=8)
                r.raise_for_status()
                from .normalize import normalize_metric
                pts = [normalize_metric(p) for p in parse_vector(r.json(), name)]
                stored += store.insert_metrics(pts)
            except Exception as e:  # noqa: BLE001
                errors.append(f"{name}: {type(e).__name__}: {e}"[:160])
        self.last = {"status": "ok" if stored or not errors else "error", "stored": stored, "errors": errors,
                     "at_ns": now_ns()}
        return self.last
