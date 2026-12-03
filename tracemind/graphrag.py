"""Graph-RAG: retrieve the incident's evidence from the graph, build a structured, evidence-id-indexed
context, and hand it to the LLM (or a deterministic explainer when no LLM is available)."""
from __future__ import annotations

from . import llm_guard
from .llm import LLMClient, validate_llm_output


def retrieve(graph, incident: dict, core: dict, res: dict) -> dict:
    """Pull the incident subgraph from the graph store and verify that each piece of evidence
    is actually present in it. Evidence missing from the graph is flagged, not trusted silently."""
    sub = graph.incident_subgraph(incident["id"])
    ids = {n["id"] for n in sub["nodes"]}
    verified, unverified = {}, []
    for eid, ev in core["evidence_index"].items():
        if ev["type"] == "metric":          # stored metrics are not graph nodes
            verified[eid] = ev
        elif eid in ids:
            verified[eid] = ev
        else:
            unverified.append(eid)
    deps = {}
    if core["root_cause_service"]:
        try:
            deps = {"callees_of_root_cause": graph.dependency_closure(core["root_cause_service"]),
                    "callers_of_root_cause": graph.callers_closure(core["root_cause_service"])}
        except Exception as e:  # noqa: BLE001
            deps = {"error": str(e)}
    rel_counts: dict[str, int] = {}
    for e in sub["edges"]:
        rel_counts[e["type"]] = rel_counts.get(e["type"], 0) + 1
    return {"subgraph_nodes": len(sub["nodes"]), "subgraph_edges": len(sub["edges"]),
            "relationship_counts": rel_counts, "verified_evidence": verified, "unverified_evidence_ids": unverified,
            "dependency_paths": deps, "graph_backend": graph.name}


def build_context(incident: dict, core: dict, res: dict, corr: dict, retrieval: dict | None) -> dict:
    ev = retrieval["verified_evidence"] if retrieval else core["evidence_index"]
    use = {}
    cands = []
    for c in core["candidates"][:3]:
        ids = [i for i in c["evidence_ids"] if i in ev]
        for i in ids:
            use[i] = {"type": ev[i]["type"], "service": ev[i]["service"], "ts": ev[i]["ts"], "text": ev[i]["text"]}
        cands.append({"rank": c["rank"], "service": c["service"], "suspected_event": c["event"],
                      "first_event_ts": c["timestamp"], "evidence_strength": c["confidence"],
                      "strength_label": c["strength"], "signals": c["signals"], "evidence_ids": ids})
    for o in core["observations"]:
        for i in o["evidence_ids"]:
            if i in ev:
                use[i] = {"type": ev[i]["type"], "service": ev[i]["service"], "ts": ev[i]["ts"], "text": ev[i]["text"]}
    return {
        "incident": {"id": incident["id"], "affected_service": incident["service"], "severity": incident["severity"],
                     "detected_at": incident["detected_at"],
                     "anomalies": [{"id": a["id"], "type": a["type"], "service": a["service"]} for a in incident["anomalies"]]},
        "engine_verdict": res["verdict"], "inconclusive_reason": res["inconclusive_reason"],
        "ranked_candidates": cands,
        "observations": [{"text": o["text"], "evidence_ids": o["evidence_ids"]} for o in core["observations"]],
        "timeline": [{"ts": t["ts"], "service": t["service"], "text": t["text"], "evidence_ids": t["evidence_ids"]}
                     for t in core["timeline"][:25]],
        "service_dependencies": [{"caller": e["caller"], "callee": e["callee"], "calls": e["calls"], "errors": e["errors"]}
                                 for e in corr["edges"]],
        "related_deployments": core["related_deployments"],
        "telemetry_gaps": [g["detail"] for g in corr["gaps"]],
        "graph": ({"nodes": retrieval["subgraph_nodes"], "edges": retrieval["subgraph_edges"],
                   "dependency_paths": retrieval["dependency_paths"]} if retrieval else {"status": "unavailable"}),
        "evidence": use,
    }


def deterministic_explanation(context: dict, core: dict, res: dict) -> dict:
    inc = context["incident"]
    obs = core["observations"]
    out = {"summary": "", "what_happened": "", "root_cause": "", "confidence_statement": "",
           "sequence_of_events": [], "impacted_services": [], "next_steps": [], "remediation_notes": [], "claims": []}
    out["what_happened"] = (f"Incident {inc['id']}: anomaly detected at {inc['detected_at']} on {inc['affected_service']} "
                            f"({', '.join(sorted({a['type'] for a in inc['anomalies']}))}). "
                            f"{len(obs)} observation(s) were recorded.")
    if res["verdict"] == "suspected" and core["candidates"]:
        c = core["candidates"][0]
        out["summary"] = f"Suspected root cause: {c['event']} (evidence strength {c['confidence']}, {c['strength']})."
        out["root_cause"] = f"Suspected (not confirmed): {c['event']}. {c['explanation']}"
        out["confidence_statement"] = (f"Evidence strength {c['confidence']} ({c['strength']}) from signals: "
                                       f"{', '.join(k for k, v in c['signals'].items() if v > 0)}.")
        out["claims"].append({"text": f"{c['service']} shows the earliest/deepest failure evidence", "evidence_ids": c["evidence_ids"][:4]})
        out["next_steps"] = [f"Inspect {c['service']} logs and the cited spans around {c['timestamp']}.",
                             "Check the recent deployments listed in the report for this service."]
    else:
        out["summary"] = "Root cause could not be determined confidently."
        out["root_cause"] = "The root cause could not be determined confidently from the available evidence. " + res["inconclusive_reason"]
        out["confidence_statement"] = "Inconclusive."
        out["next_steps"] = ["Verify trace propagation and log correlation (trace_id/span_id) for the affected services.",
                             "Collect more telemetry for the incident window and re-run the investigation."]
    for t in core["timeline"][:8]:
        out["sequence_of_events"].append({"text": f"{t['ts']} {t['service']}: {t['text']}", "evidence_ids": t["evidence_ids"]})
    for i in core["impacted_services"]:
        out["impacted_services"].append({"service": i["service"], "impact": f"{i['error_spans']} error span(s), {i['slow_spans']} slow span(s)",
                                         "evidence_ids": [a["id"] for a in inc["anomalies"] if a["service"] == i["service"]][:2] or []})
    out["impacted_services"] = [i for i in out["impacted_services"] if i["evidence_ids"]] or out["impacted_services"]
    return out


def explain(llm: LLMClient, context: dict, core: dict, res: dict) -> dict:
    """Returns {source, llm_status, model, explanation, rejected_claims}."""
    allowed = set(context["evidence"].keys())
    for t in context["timeline"]:
        allowed.update(t["evidence_ids"])
    base = {"source": "deterministic_template", "model": None, "rejected_claims": [], "llm_status": ""}
    if not llm.configured:
        base["llm_status"] = "not_configured: deterministic template used (no LLM was called)"
        base["explanation"] = deterministic_explanation(context, core, res)
        return base
    try:
        raw = llm.complete_json(context)
        clean, rejected = validate_llm_output(raw, allowed, res["verdict"])
        clean, rej2 = llm_guard.check_explanation(clean, {**core["evidence_index"], **context["evidence"]})        # claim-level support, not just id existence
        rejected += rej2
        known = {c["service"] for c in context["ranked_candidates"]} | {a["service"] for a in context["incident"]["anomalies"]} \
            | {e["service"] for e in context["evidence"].values()} \
            | {d["caller"] for d in context["service_dependencies"]} | {d["callee"] for d in context["service_dependencies"]}
        for k in ("summary", "what_happened", "root_cause", "confidence_statement"):
            clean[k], bad = llm_guard.sanitize_service_mentions(clean[k], known)
            if bad:
                rejected.append({"item": {k: clean[k][:200]}, "reason": f"mentions service(s) TraceMind never provided: {sorted(set(bad))}"})
        findings = getattr(llm, "last_injection_findings", None) or []      # duck-typed LLM clients may not expose it
        if findings:
            rejected.append({"item": {"findings": findings[:5]},
                             "reason": "telemetry text resembling instructions was removed from the AI context (prompt-injection screen)"})
        if not clean["summary"] and not clean["root_cause"]:
            raise ValueError("LLM returned no usable summary/root_cause")
        return {"source": "llm", "model": llm.model, "llm_status": "ok", "rejected_claims": rejected, "explanation": clean}
    except Exception as e:  # noqa: BLE001
        base["llm_status"] = f"failed: {type(e).__name__}: {e}"[:300] + " - deterministic template used"
        base["explanation"] = deterministic_explanation(context, core, res)
        return base
