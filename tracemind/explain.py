"""Explainable RCA: turns the engine's own numbers into a per-candidate evidence breakdown.

Nothing here re-scores anything. Every figure is copied from `rca.rank()` output and the breakdown VERIFIES that
the displayed contributions reproduce the engine score (`reproduces`). The final value is *evidence strength* (a
weighted heuristic over six signals, scaled by correlation quality) - it is NOT a probability.
"""
from __future__ import annotations

from .rca import WEIGHTS

LABEL = "evidence strength (weighted heuristic score x correlation quality) - not a probability"

SIGNAL_TEXT = {
    "origin": "Failure origin: share of failing (or slow) traces whose deepest failing/slow span is in this service",
    "log": "Logs: error log linked to the failing span (1.0 exact trace_id+span_id, 0.5 trace/time heuristic, 0.15 unlinked)",
    "temporal": "Temporal correlation: how early this service's failure evidence ended relative to other affected services",
    "anomaly": "Anomaly: the anomaly detector flagged this service (error spike, latency spike or unavailability)",
    "deploy": "Deployment: a deployment of this service preceded its first failure (association only)",
    "topology": "Topology: share of other affected services that (transitively) call this service",
}


def _signal_evidence(c: dict) -> dict[str, list[str]]:
    spans = [s["evidence_id"] for s in c.get("supporting_spans", [])]
    logs = [l["evidence_id"] for l in c.get("supporting_logs", [])]
    deps = [d["evidence_id"] for d in c.get("deployments", [])]
    first = (spans[:1] + logs[:1])
    return {"origin": spans, "log": logs, "temporal": first, "anomaly": list(c.get("anomaly_ids", [])),
            "deploy": deps, "topology": []}


def _gaps_for(service: str, gaps: list[dict]) -> list[dict]:
    return [g for g in gaps if g.get("service") in (None, service)]


def _breakdown_one(c: dict, quality: float, evidence_index: dict, gaps: list[dict], n_candidates: int) -> dict:
    sig_ev = _signal_evidence(c)
    rows = []
    for k, w in WEIGHTS.items():
        raw = float(c["signals"].get(k, 0.0))
        contrib = float(c["signal_contributions"].get(k, round(w * raw, 3)))
        ids = sig_ev.get(k, [])
        rows.append({"signal": k, "meaning": SIGNAL_TEXT[k], "raw_value": raw, "weight": w, "contribution": contrib,
                     "evidence_ids": ids,
                     "evidence_links": [{"evidence_id": i, "resolves": i in evidence_index} for i in ids],
                     "evidence_note": "derived from dependency edges / graph (no single evidence item)" if k == "topology" else None})
    weighted_sum = round(sum(r["contribution"] for r in rows), 3)
    strength = round(weighted_sum * quality, 3)
    reproduces = {"weighted_sum_matches_engine": abs(weighted_sum - c["score_before_quality"]) <= 0.002,
                  "strength_matches_engine": abs(strength - c["confidence"]) <= 0.002,
                  "all_evidence_links_resolve": all(l["resolves"] for r in rows for l in r["evidence_links"])}

    supporting, contradicting = [], []
    s = c["signals"]
    if s["origin"] >= 0.99:
        supporting.append("deepest failing/slow span in every failing trace examined")
    elif s["origin"] > 0:
        contradicting.append(f"origin signal is partial ({s['origin']:.2f}): other services also contain failing origins "
                             "or this service's failing calls have no observed callee")
    if s["log"] >= 1.0:
        supporting.append("error log linked by exact trace_id+span_id")
    elif s["log"] > 0:
        contradicting.append("error logs exist but the link to the failing span is heuristic or missing")
    else:
        contradicting.append("no error-level log from this service in the window")
    if s["anomaly"] > 0:
        supporting.append("anomaly detector flagged this service")
    if s["deploy"] > 0:
        supporting.append("a deployment of this service preceded the first failure (association, not proof)")
    if c.get("late_deployments"):
        contradicting.append("a deployment of this service happened AFTER the first failure and is not counted")
    if s["temporal"] < 0.99 and n_candidates > 1:
        contradicting.append(f"other affected services showed failure evidence earlier (temporal {s['temporal']:.2f})")
    if not c.get("direct_evidence"):
        contradicting.append("no direct evidence (origin span or log) - cannot be called a cause")
    missing = [g["detail"] for g in _gaps_for(c["service"], gaps)]
    return {"service": c["service"], "rank": c.get("rank"), "cause_type": c.get("cause_type"), "signals": rows,
            "weighted_sum": weighted_sum, "correlation_quality_factor": quality, "evidence_strength": strength,
            "strength_label": c.get("strength"), "reproduces": reproduces, "supporting": supporting,
            "contradicting": contradicting, "missing_telemetry": missing}


def build(core: dict, res: dict, corr: dict) -> dict:
    """Return the `rca_explanation` block stored in the RCA report and served by the API/dashboard."""
    cands = core["candidates"]
    quality, gaps, index = corr["quality"], corr["gaps"], core["evidence_index"]
    items = [_breakdown_one(c, quality, index, gaps, len(cands)) for c in cands]
    comparison = []
    if items:
        top = items[0]
        for it in items[1:]:
            reasons = []
            for a, b in zip(top["signals"], it["signals"]):
                d = round(b["contribution"] - a["contribution"], 3)
                if d < -0.0005:
                    reasons.append({"signal": a["signal"], "top_contribution": a["contribution"],
                                    "this_contribution": b["contribution"], "delta": d,
                                    "why": SIGNAL_TEXT[a["signal"]].split(":")[0] + f" is weaker here ({b['raw_value']:.2f} vs {a['raw_value']:.2f})"})
            reasons.sort(key=lambda r: r["delta"])
            comparison.append({"service": it["service"], "rank": it["rank"],
                               "strength_gap_vs_top": round(top["evidence_strength"] - it["evidence_strength"], 3),
                               "reasons_ranked_lower": reasons})
    ambiguity = None
    if len(items) > 1:
        gap = items[0]["evidence_strength"] - items[1]["evidence_strength"]
        if gap < 0.05:
            ambiguity = {"near_tie": True, "services": [items[0]["service"], items[1]["service"]],
                         "strength_gap": round(gap, 3),
                         "note": "The two best candidates differ by less than 0.05 evidence strength."}
    return {"label": LABEL, "weights": WEIGHTS, "verdict": res["verdict"],
            "inconclusive_reason": res.get("inconclusive_reason") or None,
            "correlation_quality_factor": quality, "candidates": items, "comparison": comparison,
            "ambiguity": ambiguity, "telemetry_gaps": [g["detail"] for g in gaps],
            "all_reproduce_engine_score": all(all(i["reproduces"].values()) for i in items),
            "note": "Contributions are copied from the RCA engine and re-added here as a self-check."}
