"""OTLP/HTTP decoding (JSON and protobuf) into TraceMind's normalised records.
OpenTelemetry SDKs export http/protobuf by default, so both encodings are supported."""
from __future__ import annotations
import base64
from typing import Any

from .normalize import normalize_log, normalize_metric, normalize_span

KIND = {0: "UNSPECIFIED", 1: "INTERNAL", 2: "SERVER", 3: "CLIENT", 4: "PRODUCER", 5: "CONSUMER"}
STATUS = {0: "UNSET", 1: "OK", 2: "ERROR"}


def _any_value(v: Any) -> Any:
    if not isinstance(v, dict):
        return v
    for k in ("stringValue", "boolValue", "doubleValue"):
        if k in v:
            return v[k]
    if "intValue" in v:
        try:
            return int(v["intValue"])
        except (TypeError, ValueError):
            return v["intValue"]
    if "arrayValue" in v:
        return [_any_value(x) for x in (v["arrayValue"] or {}).get("values", [])]
    if "kvlistValue" in v:
        return _attrs((v["kvlistValue"] or {}).get("values", []))
    return None


def _attrs(lst: Any) -> dict:
    out = {}
    for kv in lst or []:
        if isinstance(kv, dict) and "key" in kv:
            out[kv["key"]] = _any_value(kv.get("value"))
    return out


def _id(v: Any, proto: bool) -> str:
    if not v:
        return ""
    if proto:  # MessageToDict renders bytes as base64
        try:
            return base64.b64decode(v).hex()
        except Exception:  # noqa: BLE001
            return ""
    return str(v)


def _enum(v: Any, table: dict, prefix: str, default: str) -> str:
    if isinstance(v, int):
        return table.get(v, default)
    if isinstance(v, str):
        if v.isdigit():
            return table.get(int(v), default)
        return v.replace(prefix, "")
    return default


def _res(rs: dict) -> tuple[str, dict, bool]:
    attrs = _attrs((rs.get("resource") or {}).get("attributes"))
    sim = str(attrs.get("tracemind.simulated", "")).lower() in ("true", "1")
    return str(attrs.get("service.name") or "unknown_service"), attrs, sim


def decode_traces(payload: dict, proto: bool = False) -> tuple[list[dict], list[str]]:
    spans, errors = [], []
    for rs in payload.get("resourceSpans", []) or []:
        service, rattrs, sim = _res(rs)
        for ss in rs.get("scopeSpans", []) or []:
            for sp in ss.get("spans", []) or []:
                try:
                    attrs = _attrs(sp.get("attributes"))
                    attrs.setdefault("service.version", rattrs.get("service.version"))
                    st = sp.get("status") or {}
                    events = [{"name": e.get("name"), "ts_ns": int(e.get("timeUnixNano", 0) or 0),
                               "attrs": _attrs(e.get("attributes"))} for e in sp.get("events", []) or []]
                    spans.append(normalize_span({
                        "trace_id": _id(sp.get("traceId"), proto), "span_id": _id(sp.get("spanId"), proto),
                        "parent_span_id": _id(sp.get("parentSpanId"), proto), "service": service,
                        "name": sp.get("name"), "kind": _enum(sp.get("kind"), KIND, "SPAN_KIND_", "INTERNAL"),
                        "start_ns": int(sp.get("startTimeUnixNano", 0) or 0),
                        "end_ns": int(sp.get("endTimeUnixNano", 0) or 0),
                        "status_code": _enum(st.get("code"), STATUS, "STATUS_CODE_", "UNSET"),
                        "status_message": st.get("message", ""), "attrs": attrs, "events": events,
                        "simulated": sim}))
                except (ValueError, TypeError, AttributeError) as e:
                    errors.append(str(e))
    return spans, errors


def _sev_number(v):
    """Protobuf JSON renders the enum by name (SEVERITY_NUMBER_WARN2); JSON uses an int."""
    if isinstance(v, str) and v.startswith("SEVERITY_NUMBER_"):
        name = v[len("SEVERITY_NUMBER_"):].rstrip("0123456789")
        base = {"TRACE": 1, "DEBUG": 5, "INFO": 9, "WARN": 13, "ERROR": 17, "FATAL": 21}.get(name)
        return base
    return v


def decode_logs(payload: dict, proto: bool = False) -> tuple[list[dict], list[str]]:
    logs, errors = [], []
    for rl in payload.get("resourceLogs", []) or []:
        service, _, sim = _res(rl)
        for sl in rl.get("scopeLogs", []) or []:
            for lr in sl.get("logRecords", []) or []:
                try:
                    ts = lr.get("timeUnixNano") or lr.get("observedTimeUnixNano")
                    logs.append(normalize_log({
                        "service": service, "ts_ns": int(ts) if ts else None,
                        "body": _any_value(lr.get("body")),
                        "severity": lr.get("severityText"), "severity_number": _sev_number(lr.get("severityNumber")),
                        "trace_id": _id(lr.get("traceId"), proto), "span_id": _id(lr.get("spanId"), proto),
                        "attrs": _attrs(lr.get("attributes")), "simulated": sim}))
                except (ValueError, TypeError, AttributeError) as e:
                    errors.append(str(e))
    return logs, errors


def decode_metrics(payload: dict, proto: bool = False) -> tuple[list[dict], list[str]]:
    out, errors = [], []
    for rm in payload.get("resourceMetrics", []) or []:
        service, _, sim = _res(rm)
        for sm in rm.get("scopeMetrics", []) or []:
            for m in sm.get("metrics", []) or []:
                name = m.get("name", "")
                for kind in ("gauge", "sum", "histogram"):
                    block = m.get(kind)
                    if not block:
                        continue
                    for dp in block.get("dataPoints", []) or []:
                        try:
                            ts = dp.get("timeUnixNano")
                            labels = _attrs(dp.get("attributes"))
                            if kind == "histogram":
                                pts = [(f"{name}_sum", dp.get("sum")), (f"{name}_count", dp.get("count"))]
                            else:
                                v = dp.get("asDouble", dp.get("asInt"))
                                pts = [(name, v)]
                            for n, v in pts:
                                if v is None:
                                    continue
                                out.append(normalize_metric({
                                    "service": service, "name": n, "value": v, "labels": labels,
                                    "ts_ns": int(ts) if ts else None, "source": "otlp", "simulated": sim}))
                        except (ValueError, TypeError) as e:
                            errors.append(str(e))
    return out, errors


def parse_protobuf(kind: str, body: bytes) -> dict:
    """Parse an OTLP protobuf body into the JSON-shaped dict used by the decoders."""
    from google.protobuf.json_format import MessageToDict
    if kind == "traces":
        from opentelemetry.proto.collector.trace.v1.trace_service_pb2 import ExportTraceServiceRequest as M
    elif kind == "logs":
        from opentelemetry.proto.collector.logs.v1.logs_service_pb2 import ExportLogsServiceRequest as M
    else:
        from opentelemetry.proto.collector.metrics.v1.metrics_service_pb2 import ExportMetricsServiceRequest as M
    msg = M()
    msg.ParseFromString(body)
    return MessageToDict(msg)
