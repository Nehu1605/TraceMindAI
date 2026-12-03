"""Graph-based investigation helpers: failure propagation, blast radius, critical dependencies, graph search,
healthy-vs-incident snapshot comparison, independent-origin detection and a time-sliced edge timeline.

Direction matters and is kept explicit:
  * REQUEST direction  : caller -> callee   (who calls whom; what the trace edges record)
  * IMPACT direction   : callee -> caller   (a failing callee is observed to hurt its callers)
Everything derived here is ASSOCIATION along observed dependency edges, never proof of causality; each result says so.
"""
from __future__ import annotations
from collections import defaultdict, deque

from .graph.builder import MAX_TRACES_IN_GRAPH

BASIS = ("association along observed call edges (request direction caller->callee, impact callee->caller); "
         "co-failure along an edge is consistent with propagation but does not prove it")


def adjacency(edges: list[dict]) -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """(callees_of, callers_of)"""
    callees: dict[str, set[str]] = defaultdict(set)
    callers: dict[str, set[str]] = defaultdict(set)
    for e in edges:
        if e["caller"] != e["callee"]:
            callees[e["caller"]].add(e["callee"]); callers[e["callee"]].add(e["caller"])
    return callees, callers


def _bfs(start: str, nxt: dict[str, set[str]]) -> dict[str, int]:
    seen, q = {start: 0}, deque([start])
    while q:
        cur = q.popleft()
        for n in sorted(nxt.get(cur, ())):
            if n not in seen:
                seen[n] = seen[cur] + 1; q.append(n)
    seen.pop(start)
    return seen


def blast_radius(edges: list[dict], service: str) -> dict:
    callees, callers = adjacency(edges)
    up = _bfs(service, callers)          # everyone who (transitively) depends on `service`
    down = _bfs(service, callees)        # everything `service` depends on
    return {"service": service, "impacted_callers": [{"service": s, "hops": h} for s, h in sorted(up.items(), key=lambda x: (x[1], x[0]))],
            "depends_on": [{"service": s, "hops": h} for s, h in sorted(down.items(), key=lambda x: (x[1], x[0]))],
            "radius": len(up), "basis": BASIS}


def critical_dependencies(edges: list[dict], top: int = 10) -> list[dict]:
    """Services ranked by how many services would sit upstream of their failure (transitive callers)."""
    _, callers = adjacency(edges)
    nodes = {e["caller"] for e in edges} | {e["callee"] for e in edges}
    rows = []
    for n in nodes:
        up = _bfs(n, callers)
        direct = len(callers.get(n, ()))
        rows.append({"service": n, "transitive_callers": len(up), "direct_callers": direct,
                     "single_point_of_failure_risk": "high" if len(up) >= max(2, len(nodes) - 1) else "medium" if len(up) >= 2 else "low"})
    rows.sort(key=lambda r: (-r["transitive_callers"], -r["direct_callers"], r["service"]))
    return rows[:top]


def _path(callees: dict[str, set[str]], src: str, dst: str) -> list[str] | None:
    """Shortest request-direction path src -> ... -> dst."""
    prev, q, seen = {}, deque([src]), {src}
    while q:
        cur = q.popleft()
        if cur == dst:
            out = [dst]
            while out[-1] != src:
                out.append(prev[out[-1]])
            return out[::-1]
        for n in sorted(callees.get(cur, ())):
            if n not in seen:
                seen.add(n); prev[n] = cur; q.append(n)
    return None


def propagation(edges: list[dict], origin: str, failing: set[str], evidence_by_service: dict[str, list[str]] | None = None) -> dict:
    """Highlight how a failure at `origin` is observed to travel to its callers."""
    callees, callers = adjacency(edges)
    up = _bfs(origin, callers)
    ev = evidence_by_service or {}
    err = {(e["caller"], e["callee"]): (e.get("calls", 0), e.get("errors", 0)) for e in edges}
    paths, hl_edges = [], set()
    for svc, hops in sorted(up.items(), key=lambda x: (x[1], x[0])):
        p = _path(callees, svc, origin)
        if not p:
            continue
        for a, b in zip(p, p[1:]):
            hl_edges.add((a, b))
        paths.append({"affected_caller": svc, "request_path": p, "impact_path": p[::-1], "hops": hops,
                      "caller_shows_failure": svc in failing, "evidence_ids": ev.get(svc, [])[:4],
                      "status": "observed_failing" if svc in failing else "dependent_but_no_failure_observed"})
    return {"origin": origin, "origin_evidence_ids": ev.get(origin, [])[:6], "paths": paths,
            "highlighted_edges": [{"caller": a, "callee": b, "calls": err.get((a, b), (0, 0))[0],
                                   "errors": err.get((a, b), (0, 0))[1]} for a, b in sorted(hl_edges)],
            "propagated_to": sorted(p["affected_caller"] for p in paths if p["caller_shows_failure"]),
            "at_risk_not_failing": sorted(p["affected_caller"] for p in paths if not p["caller_shows_failure"]),
            "basis": BASIS}


def independent_origins(edges: list[dict], origin_services: dict[str, float]) -> dict:
    """origin_services: service -> origin signal (0..1). Several services that each contain failing origins may be
    independent faults; if one depends on the other it may be a single fault seen from two places."""
    cands = sorted(s for s, v in origin_services.items() if v > 0)
    callees, _ = adjacency(edges)
    pairs = []
    for i, a in enumerate(cands):
        for b in cands[i + 1:]:
            rel = "dependent" if (_path(callees, a, b) or _path(callees, b, a)) else "independent"
            pairs.append({"a": a, "b": b, "relation": rel})
    multi = len(cands) > 1 and any(p["relation"] == "independent" for p in pairs)
    return {"origin_services": cands, "pairs": pairs, "multiple_independent_origins": multi,
            "note": ("More than one service contains failing origins with no dependency path between them: treat as possibly "
                     "independent faults.") if multi else "No evidence of multiple independent origins."}


def compare_snapshots(healthy: list[dict], incident: list[dict]) -> dict:
    def idx(es):
        return {(e["caller"], e["callee"]): e for e in es}
    h, i = idx(healthy), idx(incident)
    changed = []
    for k in sorted(set(h) & set(i)):
        hr = h[k].get("errors", 0) / max(1, h[k].get("calls", 0))
        ir = i[k].get("errors", 0) / max(1, i[k].get("calls", 0))
        if abs(ir - hr) >= 0.05:
            changed.append({"caller": k[0], "callee": k[1], "healthy_error_rate": round(hr, 3), "incident_error_rate": round(ir, 3),
                            "delta": round(ir - hr, 3)})
    return {"new_edges": [{"caller": a, "callee": b} for a, b in sorted(set(i) - set(h))],
            "missing_edges": [{"caller": a, "callee": b} for a, b in sorted(set(h) - set(i))],
            "error_rate_changed": sorted(changed, key=lambda c: -abs(c["delta"])),
            "healthy_edge_count": len(h), "incident_edge_count": len(i),
            "note": "A missing edge can mean a dependency stopped being called (e.g. upstream failure) or lost trace context."}


def search(report: dict, query: str, limit: int = 25) -> list[dict]:
    q = (query or "").strip().lower()
    if not q:
        return []
    out = []
    services = {e["caller"] for e in report.get("correlation", {}).get("edges", [])} | \
               {e["callee"] for e in report.get("correlation", {}).get("edges", [])}
    for s in sorted(services):
        if q in s.lower():
            out.append({"kind": "service", "id": s, "label": s})
    for eid, e in (report.get("evidence_index") or {}).items():
        if q in eid.lower() or q in str(e.get("text", "")).lower() or q in str(e.get("service", "")).lower():
            out.append({"kind": e.get("type", "evidence"), "id": eid, "service": e.get("service"), "label": str(e.get("text", ""))[:140]})
        if len(out) >= limit:
            break
    return out[:limit]


def edge_timeline(spans: list[dict], t0: int, t1: int, buckets: int = 12) -> list[dict]:
    """Cross-service edges per time bucket (for the history slider). `spans` are correlator span dicts."""
    buckets = max(1, min(60, buckets))
    width = max(1, (t1 - t0) // buckets)
    by_id = {(s["trace_id"], s["span_id"]): s for s in spans}
    b: list[dict] = [defaultdict(lambda: [0, 0]) for _ in range(buckets)]
    fail: list[set] = [set() for _ in range(buckets)]
    for s in spans:
        i = min(buckets - 1, max(0, (s["start_ns"] - t0) // width))
        if s.get("is_error"):
            fail[i].add(s["service"])
        p = by_id.get((s["trace_id"], s.get("parent_span_id")))
        if p and p["service"] != s["service"]:
            cell = b[i][(p["service"], s["service"])]
            cell[0] += 1; cell[1] += 1 if s.get("is_error") else 0
    return [{"index": i, "start_ns": t0 + i * width, "end_ns": t0 + (i + 1) * width,
             "edges": [{"caller": k[0], "callee": k[1], "calls": v[0], "errors": v[1]} for k, v in sorted(b[i].items())],
             "failing_services": sorted(fail[i])} for i in range(buckets)]


def sampling_disclosure(report: dict) -> dict:
    total = report.get("correlation", {}).get("traces", 0)
    used = min(total, MAX_TRACES_IN_GRAPH)
    return {"graph_trace_limit": MAX_TRACES_IN_GRAPH, "traces_in_incident_window": total, "traces_in_graph_at_least": used,
            "sampled": total > MAX_TRACES_IN_GRAPH,
            "note": (f"The graph is built from up to {MAX_TRACES_IN_GRAPH} traces per incident (earliest failure-relevant first); "
                     f"{total} trace(s) were correlated, so some paths or edges may be missing.") if total > MAX_TRACES_IN_GRAPH
                    else "All correlated traces are represented in the graph."}


def analyze(report: dict, healthy_edges: list[dict] | None = None, spans: list[dict] | None = None,
            window: tuple[int, int] | None = None, query: str = "", buckets: int = 12) -> dict:
    """Assemble the investigation view for one incident from its stored RCA report (+ optional raw spans)."""
    edges = report.get("correlation", {}).get("edges", [])
    cands = report.get("candidates", [])
    ev_by_svc = {c["service"]: c.get("evidence_ids", []) for c in cands}
    failing = {c["service"] for c in cands if c.get("signals", {}).get("origin", 0) > 0 or c.get("signals", {}).get("log", 0) > 0}
    failing |= {i["service"] for i in report.get("impacted_services", []) if i.get("error_spans") or i.get("slow_spans")}
    origin = report.get("root_cause_service")
    out = {"basis": BASIS, "sampling": sampling_disclosure(report), "root_cause_service": origin,
           "critical_dependencies": critical_dependencies(edges),
           "independent_origins": independent_origins(edges, {c["service"]: c["signals"].get("origin", 0) for c in cands}),
           "search": search(report, query) if query else []}
    if origin:
        out["propagation"] = propagation(edges, origin, failing - {origin}, ev_by_svc)
        out["blast_radius"] = blast_radius(edges, origin)
    else:
        out["propagation"] = None
        out["blast_radius"] = None
        out["inconclusive_note"] = "RCA verdict is inconclusive: no origin is highlighted. Failing services are listed without an implied cause."
        out["failing_services"] = sorted(failing)
    if healthy_edges is not None:
        out["snapshot_comparison"] = compare_snapshots(healthy_edges, edges)
    if spans and window:
        out["timeline"] = edge_timeline(spans, window[0], window[1], buckets)
    return out
