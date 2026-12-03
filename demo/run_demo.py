"""Start the four demo services (and optionally a load generator). Ctrl+C stops everything."""
from __future__ import annotations
import argparse
import os
import subprocess
import sys
import time
from pathlib import Path

HERE = Path(__file__).parent
SERVICES = [("user-service", 8101), ("checkout-service", 8102), ("payment-service", 8103), ("database-service", 8104)]


def start_services(otlp: str, env_extra: dict | None = None) -> list[subprocess.Popen]:
    procs = []
    for name, port in SERVICES:
        env = {**os.environ, "SERVICE": name, "PORT": str(port), "TRACEMIND_OTLP": otlp, **(env_extra or {})}
        procs.append(subprocess.Popen([sys.executable, str(HERE / "shop.py")], env=env))
    return procs


def wait_ready(timeout=30):
    import httpx
    t = time.time()
    for _, port in SERVICES:
        while time.time() - t < timeout:
            try:
                httpx.get(f"http://127.0.0.1:{port}/health", timeout=1).raise_for_status(); break
            except Exception:
                time.sleep(0.3)
        else:
            raise RuntimeError(f"service on port {port} did not start")


if __name__ == "__main__":
    ap = argparse.ArgumentParser()
    ap.add_argument("--otlp", default=os.getenv("TRACEMIND_OTLP", "http://localhost:8000"))
    ap.add_argument("--rps", type=float, default=5.0, help="requests/second of simulated traffic (0 = none)")
    a = ap.parse_args()
    procs = start_services(a.otlp)
    try:
        wait_ready()
        print("Demo services up (SIMULATED traffic). Inject faults with demo/faults.py, e.g. `python demo/faults.py payment-service error500`")
        if a.rps > 0:
            from loadgen import run_load
            run_load(a.rps, 10**9)
        else:
            while True:
                time.sleep(1)  # works on Windows as well as Unix
    except KeyboardInterrupt:
        pass
    finally:
        for p in procs:
            p.terminate()
