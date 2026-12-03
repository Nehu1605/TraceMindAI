"""RCA + detection benchmark on CONTROLLED SIMULATED scenarios with known ground truth. Every number is measured by running the
real pipeline; nothing is hard-coded. Writes docs/benchmark_results.json (shown on the dashboard Evaluation page).

  python scripts/run_benchmark.py [--seeds 5]

What it measures: Top-1/Top-3 RCA accuracy, abstention (inconclusive) rate, incorrect-diagnosis rate, detection delay (MTTD),
RCA latency, false-positive rate on no-fault runs, plus ablations (fixed weights vs no topology / no log signal / equal weights)
on the SAME scenarios, and detector comparison on labelled series. LIMITS (also written into the output): the scenarios are
synthetic and share one 4-service topology; weights were NOT tuned here, so there is no train/test split to leak - if you tune
weights, tune on one scenario set and report on a different one."""
import argparse, json, os, platform, sys, time
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tests.rm_helpers import S, T0, make_settings  # noqa: E402
from tests.synth import load  # noqa: E402
from tracemind import evaluation, rca  # noqa: E402
from tracemind.bench_scenarios import run_benchmark  # noqa: E402
from tracemind.graph import MemoryGraphStore  # noqa: E402
from tracemind.pipeline import Pipeline  # noqa: E402

TRUTH = {"db_down": "database-service", "payment_500": "payment-service", "latency": "payment-service", None: None}
ap = argparse.ArgumentParser(); ap.add_argument("--seeds", type=int, default=5); args = ap.parse_args()


def run_one(fault, seed, rps, drop_ids, with_logs):
    p = Pipeline(make_settings(), graph=MemoryGraphStore())
    load(p.store, T0, 60, rps, seed=seed, drop_trace_ids_in_logs=drop_ids, with_logs=with_logs)
    if fault is None:
        load(p.store, T0 + 60 * S, 30, rps, seed=seed + 100, drop_trace_ids_in_logs=drop_ids, with_logs=with_logs)
        for t in range(62, 92, 3):
            p.detect_and_investigate(T0 + t * S)
        n = len(p.store.list_incidents())
        return {"truth": None, "ranking": [], "verdict": "no_incident" if not n else "false_alarm", "false_positive": bool(n), "scenario": "no_fault"}
    load(p.store, T0 + 60 * S, 25, rps, fault=fault, seed=seed + 100, drop_trace_ids_in_logs=drop_ids, with_logs=with_logs)
    delay = None
    for t in range(1, 26):
        p.detect_and_investigate(T0 + (60 + t) * S)
        if p.store.list_incidents():
            delay = t; break
    if delay is None:
        return {"truth": TRUTH[fault], "ranking": [], "verdict": "inconclusive", "detection_delay_s": None, "scenario": fault, "missed_detection": True}
    iid = p.store.list_incidents()[0]["id"]
    t0 = time.perf_counter(); rep = p.investigate(iid); lat = (time.perf_counter() - t0) * 1000
    return {"truth": TRUTH[fault], "ranking": [c["service"] for c in rep["candidates"]], "verdict": rep["verdict"], "detection_delay_s": float(delay),
            "rca_latency_ms": lat, "scenario": fault}


def suite():
    out = []
    for fault in ("db_down", "payment_500", "latency", None):
        for seed in range(1, args.seeds + 1):
            for rps in (4, 8):
                for drop_ids in (False, True):
                    r = run_one(fault, seed, rps, drop_ids, True)
                    r["config"] = {"seed": seed, "rps": rps, "logs_without_trace_ids": drop_ids}
                    out.append(r)
    return out


results = {}
base = dict(rca.WEIGHTS)
CONFIGS = {"fixed_weights (default)": dict(base),
           "no_topology_signal (graph ablation)": {**base, "topology": 0.0},
           "no_log_signal": {**base, "log": 0.0},
           "equal_weights": {k: round(1 / len(base), 4) for k in base}}
per_scenario = {}
for name, w in CONFIGS.items():
    rca.WEIGHTS.clear(); rca.WEIGHTS.update(w)
    print("running config:", name, flush=True)
    res = suite(); results[name] = evaluation.rca_metrics(res)
    if name.startswith("fixed"):
        for sc in ("db_down", "payment_500", "latency", "no_fault"):
            per_scenario[sc] = evaluation.rca_metrics([r for r in res if r["scenario"] == sc])
        missed = sum(1 for r in res if r.get("missed_detection"))
rca.WEIGHTS.clear(); rca.WEIGHTS.update(base)
out = {"generated_at": time.strftime("%Y-%m-%dT%H:%M:%S%z"), "environment": f"python {platform.python_version()} on {platform.platform()}",
       "kind": "controlled SIMULATED scenarios (tests/synth.py); in-memory graph; LLM not used (deterministic engine only)",
       "scenario_grid": f"{{db_down, payment_500, latency}} x {args.seeds} seeds x rps {{4,8}} x logs-with/without trace ids, plus no-fault runs",
       "rca": results["fixed_weights (default)"], "rca_by_scenario": per_scenario, "missed_detections_fixed_weights": missed,
       "ablations_same_scenarios": results,
       "detectors_simulated_series": run_benchmark(20),
       "limitations": ["Synthetic faults on one 4-service topology: not evidence of accuracy on real systems.",
                       "On this grid ALL configurations (fixed, no-topology, no-log, equal weights) score identically: these single-origin chains are too easy to separate them. Add harder labelled scenarios (concurrent faults, red-herring deployments, missing telemetry) before drawing any conclusion about weights or the graph signal.",
                       "Weights were not tuned here, so there is no tuning/evaluation split; do not tune and report on the same scenarios.",
                       "Detection delay is simulated time between fault start and first incident (1 s evaluation steps).",
                       "LLM factual accuracy needs a real model: run scripts/verify_ollama.py and label claims."]}
path = os.path.join(os.path.dirname(__file__), "..", "docs", "benchmark_results.json")
open(path, "w").write(json.dumps(out, indent=1)); print(json.dumps({"rca": out["rca"], "by_scenario": per_scenario, "missed": missed}, indent=1))
