"""Real HTTP traffic against the bookstore (customers browse and order)."""
import argparse
import random
import threading
import time

import httpx


def run(base: str, rps: float, seconds: float) -> dict:
    stats = {"ok": 0, "fail": 0}
    lock = threading.Lock()

    def one():
        cust = f"cust-{random.randint(1, 30):03d}"
        try:
            with httpx.Client(base_url=base, timeout=10) as c:
                r1 = c.get("/books")
                r2 = c.post("/orders", json={"customer": cust, "book_id": random.randint(1, 50), "qty": 1})
            bad = r1.status_code >= 500 or r2.status_code >= 500
        except Exception:
            bad = True
        with lock:
            stats["fail" if bad else "ok"] += 1

    end, ts = time.time() + seconds, []
    while time.time() < end:
        t = threading.Thread(target=one, daemon=True); t.start(); ts.append(t); time.sleep(1 / rps)
    for t in ts: t.join(15)
    return stats


if __name__ == "__main__":
    ap = argparse.ArgumentParser(); ap.add_argument("--base", default="http://127.0.0.1:8200"); ap.add_argument("--rps", type=float, default=4); ap.add_argument("--seconds", type=float, default=3600)
    a = ap.parse_args(); print(run(a.base, a.rps, a.seconds))
