"""Builds the temporal causality graph for an incident from correlated evidence.
Every node keeps its source id, timestamp (ts_ns + ISO) and origin so the evidence can be inspected."""
from __future__ import annotations

from ..normalize import ns_to_iso, span_is_error


MAX_TRACES_IN_GRAPH = 25


def sid(svc): return f"service:{svc}"
def span_nid(sp): return f"span:{sp['trace_id']}:{sp['span_id']}"
def log_nid(l): return f"log:{l['id']}"


def build_incident_graph(graph, incident: dict, corr: dict, extra_traces: set | None = None) -> dict:
    """Returns {nodes, relationships} counters written (idempotent: MERGE semantics)."""
    iid = incident["id"]
    n_nodes = n_rels = 0

    def node(label, nid, props):
        nonlocal n_nodes
        graph.merge_node(label, nid, props); n_nodes += 1

    def rel(t, a, b, props=None):
        nonlocal n_rels
        graph.merge_rel(t, a, b, props); n_rels += 1

    inc_key = ("Incident", iid)
    node("Incident", iid, {
        "service": incident["service"], "severity": incident["severity"], "status": incident["status"],
        "anomaly_types": ",".join(sorted({a["type"] for a in incident["anomalies"]})),
        "ts_ns": incident["detected_ns"], "ts": ns_to_iso(incident["detected_ns"]),
        "window_start_ns": incident["window_start_ns"], "window_end_ns": incident["window_end_ns"],
        "source": "tracemind.anomaly_detector"})

    def associate(label, nid, method, conf):
        rel("ASSOCIATED_WITH_INCIDENT", (label, nid), inc_key, {"method": method, "confidence": conf})

    # only traces that matter are written (failing / slow); healthy bulk traffic is not graphed
    relevant = set(corr["failing_traces"]) | set(corr.get("slow_traces", []))
    if not relevant:
        relevant = set(corr["trace_ids"][-5:])
    relevant_total = len(relevant)
    first_ts = {}   # earliest failure/slow *end* time per trace - same ordering the RCA evidence uses
    for sp in corr["spans"]:
        if sp["is_error"] or sp.get("self_slow"):
            first_ts[sp["trace_id"]] = min(first_ts.get(sp["trace_id"], sp["end_ns"]), sp["end_ns"])
    relevant = set(sorted(relevant, key=lambda t: first_ts.get(t, 0))[:MAX_TRACES_IN_GRAPH])
    relevant |= set(extra_traces or ())
    all_spans = corr["spans"]
    spans = [sp for sp in all_spans if sp["trace_id"] in relevant]
    corr = {**corr, "logs": [l for l in corr["logs"]
                             if (corr["log_links"].get(l["id"], {}).get("trace_id") in relevant)
                             or l["severity"] in ("WARN", "ERROR", "FATAL")]}
    services = {sp["service"] for sp in spans} | {l["service"] for l in corr["logs"]} \
        | {a["service"] for a in incident["anomalies"]}
    for svc in sorted(services):
        node("Service", sid(svc), {"name": svc, "source": "observed"})
        associate("Service", sid(svc), "observed_in_window", 1.0)

    for e in corr["edges"]:
        if e["caller"] in services and e["callee"] in services:
            for a, b in ((e["caller"], e["callee"]),):
                node("Service", sid(a), {"name": a}); node("Service", sid(b), {"name": b})
                rel("SERVICE_CALLS", ("Service", sid(a)), ("Service", sid(b)),
                    {"calls": e["calls"], "errors": e["errors"], "source": "trace_parent_child"})
                rel("DEPENDS_ON", ("Service", sid(a)), ("Service", sid(b)), {"source": "trace_parent_child"})

    for tid in sorted(relevant):
        failing = tid in set(corr["failing_traces"])
        node("Trace", f"trace:{tid}", {"trace_id": tid, "failing": failing, "source": "otlp"})
        associate("Trace", f"trace:{tid}", "in_window", 1.0)

    span_nodes = set()
    for sp in spans:
        nid = span_nid(sp)
        span_nodes.add((sp["trace_id"], sp["span_id"]))
        node("Span", nid, {
            "span_id": sp["span_id"], "trace_id": sp["trace_id"], "service": sp["service"], "name": sp["name"],
            "kind": sp["kind"], "ts_ns": sp["start_ns"], "ts": ns_to_iso(sp["start_ns"]), "end_ns": sp["end_ns"],
            "duration_ms": round(sp["duration_ms"], 3), "self_ms": round(sp.get("self_ms", 0), 3),
            "status": sp["status_code"], "http_status": sp.get("http_status"),
            "is_error": span_is_error(sp), "source": "otlp", "simulated": sp["simulated"]})
        rel("PRODUCED_SPAN", ("Service", sid(sp["service"])), ("Span", nid), {})
        rel("HAS_SPAN", ("Trace", f"trace:{sp['trace_id']}"), ("Span", nid), {})
        if sp["is_error"] or sp.get("self_slow"):
            associate("Span", nid, "error_or_slow_span", 1.0)
        else:
            associate("Span", nid, "span_of_relevant_trace", 0.7)
    for sp in spans:
        if sp["parent_span_id"] and (sp["trace_id"], sp["parent_span_id"]) in span_nodes:
            rel("CHILD_OF", ("Span", span_nid(sp)), ("Span", f"span:{sp['trace_id']}:{sp['parent_span_id']}"), {})
        if sp["is_error"]:
            eid = f"error:{sp['trace_id']}:{sp['span_id']}"
            node("Error", eid, {"service": sp["service"], "message": sp["status_message"] or f"HTTP {sp.get('http_status')}",
                                "http_status": sp.get("http_status"), "ts_ns": sp["end_ns"], "ts": ns_to_iso(sp["end_ns"]),
                                "origin": not sp.get("has_error_child", False), "source": "otlp"})
            rel("EXPERIENCED_ERROR", ("Span", span_nid(sp)), ("Error", eid), {})
            associate("Error", eid, "span_error", 1.0)

    for l in corr["logs"]:
        nid = log_nid(l)
        lk = corr["log_links"].get(l["id"], {})
        node("LogEvent", nid, {"service": l["service"], "severity": l["severity"], "body": l["body"][:500],
                               "ts_ns": l["ts_ns"], "ts": ns_to_iso(l["ts_ns"]), "trace_id": l.get("trace_id") or None,
                               "span_id": l.get("span_id") or None, "link_method": lk.get("method"),
                               "link_confidence": lk.get("confidence"), "source": "otlp_logs",
                               "simulated": l["simulated"]})
        rel("GENERATED_LOG", ("Service", sid(l["service"])), ("LogEvent", nid), {})
        if lk.get("span_id") and lk.get("trace_id") and (lk["trace_id"], lk["span_id"]) in span_nodes:
            rel("GENERATED_LOG", ("Span", f"span:{lk['trace_id']}:{lk['span_id']}"), ("LogEvent", nid),
                {"method": lk["method"], "confidence": lk["confidence"]})
        associate("LogEvent", nid, lk.get("method", "none"), lk.get("confidence", 0.2))

    for a in incident["anomalies"]:
        node("Anomaly", a["id"], {"service": a["service"], "type": a["type"], "severity": a["severity"],
                                  "ts_ns": a["detected_ns"], "ts": a["detected_at"], "details": a["details"],
                                  "source": "tracemind.anomaly_detector"})
        node("Service", sid(a["service"]), {"name": a["service"]})
        rel("DETECTED_ANOMALY", ("Service", sid(a["service"])), ("Anomaly", a["id"]), {})
        associate("Anomaly", a["id"], "detected", 1.0)

    for d in corr["deployments"]:
        nid = f"deployment:{d['id']}"
        node("Deployment", nid, {"service": d["service"], "version": d.get("version"), "ts_ns": d["ts_ns"],
                                 "ts": ns_to_iso(d["ts_ns"]), "commit_sha": d.get("commit_sha"),
                                 "description": d.get("description"), "source": d.get("source"),
                                 "simulated": d["simulated"]})
        node("Service", sid(d["service"]), {"name": d["service"]})
        rel("DEPLOYED_CHANGE", ("Service", sid(d["service"])), ("Deployment", nid), {})
        associate("Deployment", nid, "deployment_before_incident_window_end", 0.5)
        c = d.get("commit")
        if c:
            cid = f"commit:{c['sha']}"
            node("Commit", cid, {"sha": c["sha"], "author": c.get("author"), "message": (c.get("message") or "")[:300],
                                 "ts_ns": c["ts_ns"], "ts": ns_to_iso(c["ts_ns"]), "repo": c.get("repo"),
                                 "source": c.get("source")})
            rel("INCLUDES_COMMIT", ("Deployment", nid), ("Commit", cid), {})
            associate("Commit", cid, "deployment_commit", 0.5)

    # temporal chain over incident events (ordering only - NOT a causal claim)
    events = []
    for sp in spans:
        if sp["is_error"]:
            events.append((sp["end_ns"], "Error", f"error:{sp['trace_id']}:{sp['span_id']}"))
    for l in corr["logs"]:
        if l["severity"] in ("ERROR", "FATAL"):
            events.append((l["ts_ns"], "LogEvent", log_nid(l)))
    for a in incident["anomalies"]:
        events.append((a["detected_ns"], "Anomaly", a["id"]))
    for d in corr["deployments"]:
        events.append((d["ts_ns"], "Deployment", f"deployment:{d['id']}"))
    events.sort()
    events = events[:300]
    for (t1, l1, i1), (t2, l2, i2) in zip(events, events[1:]):
        rel("OCCURRED_BEFORE", (l1, i1), (l2, i2), {"delta_ms": round((t2 - t1) / 1e6, 3),
                                                     "note": "temporal order only, not causation"})
    return {"nodes_written": n_nodes, "relationships_written": n_rels, "temporal_events": len(events),
            "traces_in_graph": len(relevant), "traces_relevant_total": relevant_total}
