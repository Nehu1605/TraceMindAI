"""Telemetry retention. Raw spans/logs/metrics older than RETENTION_DAYS are deleted, EXCEPT data inside the window of
any incident that is still active or younger than INCIDENT_RETENTION_DAYS, so recent incidents stay explainable.
Incidents, reports and incident memory are never deleted by retention."""
from __future__ import annotations

from .detectors import ACTIVE_STATUSES
from .normalize import now_ns, ns_to_iso


def protected_windows(store, settings, now: int) -> list[tuple[int, int]]:
    keep_ns = int(settings.incident_retention_days * 86400e9)
    pad = int(settings.deploy_lookback_s * 1e9)
    out = []
    for inc in store.list_incidents(limit=5000):
        if inc["status"] in ACTIVE_STATUSES or now - inc.get("created_ns", now) <= keep_ns:
            out.append((inc["window_start_ns"] - pad, inc["window_end_ns"]))
    return out


def purge(store, settings, now: int | None = None) -> dict:
    now = now or now_ns()
    if settings.retention_days <= 0:
        return {"enabled": False, "note": "RETENTION_DAYS=0: raw telemetry is kept forever"}
    cutoff = now - int(settings.retention_days * 86400e9)
    prot = protected_windows(store, settings, now)
    deleted = store.purge_before(cutoff, prot)
    store.audit("system", "retention_purge", "telemetry", {"cutoff": ns_to_iso(cutoff), "deleted": deleted, "protected_windows": len(prot)})
    return {"enabled": True, "cutoff": ns_to_iso(cutoff), "deleted": deleted, "protected_incident_windows": len(prot)}
