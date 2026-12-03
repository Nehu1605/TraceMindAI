"""Controlled, SIMULATED telemetry for the shop topology (user -> checkout -> payment -> database).
Everything produced here carries simulated=True so it can never be mistaken for real data."""
from __future__ import annotations
import itertools
import random

from tracemind.normalize import normalize_log, normalize_span

_ctr = itertools.count(1)
MS = 1_000_000


def _tid(): return f"{next(_ctr):032x}"
def _sid(): return f"{next(_ctr):016x}"


def shop_trace(start_ns: int, fault: str | None = None, rng: random.Random | None = None,
               drop_trace_ids_in_logs: bool = False, with_logs: bool = True):
    """Return (spans, logs) raw dicts. fault in {None,'db_down','latency','payment_500'}."""
    rng = rng or random.Random(1)
    tid = _tid()
    j = lambda x: x + rng.uniform(-1, 1)  # noqa: E731
    db_ms = j(8)
    pay_self = j(6)
    if fault == "latency":
        pay_self += 1500
    db_err = fault == "db_down"
    pay_err = fault in ("db_down", "payment_500")
    ids = {k: _sid() for k in ("u", "uc", "c", "cc", "p", "pc", "d")}
    t = start_ns
    # timeline (ms offsets)
    d_start = t + int((3 + 2 + 2 + pay_self / 2) * MS)
    d_end = d_start + int(db_ms * MS)
    p_cli_s, p_cli_e = d_start - 1 * MS, d_end + 1 * MS
    p_s = p_cli_s - int(pay_self / 2 * MS)
    p_e = p_cli_e + int(pay_self / 2 * MS)
    c_cli_s, c_cli_e = p_s - 1 * MS, p_e + 1 * MS
    c_s, c_e = c_cli_s - 2 * MS, c_cli_e + 2 * MS
    u_cli_s, u_cli_e = c_s - 1 * MS, c_e + 1 * MS
    u_s, u_e = u_cli_s - 2 * MS, u_cli_e + 2 * MS

    def sp(svc, kind, name, s, e, sid, parent, err=False, http=200, msg=""):
        return {"trace_id": tid, "span_id": sid, "parent_span_id": parent, "service": svc, "name": name, "kind": kind,
                "start_ns": s, "end_ns": e, "status_code": "ERROR" if err else "UNSET", "http_status": 500 if err else http,
                "status_message": msg, "simulated": True, "attrs": {}}

    spans = [
        sp("user-service", "SERVER", "POST /order", u_s, u_e, ids["u"], "", pay_err),
        sp("user-service", "CLIENT", "POST checkout", u_cli_s, u_cli_e, ids["uc"], ids["u"], pay_err),
        sp("checkout-service", "SERVER", "POST /checkout", c_s, c_e, ids["c"], ids["uc"], pay_err),
        sp("checkout-service", "CLIENT", "POST payment", c_cli_s, c_cli_e, ids["cc"], ids["c"], pay_err),
        sp("payment-service", "SERVER", "POST /pay", p_s, p_e, ids["p"], ids["cc"], pay_err),
        sp("payment-service", "CLIENT", "POST database", p_cli_s, p_cli_e, ids["pc"], ids["p"], db_err),
        sp("database-service", "SERVER", "POST /query", d_start, d_end, ids["d"], ids["pc"], db_err),
    ]
    logs = []
    if with_logs:
        def lg(svc, sev, body, ts, sid):
            logs.append({"service": svc, "severity": sev, "body": body, "ts_ns": ts, "simulated": True,
                         "trace_id": "" if drop_trace_ids_in_logs else tid,
                         "span_id": "" if drop_trace_ids_in_logs else sid})
        lg("checkout-service", "INFO", "checkout started", c_s + MS, ids["c"])
        if db_err:
            lg("database-service", "ERROR", "could not connect to server: Connection refused (postgres:5432)", d_end - MS, ids["d"])
            lg("payment-service", "ERROR", "database call failed with status 500", p_cli_e, ids["p"])
            lg("checkout-service", "ERROR", "payment call failed with status 500", c_cli_e, ids["c"])
        elif fault == "payment_500":
            lg("payment-service", "ERROR", "unhandled exception in charge(): KeyError 'currency'", p_e - MS, ids["p"])
            lg("checkout-service", "ERROR", "payment call failed with status 500", c_cli_e, ids["c"])
        elif fault == "latency":
            lg("payment-service", "WARN", "charge took unusually long (fraud-check)", p_e - MS, ids["p"])
    return spans, logs


def load(store, start_ns: int, seconds: float, rps: float, fault=None, seed=1, **kw):
    """Insert `rps*seconds` traces evenly spread starting at start_ns. Returns count."""
    rng = random.Random(seed)
    n = int(seconds * rps)
    step = int(1e9 / rps)
    for i in range(n):
        spans, logs = shop_trace(start_ns + i * step, fault, rng, **kw)
        store.insert_spans([normalize_span(s) for s in spans])
        store.insert_logs([normalize_log(l) for l in logs])
    return n
