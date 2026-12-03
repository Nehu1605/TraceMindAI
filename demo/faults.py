"""Inject / clear a fault in a demo service.  python demo/faults.py payment-service error500"""
import sys

import httpx

PORTS = {"user-service": 8101, "checkout-service": 8102, "payment-service": 8103, "database-service": 8104}
if __name__ == "__main__":
    if len(sys.argv) < 3 or sys.argv[1] not in PORTS:
        sys.exit(f"usage: faults.py <{'|'.join(PORTS)}> <none|latency|error500|db_down|flaky|pool_exhaustion|timeout|cpu_burn|memory_leak|bad_deploy> [delay_ms|rate]")
    arg = float(sys.argv[3]) if len(sys.argv) > 3 else None
    body = {"mode": sys.argv[2], **({("rate" if arg <= 1 else "delay_ms"): (arg if arg <= 1 else int(arg))} if arg is not None else {})}
    print(httpx.post(f"http://127.0.0.1:{PORTS[sys.argv[1]]}/admin/fault", json=body).json())
