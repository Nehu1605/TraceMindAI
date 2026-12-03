import os
import pytest
from fastapi.testclient import TestClient

from tracemind.app import create_app
from tracemind.config import Settings
from tracemind.graph import MemoryGraphStore
from tracemind.pipeline import Pipeline

S = 10**9
T0 = 1_900_000_000 * S


def make_settings(**kw):
    base = dict(db_path=":memory:", graph_backend="memory", detector_interval_s=0, detect_window_s=10,
                detect_baseline_s=60, window_before_s=30, window_after_s=5, allow_reset=True,
                llm_async=False, llm_auto_detect=False)
    base.update(kw)
    return Settings(**base)


@pytest.fixture
def pipe():
    return Pipeline(make_settings(), graph=MemoryGraphStore())


@pytest.fixture
def client(pipe):
    with TestClient(create_app(pipe.s, pipe)) as c:
        c.pipe = pipe
        yield c
