"""Correlates logs, metrics, traces and deployments around an incident.

Rules (never invent relationships):
  * log <-> span links are exact only when trace_id AND span_id match a stored span (confidence 1.0)
  * trace_id only: linked to the trace, and to a same-service span in it if one exists (0.8)
  * no trace_id: only a weak, explicitly labelled heuristic (same service, within 2s of an error/slow
    span of that service) with confidence 0.4. Otherwise left unlinked (confidence 0.2, service-level).
Every link carries its `method` and `confidence`, and gaps in telemetry are reported."""
from __future__ import annotations
from collections import defaultdict

from .config import Settings
from .normalize import now_ns, ns_to_iso, severity_at_least, span_is_error

HEURISTIC_NS = 2_000_000_000


def correlate(store, incident: dict, s: Settings) -> dict:
    if incident.get("analysis_source"):
        from .store import Store
        snapshot = store.get_analysis_input(incident["id"])
        if snapshot is None:
            raise ValueError("isolated analysis input is missing")
        local = Store()
        try:
            local.insert_spans(snapshot["spans"])
            local.insert_logs(snapshot["logs"])
            local.insert_metrics(snapshot["metrics"])
            for d in snapshot["deployments"]:
                local.upsert_deployment(d)
            return correlate(local, {k: v for k, v in incident.items() if k != "analysis_source"}, s)
        finally:
            local.close()
    t0, t1 = incident["window_start_ns"], incident["window_end_ns"]
    spans = store.spans_in_window(t0, t1)
    trace_ids = sorted({sp["trace_id"] for sp in spans})
    # pull complete traces (spans that started slightly outside the window are still part of the story)
    if trace_ids:
        have = {(x["trace_id"], x["span_id"]) for x in spans}
        for sp in store.spans_by_trace_ids(trace_ids):
            if (sp["trace_id"], sp["span_id"]) not in have:
                spans.append(sp)
    spans.sort(key=lambda x: x["start_ns"])
    by_key = {(x["trace_id"], x["span_id"]): x for x in spans}
    by_trace: dict[str, list[dict]] = defaultdict(list)
    for sp in spans:
        by_trace[sp["trace_id"]].append(sp)

    # ---- span tree: children, errors, self-time ----
    children: dict[tuple, list[dict]] = defaultdict(list)
    orphans = 0
    for sp in spans:
        if sp["parent_span_id"]:
            parent = by_key.get((sp["trace_id"], sp["parent_span_id"]))
            if parent:
                children[(sp["trace_id"], sp["parent_span_id"])].append(sp)
            else:
                orphans += 1
    for sp in spans:
        kids = children.get((sp["trace_id"], sp["span_id"]), [])
        sp["self_ms"] = max(0.0, sp["duration_ms"] - _covered_ms(kids))
        sp["child_ids"] = [k["span_id"] for k in kids]
        sp["has_error_child"] = any(k["is_error"] or _desc_error(k, children) for k in kids)

    # ---- slow spans (threshold from latency anomaly of that service, else configured floor) ----
    thresholds = {a["service"]: a["details"].get("threshold_ms", s.slow_span_floor_ms)
                  for a in incident.get("anomalies", []) if a["type"] == "latency_spike"}
    for sp in spans:
        thr = thresholds.get(sp["service"], s.slow_span_floor_ms)
        sp["slow_threshold_ms"] = thr
        sp["is_slow"] = sp["duration_ms"] >= thr
        sp["self_slow"] = sp["self_ms"] >= thr
    slow_traces = sorted({sp["trace_id"] for sp in spans if sp["self_slow"]})

    # ---- logs ----
    logs_all = store.logs_in_window(t0, t1)
    logs_trace = store.logs_by_trace_ids(trace_ids) if trace_ids else []
    seen, logs = set(), []
    for l in logs_all + logs_trace:
        if l["id"] not in seen:
            seen.add(l["id"]); logs.append(l)
    logs.sort(key=lambda x: x["ts_ns"])
    err_like = [sp for sp in spans if sp["is_error"]]
    links = []
    for l in logs:
        link = {"log_id": l["id"], "method": "none", "confidence": 0.2, "span_id": None, "trace_id": None}
        sp = by_key.get((l["trace_id"], l["span_id"])) if l["trace_id"] and l["span_id"] else None
        if sp:
            link.update(method="trace_id+span_id", confidence=1.0, span_id=sp["span_id"], trace_id=sp["trace_id"])
        elif l["trace_id"] and l["trace_id"] in by_trace:
            same = [x for x in by_trace[l["trace_id"]] if x["service"] == l["service"]]
            if same:
                nearest = min(same, key=lambda x: abs(x["start_ns"] - l["ts_ns"]))
                link.update(method="trace_id+service", confidence=0.8, span_id=nearest["span_id"],
                            trace_id=l["trace_id"])
            else:
                link.update(method="trace_id", confidence=0.6, trace_id=l["trace_id"])
        elif not l["trace_id"] and severity_at_least(l["severity"], "WARN"):
            near = [x for x in err_like if x["service"] == l["service"]
                    and x["start_ns"] - HEURISTIC_NS <= l["ts_ns"] <= x["end_ns"] + HEURISTIC_NS]
            if near:
                nearest = min(near, key=lambda x: abs(x["end_ns"] - l["ts_ns"]))
                link.update(method="time_service_heuristic", confidence=0.4,
                            span_id=nearest["span_id"], trace_id=nearest["trace_id"])
        links.append(link)
    link_by_log = {x["log_id"]: x for x in links}
    # keep: WARN+ logs and every log tied to a span of a failing trace
    failing_traces = {sp["trace_id"] for sp in err_like}
    keep = []
    for l in logs:
        lk = link_by_log[l["id"]]
        if severity_at_least(l["severity"], "WARN") or (lk["trace_id"] in failing_traces):
            keep.append(l)
    keep = keep[-600:]

    # ---- metrics ----
    metrics = store.metrics_in_window(t0, t1)

    # ---- dependencies ----
    edges = store.dependency_edges(t0 - int(s.detect_baseline_s * 1e9), t1)

    # ---- deployments / commits ----
    deployments = store.deployments_in_window(t0 - int(s.deploy_lookback_s * 1e9), t1)
    for d in deployments:
        d["commit"] = store.get_commit(d["commit_sha"]) if d.get("commit_sha") else None
    commits = store.commits_in_window(t0 - int(s.deploy_lookback_s * 1e9), t1)

    # ---- gaps ----
    gaps = []
    if not spans:
        gaps.append({"type": "no_traces", "detail": "No spans found in the incident window."})
    if orphans:
        gaps.append({"type": "orphan_spans", "detail": f"{orphans} span(s) reference a parent span that is missing; "
                                                       "parts of the call chain are not observable."})
    no_trace_logs = sum(1 for l in keep if not l["trace_id"])
    if keep and no_trace_logs:
        gaps.append({"type": "logs_without_trace_id", "detail": f"{no_trace_logs} of {len(keep)} relevant log(s) "
                     "carry no trace_id; they are linked only by weak time/service heuristics or left unlinked."})
    if not logs:
        gaps.append({"type": "no_logs", "detail": "No logs were found for the incident window."})
    if not metrics:
        gaps.append({"type": "no_stored_metrics", "detail": "No OTLP/Prometheus metrics stored for the window; "
                     "only trace-derived request metrics are available."})
    leaf_client_errors: dict[str, int] = defaultdict(int)
    for sp in spans:
        if (sp["kind"] == "CLIENT" and sp["is_error"] and not sp["child_ids"]
                and not any(k in sp["attrs"] for k in ("db.system", "db.statement", "db.name", "db.operation"))):
            leaf_client_errors[sp["service"]] += 1
    for svc, n in sorted(leaf_client_errors.items()):
        gaps.append({"type": "unobserved_callee", "service": svc,
                     "detail": f"{n} failing outbound call(s) from {svc} have no matching server span: the callee exported no "
                               "telemetry for them (not instrumented, or trace context was lost). The failure may lie in that "
                               "unobserved dependency rather than in the caller."})
    services_in_spans = {sp["service"] for sp in spans}
    services_in_logs = {l["service"] for l in keep}
    for svc in sorted(services_in_spans - services_in_logs - set()):
        gaps.append({"type": "service_without_logs", "service": svc,
                     "detail": f"No relevant logs from {svc} in the window."})

    quality = 1.0
    if spans:
        quality -= 0.15 * min(1.0, orphans / max(1, len(spans)) * 5)
    if keep:
        quality -= 0.15 * (no_trace_logs / len(keep))
    else:
        quality -= 0.15
    if not metrics:
        quality -= 0.05
    quality = max(0.3, round(quality, 3))

    return {"window": {"start_ns": t0, "end_ns": t1, "start": ns_to_iso(t0), "end": ns_to_iso(t1)},
            "spans": spans, "logs": keep, "log_links": link_by_log, "metrics": metrics,
            "edges": edges, "deployments": deployments, "commits": commits,
            "trace_ids": trace_ids, "failing_traces": sorted(failing_traces), "slow_traces": slow_traces,
            "gaps": gaps, "quality": quality, "generated_ns": now_ns()}


def _covered_ms(kids: list[dict]) -> float:
    """Union of child intervals (children may overlap)."""
    iv = sorted((k["start_ns"], k["end_ns"]) for k in kids)
    total, cur_s, cur_e = 0, None, None
    for s_, e_ in iv:
        if cur_e is None or s_ > cur_e:
            if cur_e is not None:
                total += cur_e - cur_s
            cur_s, cur_e = s_, e_
        else:
            cur_e = max(cur_e, e_)
    if cur_e is not None:
        total += cur_e - cur_s
    return total / 1e6


def _desc_error(span: dict, children: dict, depth: int = 0) -> bool:
    if depth > 50:
        return False
    for k in children.get((span["trace_id"], span["span_id"]), []):
        if k["is_error"] or _desc_error(k, children, depth + 1):
            return True
    return False
