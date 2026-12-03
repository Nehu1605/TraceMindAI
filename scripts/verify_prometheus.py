"""Verify the Prometheus integration against YOUR real Prometheus (not run in the build sandbox).
  docker compose up -d prometheus   (and run any service exposing /metrics)
  PROMETHEUS_URL=http://localhost:9090 python scripts/verify_prometheus.py"""
import os, sys
sys.path.insert(0, os.path.dirname(os.path.dirname(os.path.abspath(__file__))))
from tracemind.prometheus import PrometheusClient  # noqa: E402
from tracemind.store import Store  # noqa: E402
url = os.getenv("PROMETHEUS_URL") or sys.exit("set PROMETHEUS_URL")
c = PrometheusClient(url); ok, d = c.ping(); print("ping:", ok, d)
if not ok: sys.exit(1)
st = Store(":memory:"); r = c.collect(st); print("collect:", r)
n = len(st.query("SELECT 1 FROM metrics LIMIT 5")); print("metric rows stored (sample):", n)
sys.exit(0 if n else "collect() stored no metrics - check scrape targets/queries")
