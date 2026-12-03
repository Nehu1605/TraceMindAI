"""Tail a log file of ANY application and stream it to TraceMind (POST /api/ingest/logs).
  python scripts/tail_logs.py --file /var/log/myapp.log --service my-app --url http://localhost:8000 [--api-key K] [--from-start]
Lines with trace_id/span_id (JSON or `trace_id=<32 hex>` text) are correlated exactly; others are kept but only weakly linked."""
import argparse
import os
import sys
import time
from pathlib import Path

import httpx

sys.path.insert(0, str(Path(__file__).resolve().parent.parent))
from tracemind.logtail import parse_line  # noqa: E402


def main():
    ap = argparse.ArgumentParser()
    ap.add_argument("--file", required=True); ap.add_argument("--service", required=True)
    ap.add_argument("--url", default=os.getenv("TRACEMIND_ENDPOINT", "http://localhost:8000"))
    ap.add_argument("--api-key", default=os.getenv("TRACEMIND_API_KEY", "")); ap.add_argument("--from-start", action="store_true")
    ap.add_argument("--interval", type=float, default=1.0)
    a = ap.parse_args()
    headers = {"X-API-Key": a.api_key} if a.api_key else {}
    sent = 0
    with open(a.file, "r", encoding="utf-8", errors="replace") as f:
        if not a.from_start:
            f.seek(0, os.SEEK_END)
        print(f"tailing {a.file} -> {a.url} as '{a.service}' (Ctrl+C to stop)")
        buf: list[dict] = []
        last = time.time()
        while True:
            line = f.readline()
            if line:
                p = parse_line(line)
                if p:
                    buf.append(p)
            if buf and (not line or len(buf) >= 200 or time.time() - last > a.interval):
                try:
                    r = httpx.post(f"{a.url}/api/ingest/logs", json={"service": a.service, "logs": buf}, headers=headers, timeout=5)
                    r.raise_for_status(); sent += len(buf); print(f"sent {len(buf)} line(s) (total {sent}); rejected={r.json()['rejected']}")
                    buf = []
                except Exception as e:  # noqa: BLE001
                    print("send failed, will retry:", type(e).__name__)
                last = time.time()
            if not line:
                time.sleep(0.3)


if __name__ == "__main__":
    try:
        main()
    except KeyboardInterrupt:
        pass
