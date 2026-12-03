"""'What is happening right now': a live snapshot of the telemetry arriving, with a plain-language narrative.
All numbers come from stored telemetry; the narrative is generated deterministically from them."""
from __future__ import annotations

from . import predict
from .normalize import now_ns, ns_to_iso, percentile


def _fmt_age(sec: float) -> str:
    return f"{sec:.0f} s ago" if sec < 90 else f"{sec / 60:.0f} min ago"


def snapshot(pipe, now: int | None = None) -> dict:
    s, store = pipe.s, pipe.store
    now = now or now_ns()
    dataset = pipe.dataset
    w = int(s.live_window_s * 1e9)
    t0 = (dataset or {}).get("start_ns") or now - w
    duration = max(1, (now - t0) / 1e9) if dataset else s.live_window_s
    cur = store.entry_span_stats(t0, now + 1)
    base = store.entry_span_stats(now - w - int(300e9), t0)
    n_spans, n_logs, n_metrics = (store.count_since("spans", "start_ns", t0), store.count_since("logs", "ts_ns", t0),
                                  store.count_since("metrics", "ts_ns", t0))
    sources = store.service_sources()
    affected = {a["service"] for i in store.list_incidents() for a in i["anomalies"]} if dataset else set()
    rows = []
    for svc in sorted(set(store.services()) if dataset else set(cur) | set(base)):
        c = cur.get(svc, {"count": 0, "errors": 0, "durations": []}); b = base.get(svc, {"count": 0, "errors": 0, "durations": []})
        err = c["errors"] / c["count"] if c["count"] else None
        b_err = b["errors"] / b["count"] if b["count"] else None
        p95 = percentile(c["durations"], 0.95) if c["count"] else None
        b_p95 = percentile(b["durations"], 0.95) if b["count"] else None
        state = "healthy"
        if c["count"] == 0:
            state = "quiet"
        elif err is not None and err >= s.detect_error_rate and (dataset or err >= (b_err or 0) + s.detect_error_delta):
            state = "failing"
        elif p95 is not None and b_p95 and p95 >= max(s.detect_latency_factor * b_p95, b_p95 + s.detect_latency_floor_ms):
            state = "degraded"
        if svc in affected and state != "failing":
            state = "degraded"
        rows.append({"service": svc, "origin": ("upload" if dataset and dataset["source"] == "file_upload" else "simulated" if dataset else sources.get(svc, {}).get("origin", "live")), "requests": c["count"],
                     "rps": round(c["count"] / duration, 2), "error_rate": err, "p95_ms": p95, "baseline_error_rate": b_err,
                     "baseline_p95_ms": b_p95, "state": state})
    ops = [o for o in store.operation_stats(t0, now) if o["count"]]
    for o in ops:
        o["p95_ms"] = round(percentile(o.pop("durations"), 0.95), 1); o["error_rate"] = round(o["errors"] / o["count"], 3)
    ops.sort(key=lambda o: (-o["errors"], -o["p95_ms"]))
    logs = store.recent_logs(t0, min_sev=("TRACE", "DEBUG", "INFO", "WARN", "ERROR", "FATAL"), limit=20) if dataset else store.recent_logs(now - int(120e9), limit=20)
    new_services = [k for k, v in sources.items() if now - v["first_seen_ns"] < 120e9 and v["spans"] < 5000]
    deploys = [d for d in store.list_deployments(20) if dataset or now - d["ts_ns"] < 900e9]
    incidents = [i for i in store.list_incidents() if i["status"] in ("detected", "investigating", "rca_complete", "rca_failed")]
    preds = predict.forecast(store, s, now)

    # ---- narrative ----
    n: list[str] = []
    live = [r["service"] for r in rows if r["origin"] == "live"]
    sim = [r["service"] for r in rows if r["origin"] != "live"]
    last_seen = max([v["last_seen_ns"] for v in sources.values()] or [0])
    if dataset:
        n.append(f"Selected dataset: {dataset['filename']}. {n_spans} spans, {n_logs} logs and {n_metrics} metric points from {len(rows)} service(s). Historical snapshot, not live traffic.")
    elif n_spans == 0 and n_logs == 0:
        n.append("No telemetry has arrived in the last %d s." % s.live_window_s +
                 (f" The most recent span was {_fmt_age((now - last_seen) / 1e9)}." if last_seen else
                  " Nothing has ever been received - connect an application (see the Connect page)."))
    else:
        origin = (f" Live applications: {', '.join(live)}." if live else "") + (f" Simulated demo services: {', '.join(sim)}." if sim else "")
        n.append(f"In the last {s.live_window_s:.0f} s TraceMind received {n_spans} spans ({n_spans / duration:.1f}/s), "
                 f"{n_logs} logs ({n_logs / duration:.1f}/s) and {n_metrics} metric points from {len(rows)} service(s)." + origin)
    healthy = [r for r in rows if r["state"] == "healthy" and r["requests"]]
    for r in rows:
        if dataset and r["state"] in ("failing", "degraded"):
            n.append(f"{r['service']} is {r['state'].upper()} in this dataset: {r['requests']} recorded requests; "
                     + (f"error rate {r['error_rate']:.0%}, p95 {r['p95_ms']:.0f} ms." if r['requests'] else "no request spans; inspect the available evidence."))
        elif r["state"] == "failing":
            n.append(f"{r['service']} is FAILING: {r['requests']} requests, {r['error_rate']:.0%} returned 5xx "
                     f"(normally {(r['baseline_error_rate'] or 0):.0%}), p95 {r['p95_ms']:.0f} ms.")
        elif r["state"] == "degraded":
            n.append(f"{r['service']} is SLOW: p95 {r['p95_ms']:.0f} ms vs {r['baseline_p95_ms']:.0f} ms normally ({r['requests']} requests).")
        elif r["state"] == "quiet" and r["baseline_error_rate"] is not None:
            n.append(f"{r['service']} has gone quiet: no requests in the last {s.live_window_s:.0f} s although it was active before.")
    if healthy:
        n.append("Healthy: " + "; ".join(f"{r['service']} ({r['rps']} req/s, p95 {r['p95_ms']:.0f} ms)" for r in healthy[:6]) + ".")
    bad_ops = [o for o in ops if o["errors"]][:2]
    for o in bad_ops:
        n.append(f"Most failures: {o['operation']} in {o['service']} ({o['errors']} of {o['count']} requests failed).")
    if logs:
        l = logs[0]
        n.append(f"Latest {l['severity']} log ({_fmt_age((now - l['ts_ns']) / 1e9)}) from {l['service']}: \"{l['body'][:140]}\"")
    for d in deploys[:2]:
        n.append(f"Deployment of {d['service']} {d.get('version') or ''} was recorded {_fmt_age((now - d['ts_ns']) / 1e9)}"
                 f"{' (simulated)' if d['simulated'] else ''}.")
    for nsv in ([] if dataset else new_services[:3]):
        n.append(f"New service discovered: {nsv} started sending telemetry within the last 2 minutes.")
    for inc in incidents[:2]:
        rep = store.get_report(inc["id"]) or {}
        sus = rep.get("root_cause_service")
        n.append(f"Active incident {inc['id']} ({inc['severity']}, {inc['status'].replace('_', ' ')})"
                 + (f" - suspected root cause: {sus}." if sus else " - root cause inconclusive." if rep.get("verdict") == "inconclusive" else "."))
    if not incidents and n_spans:
        n.append("No active incidents.")
    for p in preds[:3]:
        n.append("Early warning: " + p["message"])
    return {"time": ns_to_iso(now), "window_s": round(duration, 2), "dataset": dataset,
            "rates": {"spans_per_s": round(n_spans / duration, 2), "logs_per_s": round(n_logs / duration, 2),
                      "metrics_per_s": round(n_metrics / duration, 2)},
            "services": rows, "operations": ops[:10], "recent_logs": [{"ts": ns_to_iso(l["ts_ns"]), "service": l["service"], "severity": l["severity"],
                                                                         "body": l["body"][:300], "trace_id": l["trace_id"] or None} for l in logs],
            "deployments": deploys, "incidents": [{"id": i["id"], "severity": i["severity"], "status": i["status"], "service": i["service"]} for i in incidents[:5]],
            "predictions": preds, "narrative": n, "last_data_age_s": round((now - last_seen) / 1e9, 1) if last_seen else None}
