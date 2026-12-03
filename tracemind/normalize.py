"""Normalisation of timestamps, severities, spans, logs and metrics.
Every function validates its input and raises ValueError on unusable records
so that bad telemetry is counted and rejected instead of crashing ingestion."""
from __future__ import annotations
import hashlib
import json
import time
from datetime import datetime, timezone
from typing import Any

SEVERITY_ORDER = {"TRACE": 0, "DEBUG": 1, "INFO": 2, "WARN": 3, "ERROR": 4, "FATAL": 5}


def now_ns() -> int:
    return time.time_ns()


def to_ns(value: Any) -> int:
    """Accept ISO-8601 strings and epoch seconds/ms/us/ns (int, float or numeric string)."""
    if value is None or value == "" or isinstance(value, bool):
        raise ValueError("missing timestamp")
    if isinstance(value, str):
        s = value.strip()
        try:
            value = float(s)
        except ValueError:
            try:
                dt = datetime.fromisoformat(s.replace("Z", "+00:00"))
            except ValueError as e:
                raise ValueError(f"bad timestamp {s!r}") from e
            if dt.tzinfo is None:
                dt = dt.replace(tzinfo=timezone.utc)
            return int(dt.timestamp() * 1_000_000_000)
    if isinstance(value, int) and value >= 10**17:
        return value  # exact nanoseconds, no float rounding
    v = float(value)
    if v != v or v <= 0:
        raise ValueError("non-positive timestamp")
    # magnitude heuristics: s ~1e9, ms ~1e12, us ~1e15, ns ~1e18
    if v < 1e11:
        return int(v * 1e9)
    if v < 1e14:
        return int(v * 1e6)
    if v < 1e17:
        return int(v * 1e3)
    return int(v)


def ns_to_iso(ns: int | None) -> str | None:
    if ns is None:
        return None
    return datetime.fromtimestamp(ns / 1e9, tz=timezone.utc).isoformat(timespec="milliseconds")


def normalize_severity(text: Any = None, number: Any = None) -> str:
    if isinstance(text, str) and text.strip():
        t = text.strip().upper()
        t = {"WARNING": "WARN", "CRITICAL": "FATAL", "ERR": "ERROR", "SEVERE": "ERROR"}.get(t, t)
        if t in SEVERITY_ORDER:
            return t
    try:
        n = int(number)
    except (TypeError, ValueError):
        return "INFO"
    if n >= 21: return "FATAL"
    if n >= 17: return "ERROR"
    if n >= 13: return "WARN"
    if n >= 9: return "INFO"
    if n >= 5: return "DEBUG"
    if n >= 1: return "TRACE"
    return "INFO"


def severity_at_least(sev: str, floor: str) -> bool:
    return SEVERITY_ORDER.get(sev, 2) >= SEVERITY_ORDER.get(floor, 2)


def _hexid(v: Any, length: int, what: str, required: bool) -> str:
    if v is None or v == "":
        if required:
            raise ValueError(f"missing {what}")
        return ""
    s = str(v).strip().lower()
    if not all(c in "0123456789abcdef" for c in s) or len(s) > length:
        raise ValueError(f"bad {what}: {v!r}")
    if set(s) == {"0"}:
        if required:
            raise ValueError(f"all-zero {what}")
        return ""
    return s.zfill(length)


def normalize_span(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("span must be an object")
    start = to_ns(raw.get("start_ns"))
    end = to_ns(raw.get("end_ns"))
    if end < start:
        raise ValueError("span ends before it starts")
    attrs = raw.get("attrs") or {}
    if not isinstance(attrs, dict):
        attrs = {}
    status = str(raw.get("status_code") or "UNSET").upper().replace("STATUS_CODE_", "")
    if status not in ("OK", "ERROR", "UNSET"):
        status = "UNSET"
    http = raw.get("http_status")
    if http is None:
        http = attrs.get("http.status_code", attrs.get("http.response.status_code"))
    try:
        http = int(http) if http is not None else None
    except (TypeError, ValueError):
        http = None
    service = str(raw.get("service") or "").strip()
    if not service:
        raise ValueError("missing service name")
    kind = str(raw.get("kind") or "INTERNAL").upper().replace("SPAN_KIND_", "")
    return {
        "trace_id": _hexid(raw.get("trace_id"), 32, "trace_id", True),
        "span_id": _hexid(raw.get("span_id"), 16, "span_id", True),
        "parent_span_id": _hexid(raw.get("parent_span_id"), 16, "parent_span_id", False),
        "service": service,
        "name": str(raw.get("name") or "unnamed")[:300],
        "kind": kind,
        "start_ns": start,
        "end_ns": end,
        "duration_ms": (end - start) / 1e6,
        "status_code": status,
        "status_message": str(raw.get("status_message") or "")[:1000],
        "http_status": http,
        "attrs": attrs,
        "events": raw.get("events") or [],
        "simulated": bool(raw.get("simulated", False)),
    }


def span_is_error(span: dict) -> bool:
    """HTTP 5xx only counts on SERVER/CLIENT spans: framework-internal spans (e.g. ASGI 'http send')
    copy http.status_code from the response but are not themselves failure origins."""
    attrs = span.get("attrs") or {}
    name = span.get("name") or ""
    if "asgi.event.type" in attrs or name.endswith((" http send", " http receive")):
        return False  # ASGI plumbing span: mirrors the response status, never a failure origin
    if span.get("status_code") == "ERROR":
        return True
    h = span.get("http_status")
    return span.get("kind") in ("SERVER", "CLIENT") and h is not None and h >= 500


def normalize_log(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("log must be an object")
    service = str(raw.get("service") or "").strip()
    if not service:
        raise ValueError("missing service name")
    ts = to_ns(raw.get("ts_ns", raw.get("timestamp")))
    body = raw.get("body")
    if body is None:
        raise ValueError("missing log body")
    body = body if isinstance(body, str) else json.dumps(body, default=str)
    trace_id = _hexid(raw.get("trace_id"), 32, "trace_id", False)
    span_id = _hexid(raw.get("span_id"), 16, "span_id", False)
    sev = normalize_severity(raw.get("severity"), raw.get("severity_number"))
    attrs = raw.get("attrs") if isinstance(raw.get("attrs"), dict) else {}
    lid = hashlib.sha1(f"{ts}|{service}|{sev}|{body}|{trace_id}|{span_id}".encode()).hexdigest()[:20]
    return {"id": lid, "ts_ns": ts, "service": service, "severity": sev, "body": body[:4000],
            "trace_id": trace_id, "span_id": span_id, "attrs": attrs,
            "simulated": bool(raw.get("simulated", False))}


def normalize_metric(raw: dict) -> dict:
    if not isinstance(raw, dict):
        raise ValueError("metric must be an object")
    service = str(raw.get("service") or "").strip()
    name = str(raw.get("name") or "").strip()
    if not service or not name:
        raise ValueError("metric needs service and name")
    try:
        value = float(raw.get("value"))
    except (TypeError, ValueError) as e:
        raise ValueError("metric value is not numeric") from e
    if value != value or value in (float("inf"), float("-inf")):
        raise ValueError("metric value is not finite")
    labels = raw.get("labels") if isinstance(raw.get("labels"), dict) else {}
    return {"ts_ns": to_ns(raw.get("ts_ns", raw.get("timestamp"))), "service": service, "name": name,
            "value": value, "labels": labels, "source": str(raw.get("source") or "unknown"),
            "simulated": bool(raw.get("simulated", False))}


def percentile(values: list[float], p: float) -> float:
    if not values:
        return 0.0
    v = sorted(values)
    k = (len(v) - 1) * p
    lo = int(k)
    hi = min(lo + 1, len(v) - 1)
    return v[lo] + (v[hi] - v[lo]) * (k - lo)
