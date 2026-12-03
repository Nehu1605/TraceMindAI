"""Bounded, offline Chaos Lab: generate SIMULATED telemetry, not real faults or load."""
from __future__ import annotations
import math
import uuid

from .chaos import MODES
from .file_ingest import _Bucket, analyze_bucket
from .normalize import normalize_log, normalize_metric, normalize_span, now_ns

SERVICES = ("user-service", "checkout-service", "payment-service", "database-service")
RATE_MODES = {"flaky", "pool_exhaustion", "bad_deploy"}
MESSAGES = {
    "error500": "Unhandled exception: KeyError in simulated request",
    "db_down": "Database connection refused",
    "flaky": "Intermittent upstream connection reset",
    "pool_exhaustion": "Database connection pool exhausted: too many connections",
    "timeout": "Dependency request timed out",
    "memory_leak": "Out of memory: simulated memory limit exceeded",
    "bad_deploy": "Unhandled NullPointer exception after simulated deployment",
    "latency": "Simulated local latency increased",
    "cpu_burn": "Simulated CPU saturation increased local latency",
}
MS = 1_000_000


def run(pipe, service: str, mode: str, delay_ms: int | None = None, rate: float | None = None) -> dict:
    if service not in SERVICES:
        raise ValueError("select one of the built-in demo services")
    if mode not in MODES:
        raise ValueError("unknown simulation mode")
    delay = 1500 if delay_ms is None else delay_ms
    fraction = (0.6 if mode == "bad_deploy" else 0.5) if rate is None else rate
    if not 0 <= delay <= 30000 or not math.isfinite(fraction) or not 0 <= fraction <= 1:
        raise ValueError("delay must be 0–30000 ms and rate must be 0–1")
    settings = pipe.s
    bucket = _Bucket(service)
    bucket.formats.add("synthetic_demo")
    target = SERVICES.index(service)
    count = max(20, min(100, settings.detect_min_requests * 2))
    # Two groups of requests: healthy baseline, then selected fault. End before wall clock now.
    window = max(1, settings.detect_window_s)
    gap = (max(delay, 6000) + 100) * MS
    end = now_ns() - gap
    current = end - int(window * 0.8 * 1e9)
    baseline = end - int((window + max(1, settings.detect_baseline_s) * 0.5) * 1e9)
    if mode == "bad_deploy":
        bucket.deployments.append({"id": f"lab-{uuid.uuid4().hex}", "service": service, "ts_ns": current - MS,
                                   "version": "simulated-v2", "description": "Simulated release", "source": "chaos_lab", "simulated": True})
    for phase, start in enumerate((baseline, current)):
        for i in range(count):
            affected = phase == 1 and mode != "none"
            if mode in RATE_MODES:
                affected = affected and i < round(count * fraction)
            if mode == "memory_leak":
                affected = affected and i >= count // 2
            err = affected and mode not in ("latency", "cpu_burn")
            slow = (delay if mode in ("latency", "cpu_burn") else 6000 if mode == "timeout" else 0) if affected else 0
            trace = uuid.uuid4().hex
            ts = start + int(i * window * 0.75 * 1e9 / count)
            last = target if err else len(SERVICES) - 1
            # Recursive server/client spans preserve the call hierarchy and distinguish self-time.
            def visit(j, at, parent=""):
                svc = SERVICES[j]
                sid = uuid.uuid4().hex[:16]
                own = (8 + (slow if j == target else 0)) * MS
                child_end = at + own // 2
                if j < last:
                    cid = uuid.uuid4().hex[:16]
                    begin = child_end
                    child_end = visit(j + 1, begin + MS, cid) + MS
                    add(svc, cid, sid, "CLIENT", f"call {SERVICES[j+1]}", begin, child_end, err, "dependency failed" if err else "")
                finish = child_end + own - own // 2
                message = MESSAGES.get(mode, "") if affected and j == target else "dependency failed" if err else ""
                add(svc, sid, parent, "SERVER", "simulated request", at, finish, err, message)
                if message or j == target:
                    bucket.logs.append(normalize_log({"service": svc, "ts_ns": finish, "severity": "ERROR" if err else "WARN" if message else "INFO",
                                                     "body": message or "Simulated healthy request", "trace_id": trace, "span_id": sid, "simulated": True}))
                return finish
            def add(svc, sid, parent, kind, name, a, b, failed, message):
                bucket.spans.append(normalize_span({"service": svc, "trace_id": trace, "span_id": sid, "parent_span_id": parent,
                    "kind": kind, "name": name, "start_ns": a, "end_ns": b, "status_code": "ERROR" if failed else "OK",
                    "http_status": 500 if failed else 200, "status_message": message, "simulated": True}))
            finish = visit(0, ts)
            if mode in ("cpu_burn", "memory_leak"):
                value = 20 if phase == 0 else (20 + 75 * (i + 1) / count if mode == "memory_leak" else 95 if affected and delay else 20)
                bucket.metrics.append(normalize_metric({"service": service, "ts_ns": finish, "name": "memory.utilization" if mode == "memory_leak" else "cpu.utilization",
                                                        "value": value / 100, "source": "chaos_lab", "simulated": True}))
    result = analyze_bucket(bucket, f"{service} / {mode}", pipe, settings, source="chaos_lab", isolated=True)
    result.update({"simulated": True, "scenario": {"service": service, "mode": mode, "delay_ms": delay, "rate": fraction}})
    return result
