"""Ingest uploaded telemetry/log files (OTLP JSON/protobuf, JSONL, TraceMind JSON, plain logs) and run RCA."""
from __future__ import annotations
import gzip
import io
import json
import re
import uuid
from collections import defaultdict
from pathlib import Path
from typing import Any

from . import logtail, masking, otlp
from .anomaly import SEV_RANK, AnomalyDetector
from .store import Store
from .config import Settings
from .normalize import (
    now_ns,
    normalize_log,
    normalize_metric,
    normalize_span,
    ns_to_iso,
    percentile,
    span_is_error,
    to_ns,
)

MAX_BYTES = 20 * 1024 * 1024


def _default_service(filename: str, service: str) -> str:
    s = (service or "").strip()
    if s:
        return s[:200]
    stem = Path(filename).stem if filename else ""
    stem = re.sub(r"[^a-zA-Z0-9._-]+", "-", stem).strip("-._")
    return (stem or "uploaded-service")[:200]


def _maybe_gunzip(raw: bytes, filename: str) -> tuple[bytes, str]:
    is_gz = filename.lower().endswith(".gz") or raw[:2] == b"\x1f\x8b"
    if not is_gz:
        return raw, filename
    try:
        with gzip.GzipFile(fileobj=io.BytesIO(raw)) as gz:
            out = gz.read(MAX_BYTES + 1)
    except Exception as e:
        raise ValueError(f"invalid gzip archive: {type(e).__name__}: {e}") from e
    if len(out) > MAX_BYTES:
        raise ValueError("decompressed file exceeds 20 MB limit")
    clean_name = filename[:-3] if filename.lower().endswith(".gz") else filename
    return out, clean_name


def _flex_span(sp: dict, fallback_svc: str) -> dict:
    if not isinstance(sp, dict):
        raise ValueError("span must be an object")
    attrs = sp.get("attrs") if isinstance(sp.get("attrs"), dict) else {}
    st = sp.get("status")
    status_code = sp.get("status_code") or (st.get("code") if isinstance(st, dict) else st) or "UNSET"
    status_msg = sp.get("status_message") or (st.get("message") if isinstance(st, dict) else sp.get("message")) or ""
    raw = {
        "trace_id": sp.get("trace_id") or sp.get("traceId"),
        "span_id": sp.get("span_id") or sp.get("spanId"),
        "parent_span_id": sp.get("parent_span_id") or sp.get("parentSpanId") or "",
        "service": sp.get("service") or attrs.get("service.name") or fallback_svc,
        "name": sp.get("name") or "unnamed",
        "kind": sp.get("kind") or "INTERNAL",
        "start_ns": sp.get("start_ns", sp.get("startTimeUnixNano", sp.get("start"))),
        "end_ns": sp.get("end_ns", sp.get("endTimeUnixNano", sp.get("end"))),
        "status_code": status_code,
        "status_message": status_msg,
        "http_status": sp.get("http_status"),
        "attrs": attrs,
        "events": sp.get("events") or [],
        "simulated": bool(sp.get("simulated", False)),
    }
    return normalize_span(raw)


def _flex_log(item: Any, fallback_svc: str, fallback_ts: int, batch_sim: bool = False) -> dict:
    if isinstance(item, str):
        parsed = logtail.parse_line(item)
        if not parsed:
            raise ValueError("empty log line")
        item = parsed
    if not isinstance(item, dict):
        raise ValueError("log entry must be an object or line")
    res_attrs = (item.get("resource") or {}).get("attributes") if isinstance(item.get("resource"), dict) else {}
    svc = (
        item.get("service")
        or item.get("service_name")
        or (res_attrs.get("service.name") if isinstance(res_attrs, dict) else None)
        or fallback_svc
    )
    ts = item.get("ts_ns", item.get("timestamp", item.get("time", item.get("ts", item.get("@timestamp")))))
    if ts is None or ts == "":
        ts = fallback_ts
    body = item.get("body", item.get("message", item.get("msg", item.get("event"))))
    sev = item.get("severity", item.get("level", item.get("levelname", item.get("log.level"))))
    attrs = item.get("attrs") if isinstance(item.get("attrs"), dict) else (
        item.get("attributes") if isinstance(item.get("attributes"), dict) else {}
    )
    return normalize_log({
        "service": svc,
        "ts_ns": ts,
        "body": body,
        "severity": sev,
        "severity_number": item.get("severity_number"),
        "trace_id": item.get("trace_id") or item.get("traceId") or item.get("otelTraceID") or "",
        "span_id": item.get("span_id") or item.get("spanId") or item.get("otelSpanID") or "",
        "attrs": attrs,
        "simulated": bool(item.get("simulated", batch_sim)),
    })


def _flex_metric(m: dict, fallback_svc: str) -> dict:
    if not isinstance(m, dict):
        raise ValueError("metric must be an object")
    return normalize_metric({
        "service": m.get("service") or fallback_svc,
        "name": m.get("name") or m.get("metric"),
        "value": m.get("value"),
        "labels": m.get("labels") if isinstance(m.get("labels"), dict) else {},
        "ts_ns": m.get("ts_ns", m.get("timestamp", m.get("ts"))),
        "source": m.get("source") or "file_upload",
        "simulated": bool(m.get("simulated", False)),
    })


def _flex_deployment(d: dict, fallback_svc: str) -> dict:
    if not isinstance(d, dict):
        raise ValueError("deployment must be an object")
    svc = str(d.get("service") or fallback_svc or "").strip()
    if not svc:
        raise ValueError("deployment missing service")
    ts = to_ns(d.get("ts_ns", d.get("timestamp")))
    return {
        "id": str(d.get("id") or f"dep-{uuid.uuid4().hex[:8]}"),
        "service": svc,
        "ts_ns": ts,
        "version": d.get("version"),
        "commit_sha": d.get("commit_sha"),
        "description": d.get("description"),
        "source": str(d.get("source") or "file_upload"),
        "simulated": bool(d.get("simulated", False)),
    }


class _Bucket:
    def __init__(self, default_svc: str):
        self.default_svc = default_svc
        self.default_ts = now_ns()
        self.prev_ts = self.default_ts
        self.spans: list[dict] = []
        self.logs: list[dict] = []
        self.metrics: list[dict] = []
        self.deployments: list[dict] = []
        self.commits: list[dict] = []
        self.span_errors: list[str] = []
        self.log_errors: list[str] = []
        self.metric_errors: list[str] = []
        self.other_errors: list[str] = []
        self.formats: set[str] = set()
        self.saw_empty_otlp = False

    @property
    def total_accepted(self) -> int:
        return len(self.spans) + len(self.logs) + len(self.metrics) + len(self.deployments) + len(self.commits)

    @property
    def all_errors(self) -> list[str]:
        return self.span_errors + self.log_errors + self.metric_errors + self.other_errors

    def add_json_obj(self, obj: Any):
        if not isinstance(obj, dict):
            self.other_errors.append("expected JSON object")
            return
        matched = False
        if "resourceSpans" in obj:
            matched = True
            self.formats.add("otlp_json")
            self.saw_empty_otlp = True
            sp, err = otlp.decode_traces(obj)
            self.spans.extend(sp)
            self.span_errors.extend(err)
        if "resourceLogs" in obj:
            matched = True
            self.formats.add("otlp_json")
            self.saw_empty_otlp = True
            lg, err = otlp.decode_logs(obj)
            self.logs.extend(lg)
            self.log_errors.extend(err)
        if "resourceMetrics" in obj:
            matched = True
            self.formats.add("otlp_json")
            self.saw_empty_otlp = True
            mt, err = otlp.decode_metrics(obj)
            self.metrics.extend(mt)
            self.metric_errors.extend(err)

        if isinstance(obj.get("logs"), list):
            matched = True
            self.formats.add("tracemind_logs_json")
            svc = str(obj.get("service") or self.default_svc).strip()
            sim = bool(obj.get("simulated", False))
            for item in obj["logs"]:
                try:
                    rec = _flex_log(item, svc, self.prev_ts, sim)
                    self.prev_ts = rec["ts_ns"]
                    self.logs.append(rec)
                except ValueError as e:
                    self.log_errors.append(str(e))

        if isinstance(obj.get("spans"), list):
            matched = True
            self.formats.add("tracemind_spans_json")
            svc = str(obj.get("service") or self.default_svc).strip()
            for sp in obj["spans"]:
                try:
                    self.spans.append(_flex_span(sp, svc))
                except (ValueError, TypeError) as e:
                    self.span_errors.append(str(e))

        if isinstance(obj.get("metrics"), list):
            matched = True
            self.formats.add("tracemind_metrics_json")
            svc = str(obj.get("service") or self.default_svc).strip()
            for m in obj["metrics"]:
                try:
                    self.metrics.append(_flex_metric(m, svc))
                except (ValueError, TypeError) as e:
                    self.metric_errors.append(str(e))

        if isinstance(obj.get("deployments"), list):
            matched = True
            self.formats.add("tracemind_deployments_json")
            for d in obj["deployments"]:
                try:
                    self.deployments.append(_flex_deployment(d, self.default_svc))
                except (ValueError, TypeError) as e:
                    self.other_errors.append(str(e))

        if isinstance(obj.get("items"), list):
            matched = True
            for it in obj["items"]:
                if isinstance(it, dict):
                    self.add_json_obj(it)
                elif isinstance(it, str):
                    self.add_log_line(it)

        if matched:
            return

        # Single flat record fallback
        if ("start_ns" in obj and "end_ns" in obj) or ("startTimeUnixNano" in obj and "endTimeUnixNano" in obj) or (any(k in obj for k in ("span_id", "spanId")) and not any(k in obj for k in ("body", "message", "msg", "event"))):
            self.formats.add("tracemind_spans_json")
            try:
                self.spans.append(_flex_span(obj, self.default_svc))
            except (ValueError, TypeError) as e:
                self.span_errors.append(str(e))
        elif "value" in obj and ("name" in obj or "metric" in obj):
            self.formats.add("tracemind_metrics_json")
            try:
                self.metrics.append(_flex_metric(obj, self.default_svc))
            except (ValueError, TypeError) as e:
                self.metric_errors.append(str(e))
        elif any(k in obj for k in ("body", "message", "msg", "event")):
            self.formats.add("json_logs")
            try:
                rec = _flex_log(obj, self.default_svc, self.prev_ts)
                self.prev_ts = rec["ts_ns"]
                self.logs.append(rec)
            except ValueError as e:
                self.log_errors.append(str(e))
        elif "version" in obj and "service" in obj and ("ts_ns" in obj or "timestamp" in obj):
            self.formats.add("tracemind_deployments_json")
            try:
                self.deployments.append(_flex_deployment(obj, self.default_svc))
            except (ValueError, TypeError) as e:
                self.other_errors.append(str(e))
        else:
            self.other_errors.append("unrecognized JSON telemetry structure")

    def add_log_line(self, line: str):
        parsed = logtail.parse_line(line)
        if not parsed:
            return
        svc = self.default_svc
        if line.lstrip().startswith("{"):
            try:
                o = json.loads(line)
                if isinstance(o, dict):
                    svc = str(o.get("service") or o.get("service_name") or svc).strip()
                    if any(k in o for k in ("resourceSpans", "resourceLogs", "resourceMetrics", "spans", "logs", "metrics", "deployments", "span_id", "spanId")) or any(k in o for k in ("body", "message", "msg", "event")) or ("value" in o and ("name" in o or "metric" in o)):
                        self.add_json_obj(o)
                        return
                    if isinstance(o.get("attrs"), dict):
                        parsed["attrs"] = o["attrs"]
            except json.JSONDecodeError:
                pass
        self.formats.add("plain_logs" if not line.lstrip().startswith("{") else "jsonl_logs")
        try:
            rec = _flex_log({**parsed, "service": svc}, svc, self.prev_ts)
            self.prev_ts = rec["ts_ns"]
            self.logs.append(rec)
        except ValueError as e:
            self.log_errors.append(str(e))


def _try_protobuf(raw: bytes, filename: str, bucket: _Bucket) -> bool:
    low = filename.lower()
    order = ["traces", "logs", "metrics"]
    if "log" in low:
        order = ["logs", "traces", "metrics"]
    elif "metric" in low:
        order = ["metrics", "traces", "logs"]
    best: tuple[int, int, str, list[dict], list[str]] | None = None
    for kind in order:
        try:
            payload = otlp.parse_protobuf(kind, raw)
        except Exception:  # noqa: BLE001
            continue
        dec = {"traces": otlp.decode_traces, "logs": otlp.decode_logs, "metrics": otlp.decode_metrics}[kind]
        recs, errs = dec(payload, proto=True)
        if recs:
            score = (len(recs) - len(errs), len(recs))
            if best is None or score > (best[0], best[1]):
                best = (score[0], score[1], kind, recs, errs)
    if not best:
        return False
    _, _, kind, recs, errs = best
    bucket.formats.add(f"otlp_protobuf_{kind}")
    if kind == "traces":
        bucket.spans.extend(recs); bucket.span_errors.extend(errs)
    elif kind == "logs":
        bucket.logs.extend(recs); bucket.log_errors.extend(errs)
    else:
        bucket.metrics.extend(recs); bucket.metric_errors.extend(errs)
    return True


def _parse_payload(raw: bytes, filename: str, service: str) -> _Bucket:
    if not raw:
        raise ValueError("uploaded file is empty")
    if len(raw) > MAX_BYTES:
        raise ValueError("uploaded file exceeds 20 MB limit")
    raw, clean_name = _maybe_gunzip(raw, filename)
    default_svc = _default_service(clean_name, service)
    bucket = _Bucket(default_svc)
    ext = Path(clean_name).suffix.lower()

    if ext in (".pb", ".bin", ".proto"):
        if _try_protobuf(raw, clean_name, bucket):
            return bucket
        raise ValueError("could not decode OTLP protobuf file")

    try:
        text = raw.decode("utf-8")
    except UnicodeDecodeError:
        if _try_protobuf(raw, clean_name, bucket):
            return bucket
        raise ValueError("binary file is neither UTF-8 text/JSON nor valid OTLP protobuf")

    stripped = text.lstrip()
    if ext not in (".jsonl", ".ndjson", ".log", ".txt") and stripped.startswith(("{", "[")):
        try:
            parsed = json.loads(text)
            if isinstance(parsed, dict):
                bucket.add_json_obj(parsed)
                if bucket.total_accepted or bucket.saw_empty_otlp:
                    return bucket
                if bucket.all_errors:
                    raise ValueError(bucket.all_errors[0])
            elif isinstance(parsed, list):
                for item in parsed:
                    if isinstance(item, dict):
                        bucket.add_json_obj(item)
                    elif isinstance(item, str):
                        bucket.add_log_line(item)
                if bucket.total_accepted or not parsed:
                    return bucket
                if bucket.all_errors:
                    raise ValueError(bucket.all_errors[0])
        except json.JSONDecodeError as e:
            if ext == ".json":
                raise ValueError("invalid JSON telemetry file") from e
    if ext == ".json":
        raise ValueError("unrecognized JSON telemetry structure")

    # JSONL / NDJSON / plain-text logs
    for line in text.splitlines():
        if line.strip():
            bucket.add_log_line(line)

    if bucket.total_accepted == 0 and not bucket.saw_empty_otlp:
        if bucket.all_errors:
            raise ValueError(bucket.all_errors[0])
        if _try_protobuf(raw, clean_name, bucket):
            return bucket
        raise ValueError("no valid traces, logs, metrics or deployments found in file")
    return bucket


def _upload_anomalies(bucket: _Bucket, settings: Settings, eval_ns: int) -> list[dict]:
    """Synthesize anomalies from uploaded records when standard volume thresholds were not met."""
    out: list[dict] = []
    by_svc_spans: dict[str, list[dict]] = defaultdict(list)
    for sp in bucket.spans:
        by_svc_spans[sp["service"]].append(sp)

    for svc, svc_spans in sorted(by_svc_spans.items()):
        entry = [s for s in svc_spans if s["kind"] == "SERVER"] or svc_spans
        n = len(entry)
        errs = [s for s in entry if span_is_error(s)]
        rate = len(errs) / n
        w_start = min(s["start_ns"] for s in entry)
        w_end = max(s["end_ns"] for s in entry)
        if errs and rate >= settings.detect_error_rate:
            sev = "critical" if rate >= 0.5 else "high" if rate >= 0.3 else "medium"
            out.append({
                "id": f"AN-{uuid.uuid4().hex[:10]}",
                "service": svc,
                "type": "http_5xx_spike",
                "severity": sev,
                "detected_ns": eval_ns,
                "detected_at": ns_to_iso(eval_ns),
                "window_start_ns": w_start,
                "window_end_ns": w_end,
                "details": {
                    "window_requests": n,
                    "window_errors": len(errs),
                    "window_error_rate": round(rate, 4),
                    "metric": "http_5xx_rate",
                    "source": "file_upload",
                },
            })
        p95 = percentile([s["duration_ms"] for s in entry], 0.95)
        if p95 >= settings.slow_span_floor_ms:
            sev = "critical" if p95 >= 5 * settings.slow_span_floor_ms else "high" if p95 >= 2 * settings.slow_span_floor_ms else "medium"
            out.append({
                "id": f"AN-{uuid.uuid4().hex[:10]}",
                "service": svc,
                "type": "latency_spike",
                "severity": sev,
                "detected_ns": eval_ns,
                "detected_at": ns_to_iso(eval_ns),
                "window_start_ns": w_start,
                "window_end_ns": w_end,
                "details": {
                    "window_requests": n,
                    "window_p95_ms": round(p95, 2),
                    "threshold_ms": settings.slow_span_floor_ms,
                    "metric": "latency_p95_ms",
                    "source": "file_upload",
                },
            })

    if out:
        return out

    # Log-only uploads (or spans had no errors, but logs contain ERROR/FATAL)
    by_svc_logs: dict[str, list[dict]] = defaultdict(list)
    for l in bucket.logs:
        by_svc_logs[l["service"]].append(l)
    for svc, svc_logs in sorted(by_svc_logs.items()):
        errs = [l for l in svc_logs if l["severity"] in ("ERROR", "FATAL")]
        if not errs:
            continue
        sev = "high" if (any(l["severity"] == "FATAL" for l in errs) or len(errs) >= 5) else "medium"
        out.append({
            "id": f"AN-{uuid.uuid4().hex[:10]}",
            "service": svc,
            "type": "log_error_spike",
            "severity": sev,
            "detected_ns": eval_ns,
            "detected_at": ns_to_iso(eval_ns),
            "window_start_ns": min(l["ts_ns"] for l in svc_logs),
            "window_end_ns": max(l["ts_ns"] for l in svc_logs),
            "details": {
                "error_logs": len(errs),
                "total_logs": len(svc_logs),
                "metric": "error_log_count",
                "source": "file_upload",
            },
        })
    return out


def ingest_and_analyze(raw: bytes, filename: str, service: str, pipe, settings: Settings,
                       *, isolated: bool = False) -> dict:
    """Analyse only the uploaded records. Other dashboard pages may also import them into live storage."""
    return analyze_bucket(_parse_payload(raw, filename, service), filename, pipe, settings,
                          source="file_upload", isolated=isolated)


def analyze_bucket(bucket: _Bucket, filename: str, pipe, settings: Settings, *,
                   source: str, isolated: bool = True) -> dict:
    spans, logs, metrics = bucket.spans, bucket.logs, bucket.metrics
    if settings.mask_telemetry:
        spans = masking.mask_records("traces", spans, settings.mask_pii)
        logs = masking.mask_records("logs", logs, settings.mask_pii)
        metrics = masking.mask_records("metrics", metrics, settings.mask_pii)
    snapshot = {"spans": spans, "logs": logs, "metrics": metrics, "deployments": bucket.deployments}
    all_ts = ([s["start_ns"] for s in spans] + [s["end_ns"] for s in spans]
              + [l["ts_ns"] for l in logs] + [m["ts_ns"] for m in metrics]
              + [d["ts_ns"] for d in bucket.deployments])
    t_min, t_max = (min(all_ts), max(all_ts)) if all_ts else (None, None)
    anomalies = {}
    if spans:
        # Use the ordinary streaming detector, but with ONLY this run's telemetry.
        local = Store()
        try:
            local.insert_spans(spans)
            detector = AnomalyDetector(local, settings)
            w = max(1, int(settings.detect_window_s * 1e9))
            lo, hi = min(s["start_ns"] for s in spans), max(s["end_ns"] for s in spans) + 1
            step = max(w // 2, (hi - lo) // 20, 1)
            checkpoints = sorted(set([hi] + list(range(min(lo + w, hi), hi, step))))
            for cp in checkpoints:
                for a in detector.detect(cp):
                    # A historical file ending is not evidence of a service going offline.
                    if a["type"] in ("service_unavailable", "request_volume_change"):
                        continue
                    key = (a["service"], a["type"])
                    if key not in anomalies or SEV_RANK[a["severity"]] > SEV_RANK[anomalies[key]["severity"]]:
                        anomalies[key] = a
        finally:
            local.close()
    if not anomalies and all_ts:
        anomalies = {(a["service"], a["type"]): a for a in _upload_anomalies(bucket, settings, t_max + 1)}
    for a in anomalies.values():
        a["details"]["source"] = source

    # A selected dataset has its own DB; legacy isolated calls leave live telemetry untouched.
    if not isolated or pipe.dataset:
        now = (t_max or now_ns()) if pipe.dataset else now_ns()
        for kind, rows, errors, insert in (("traces", spans, bucket.span_errors, pipe.store.insert_spans),
                                           ("logs", logs, bucket.log_errors, pipe.store.insert_logs),
                                           ("metrics", metrics, bucket.metric_errors, pipe.store.insert_metrics)):
            if rows or errors:
                insert(rows)
                pipe.store.record_ingest(kind, len(rows), len(errors), errors[0] if errors else "", now)
        for d in bucket.deployments:
            pipe.store.upsert_deployment(d)

    summaries = []
    if anomalies:
        with pipe._lock:
            inc = pipe._new_incident(list(anomalies.values()), t_max + 1)
            inc["analysis_source"] = source
            inc["analysis_name"] = filename
            inc["window_start_ns"] = t_min
            inc["window_end_ns"] = t_max
            pipe.store.save_analysis_input(inc["id"], snapshot)
            pipe.store.save_incident(inc)
            rep = pipe.investigate(inc["id"])
            inc = pipe.store.get_incident(inc["id"])
        summaries.append({"id": inc["id"], "severity": inc["severity"], "status": inc["status"],
                          "service": inc["service"], "verdict": rep.get("verdict"),
                          "root_cause_service": rep.get("root_cause_service"), "summary": rep.get("summary", "")})
    services = sorted({r["service"] for rows in snapshot.values() for r in rows})
    status = ("incident_detected" if summaries else "empty" if not bucket.total_accepted
              else "insufficient_data" if not (spans or logs) else "healthy")
    result = {"filename": filename or "upload", "format": ", ".join(sorted(bucket.formats)) or "unknown",
            "source": source, "isolated": isolated, "status": status,
            "accepted": {k: len(rows) for k, rows in snapshot.items()},
            "rejected": len(bucket.all_errors), "errors": bucket.all_errors[:5], "services": services,
            "time_range": {"start": ns_to_iso(t_min), "end": ns_to_iso(t_max)},
            "anomalies_detected": len(anomalies), "incidents": summaries}
    if pipe.dataset:
        result["dataset_id"] = pipe.dataset["dataset_id"]
        pipe.dataset.update(result, start_ns=t_min, end_ns=(t_max + 1 if t_max is not None else None))
        pipe.store.save_analysis_input("__dataset__", pipe.dataset)
    return result
