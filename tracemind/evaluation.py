"""Evaluation metrics for RCA and detection. Pure functions over RECORDED RESULTS - this module never fabricates
numbers: it computes metrics from scenario outcomes that were actually produced (see scripts/run_benchmark.py).

Incorrect diagnoses are counted separately from inconclusive (abstained) results, because abstaining is the safe
behaviour and must not be folded into either "correct" or "wrong"."""
from __future__ import annotations
from statistics import mean, median


def rca_metrics(results: list[dict]) -> dict:
    """results: [{scenario, truth: service|None, ranking: [service...], verdict: suspected|inconclusive,
                  rca_latency_ms?, detection_delay_s?, false_positive?: bool}]
    truth=None means 'no incident / cause not identifiable' (a correct answer is to abstain / not alert)."""
    n = len(results)
    if not n:
        return {"n": 0}
    with_truth = [r for r in results if r.get("truth")]
    answered = [r for r in with_truth if r["verdict"] == "suspected"]
    abstained = [r for r in with_truth if r["verdict"] == "inconclusive"]
    top1 = [r for r in answered if r["ranking"] and r["ranking"][0] == r["truth"]]
    top3 = [r for r in with_truth if r["truth"] in r.get("ranking", [])[:3]]
    wrong = [r for r in answered if not (r["ranking"] and r["ranking"][0] == r["truth"])]
    lat = [r["rca_latency_ms"] for r in results if r.get("rca_latency_ms") is not None]
    dly = [r["detection_delay_s"] for r in results if r.get("detection_delay_s") is not None]
    no_inc = [r for r in results if not r.get("truth")]
    fp = [r for r in no_inc if r.get("false_positive")]
    m = len(with_truth)
    return {"n_scenarios": n, "n_with_ground_truth": m,
            "top1_accuracy_all": round(len(top1) / m, 3) if m else None,
            "top1_accuracy_when_answered": round(len(top1) / len(answered), 3) if answered else None,
            "top3_accuracy": round(len(top3) / m, 3) if m else None,
            "abstention_rate": round(len(abstained) / m, 3) if m else None,
            "incorrect_diagnosis_rate": round(len(wrong) / m, 3) if m else None,
            "counts": {"correct_top1": len(top1), "incorrect": len(wrong), "inconclusive": len(abstained)},
            "false_positive_rate": round(len(fp) / len(no_inc), 3) if no_inc else None, "n_no_incident_scenarios": len(no_inc),
            "mttd_s": {"n": len(dly), "mean": round(mean(dly), 2) if dly else None, "median": round(median(dly), 2) if dly else None},
            "rca_latency_ms": {"n": len(lat), "mean": round(mean(lat), 1) if lat else None, "median": round(median(lat), 1) if lat else None,
                               "max": round(max(lat), 1) if lat else None}}


def detection_metrics(labels: list[bool], flags: list[bool], delay_buckets: bool = True) -> dict:
    """labels[i] = a real anomaly is present at point i; flags[i] = detector alarmed. Event-level delay: the number of
    points between the first labelled anomaly point and the first alarm at/after it."""
    tp = sum(1 for l, f in zip(labels, flags) if l and f)
    fp = sum(1 for l, f in zip(labels, flags) if not l and f)
    fn = sum(1 for l, f in zip(labels, flags) if l and not f)
    tn = len(labels) - tp - fp - fn
    out = {"tp": tp, "fp": fp, "fn": fn, "tn": tn,
           "precision": round(tp / (tp + fp), 3) if tp + fp else None, "recall": round(tp / (tp + fn), 3) if tp + fn else None,
           "false_positive_rate": round(fp / (fp + tn), 3) if fp + tn else None}
    if delay_buckets:
        start = next((i for i, l in enumerate(labels) if l), None)
        first = next((i for i in range(start, len(flags)) if flags[i]), None) if start is not None else None
        out["detection_delay_points"] = (first - start) if (start is not None and first is not None) else None
        out["detected"] = first is not None if start is not None else None
    return out


def compare_configs(a: list[dict], b: list[dict]) -> dict:
    """Side-by-side RCA metrics for two configurations on the SAME scenarios (e.g. graph vs no graph)."""
    return {"a": rca_metrics(a), "b": rca_metrics(b)}


def llm_claim_accuracy(checked: list[dict]) -> dict:
    """checked: [{status: supported|uncertain|unsupported}] from llm_guard claim checks (+ optional human labels).
    `lexical_support_rate` is a lexical proxy; use human-labelled claims for true factual accuracy."""
    n = len(checked)
    if not n:
        return {"n_claims": 0}
    c = {k: sum(1 for x in checked if x["status"] == k) for k in ("supported", "uncertain", "unsupported")}
    out = {"n_claims": n, **c, "lexical_support_rate": round(c["supported"] / n, 3),
           "unsupported_rate": round(c["unsupported"] / n, 3)}
    labelled = [x for x in checked if "human_correct" in x]
    if labelled:
        out["human_labelled"] = {"n": len(labelled), "factual_accuracy": round(sum(1 for x in labelled if x["human_correct"]) / len(labelled), 3)}
    return out


def throughput(n_records: int, seconds: float) -> dict:
    return {"records": n_records, "seconds": round(seconds, 3), "records_per_s": round(n_records / seconds, 1) if seconds > 0 else None}
