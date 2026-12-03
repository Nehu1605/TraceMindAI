"""Anomaly detection on service-level RED metrics (rate, errors, duration).
Statistics are computed from SERVER spans (always available) - Prometheus data is
stored and used as additional evidence but detection does not depend on it."""
from __future__ import annotations
import uuid

from .config import Settings
from .detectors import protected_baseline_window
from .normalize import ns_to_iso, percentile
from .store import Store

SEV_RANK = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class AnomalyDetector:
    def __init__(self, store: Store, settings: Settings):
        self.store, self.s = store, settings
        self._shifted = False

    def detect(self, now_ns: int) -> list[dict]:
        w = int(self.s.detect_window_s * 1e9)
        b = int(self.s.detect_baseline_s * 1e9)
        cur = self.store.entry_span_stats(now_ns - w, now_ns + 1)
        if self.s.detect_protect_baseline:
            # an ACTIVE incident must never become the "healthy" baseline (it would absorb the fault and hide recovery)
            b0, b1, self._shifted = protected_baseline_window(now_ns, w, b, self.store.list_incidents(limit=200))
        else:
            b0, b1, self._shifted = now_ns - w - b, now_ns - w, False
        base = self.store.entry_span_stats(b0, b1)
        out: list[dict] = []
        for svc in sorted(set(cur) | set(base)):
            c = cur.get(svc, {"count": 0, "errors": 0, "durations": []})
            bs = base.get(svc, {"count": 0, "errors": 0, "durations": []})
            out += self._check_service(svc, c, bs, now_ns, w)
        return out

    def _mk(self, svc, kind, severity, now_ns, details, w):
        if self._shifted:
            details = {**details, "baseline_protected": True}
        return {"id": f"AN-{uuid.uuid4().hex[:10]}", "service": svc, "type": kind, "severity": severity,
                "detected_ns": now_ns, "detected_at": ns_to_iso(now_ns),
                "window_start_ns": now_ns - w, "window_end_ns": now_ns, "details": details}

    def _check_service(self, svc, c, bs, now_ns, w) -> list[dict]:
        s, res = self.s, []
        n, b_n = c["count"], bs["count"]
        b_rate = bs["errors"] / b_n if b_n else 0.0
        if n >= s.detect_min_requests:
            rate = c["errors"] / n
            if rate >= s.detect_error_rate and rate >= b_rate + s.detect_error_delta:
                sev = "critical" if rate >= 0.5 else "high" if rate >= 0.3 else "medium"
                res.append(self._mk(svc, "http_5xx_spike", sev, now_ns, {
                    "window_requests": n, "window_errors": c["errors"], "window_error_rate": round(rate, 4),
                    "baseline_requests": b_n, "baseline_error_rate": round(b_rate, 4),
                    "metric": "http_5xx_rate"}, w))
            p95 = percentile(c["durations"], 0.95)
            b_p95 = percentile(bs["durations"], 0.95)
            have_base = b_n >= s.detect_min_requests
            threshold = (max(s.detect_latency_factor * b_p95, b_p95 + s.detect_latency_floor_ms)
                         if have_base else s.detect_latency_abs_ms)
            threshold = max(threshold, s.detect_latency_min_ms)
            if p95 >= threshold:
                ratio = p95 / b_p95 if b_p95 else None
                sev = "critical" if p95 >= 5 * threshold else "high" if p95 >= 2 * threshold else "medium"
                res.append(self._mk(svc, "latency_spike", sev, now_ns, {
                    "window_requests": n, "window_p95_ms": round(p95, 2), "baseline_p95_ms": round(b_p95, 2),
                    "baseline_requests": b_n, "threshold_ms": round(threshold, 2),
                    "ratio_to_baseline": round(ratio, 2) if ratio else None, "metric": "latency_p95_ms"}, w))
        if s.detect_volume_enabled and b_n >= s.detect_min_requests:
            expected = b_n * (w / (self.s.detect_baseline_s * 1e9))
            if expected >= 10:
                if n == 0:
                    res.append(self._mk(svc, "service_unavailable", "critical", now_ns, {
                        "expected_requests": round(expected, 1), "window_requests": 0,
                        "metric": "request_count"}, w))
                elif n >= s.detect_volume_factor * expected or n <= expected / s.detect_volume_factor / 2:
                    res.append(self._mk(svc, "request_volume_change", "low", now_ns, {
                        "expected_requests": round(expected, 1), "window_requests": n,
                        "metric": "request_count"}, w))
        return res
