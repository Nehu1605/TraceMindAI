"""Turns ranked candidates into serialisable, evidence-indexed RCA material.
Facts ("observations") and interpretation (candidate explanations) are kept separate; every
statement references evidence ids that exist in the evidence index (and in the graph)."""
from __future__ import annotations
from collections import defaultdict

from .graph.builder import log_nid, span_nid
from .normalize import ns_to_iso, percentile


def _ev(index, eid, etype, service, ts_ns, text, **extra):
    index[eid] = {"id": eid, "type": etype, "service": service, "ts_ns": ts_ns, "ts": ns_to_iso(ts_ns),
                  "text": text, **extra}
    return eid


def span_text(sp) -> str:
    st = f"HTTP {sp['http_status']}" if sp.get("http_status") else sp["status_code"]
    extra = f" - {sp['status_message']}" if sp.get("status_message") else ""
    return (f"{sp['service']} {sp['kind']} span '{sp['name']}' {st}, duration {sp['duration_ms']:.0f} ms "
            f"(self {sp.get('self_ms', 0):.0f} ms){extra}")


def build_core(incident: dict, corr: dict, res: dict, max_candidates: int = 5) -> dict:
    index: dict[str, dict] = {}
    for a in incident["anomalies"]:
        d = a["details"]
        _ev(index, a["id"], "anomaly", a["service"], a["detected_ns"],
            f"{a['type']} ({a['severity']}) on {a['service']}: " + ", ".join(f"{k}={v}" for k, v in d.items()),
            metric=d.get("metric"), details=d)
    for dep in corr["deployments"]:
        _ev(index, f"deployment:{dep['id']}", "deployment", dep["service"], dep["ts_ns"],
            f"Deployment of {dep['service']} version={dep.get('version')} commit={dep.get('commit_sha')} "
            f"({dep.get('description') or 'no description'}) source={dep.get('source')}",
            simulated=dep["simulated"])
        c = dep.get("commit")
        if c:
            _ev(index, f"commit:{c['sha']}", "commit", dep["service"], c["ts_ns"],
                f"Commit {c['sha'][:10]} by {c.get('author')}: {(c.get('message') or '')[:160]}", url=c.get("url"))

    # stored metrics (Prometheus / OTLP) summarised per service+name
    mm = defaultdict(list)
    for m in corr["metrics"]:
        mm[(m["service"], m["name"])].append(m)
    for (svc, name), pts in list(mm.items())[:30]:
        vals = [p["value"] for p in pts]
        _ev(index, f"metric:{svc}:{name}", "metric", svc, pts[-1]["ts_ns"],
            f"{name} on {svc}: last={vals[-1]:.4g} min={min(vals):.4g} max={max(vals):.4g} n={len(vals)} "
            f"(source {pts[-1]['source']})", source=pts[-1]["source"])

    cands = []
    for rank_i, c in enumerate(res["candidates"][:max_candidates], 1):
        svc = c["service"]
        ev_ids: list[str] = []
        spans = []
        seen = set()
        for sp in (sorted(c["origin_spans"], key=lambda x: x["end_ns"]) + sorted(
                [s for s in corr["spans"] if s["service"] == svc and s["is_error"]], key=lambda x: x["end_ns"])):
            k = (sp["trace_id"], sp["span_id"])
            if k in seen:
                continue
            seen.add(k)
            eid = _ev(index, span_nid(sp), "span", svc, sp["end_ns"], span_text(sp), trace_id=sp["trace_id"],
                      span_id=sp["span_id"], parent_span_id=sp["parent_span_id"], simulated=sp["simulated"])
            spans.append({"evidence_id": eid, "trace_id": sp["trace_id"], "span_id": sp["span_id"],
                          "parent_span_id": sp["parent_span_id"], "name": sp["name"],
                          "duration_ms": round(sp["duration_ms"], 2), "self_ms": round(sp.get("self_ms", 0), 2),
                          "http_status": sp.get("http_status"), "status": sp["status_code"]})
            if len(spans) >= 5:
                break
        logs = []
        for l in c["logs"][:5]:
            eid = _ev(index, log_nid(l), "log", svc, l["ts_ns"], f"[{l['severity']}] {l['body'][:300]}",
                      trace_id=l["trace_id"] or None, span_id=l["span_id"] or None,
                      link_method=corr["log_links"][l["id"]]["method"],
                      link_confidence=corr["log_links"][l["id"]]["confidence"], simulated=l["simulated"])
            logs.append({"evidence_id": eid, "ts": ns_to_iso(l["ts_ns"]), "severity": l["severity"],
                         "body": l["body"][:300], "link_method": corr["log_links"][l["id"]]["method"],
                         "link_confidence": corr["log_links"][l["id"]]["confidence"]})
        anomalies = [a["id"] for a in incident["anomalies"] if a["service"] == svc]
        mets = [e["id"] for e in index.values() if e["type"] == "metric" and e["service"] == svc][:5]
        deps = []
        for dep in c["deploy_hits"]:
            deps.append({"evidence_id": f"deployment:{dep['id']}", "version": dep.get("version"),
                         "commit_sha": dep.get("commit_sha"), "ts": ns_to_iso(dep["ts_ns"]),
                         "minutes_before_first_failure": round((c["first_event_ns"] - dep["ts_ns"]) / 6e10, 1),
                         "commit_evidence_id": f"commit:{dep['commit_sha']}" if dep.get("commit") else None,
                         "caveat": "temporal association only; does not prove this change caused the failure"})
        ev_ids = [s["evidence_id"] for s in spans] + [l["evidence_id"] for l in logs] + anomalies + mets \
            + [d["evidence_id"] for d in deps] + [d["commit_evidence_id"] for d in deps if d["commit_evidence_id"]]
        cands.append({
            "rank": rank_i, "service": svc, "cause_type": c["cause_type"], "status": "suspected",
            "event": _event_text(c), "timestamp": c["timestamp"], "timestamp_ns": c["first_event_ns"],
            "confidence": c["confidence"], "strength": c["strength"], "score_before_quality": c["score"],
            "signals": c["signals"], "signal_contributions": c["signal_contributions"],
            "supporting_spans": spans, "supporting_logs": logs, "anomaly_ids": anomalies, "metric_ids": mets,
            "deployments": deps, "late_deployments": [
                {"evidence_id": f"deployment:{d['id']}", "ts": ns_to_iso(d["ts_ns"]),
                 "note": "deployed AFTER the first failure evidence; not considered a cause"} for d in c["deploy_late"]],
            "explanation": _explain(c, res), "evidence_ids": ev_ids})

    # confirmed observations (facts only)
    obs = []
    for svc in res["services_with_failure_evidence"]:
        errs = [s for s in corr["spans"] if s["service"] == svc and s["is_error"]]
        if errs:
            first = min(errs, key=lambda x: x["end_ns"])
            eid = _ev(index, span_nid(first), "span", svc, first["end_ns"], span_text(first),
                      trace_id=first["trace_id"], span_id=first["span_id"], parent_span_id=first["parent_span_id"],
                      simulated=first["simulated"])
            obs.append({"kind": "observation", "service": svc, "ts": ns_to_iso(first["end_ns"]),
                        "text": f"{svc}: {len(errs)} error span(s) in window; earliest: {span_text(first)}",
                        "evidence_ids": [eid]})
        slow = [s for s in corr["spans"] if s["service"] == svc and s.get("self_slow")]
        if slow and any(a["type"] == "latency_spike" for a in incident["anomalies"]):
            w = max(slow, key=lambda x: x["self_ms"])
            eid = _ev(index, span_nid(w), "span", svc, w["end_ns"], span_text(w), trace_id=w["trace_id"],
                      span_id=w["span_id"], parent_span_id=w["parent_span_id"], simulated=w["simulated"])
            obs.append({"kind": "observation", "service": svc, "ts": ns_to_iso(w["end_ns"]),
                        "text": f"{svc}: {len(slow)} span(s) with slow self time; worst: {span_text(w)}",
                        "evidence_ids": [eid]})
    for a in incident["anomalies"]:
        obs.append({"kind": "observation", "service": a["service"], "ts": a["detected_at"],
                    "text": index[a["id"]]["text"], "evidence_ids": [a["id"]]})

    # timeline
    tl = [{"ts_ns": a["detected_ns"], "ts": a["detected_at"], "service": a["service"], "kind": "anomaly",
           "text": f"Anomaly detected: {a['type']} ({a['severity']})", "evidence_ids": [a["id"]]}
          for a in incident["anomalies"]]
    for svc in res["services_with_failure_evidence"]:
        errs = sorted([s for s in corr["spans"] if s["service"] == svc and s["is_error"]], key=lambda x: x["end_ns"])
        if errs:
            f = errs[0]
            tl.append({"ts_ns": f["end_ns"], "ts": ns_to_iso(f["end_ns"]), "service": svc, "kind": "first_error",
                       "text": f"First error span at {svc}: {span_text(f)}",
                       "evidence_ids": [span_nid(f)]})
        elogs = [l for l in corr["logs"] if l["service"] == svc and l["severity"] in ("ERROR", "FATAL")][:2]
        for l in elogs:
            _ev(index, log_nid(l), "log", svc, l["ts_ns"], f"[{l['severity']}] {l['body'][:300]}",
                trace_id=l["trace_id"] or None, span_id=l["span_id"] or None,
                link_method=corr["log_links"][l["id"]]["method"], link_confidence=corr["log_links"][l["id"]]["confidence"],
                simulated=l["simulated"])
            tl.append({"ts_ns": l["ts_ns"], "ts": ns_to_iso(l["ts_ns"]), "service": svc, "kind": "error_log",
                       "text": f"Error log at {svc}: {l['body'][:160]}", "evidence_ids": [log_nid(l)]})
    for d in corr["deployments"]:
        tl.append({"ts_ns": d["ts_ns"], "ts": ns_to_iso(d["ts_ns"]), "service": d["service"], "kind": "deployment",
                   "text": f"Deployment of {d['service']} {d.get('version') or ''}".strip(),
                   "evidence_ids": [f"deployment:{d['id']}"]})
    tl.sort(key=lambda x: x["ts_ns"])

    # deployments context: implicated or not
    top_services = {c["service"] for c in cands[:3]} if res["verdict"] == "suspected" else set()
    implicated_ids = {d["evidence_id"] for d in cands[0]["deployments"]} if (res["verdict"] == "suspected" and cands) else set()
    deps_ctx = []
    for d in corr["deployments"]:
        eid = f"deployment:{d['id']}"
        if eid in implicated_ids:
            note = "Temporally associated with a suspected cause (deployed before its first failure). Association, not proof."
        elif d["service"] not in res["services_with_failure_evidence"]:
            note = "Service shows no failure evidence in this incident; deployment not implicated."
        else:
            note = "Deployed after the first failure evidence, or outside the lookback; not considered a cause."
        deps_ctx.append({"evidence_id": eid, "service": d["service"], "version": d.get("version"),
                         "commit_sha": d.get("commit_sha"), "ts": ns_to_iso(d["ts_ns"]), "source": d.get("source"),
                         "simulated": d["simulated"], "implicated": eid in implicated_ids, "note": note})

    top_svc = cands[0]["service"] if cands and res["verdict"] == "suspected" else None
    impacted = []
    for svc in res["affected_services"]:
        if svc == top_svc:
            continue
        errs = len([s for s in corr["spans"] if s["service"] == svc and s["is_error"]])
        slow = len([s for s in corr["spans"] if s["service"] == svc and s.get("self_slow")])
        impacted.append({"service": svc, "error_spans": errs, "slow_spans": slow,
                         "relationship": "propagated/affected (see dependency edges)" if top_svc else "affected"})
    return {"candidates": cands, "observations": obs, "timeline": tl[:60], "evidence_index": index,
            "related_deployments": deps_ctx, "impacted_services": impacted, "root_cause_service": top_svc}


def _event_text(c) -> str:
    sp = c["top_span"]
    base = {"database_error": "database error (query/lock failure)", "database_connection_failure": "database connection failure", "timeout": "timeout",
            "resource_exhaustion": "resource exhaustion", "unhandled_exception": "unhandled exception / server error",
            "latency_regression": "latency regression (slow self time)", "application_error": "application error (5xx)"
            }[c["cause_type"]]
    return f"{base} at {c['service']}" + (f" ({sp['name']})" if sp else "")


def _explain(c, res) -> str:
    s = c["signals"]
    parts = []
    if s["origin"] > 0:
        parts.append(f"{c['service']} is the deepest failing/slow span in {c['origin_trace_count'] or len(c['origin_spans'])} "
                     f"trace(s) - none of its downstream calls failed, so the failure did not propagate from below")
    if s["temporal"] >= 0.99 and len(res["services_with_failure_evidence"]) > 1:
        parts.append("its failure evidence appeared first among affected services (measured by failure end time, since "
                     "callers start before callees)")
    if s["log"] >= 1.0:
        parts.append("error log(s) are linked by exact trace_id+span_id to the failing span")
    elif s["log"] > 0:
        parts.append("error logs exist but their link to the failing span is weaker (trace/time heuristic) or indirect")
    if s["anomaly"] > 0:
        parts.append("the anomaly detector flagged this service")
    if s["topology"] >= 0.5:
        parts.append("most other affected services depend on it (direct or transitive calls)")
    if s["deploy"] > 0:
        parts.append("a deployment of this service preceded the first failure (association only)")
    if not parts:
        parts.append("only weak signals support this service")
    return "Suspected because " + "; ".join(parts) + ". This is an evidence-ranked hypothesis, not a confirmed cause."
