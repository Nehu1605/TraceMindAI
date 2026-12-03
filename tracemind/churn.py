"""Customer Impact & Risk Analysis (formerly "churn risk"). Built from real service experience in traces.

Naming is deliberate: until real churn LABELS exist this is an EXPERIENCE-RISK indicator, not a churn probability, and the
output says so (`risk_kind`, `churn_probability: null`). For each customer it reports request failure ratio, latency and
exposure to detected incidents with sample traces as supporting evidence. If labelled customer history becomes available,
`tracemind.impact_model.compare_models` evaluates trained models on a time-ordered held-out split.

Honest scope: this is a transparent, experience-based heuristic computed from telemetry (failed/slow requests per customer,
streaks, recency). It is NOT a trained ML model and it knows nothing about billing, engagement or competitors. Customers are
identified by a span attribute (default app.customer_id / enduser.id / user.id ...). Each at-risk customer is traced to the
service where their failed requests originated, so retention actions can be tied to engineering fixes."""
from __future__ import annotations
from collections import Counter, defaultdict

from .normalize import ns_to_iso, percentile


def _customer(sp: dict, keys: list[str]) -> str | None:
    for k in keys:
        v = sp["attrs"].get(k)
        if v not in (None, ""):
            return str(v)
    return None


def _origin_services(spans: list[dict]) -> dict[str, str]:
    """trace_id -> service of the deepest failing span."""
    by_trace: dict[str, list[dict]] = defaultdict(list)
    for sp in spans:
        by_trace[sp["trace_id"]].append(sp)
    out = {}
    for tid, sps in by_trace.items():
        ids = {s["span_id"]: s for s in sps}
        err_parent = {s["parent_span_id"] for s in sps if s["is_error"] and s["parent_span_id"] in ids}
        origins = [s for s in sps if s["is_error"] and s["span_id"] not in err_parent and s["kind"] in ("SERVER", "CLIENT", "INTERNAL")]
        server_origins = [s for s in origins if s["kind"] == "SERVER"] or origins
        if server_origins:
            out[tid] = min(server_origins, key=lambda s: s["end_ns"])["service"]
    return out


def level(risk: float) -> str:
    return "high" if risk >= 0.6 else "medium" if risk >= 0.3 else "low"


def analyze(store, s, now_ns: int, window_s: float | None = None) -> dict:
    window_s = window_s or s.churn_window_s
    keys = [k.strip() for k in s.customer_attrs.split(",") if k.strip()]
    spans = store.spans_with_attrs(now_ns - int(window_s * 1e9), now_ns, keys)
    base = {"module": "Customer Impact & Risk Analysis", "risk_kind": "experience_risk (not churn probability)",
            "churn_probability": None,
            "churn_probability_note": "Not computed: no churn labels exist. Risk reflects failed/slow requests and incident exposure only.",
            "window_s": window_s, "attribute_keys": keys, "generated_at": ns_to_iso(now_ns),
            "method": "experience-based heuristic (not a trained model)",
            "disclaimer": ("Estimates churn RISK from service experience only (failed/slow requests, streaks, recency). It has no "
                           "billing, engagement or competitor data. Use it to prioritise outreach and engineering fixes, not as a forecast.")}
    by_c: dict[str, list[dict]] = defaultdict(list)
    for sp in spans:
        c = _customer(sp, keys)
        if c:
            by_c[c].append(sp)
    if not by_c:
        return {**base, "status": "no_customer_data", "customers": [], "summary": {},
                "hint": f"No SERVER spans carry a customer attribute ({', '.join(keys)}). Set one in your app, e.g. "
                        "span.set_attribute('app.customer_id', user_id)."}
    all_d = [sp["duration_ms"] for v in by_c.values() for sp in v]
    slow_thr = max(s.slow_span_floor_ms, 3 * percentile(all_d, 0.5))
    failing_traces = list({sp["trace_id"] for v in by_c.values() for sp in v if sp["is_error"]})[:3000]
    origin = _origin_services(store.spans_by_trace_ids(failing_traces)) if failing_traces else {}
    inc_windows = [(i["id"], i["window_start_ns"], i["window_end_ns"]) for i in store.list_incidents(limit=200)]
    rows = []
    for cid, reqs in by_c.items():
        reqs.sort(key=lambda x: x["start_ns"])
        n = len(reqs)
        if n < s.churn_min_requests:
            continue
        fails = [r for r in reqs if r["is_error"]]
        slow = [r for r in reqs if not r["is_error"] and r["duration_ms"] >= slow_thr]
        streak = 0
        for r in reversed(reqs):
            if r["is_error"]:
                streak += 1
            else:
                break
        f, sl = len(fails) / n, len(slow) / n
        risk = round(0.45 * min(1, f * 2) + 0.20 * min(1, sl * 2) + 0.25 * min(1, streak / 3) + 0.10 * (1 if reqs[-1]["is_error"] else 0), 3)
        reasons = []
        if fails: reasons.append(f"{len(fails)} of {n} requests failed ({f:.0%})")
        if streak >= 2: reasons.append(f"the last {streak} requests in a row failed")
        if slow: reasons.append(f"{len(slow)} request(s) slower than {slow_thr:.0f} ms")
        causes = Counter(origin[r["trace_id"]] for r in fails if r["trace_id"] in origin)
        exposure = sorted({iid for r in fails for iid, a, b in inc_windows if a <= r["start_ns"] <= b})
        rows.append({"request_failure_ratio": round(f, 3), "p95_ms": round(percentile([r["duration_ms"] for r in reqs], 0.95), 1),
                     "incident_exposure": exposure, "customer_id": cid, "requests": n, "failures": len(fails), "slow": len(slow), "fail_rate": round(f, 3),
                     "failure_streak": streak, "last_request": ns_to_iso(reqs[-1]["start_ns"]), "last_request_failed": reqs[-1]["is_error"],
                     "risk": risk, "level": level(risk), "reasons": reasons or ["no friction observed"],
                     "top_cause_service": causes.most_common(1)[0][0] if causes else None,
                     "sample_failing_traces": [r["trace_id"] for r in fails[-3:]]})
    rows.sort(key=lambda r: (-r["risk"], -r["failures"], r["customer_id"]))
    lv = Counter(r["level"] for r in rows)
    cause_ct: Counter = Counter()
    for r in rows:
        if r["level"] != "low" and r["top_cause_service"]:
            cause_ct[r["top_cause_service"]] += 1
    return {**base, "status": "ok", "slow_threshold_ms": round(slow_thr), "customers": rows[:200],
            "summary": {"customers_analysed": len(rows), "high": lv["high"], "medium": lv["medium"], "low": lv["low"],
                        "total_requests": sum(r["requests"] for r in rows), "total_failures": sum(r["failures"] for r in rows),
                        "at_risk_by_root_cause_service": dict(cause_ct.most_common())}}
