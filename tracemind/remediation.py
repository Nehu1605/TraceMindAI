"""Remediation recommendations + human-approval workflow.
Nothing is executed without explicit approval and, in v1, the only executor is `dry_run`,
which records what WOULD be done and never touches infrastructure."""
from __future__ import annotations
import uuid

from .normalize import now_ns, ns_to_iso
from .runbooks import GENERIC, RUNBOOKS

TEMPLATES = {
    "database_error": ("Investigate the failing database operation",
        "A database call failed inside the service: inspect the statement, locks/long transactions and recent schema or query changes.", "investigate"),
    "database_connection_failure": ("Check database connectivity and credentials",
        "Verify the database is reachable from the failing service: network/DNS, connection pool limits, credentials and DB health.", "config_check"),
    "timeout": ("Investigate timeouts between the affected services",
        "Review timeout settings and the health/load of the callee; look for saturation or a slow dependency.", "investigate"),
    "resource_exhaustion": ("Inspect resource limits (memory/disk/CPU)",
        "Check container/host resource usage and limits for the service; consider scaling or restarting if saturated.", "investigate"),
    "unhandled_exception": ("Inspect the service's error logs and recent code changes",
        "Review the cited error spans/logs and the stack trace; compare against the latest deployed change.", "investigate"),
    "latency_regression": ("Investigate the latency regression inside the service",
        "The service spends its time in its own code (self time), not in downstream calls: profile the slow operation, check CPU/GC and locks.", "investigate"),
    "application_error": ("Inspect the failing endpoint of the service",
        "Review the cited 5xx spans and logs for the failing operation and its inputs.", "investigate"),
}


def recommend(incident: dict, core: dict, res: dict) -> list[dict]:
    recs: list[dict] = []

    def add(title, desc, action, evidence, risk, service=None, executable=False, steps=None, source="rules"):
        recs.append({"id": f"REM-{uuid.uuid4().hex[:8]}", "incident_id": incident["id"], "title": title, "steps": steps or [],
                     "source": source,
                     "description": desc, "action_type": action, "service": service, "evidence_ids": evidence[:8],
                     "risk": risk, "requires_approval": True, "executable": executable, "status": "proposed",
                     "created_at": ns_to_iso(now_ns()), "history": []})

    if res["verdict"] != "suspected" or not core["candidates"]:
        add("Collect more telemetry and re-investigate",
            "Evidence is insufficient to name a cause. Verify trace-context propagation, log correlation fields and that all "
            "services export telemetry, then re-run the investigation.", "investigate",
            [a["id"] for a in incident["anomalies"]], "none", steps=GENERIC["steps"])
        return recs
    c = core["candidates"][0]
    title, desc, action = TEMPLATES[c["cause_type"]]
    rb = RUNBOOKS.get(c["cause_type"], GENERIC)
    add(f"{title} ({c['service']})", desc, action, c["evidence_ids"], "none", c["service"], steps=rb["steps"])
    for d in c["deployments"]:
        add(f"Review recent deployment of {c['service']} ({d.get('version') or d.get('commit_sha') or 'unknown version'})",
            f"A deployment {d['minutes_before_first_failure']} min before the first failure is temporally associated with this "
            "incident. Review its changes; this is an association, not proof.", "investigate",
            [d["evidence_id"]] + c["evidence_ids"][:4], "none", c["service"])
        add(f"Roll back deployment of {c['service']} ({d.get('version') or d.get('commit_sha') or 'unknown'}) - ONLY if review confirms",
            "Rolling back may resolve the incident if the change is at fault. Production-impacting: requires explicit approval.",
            "rollback", [d["evidence_id"]] + c["evidence_ids"][:4], "medium", c["service"], executable=True)
        break
    add(f"Restart {c['service']} (last resort, if unhealthy)",
        "A restart can clear transient state but may hide the underlying cause. Requires explicit approval.",
        "restart", c["evidence_ids"], "medium", c["service"], executable=True)
    return recs


class RemediationError(Exception):
    pass


def transition(rem: dict, new_status: str, actor: str, note: str = "") -> dict:
    allowed = {"proposed": {"approved", "rejected"}, "approved": {"executed_dry_run", "rejected"}}
    if new_status not in allowed.get(rem["status"], set()):
        raise RemediationError(f"cannot move remediation from {rem['status']} to {new_status}")
    rem["history"].append({"from": rem["status"], "to": new_status, "actor": actor, "note": note, "at": ns_to_iso(now_ns())})
    rem["status"] = new_status
    return rem


def execute(rem: dict, executor: str, actor: str) -> dict:
    if rem["status"] != "approved":
        raise RemediationError("remediation must be explicitly approved before execution")
    if not rem.get("executable"):
        raise RemediationError("this recommendation is manual guidance and has no executable action")
    if executor != "dry_run":
        raise RemediationError(f"executor {executor!r} is not implemented; only 'dry_run' is available in v1")
    transition(rem, "executed_dry_run", actor, f"DRY RUN: would perform '{rem['action_type']}' on {rem.get('service')} - no infrastructure was changed")
    rem["result"] = {"dry_run": True, "message": f"Would perform {rem['action_type']} on {rem.get('service')}. No change was made."}
    return rem
