"""Simulated customer traffic: POST /order on the user service."""
from __future__ import annotations
import random
import threading
import time

import httpx

STOP = threading.Event()


def run_load(rps: float, seconds: float, url: str = "http://127.0.0.1:8101/order", stop: threading.Event | None = None) -> dict:
    stop = stop or STOP
    sent = ok = fail = 0
    lock = threading.Lock()
    end = time.time() + seconds
    interval = 1.0 / rps

    def one():
        nonlocal ok, fail
        try:
            r = httpx.post(url, json={"customer": f"cust-{random.randint(1, 40):03d}", "amount": random.randint(5, 200)}, timeout=15)
            with lock:
                if r.status_code < 500: ok += 1
                else: fail += 1
        except Exception:
            with lock: fail += 1

    threads = []
    nxt = time.time()
    while time.time() < end and not stop.is_set():
        t = threading.Thread(target=one, daemon=True); t.start(); threads.append(t); sent += 1
        nxt += interval
        time.sleep(max(0, nxt - time.time()))
    for t in threads:
        t.join(timeout=20)
    return {"sent": sent, "ok": ok, "failed": fail}


if __name__ == "__main__":
    import argparse
    ap = argparse.ArgumentParser(); ap.add_argument("--rps", type=float, default=5); ap.add_argument("--seconds", type=float, default=60)
    print(run_load(ap.parse_args().rps, ap.parse_args().seconds))
