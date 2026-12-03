"""Labelled SYNTHETIC series for benchmarking anomaly detectors (stable, spike, persistent shift, seasonal, sparse).
Everything here is simulated and says so; results are measured by actually running the detectors (nothing hard-coded)."""
from __future__ import annotations
import math
import random
from statistics import mean, pstdev

from . import detectors as D
from .evaluation import detection_metrics

N, WARM, PERIOD = 120, 30, 12


def scenario(name: str, seed: int) -> tuple[list[float], list[bool]]:
    r = random.Random(seed)
    base = [100 + r.gauss(0, 5) for _ in range(N)]
    lab = [False] * N
    if name == "stable":
        pass
    elif name == "spike":
        for i in (60, 61, 62):
            base[i] += 60; lab[i] = True
    elif name == "persistent_shift":
        for i in range(70, N):
            base[i] += 18; lab[i] = True
    elif name == "seasonal":      # strong daily-like cycle, plus one real spike
        base = [b + 30 * math.sin(2 * math.pi * i / PERIOD) for i, b in enumerate(base)]
        for i in (90, 91):
            base[i] += 70; lab[i] = True
    elif name == "sparse":        # noisy low-volume signal with a real shift
        base = [max(0.0, 10 + r.gauss(0, 4)) for _ in range(N)]
        for i in range(80, 100):
            base[i] += 25; lab[i] = True
    else:
        raise ValueError(name)
    return base, lab


SCENARIOS = ("stable", "spike", "persistent_shift", "seasonal", "sparse")


def threshold_detector(values, factor=1.5, warm=WARM):
    """Stand-in for the existing rule: alarm when the value exceeds a multiple of the preceding-baseline mean."""
    b = mean(values[:warm])
    return [i for i in range(warm, len(values)) if values[i] > factor * b]


def _flags(idx, n):
    s = set(idx)
    return [i in s for i in range(n)]


def run_detectors(values: list[float]) -> dict[str, list[int]]:
    X = [[v, v * 0.5 + (i % 7)] for i, v in enumerate(values)]
    return {"threshold(1.5x baseline)": threshold_detector(values),
            "ewma": D.ewma_detect(values, warmup=WARM),
            "cusum": D.cusum_detect(values, warmup=WARM),
            "seasonal_decomposition": D.seasonal_detect(values, PERIOD, k=4.0),
            "isolation_forest": D.isolation_forest_detect(X, train=WARM)}


def run_benchmark(seeds: int = 20) -> dict:
    out: dict = {"simulated": True, "seeds_per_scenario": seeds, "series_length": N, "warmup_points": WARM, "scenarios": {}}
    for sc in SCENARIOS:
        agg: dict[str, list[dict]] = {}
        for seed in range(seeds):
            vals, lab = scenario(sc, seed)
            for name, idx in run_detectors(vals).items():
                agg.setdefault(name, []).append(detection_metrics(lab, _flags(idx, N)))
        out["scenarios"][sc] = {}
        for name, ms in agg.items():
            def avg(k):
                v = [m[k] for m in ms if m.get(k) is not None]
                return round(mean(v), 3) if v else None
            out["scenarios"][sc][name] = {"precision": avg("precision"), "recall": avg("recall"),
                                          "false_positive_rate": avg("false_positive_rate"),
                                          "detection_delay_points": avg("detection_delay_points"),
                                          "detected_fraction": avg("detected"), "fp_total": sum(m["fp"] for m in ms)}
    out["note"] = ("Synthetic data with Gaussian noise; results show relative behaviour on these scenarios only. "
                   "Evaluate on your own labelled incidents before changing production detection.")
    return out
