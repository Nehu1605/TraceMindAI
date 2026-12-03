"""Early-warning prediction: linear trend extrapolation of error rate, p95 latency and (when stored) CPU/memory metrics.
This is a transparent trend heuristic, NOT a trained model: every warning states its basis, horizon and confidence."""
from __future__ import annotations
from collections import defaultdict

from .normalize import percentile

# threshold None = relative rule (sustained growth), since there is no universal absolute memory limit
MONITORED = {"process.cpu.utilization": (0.85, "CPU utilisation", "{:.0%}"), "prom:cpu_seconds_rate": (0.85, "CPU (Prometheus)", "{:.0%}"),
             "process.memory.mb": (None, "memory (MB)", "{:.0f}"), "prom:memory_resident_bytes": (None, "resident memory (bytes)", "{:.3g}")}


def _fit(xs: list[float], ys: list[float]) -> tuple[float, float]:
    n = len(xs); mx, my = sum(xs) / n, sum(ys) / n
    den = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (y - my) for x, y in zip(xs, ys)) / den if den else 0.0
    return slope, my - slope * mx


def forecast(store, s, now_ns: int) -> list[dict]:
    B = 10
    bs = max(5.0, s.detect_window_s / 3)
    bns = int(bs * 1e9)
    start = now_ns - B * bns
    buckets: dict[str, list[dict]] = defaultdict(lambda: [{"n": 0, "e": 0, "d": []} for _ in range(B)])
    for sp in store.spans_in_window(start, now_ns, limit=60000):
        if sp["kind"] != "SERVER":
            continue
        i = min(B - 1, (sp["start_ns"] - start) // bns)
        b = buckets[sp["service"]][i]
        b["n"] += 1; b["d"].append(sp["duration_ms"]); b["e"] += 1 if sp["is_error"] else 0
    out: list[dict] = []
    horizon_b = s.predict_horizon_s / bs
    for svc, bl in sorted(buckets.items()):
        use = [(i, b) for i, b in enumerate(bl) if b["n"] >= 2]
        if len(use) < 6:
            continue
        conf = "medium" if len(use) >= 8 else "low"
        xs = [float(i) for i, _ in use]
        er = [b["e"] / b["n"] for _, b in use]
        slope, icpt = _fit(xs, er)
        cur, first = sum(er[-2:]) / 2, sum(er[:3]) / 3
        pred = icpt + slope * (B - 1 + horizon_b)
        thr = s.detect_error_rate
        if slope > 0 and sum(er[-3:]) / 3 - first >= 0.05 and cur < thr <= max(pred, 0) / 0.9:
            eta = max(0.0, (thr - cur) / slope * bs) if slope else None
            out.append({"service": svc, "signal": "error_rate", "current": round(cur, 4), "projected": round(min(pred, 1.0), 4),
                        "threshold": thr, "eta_s": round(eta) if eta is not None else None, "horizon_s": s.predict_horizon_s,
                        "confidence": conf, "method": f"linear trend over {len(use)} x {bs:.0f}s buckets",
                        "message": f"{svc}: 5xx rate is rising ({first:.0%} → {cur:.0%}); at this trend it reaches the {thr:.0%} alert threshold"
                                   + (f" in about {round(eta)} s." if eta is not None else ".")})
        p95 = [percentile(b["d"], 0.95) for _, b in use]
        base = sorted(p95[:3])[1]
        thr_l = max(s.detect_latency_factor * base, base + s.detect_latency_floor_ms)
        slope_l, icpt_l = _fit(xs, p95)
        cur_l = sum(p95[-2:]) / 2
        pred_l = icpt_l + slope_l * (B - 1 + horizon_b)
        if slope_l > 0 and cur_l < thr_l and pred_l >= 0.9 * thr_l and cur_l > base * 1.3:
            eta = max(0.0, (thr_l - cur_l) / slope_l * bs)
            out.append({"service": svc, "signal": "latency_p95_ms", "current": round(cur_l, 1), "projected": round(pred_l, 1),
                        "threshold": round(thr_l, 1), "eta_s": round(eta), "horizon_s": s.predict_horizon_s, "confidence": conf,
                        "method": f"linear trend over {len(use)} x {bs:.0f}s buckets",
                        "message": f"{svc}: p95 latency is climbing ({base:.0f} ms → {cur_l:.0f} ms); the latency alert threshold "
                                   f"({thr_l:.0f} ms) would be reached in about {round(eta)} s."})
    # stored metrics (OTLP / Prometheus): CPU & memory trends
    series: dict[tuple, list] = defaultdict(list)
    for m in store.metrics_in_window(now_ns - int(300e9), now_ns):
        if m["name"] in MONITORED:
            series[(m["service"], m["name"])].append((m["ts_ns"] / 1e9, m["value"]))
    for (svc, name), pts in sorted(series.items()):
        if len(pts) < 6:
            continue
        thr, label, fmt = MONITORED[name]
        t0 = pts[0][0]
        xs = [p[0] - t0 for p in pts]; ys = [p[1] for p in pts]
        slope, icpt = _fit(xs, ys)
        cur = sum(ys[-3:]) / 3
        pred = icpt + slope * (xs[-1] + s.predict_horizon_s)
        if thr is None:
            if slope > 0 and cur >= ys[0] * 1.25 and pred >= cur * 1.3 and all(b >= a * 0.98 for a, b in zip(ys, ys[1:])):
                out.append({"service": svc, "signal": name, "current": round(cur, 3), "projected": round(pred, 3), "threshold": None,
                            "eta_s": None, "horizon_s": s.predict_horizon_s, "confidence": "medium" if len(pts) >= 10 else "low",
                            "method": f"monotonic growth over {len(pts)} stored samples",
                            "message": f"{svc}: {label} has grown steadily ({fmt.format(ys[0])} → {fmt.format(cur)}) without dropping - "
                                       f"possible leak; trend projects {fmt.format(pred)} within {s.predict_horizon_s:.0f} s."})
            continue
        if slope > 0 and cur < thr <= pred / 0.9 and cur > ys[0] * 1.15:
            eta = max(0.0, (thr - cur) / slope)
            out.append({"service": svc, "signal": name, "current": round(cur, 4), "projected": round(pred, 4), "threshold": thr,
                        "eta_s": round(eta), "horizon_s": s.predict_horizon_s, "confidence": "medium" if len(pts) >= 10 else "low",
                        "method": f"linear trend over {len(pts)} stored samples",
                        "message": f"{svc}: {label} is trending up ({fmt.format(ys[0])} → {fmt.format(cur)}); threshold {fmt.format(thr)} "
                                   f"in about {round(eta)} s."})
    return out
