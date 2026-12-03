"""Anomaly-detection building blocks (pure Python, no numpy needed): EWMA, CUSUM, classical seasonal decomposition,
Isolation Forest, baseline protection and recovery rules.

All detectors are used two ways: (1) as additional/alternative detectors evaluated on labelled scenarios by
`tracemind.evaluation` (precision, recall, false positives, detection delay), and (2) `protected_baseline_window`
is wired into the production AnomalyDetector so an ACTIVE incident can never become the 'healthy' baseline.
Honest scope: these are standard, small implementations; they are benchmarked against the existing threshold
detector rather than assumed to be better.
"""
from __future__ import annotations
import math
import random
from statistics import mean, pstdev, median

ACTIVE_STATUSES = ("detected", "investigating", "rca_complete", "rca_failed")


# ------------------------------------------------------------------ baseline protection / warm-up / recovery
def protected_baseline_window(now_ns: int, window_ns: int, baseline_ns: int, incidents: list[dict]) -> tuple[int, int, bool]:
    """Return (start, end, shifted). The baseline normally is [now-w-b, now-w]. If an active incident's anomalous period
    began before now-w, the baseline is moved to end where the incident began, so incident data never counts as healthy."""
    end = now_ns - window_ns
    shifted = False
    for inc in incidents:
        if inc.get("analysis_source") or inc.get("status") not in ACTIVE_STATUSES or not inc.get("anomalies"):
            continue
        start = min(a.get("window_start_ns", inc.get("detected_ns", end)) for a in inc["anomalies"])
        if start < end:
            end, shifted = start, True
    return end - baseline_ns, end, shifted


def has_enough_samples(n: int, minimum: int) -> bool:
    """Warm-up / minimum-sample rule: below this a baseline must not be used for relative comparisons."""
    return n >= minimum


def recovered(window_ok_flags: list[bool], required_consecutive: int = 3) -> bool:
    """Recovery rule: the LAST `required_consecutive` evaluation windows must all be healthy."""
    return len(window_ok_flags) >= required_consecutive and all(window_ok_flags[-required_consecutive:])


# ------------------------------------------------------------------ EWMA (adaptive level shifts / spikes)
def ewma_detect(values: list[float], alpha: float = 0.3, k: float = 3.0, warmup: int = 10, min_sigma: float = 1e-9,
                freeze_on_anomaly: bool = True) -> list[int]:
    """Indices flagged. The EW mean/variance are NOT updated by flagged points (baseline protection), so a persistent
    fault keeps being flagged instead of being absorbed into the baseline."""
    if len(values) <= warmup:
        return []
    m, var = mean(values[:warmup]), pstdev(values[:warmup]) ** 2
    flagged = []
    for i in range(warmup, len(values)):
        x = values[i]
        sigma = max(math.sqrt(var), min_sigma)
        if abs(x - m) > k * sigma:
            flagged.append(i)
            if freeze_on_anomaly:
                continue
        d = x - m
        m += alpha * d
        var = (1 - alpha) * (var + alpha * d * d)
    return flagged


# ------------------------------------------------------------------ CUSUM (small persistent shifts)
def cusum_detect(values: list[float], k: float = 0.5, h: float = 5.0, warmup: int = 10) -> list[int]:
    """Two-sided tabular CUSUM on warm-up-standardised data. Returns indices where either sum crosses h; sums reset
    after an alarm so a persistent shift is re-flagged every window it persists."""
    if len(values) <= warmup:
        return []
    mu, sd = mean(values[:warmup]), pstdev(values[:warmup]) or 1e-9
    hi = lo = 0.0
    out = []
    for i in range(warmup, len(values)):
        z = (values[i] - mu) / sd
        hi, lo = max(0.0, hi + z - k), max(0.0, lo - z - k)
        if hi > h or lo > h:
            out.append(i)
            hi = lo = h / 2
    return out


# ------------------------------------------------------------------ seasonal decomposition (STL-like, classical)
def decompose(values: list[float], period: int) -> dict:
    """Classical additive decomposition (centered moving-average trend + mean seasonal profile + residual). This is a
    simple stand-in for STL: it does not do LOESS or robust fitting."""
    n = len(values)
    if period < 2 or n < 2 * period:
        raise ValueError("need at least two full seasonal periods")
    half = period // 2
    trend: list[float | None] = [None] * n
    for i in range(half, n - half):
        w = values[i - half:i + half + 1] if period % 2 else values[i - half:i + half]
        trend[i] = mean(w)
    detr = [(v - t) if t is not None else None for v, t in zip(values, trend)]
    prof = []
    for p in range(period):
        xs = [detr[i] for i in range(p, n, period) if detr[i] is not None]
        prof.append(mean(xs) if xs else 0.0)
    c = mean(prof)
    prof = [x - c for x in prof]
    seasonal = [prof[i % period] for i in range(n)]
    resid = [(values[i] - trend[i] - seasonal[i]) if trend[i] is not None else None for i in range(n)]
    return {"trend": trend, "seasonal": seasonal, "residual": resid}


def seasonal_detect(values: list[float], period: int, k: float = 4.0) -> list[int]:
    d = decompose(values, period)
    res = [r for r in d["residual"] if r is not None]
    med = median(res)
    mad = median(abs(r - med) for r in res) or 1e-9
    sigma = 1.4826 * mad
    return [i for i, r in enumerate(d["residual"]) if r is not None and abs(r - med) > k * sigma]


# ------------------------------------------------------------------ Isolation Forest (multivariate)
def _c(n: int) -> float:
    return 0.0 if n <= 1 else 2 * (math.log(n - 1) + 0.5772156649) - 2 * (n - 1) / n


class IsolationForest:
    """Liu et al. Isolation Forest, pure Python. X is a list of feature vectors (standardise before calling)."""

    def __init__(self, n_trees: int = 100, sample_size: int = 128, seed: int = 7):
        self.n_trees, self.sample_size, self.rng = n_trees, sample_size, random.Random(seed)
        self.trees: list = []
        self.psi = 0

    def _build(self, rows, depth, limit):
        if depth >= limit or len(rows) <= 1:
            return ("leaf", len(rows))
        d = len(rows[0])
        for _ in range(d * 2):
            f = self.rng.randrange(d)
            lo, hi = min(r[f] for r in rows), max(r[f] for r in rows)
            if hi > lo:
                s = self.rng.uniform(lo, hi)
                return ("node", f, s, self._build([r for r in rows if r[f] < s], depth + 1, limit),
                        self._build([r for r in rows if r[f] >= s], depth + 1, limit))
        return ("leaf", len(rows))

    def fit(self, X: list[list[float]]):
        self.psi = min(self.sample_size, len(X))
        limit = math.ceil(math.log2(max(2, self.psi)))
        self.trees = [self._build(self.rng.sample(X, self.psi), 0, limit) for _ in range(self.n_trees)]
        return self

    def _path(self, x, node, depth=0):
        if node[0] == "leaf":
            return depth + _c(node[1])
        return self._path(x, node[3] if x[node[1]] < node[2] else node[4], depth + 1)

    def score(self, x: list[float]) -> float:
        """0..1, higher = more anomalous (>~0.6 is unusual, ~0.5 is normal)."""
        e = mean(self._path(x, t) for t in self.trees)
        return 2 ** (-e / (_c(self.psi) or 1.0))


def standardise(X: list[list[float]], ref: list[list[float]] | None = None) -> list[list[float]]:
    ref = ref or X
    d = len(X[0])
    mu = [mean(r[j] for r in ref) for j in range(d)]
    sd = [pstdev([r[j] for r in ref]) or 1.0 for j in range(d)]
    return [[(r[j] - mu[j]) / sd[j] for j in range(d)] for r in X]


def isolation_forest_detect(X: list[list[float]], train: int, threshold: float = 0.62, seed: int = 7) -> list[int]:
    """Fit on the first `train` rows (warm-up, assumed healthy), flag later rows scoring above threshold."""
    if len(X) <= train or train < 10:
        return []
    Z = standardise(X, X[:train])
    f = IsolationForest(seed=seed).fit(Z[:train])
    return [i for i in range(train, len(Z)) if f.score(Z[i]) > threshold]
