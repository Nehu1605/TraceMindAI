"""Root-cause ranking. Multiple independent evidence signals are combined; an earlier event
is NOT assumed to be the cause (callers start before callees, so span start time is not used -
failure *end* time and error origin in the span tree are used instead).

Result status is always 'suspected' for causes; only raw observations are 'confirmed'."""
from __future__ import annotations
from collections import defaultdict

from .normalize import ns_to_iso, severity_at_least

WEIGHTS = {"origin": 0.30, "temporal": 0.15, "log": 0.20, "anomaly": 0.15, "deploy": 0.10, "topology": 0.10}
DIRECT = {"origin", "log"}

DB_ATTRS = ("db.system", "db.statement", "db.name", "db.operation")
CAUSE_PATTERNS = [
    ("database_error", ("database is locked", "deadlock", "lock wait timeout", "operationalerror", "integrityerror",
                        "sqlite3.", "psycopg", "syntax error at", "no such table")),
    ("database_connection_failure", ("connection refused", "could not connect", "connection pool", "too many connections",
                                     "connection reset", "database connection", "db connection", "no route to host")),
    ("timeout", ("timeout", "timed out", "deadline exceeded")),
    ("resource_exhaustion", ("out of memory", "oom", "no space left", "disk full", "memory limit")),
    ("unhandled_exception", ("exception", "traceback", "unhandled", "nullpointer", "keyerror", "typeerror")),
]


def classify_cause(texts: list[str], latency: bool) -> str:
    low = " ".join(texts).lower()
    for name, pats in CAUSE_PATTERNS:
        if any(p in low for p in pats):
            return name
    return "latency_regression" if latency else "application_error"


def _label(conf: float) -> str:
    return "likely" if conf >= 0.70 else "possible" if conf >= 0.45 else "weak"


def rank(incident: dict, corr: dict, settings, graph=None) -> dict:
    spans, logs, links = corr["spans"], corr["logs"], corr["log_links"]
    anomalies = incident["anomalies"]
    has_lat = any(a["type"] == "latency_spike" for a in anomalies)
    span_by_key = {(s["trace_id"], s["span_id"]): s for s in spans}
    failing = set(corr["failing_traces"])
    slow_traces = set(corr.get("slow_traces", [])) if has_lat else set()

    D: dict[str, dict] = defaultdict(lambda: {"error_spans": [], "origin": [], "slow": [], "err_logs": [],
                                              "first_ns": None, "origin_traces": {}, "slow_traces": set()})
    for sp in spans:
        d = D[sp["service"]]
        if sp["is_error"]:
            d["error_spans"].append(sp)
            if not sp["has_error_child"]:
                # a failing outbound CLIENT call with no observed callee span points at an UNOBSERVED dependency,
                # not at a defect in the caller: it earns only partial origin credit
                # DB client spans (db.*) ARE the failing operation - the database has no spans by nature, so full credit
                is_db = any(k in sp["attrs"] for k in DB_ATTRS)
                w = 0.4 if (sp["kind"] == "CLIENT" and not sp["child_ids"] and not is_db) else 1.0
                d["origin"].append(sp)
                d["origin_traces"][sp["trace_id"]] = max(d["origin_traces"].get(sp["trace_id"], 0), w)
        if has_lat and sp.get("self_slow"):
            d["slow"].append(sp); d["slow_traces"].add(sp["trace_id"])
    floor = "WARN" if has_lat and not failing else "ERROR"
    for l in logs:
        if severity_at_least(l["severity"], floor):
            D[l["service"]]["err_logs"].append(l)
    for svc, d in D.items():
        ev = [sp["end_ns"] for sp in d["error_spans"]] + [sp["end_ns"] for sp in d["slow"]] \
            + [l["ts_ns"] for l in d["err_logs"] if l["severity"] in ("ERROR", "FATAL")]
        d["first_ns"] = min(ev) if ev else None
    anomaly_services = {a["service"] for a in anomalies
                        if a["type"] in ("http_5xx_spike", "latency_spike", "service_unavailable", "log_error_spike")}
    cand_services = [s for s, d in D.items() if d["first_ns"] is not None]
    for a in anomalies:  # anomalous service with absolutely no span/log evidence is not a candidate
        pass
    affected = set(cand_services) | anomaly_services

    # --- topology ---
    edges = defaultdict(set)
    for e in corr["edges"]:
        edges[e["callee"]].add(e["caller"])

    def callers_of(svc: str) -> tuple[set[str], str]:
        if graph is not None:
            try:
                return {c["service"] for c in graph.callers_closure(svc)}, "graph"
            except Exception:  # noqa: BLE001
                pass
        seen, stack = set(), [svc]
        while stack:
            for c in edges.get(stack.pop(), ()):
                if c not in seen and c != svc:
                    seen.add(c); stack.append(c)
        return seen, "correlation_edges"

    # --- temporal ranks ---
    n_t = len(cand_services)
    TIE_NS = 500_000  # events within 0.5 ms are treated as simultaneous

    candidates = []
    topo_source = "correlation_edges"
    for svc in cand_services:
        d = D[svc]
        sig = {}
        sig["origin"] = max(
            sum(d["origin_traces"].values()) / len(failing) if failing else 0.0,
            len(d["slow_traces"]) / len(slow_traces) if slow_traces else 0.0)
        earlier = sum(1 for o in cand_services if D[o]["first_ns"] < d["first_ns"] - TIE_NS)
        sig["temporal"] = 1.0 if n_t == 1 else 1 - earlier / (n_t - 1)
        origin_ids = {(sp["trace_id"], sp["span_id"]) for sp in d["origin"] + d["slow"]}
        exact_origin = [l for l in d["err_logs"]
                        if links[l["id"]]["method"] == "trace_id+span_id"
                        and (links[l["id"]]["trace_id"], links[l["id"]]["span_id"]) in origin_ids]
        if exact_origin:
            sig["log"] = 1.0
        elif sig["origin"] > 0 and any(links[l["id"]]["confidence"] >= 0.4 for l in d["err_logs"]):
            sig["log"] = 0.5
        elif d["err_logs"]:
            sig["log"] = 0.15
        else:
            sig["log"] = 0.0
        sig["anomaly"] = 1.0 if svc in anomaly_services else 0.0
        callers, topo_source = callers_of(svc)
        others = affected - {svc}
        sig["topology"] = len(callers & others) / len(others) if others else 0.0
        # deployments: only deployments of THIS service that happened BEFORE its first failure evidence
        dep_hits, dep_late = [], []
        for dep in corr["deployments"]:
            if dep["service"] != svc:
                continue
            if dep["ts_ns"] <= d["first_ns"]:
                age_s = (d["first_ns"] - dep["ts_ns"]) / 1e9
                dep_hits.append((age_s, dep))
            else:
                dep_late.append(dep)
        sig["deploy"] = 0.0
        if dep_hits:
            age = min(a for a, _ in dep_hits)
            sig["deploy"] = 1.0 if age <= 300 else 0.5 if age <= settings.deploy_lookback_s else 0.0
        score = sum(WEIGHTS[k] * sig[k] for k in WEIGHTS)
        conf = round(score * corr["quality"], 3)

        texts = [l["body"] for l in (exact_origin or d["err_logs"])[:5]] + \
                [sp["status_message"] for sp in d["origin"][:3] if sp["status_message"]]
        cause = classify_cause(texts, latency=bool(d["slow"]) and not d["origin"])
        top_sp = (sorted(d["origin"], key=lambda x: x["end_ns"]) or sorted(d["slow"], key=lambda x: -x["self_ms"])
                  or sorted(d["error_spans"], key=lambda x: x["end_ns"]))
        top_sp = top_sp[0] if top_sp else None
        types = {k for k, v in sig.items() if (v >= 0.5 if k in ("temporal", "topology", "log", "origin") else v > 0)}
        candidates.append({
            "service": svc, "cause_type": cause, "score": round(score, 3), "confidence": conf,
            "strength": _label(conf), "status": "suspected", "signals": {k: round(v, 3) for k, v in sig.items()},
            "signal_contributions": {k: round(WEIGHTS[k] * sig[k], 3) for k in WEIGHTS},
            "signal_types": sorted(types), "direct_evidence": bool(types & DIRECT),
            "first_event_ns": d["first_ns"], "timestamp": ns_to_iso(d["first_ns"]),
            "top_span": top_sp, "origin_span_count": len(d["origin"]), "origin_trace_count": len(d["origin_traces"]),
            "slow_span_count": len(d["slow"]), "error_span_count": len(d["error_spans"]),
            "logs": (exact_origin or d["err_logs"]), "deploy_hits": [x[1] for x in sorted(dep_hits, key=lambda z: z[0])],
            "deploy_late": dep_late, "origin_spans": d["origin"] or d["slow"],
        })
    candidates.sort(key=lambda c: (-c["confidence"], c["first_event_ns"] or 0))

    verdict, reason = "suspected", ""
    if not candidates:
        verdict = "inconclusive"
        reason = ("No error spans, slow spans or error-level logs were found for the incident window; the anomaly "
                  "signal alone does not identify a cause.")
    else:
        top = candidates[0]
        if top["confidence"] < settings.rca_min_score:
            verdict, reason = "inconclusive", f"Best candidate evidence strength {top['confidence']} is below the threshold {settings.rca_min_score}."
        elif len(top["signal_types"]) < 2 or not top["direct_evidence"]:
            verdict, reason = "inconclusive", "The best candidate is supported by fewer than two independent signals or has no direct (origin span / log) evidence."
        elif (len(candidates) > 1 and candidates[1]["direct_evidence"]
              and top["confidence"] - candidates[1]["confidence"] < 0.05
              and candidates[1]["signals"]["origin"] > 0 and top["signals"]["origin"] > 0):
            verdict, reason = "inconclusive", (f"{top['service']} and {candidates[1]['service']} are equally plausible origins "
                                               "of failure and the evidence cannot separate them.")
    return {"verdict": verdict, "inconclusive_reason": reason, "candidates": candidates,
            "topology_source": topo_source, "affected_services": sorted(affected),
            "services_with_failure_evidence": sorted(cand_services)}
