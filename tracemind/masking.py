"""Ingest-time masking of secrets (and optionally PII) in telemetry, so they are never stored, shown in the dashboard or
placed in AI context. Applies to log bodies, span status messages and attribute values whose KEY looks sensitive."""
from __future__ import annotations
import re

from .llm_guard import REDACTED, redact_text

SENSITIVE_KEY = re.compile(r"(?i)(password|passwd|secret|token|authorization|api[_.-]?key|apikey|cookie|set-cookie|private[_.-]?key|credential)")


def mask_attrs(attrs: dict, pii: bool = False) -> dict:
    out = {}
    for k, v in (attrs or {}).items():
        if SENSITIVE_KEY.search(str(k)):
            out[k] = REDACTED
        elif isinstance(v, str):
            out[k] = redact_text(v, pii)
        else:
            out[k] = v
    return out


def mask_log(rec: dict, pii: bool = False) -> dict:
    rec["body"] = redact_text(rec["body"], pii)
    rec["attrs"] = mask_attrs(rec.get("attrs") or {}, pii)
    return rec


def mask_span(rec: dict, pii: bool = False) -> dict:
    if rec.get("status_message"):
        rec["status_message"] = redact_text(rec["status_message"], pii)
    rec["attrs"] = mask_attrs(rec.get("attrs") or {}, pii)
    return rec


def mask_records(kind: str, records: list[dict], pii: bool = False) -> list[dict]:
    fn = {"logs": mask_log, "traces": mask_span}.get(kind)
    return [fn(r, pii) for r in records] if fn else records
