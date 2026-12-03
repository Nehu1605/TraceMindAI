"""Seed a database with SIMULATED shop telemetry (flagged simulated=true) and run detection,
so the dashboard can be demonstrated/tested without running the demo services.
  python scripts/seed_simulated.py --db demo.db --fault db_down"""
import argparse
import sys
from pathlib import Path

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tests.synth import load  # noqa: E402
from tracemind.config import Settings  # noqa: E402
from tracemind.graph import MemoryGraphStore  # noqa: E402
from tracemind.pipeline import Pipeline  # noqa: E402

S = 10**9
if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--db", default="simulated.db"); ap.add_argument("--fault", default="db_down", choices=["db_down", "latency", "payment_500", "none"])
    a = ap.parse_args()
    import time
    now = int(time.time()) * S
    s = Settings(db_path=a.db, graph_backend="memory", detector_interval_s=0, detect_window_s=10, detect_baseline_s=60,
                 window_before_s=30, window_after_s=5)
    p = Pipeline(s, graph=MemoryGraphStore())
    load(p.store, now - 80 * S, 60, 5)
    load(p.store, now - 20 * S, 10, 5, fault=None if a.fault == "none" else a.fault)
    print(p.detect_and_investigate(now - 8 * S))
    print("seeded", a.db, "(SIMULATED data)")
