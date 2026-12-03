"""Parse application log lines (JSON or plain text) for ingestion. Trace ids are only used when the line actually contains them."""
from __future__ import annotations
import json
import re

TRACE = re.compile(r"(?:trace[_.]?id|traceId|otelTraceID)[\"'=: ]+([0-9a-fA-F]{32})")
SPAN = re.compile(r"(?:span[_.]?id|spanId|otelSpanID)[\"'=: ]+([0-9a-fA-F]{16})")
LEVEL = re.compile(r"\b(TRACE|DEBUG|INFO|WARN(?:ING)?|ERROR|CRITICAL|FATAL|SEVERE)\b", re.I)
TS = re.compile(r"^\[?(\d{4}-\d{2}-\d{2}[T ]\d{2}:\d{2}:\d{2}(?:[.,]\d+)?(?:Z|[+-]\d{2}:?\d{2})?)\]?")


def parse_line(line: str) -> dict | None:
    line = line.rstrip("\n")
    if not line.strip():
        return None
    if line.lstrip().startswith("{"):
        try:
            o = json.loads(line)
            if isinstance(o, dict):
                g = lambda *ks: next((o[k] for k in ks if o.get(k) not in (None, "")), None)  # noqa: E731
                return {"timestamp": g("timestamp", "time", "ts", "@timestamp", "asctime"), "level": g("level", "levelname", "severity", "log.level"),
                        "message": str(g("message", "msg", "body", "event") or line), "trace_id": g("trace_id", "traceId", "otelTraceID", "dd.trace_id"),
                        "span_id": g("span_id", "spanId", "otelSpanID")}
        except json.JSONDecodeError:
            pass
    ts = TS.match(line)
    lv = LEVEL.search(line)
    t, sp = TRACE.search(line), SPAN.search(line)
    return {"timestamp": ts.group(1).replace(",", ".").replace(" ", "T") if ts else None, "level": lv.group(1).upper() if lv else "INFO",
            "message": line, "trace_id": t.group(1).lower() if t else None, "span_id": sp.group(1).lower() if sp else None}
