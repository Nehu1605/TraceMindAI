"""Forecasting with uncertainty: Holt-Winters (additive) vs the existing linear trend, evaluated on HELD-OUT windows.

Holt-Winters needs history; when there is too little (<8 points, or <2 seasons for a seasonal model) the function says
`supported: false` instead of producing a forecast. Intervals are residual-based approximations (not exact)."""
from __future__ import annotations
import math
from statistics import mean, pstdev

from .normalize import percentile

Z95 = 1.96


def linear_forecast(y: list[float], horizon: int, window: int | None = None) -> list[float]:
    ys = y[-window:] if window else y
    n = len(ys)
    if n < 2:
        return [ys[-1] if ys else 0.0] * horizon
    xs = list(range(n))
    mx, my = mean(xs), mean(ys)
    den = sum((x - mx) ** 2 for x in xs)
    slope = sum((x - mx) * (v - my) for x, v in zip(xs, ys)) / den if den else 0.0
    return [my + slope * (n - 1 + h - mx) for h in range(1, horizon + 1)]


def _hw_fit(y, m, a, b, g):
    """returns (one-step fitted, level, trend, season[]) - additive trend & seasonality (m<2 -> Holt linear)."""
    seasonal = m >= 2
    if seasonal:
        level = mean(y[:m]); trend = (mean(y[m:2 * m]) - mean(y[:m])) / m
        season = [y[i] - level for i in range(m)]
        start = m
    else:
        level, trend, season, start = y[0], (y[1] - y[0]), [0.0], 1
    fitted = [None] * start
    for t in range(start, len(y)):
        s = season[t % m] if seasonal else 0.0
        f = level + trend + s
        fitted.append(f)
        prev = level
        level = a * (y[t] - s) + (1 - a) * (level + trend)
        trend = b * (level - prev) + (1 - b) * trend
        if seasonal:
            season[t % m] = g * (y[t] - level) + (1 - g) * s
    return fitted, level, trend, season


def holt_winters(y: list[float], horizon: int, season_len: int = 0) -> dict:
    seasonal = season_len >= 2
    need = 2 * season_len if seasonal else 8
    if len(y) < max(need, 8):
        return {"supported": False, "reason": f"need at least {max(need, 8)} points, have {len(y)}", "method": "holt-winters"}
    grid = [0.1, 0.3, 0.5, 0.8]
    best = None
    for a in grid:
        for b in (0.01, 0.1, 0.3):
            for g in (grid if seasonal else [0.0]):
                fitted, lvl, tr, sea = _hw_fit(y, season_len, a, b, g)
                err = [(v - f) for v, f in zip(y, fitted) if f is not None]
                sse = sum(e * e for e in err)
                if best is None or sse < best[0]:
                    best = (sse, a, b, g, lvl, tr, sea, err)
    _, a, b, g, lvl, tr, sea, err = best
    sigma = pstdev(err) if len(err) > 1 else 0.0
    fc, lo, hi = [], [], []
    for h in range(1, horizon + 1):
        f = lvl + h * tr + (sea[(len(y) + h - 1) % season_len] if seasonal else 0.0)
        w = Z95 * sigma * math.sqrt(h)
        fc.append(f); lo.append(f - w); hi.append(f + w)
    return {"supported": True, "method": "holt-winters (additive trend" + (", additive seasonality)" if seasonal else ")"),
            "params": {"alpha": a, "beta": b, "gamma": g, "season_length": season_len or None},
            "forecast": fc, "lower": lo, "upper": hi, "residual_sigma": sigma,
            "interval": "approx. 95% from in-sample residual spread, widening with sqrt(horizon)"}


def backtest(y: list[float], horizon: int, season_len: int = 0, folds: int = 5, min_train: int = 12) -> dict:
    """Rolling-origin evaluation: train on y[:t], forecast the NEXT `horizon` points, compare with what happened."""
    res = {"linear": [], "holt_winters": [], "naive_last": []}
    cuts = [c for c in range(min_train, len(y) - horizon + 1, max(1, (len(y) - horizon - min_train) // max(1, folds)))][:folds]
    for c in cuts:
        train, actual = y[:c], y[c:c + horizon]
        res["linear"].append(mean(abs(a - f) for a, f in zip(actual, linear_forecast(train, horizon, window=min(len(train), 12)))))
        res["naive_last"].append(mean(abs(a - train[-1]) for a in actual))
        hw = holt_winters(train, horizon, season_len)
        if hw["supported"]:
            res["holt_winters"].append(mean(abs(a - f) for a, f in zip(actual, hw["forecast"])))
    out = {"folds": len(cuts), "horizon": horizon, "metric": "mean absolute error on held-out windows (lower is better)"}
    for k, v in res.items():
        out[k] = round(mean(v), 4) if v else None
    cmp = [k for k in ("linear", "holt_winters", "naive_last") if out[k] is not None]
    out["best"] = min(cmp, key=lambda k: out[k]) if cmp else None
    return out


def series_from_store(store, service: str, signal: str, t0: int, t1: int, bucket_s: float) -> list[float | None]:
    """Bucket SERVER spans of `service` into a series. signal: error_rate | p95_ms | rps. Empty buckets -> None."""
    bns = int(bucket_s * 1e9)
    n = max(1, int((t1 - t0) // bns))
    b = [{"n": 0, "e": 0, "d": []} for _ in range(n)]
    for sp in store.spans_in_window(t0, t1, service=service, limit=100000):
        if sp["kind"] != "SERVER":
            continue
        i = min(n - 1, int((sp["start_ns"] - t0) // bns))
        b[i]["n"] += 1; b[i]["d"].append(sp["duration_ms"] or 0.0); b[i]["e"] += 1 if sp["is_error"] else 0
    out: list[float | None] = []
    for x in b:
        if signal == "rps":
            out.append(x["n"] / bucket_s)
        elif x["n"] == 0:
            out.append(None)
        else:
            out.append(x["e"] / x["n"] if signal == "error_rate" else percentile(x["d"], 0.95))
    return out


def forecast_signal(store, now_ns: int, service: str, signal: str = "error_rate", bucket_s: float = 10.0,
                    history_buckets: int = 60, horizon_buckets: int = 6, season_len: int = 0) -> dict:
    if signal not in ("error_rate", "p95_ms", "rps"):
        raise ValueError("signal must be error_rate, p95_ms or rps")
    t1 = now_ns
    t0 = t1 - int(history_buckets * bucket_s * 1e9)
    raw = series_from_store(store, service, signal, t0, t1, bucket_s)
    y = [v for v in raw if v is not None]
    base = {"service": service, "signal": signal, "bucket_s": bucket_s, "history": raw, "points_used": len(y),
            "horizon_buckets": horizon_buckets, "label": "statistical forecast of a trend; not a guarantee"}
    hw = holt_winters(y, horizon_buckets, season_len)
    base["holt_winters"] = hw
    base["linear"] = {"method": "linear trend (existing predictor)", "forecast": linear_forecast(y, horizon_buckets, window=12) if y else []}
    base["evaluation"] = backtest(y, horizon_buckets, season_len) if len(y) >= 12 + horizon_buckets else \
        {"supported": False, "reason": "not enough history for a held-out evaluation"}
    return base
