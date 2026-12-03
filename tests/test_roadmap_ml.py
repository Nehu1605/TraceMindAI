"""Incident memory, detectors, forecasting, impact model, evaluation (roadmap phase 2)."""
import math
import random

from tests.rm_helpers import incident_pipe
from tracemind import detectors as D, evaluation as E, forecast as F, impact_model as IM
from tracemind.bench_scenarios import SCENARIOS, run_benchmark, scenario
from tracemind.incident_memory import HashingEmbedder, cosine


def test_memory_requires_verified_resolution_and_retrieves_recurring():
    p, inc, rep = incident_pipe()
    try:
        p.memory.remember(inc, rep, "  ")
        assert False, "must require a resolution"
    except ValueError:
        pass
    p.memory.remember(inc, rep, "Restarted postgres and raised max_connections", "db connection exhaustion", "alice")
    inc2 = dict(inc, id="INC-NEW")                     # the same failure pattern recurring
    out = p.memory.similar(inc2, rep)
    assert out["matches"] and out["matches"][0]["incident_id"] == inc["id"]
    m = out["matches"][0]
    assert m["status"].startswith("similar") and "not a probability" in out["label"]
    assert m["prior_resolution"].startswith("Restarted") and m["components"]["suspected_origin_match"]


def test_unrelated_incident_not_presented_as_match():
    p, inc, rep = incident_pipe()
    p.memory.remember(inc, rep, "fixed pool")
    other_inc = {"id": "INC-X", "service": "search", "affected_services": ["search"], "anomalies": [{"type": "latency_spike"}]}
    other_rep = {"candidates": [], "verdict": "inconclusive", "correlation": {"edges": []}}
    assert p.memory.similar(other_inc, other_rep)["matches"] == []


def test_embedding_method_mismatch_never_compared():
    p, inc, rep = incident_pipe()
    p.memory.remember(inc, rep, "fixed")
    p.store.run("UPDATE incident_memory SET method='embed:other'")
    out = p.memory.similar(dict(inc, id="INC-2"), rep)
    assert out["matches"] == [] and out["skipped_other_embedding_method"] == 1


def test_hashing_embedder_similarity_ordering():
    e = HashingEmbedder()
    a, b, c = e.embed("database connection refused pool exhausted"), e.embed("database pool exhausted connection refused errors"), e.embed("cpu throttling slow checkout latency")
    assert cosine(a, b) > cosine(a, c)


def test_baseline_protection_and_recovery_rule():
    inc = {"status": "investigating", "anomalies": [{"window_start_ns": 1000}]}
    s, e, shifted = D.protected_baseline_window(5000, 100, 400, [inc])
    assert shifted and e == 1000 and s == 600
    s, e, shifted = D.protected_baseline_window(5000, 100, 400, [dict(inc, status="resolved")])
    assert not shifted and e == 4900
    assert D.recovered([False, True, True, True], 3) and not D.recovered([True, True, False], 3)
    assert not D.has_enough_samples(3, 5)


def test_detectors_find_known_anomalies_and_stay_quiet_when_stable():
    vals, lab = scenario("persistent_shift", 1)
    assert D.cusum_detect(vals, warmup=30), "CUSUM must catch a persistent shift"
    spike, _ = scenario("spike", 1)
    assert set(D.ewma_detect(spike, warmup=30)) & {60, 61, 62}
    seas, _ = scenario("seasonal", 1)
    assert set(D.seasonal_detect(seas, 12)) & {90, 91}
    # false-alarm budget on pure noise: across 6 seeds x 100 points at most one false flag (MAD-based sigma is tight)
    total = 0
    for seed in range(3, 9):
        r = random.Random(seed)
        total += len(D.seasonal_detect([50 + r.gauss(0, 1) for _ in range(100)], 10))
    assert total <= 1


def test_ewma_does_not_absorb_persistent_fault():
    vals = [10.0] * 30 + [40.0] * 40
    assert len(D.ewma_detect(vals, warmup=20)) == 40          # frozen baseline keeps flagging the whole fault


def test_isolation_forest_flags_multivariate_outlier():
    r = random.Random(5)
    X = [[r.gauss(0, 1), r.gauss(0, 1)] for _ in range(80)] + [[8.0, -8.0]]
    assert 80 in D.isolation_forest_detect(X, train=60)


def test_holt_winters_unsupported_then_supported_with_interval():
    assert F.holt_winters([1, 2, 3], 3)["supported"] is False
    y = [10 + 2 * i + 5 * math.sin(2 * math.pi * i / 6) for i in range(48)]
    hw = F.holt_winters(y, 6, season_len=6)
    assert hw["supported"] and len(hw["forecast"]) == 6 and all(lo < f < hi for lo, f, hi in zip(hw["lower"], hw["forecast"], hw["upper"]))
    bt = F.backtest(y, 6, 6)
    assert bt["folds"] >= 3 and bt["holt_winters"] is not None and bt["holt_winters"] <= bt["linear"]


def test_forecast_signal_from_store():
    p, inc, rep = incident_pipe()
    from tests.rm_helpers import T0, S
    out = F.forecast_signal(p.store, T0 + 70 * S, "gateway", "rps", 5.0, 14, 3)
    assert out["points_used"] >= 8 and "holt_winters" in out and out["linear"]["forecast"]


def test_impact_model_time_split_and_leakage_guard():
    r = random.Random(2)
    rows = []
    for i in range(200):
        fail = r.random()
        rows.append({"observed_at": i, "fail_ratio": fail, "p95": r.gauss(300, 50) + fail * 200, "churned": int(fail + r.gauss(0, .15) > .6)})
    out = IM.compare_models(rows, ["fail_ratio", "p95"])
    assert out["n_train"] == 140 and out["n_test"] == 60 and "logistic_regression" in out["results"]
    assert "time-ordered" in out["split"] and out["limitations"]
    try:
        IM.compare_models(rows, ["fail_ratio", "churned_flag"])
        assert False
    except ValueError as e:
        assert "leakage" in str(e)
    assert IM.pseudonymize("alice", "s") != "alice" and IM.pseudonymize("alice", "s") == IM.pseudonymize("alice", "s")


def test_evaluation_metrics_separate_wrong_from_inconclusive():
    res = [{"truth": "db", "ranking": ["db", "x"], "verdict": "suspected", "rca_latency_ms": 10},
           {"truth": "db", "ranking": ["x", "db"], "verdict": "suspected", "rca_latency_ms": 30},
           {"truth": "db", "ranking": [], "verdict": "inconclusive"},
           {"truth": None, "ranking": [], "verdict": "inconclusive", "false_positive": False}]
    m = E.rca_metrics(res)
    assert m["counts"] == {"correct_top1": 1, "incorrect": 1, "inconclusive": 1}
    assert m["top1_accuracy_all"] == round(1 / 3, 3) and m["top1_accuracy_when_answered"] == 0.5 and m["top3_accuracy"] == round(2 / 3, 3)
    assert m["false_positive_rate"] == 0.0 and m["rca_latency_ms"]["n"] == 2
    d = E.detection_metrics([False, False, True, True], [False, True, True, False])
    assert (d["tp"], d["fp"], d["fn"]) == (1, 1, 1) and d["detection_delay_points"] == 0
    assert E.llm_claim_accuracy([{"status": "supported"}, {"status": "unsupported"}])["unsupported_rate"] == 0.5


def test_benchmark_runs_and_is_deterministic():
    a, b = run_benchmark(3), run_benchmark(3)
    assert a == b and set(a["scenarios"]) == set(SCENARIOS) and a["simulated"]
