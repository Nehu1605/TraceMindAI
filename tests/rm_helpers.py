"""Shared helpers for the roadmap tests (plain functions, no pytest fixtures, no FastAPI)."""
from tracemind.config import Settings
from tracemind.graph import MemoryGraphStore
from tracemind.pipeline import Pipeline
from tests.synth import load

S = 10**9
T0 = 1_900_000_000 * S


def make_settings(**kw):
    base = dict(db_path=":memory:", graph_backend="memory", detector_interval_s=0, detect_window_s=10, detect_baseline_s=60,
                window_before_s=30, window_after_s=5, allow_reset=True, llm_async=False, llm_auto_detect=False)
    base.update(kw)
    return Settings(**base)


def incident_pipe(fault="db_down", **kw):
    p = Pipeline(make_settings(**kw), graph=MemoryGraphStore())
    load(p.store, T0, 60, 5)
    load(p.store, T0 + 60 * S, 10, 5, fault=fault)
    p.detect_and_investigate(T0 + 70 * S)
    inc = p.store.list_incidents()[0]
    return p, inc, p.store.get_report(inc["id"])
