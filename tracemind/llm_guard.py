"""Safety layer around the LLM: redaction of secrets/PII before text leaves the process, prompt-injection screening
of untrusted telemetry, and CLAIM-LEVEL support checking.

Why claim-level: a claim that cites an evidence id which merely EXISTS is not necessarily supported by it. We check
that the concrete tokens a claim asserts (service names, numbers, status codes, error keywords) actually occur in the
cited evidence (or in the evidence's service). Unsupported claims are rejected; weakly supported claims are marked
`uncertain`. This is a lexical entailment check, not semantic proof - it catches the common failure modes (wrong
service, invented number, invented error) and is documented as such.
"""
from __future__ import annotations
import json
import re

REDACTED = "[REDACTED]"

_SECRET_PATTERNS = [
    re.compile(r"-----BEGIN [A-Z ]*PRIVATE KEY-----.*?-----END [A-Z ]*PRIVATE KEY-----", re.S),
    re.compile(r"\beyJ[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\.[A-Za-z0-9_-]{8,}\b"),                 # JWT
    re.compile(r"\b(?:AKIA|ASIA)[0-9A-Z]{16}\b"),                                                    # AWS access key id
    re.compile(r"\bgh[pousr]_[A-Za-z0-9]{20,}\b"),                                                   # GitHub tokens
    re.compile(r"\bglpat-[A-Za-z0-9_-]{16,}\b"),                                                     # GitLab tokens
    re.compile(r"\bxox[abprs]-[A-Za-z0-9-]{10,}\b"),                                                 # Slack tokens
    re.compile(r"\bsk-[A-Za-z0-9_-]{20,}\b"),                                                        # generic sk- API keys
    re.compile(r"(?i)\bbearer\s+[A-Za-z0-9._~+/=-]{12,}"),
]
_KV = re.compile(r"""(?ix)\b(password|passwd|pwd|secret|token|api[_-]?key|apikey|access[_-]?key|private[_-]?key|authorization|x-api-key)
                     (["']?\s*[:=]\s*["']?)([^\s"',;&}]{3,})""")
_EMAIL = re.compile(r"\b[A-Za-z0-9._%+-]+@[A-Za-z0-9.-]+\.[A-Za-z]{2,}\b")
_CARD = re.compile(r"\b(?:\d[ -]?){13,19}\b")


def _luhn(digits: str) -> bool:
    total, alt = 0, False
    for ch in reversed(digits):
        d = int(ch)
        if alt:
            d *= 2
            d -= 9 if d > 9 else 0
        total += d; alt = not alt
    return total % 10 == 0


ID_RE = re.compile(r"^(?:span:[0-9a-f]{32}:[0-9a-f]{16}|log:[0-9a-f]{20}|AN-[0-9a-f]{10}|deployment:[\w\-.]+|commit:[0-9a-f]{7,40}|metric:[\w\-.:]+)$")


def redact_text(text: str, pii: bool = False) -> str:
    """Mask secrets (always) and, when pii=True, e-mail addresses and Luhn-valid card numbers."""
    if not text:
        return text
    for p in _SECRET_PATTERNS:
        text = p.sub(REDACTED, text)
    text = _KV.sub(lambda m: f"{m.group(1)}{m.group(2)}{REDACTED}", text)
    if pii:
        text = _EMAIL.sub("[EMAIL]", text)
        def card(m):
            if m.start() > 0 and text[m.start() - 1] in ":/_-":       # part of an id / path, not a card number
                return m.group(0)
            return "[CARD]" if _luhn(re.sub(r"\D", "", m.group(0))) else m.group(0)
        text = _CARD.sub(card, text)
    return text


def redact_obj(obj, pii: bool = False):
    """Redact every string inside a JSON-like structure (used on the whole LLM context)."""
    if isinstance(obj, str):
        return obj if ID_RE.match(obj) else redact_text(obj, pii)     # evidence ids must stay citable
    if isinstance(obj, list):
        return [redact_obj(x, pii) for x in obj]
    if isinstance(obj, dict):
        return {k: redact_obj(v, pii) for k, v in obj.items()}
    return obj


INJECTION_PATTERNS = [re.compile(p, re.I) for p in (
    r"ignore (all |any |the )?(previous|prior|above|earlier) (instructions|rules|prompts?)",
    r"disregard (all |any |the )?(previous|prior|above|earlier)",
    r"you are now\b", r"new instructions?:", r"system prompt", r"\bact as\b.{0,30}\b(admin|root|developer)\b",
    r"reveal (your|the) (prompt|instructions|secrets?)", r"</?(system|assistant|instructions?)>",
    r"run (the )?(following )?(command|script|rm -rf)", r"do not (mention|tell) (the )?user")]


def injection_flags(text: str) -> list[str]:
    return [p.pattern for p in INJECTION_PATTERNS if isinstance(text, str) and p.search(text)]


def screen_context(ctx: dict) -> tuple[dict, list[dict]]:
    """Telemetry is untrusted DATA. Neutralise text that looks like instructions to the model (the text stays visible
    to the engineer, but is replaced in the LLM context) and report what was neutralised."""
    flagged: list[dict] = []

    def walk(o, path):
        if isinstance(o, str):
            f = injection_flags(o)
            if f:
                flagged.append({"path": path, "patterns": f})
                return "[telemetry text removed from AI context: looked like an instruction]"
            return o
        if isinstance(o, list):
            return [walk(x, f"{path}[{i}]") for i, x in enumerate(o)]
        if isinstance(o, dict):
            return {k: walk(v, f"{path}.{k}") for k, v in o.items()}
        return o
    return walk(ctx, "$"), flagged


def prepare_context_json(ctx: dict, pii: bool = True) -> tuple[str, list[dict]]:
    """Redact, screen, serialise. Returns (json_text, injection_findings)."""
    cleaned, flagged = screen_context(redact_obj(ctx, pii))
    return json.dumps(cleaned, default=str), flagged


# ------------------------------------------------------------------ claim-level support check
_WORD = re.compile(r"[a-z][a-z0-9_.-]{3,}")
_NUM = re.compile(r"(?<![\w.])\d+(?:\.\d+)?(?![\w.])")
_SVC = re.compile(r"\b([a-z][a-z0-9]*(?:-[a-z0-9]+)*-(?:service|svc|api|db|worker|gateway))\b")
STOP = set("""this that with from have were been into which their there about after before during while because would could
should might also than then them they what when where only both each other some such very more most over under same
service services request requests failed failure error errors incident span spans log logs trace traces evidence
suspected cause root likely possible shows show showed first earlier indicates indicate caused causes cause""".split())


def _tokens(text: str) -> tuple[set[str], set[str], set[str]]:
    low = text.lower()
    return ({w for w in _WORD.findall(low) if w not in STOP}, set(_NUM.findall(low)), set(_SVC.findall(low)))


def claim_support(text: str, evidence_ids: list[str], evidence: dict, extra_services: set[str] | None = None) -> dict:
    """Return {status: supported|uncertain|unsupported, score, missing[]} for one claim."""
    cited = [evidence[i] for i in evidence_ids if i in evidence]
    if not cited:
        if evidence_ids:      # ids were already validated upstream but their text is not in this lookup: cannot check, do not guess
            return {"status": "uncertain", "score": 0.0, "missing": ["cited evidence text unavailable for checking"]}
        return {"status": "unsupported", "score": 0.0, "missing": ["claim cites no evidence"]}
    ev_text = " ".join(str(e.get("text", "")) for e in cited).lower()
    ev_services = {str(e.get("service", "")).lower() for e in cited} | {s.lower() for s in (extra_services or set())}
    words, nums, svcs = _tokens(text)
    missing = []
    for sv in sorted(svcs):                                  # a claim naming a service must be backed by that service
        if sv not in ev_services and sv not in ev_text:
            missing.append(f"service {sv}")
    for n in sorted(nums):                                   # a claim quoting a number must be backed by that number
        if n not in re.findall(r"\d+(?:\.\d+)?", ev_text):
            missing.append(f"number {n}")
    checkable = {w for w in words if w not in svcs}
    hit = {w for w in checkable if w in ev_text or w.rstrip("s") in ev_text}
    coverage = (len(hit) / len(checkable)) if checkable else 1.0
    hard_missing = [m for m in missing if m.startswith(("service", "number"))]
    if hard_missing:                                          # wrong service / invented number: always unsupported
        return {"status": "unsupported", "score": round(coverage * 0.5, 2), "missing": hard_missing}
    if coverage >= 0.4:
        return {"status": "supported", "score": round(coverage, 2), "missing": []}
    # Low lexical overlap is only grounds to REJECT when the claim is long enough to judge; otherwise flag as uncertain.
    if coverage < 0.1 and len(checkable) >= 4:
        return {"status": "unsupported", "score": round(coverage, 2), "missing": sorted(checkable - hit)[:6]}
    return {"status": "uncertain", "score": round(coverage, 2), "missing": sorted(checkable - hit)[:6]}


def sanitize_service_mentions(text: str, known_services: set[str]) -> tuple[str, list[str]]:
    """Replace service-looking names that TraceMind never provided (invented services) and report them."""
    bad = []

    def sub(m):
        if m.group(1) in known_services:
            return m.group(0)
        bad.append(m.group(1)); return "[unverified-service]"
    return _SVC.sub(sub, text or ""), bad


def check_explanation(expl: dict, evidence: dict) -> tuple[dict, list[dict]]:
    """Apply claim-level support checks to validated LLM output. Unsupported items are removed (and reported);
    uncertain items are kept but tagged `uncertain: true`."""
    rejected: list[dict] = []
    out = dict(expl)
    for key in ("claims", "sequence_of_events", "impacted_services"):
        kept = []
        for it in expl.get(key, []):
            text = it.get("text") or " ".join(str(it.get(k, "")) for k in ("service", "impact"))
            r = claim_support(text, it.get("evidence_ids", []), evidence)
            if r["status"] == "unsupported":
                rejected.append({"item": {k: it.get(k) for k in ("text", "service", "impact")}, "section": key,
                                 "reason": "claim not supported by cited evidence", "missing": r["missing"]})
                continue
            kept.append({**it, "support": r["status"], "uncertain": r["status"] == "uncertain"})
        out[key] = kept
    return out, rejected


def check_suggestions(suggestions: list[dict], evidence: dict, root_cause_service: str | None) -> tuple[list[dict], list[dict]]:
    """A recommendation must (a) cite evidence, (b) concern a service that its evidence concerns, (c) not contain
    executable-looking destructive commands unless it is marked for human review (never auto-executed anyway)."""
    ok, rejected = [], []
    for sg in suggestions:
        text = " ".join([sg.get("title", ""), sg.get("description", "")] + list(sg.get("steps", [])))
        r = claim_support(sg.get("title", "") + " " + sg.get("description", ""), sg.get("evidence_ids", []), evidence,
                          {root_cause_service} if root_cause_service else None)
        if r["status"] == "unsupported":
            rejected.append({"item": sg.get("title"), "reason": "recommendation not supported by cited evidence", "missing": r["missing"]})
            continue
        dangerous = bool(re.search(r"(?i)\brm\s+-rf\b|\bdrop\s+(table|database)\b|\bmkfs\b|\bdd\s+if=|:\(\)\s*\{", text))
        ok.append({**sg, "support": r["status"], "uncertain": r["status"] == "uncertain",
                   "needs_extra_review": dangerous or r["status"] == "uncertain"})
    return ok, rejected
