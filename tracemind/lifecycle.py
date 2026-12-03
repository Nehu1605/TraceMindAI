"""Incident lifecycle: validated, auditable, persistent state machine + ownership, severity, notes, MTTD/MTTR with
explicit definitions, telemetry-based recovery verification and evidence-only postmortem drafts.

The lifecycle lives in `incident["lifecycle"]` and does NOT replace the pipeline's internal `status`
(detected/investigating/rca_complete/rca_failed/resolved), which the detector loop relies on. Remediation stays
approval-gated and dry-run only; nothing here executes anything.
"""
from __future__ import annotations
from statistics import mean, median

from .detectors import recovered
from .normalize import now_ns, ns_to_iso, percentile

STATES = ("detected", "investigating", "assigned", "mitigation_proposed", "recovery_verified", "resolved", "postmortem")
TRANSITIONS = {
    "detected": {"investigating", "assigned"},
    "investigating": {"assigned", "mitigation_proposed"},
    "assigned": {"investigating", "mitigation_proposed"},
    "mitigation_proposed": {"investigating", "assigned", "recovery_verified"},
    "recovery_verified": {"resolved", "investigating"},
    "resolved": {"postmortem", "investigating"},
    "postmortem": {"investigating"},
}
SEVERITIES = ("low", "medium", "high", "critical")
DEFINITIONS = {
    "MTTD": "detected_at - first_failure_evidence_at (first error/slow span/log evidence; falls back to the start of the first anomalous window and says so)",
    "MTTR": "recovery_verified_at - detected_at (recovery is only counted when telemetry shows healthy windows)",
    "time_to_resolve": "resolved_at - detected_at (includes human sign-off time)",
}


class LifecycleError(Exception):
    pass


def ensure(inc: dict) -> dict:
    """Create the lifecycle block from the incident's existing status if it is missing."""
    lc = inc.get("lifecycle")
    if lc:
        return lc
    status = inc.get("status", "detected")
    state = "resolved" if status == "resolved" else "detected" if status == "detected" else "investigating"
    t = {"detected_ns": inc.get("detected_ns")}
    lc = {"state": state, "severity": inc.get("severity", "medium"), "owner": None, "notes": [], "recurring_of": [],
          "timestamps": t, "recovery": None,
          "timeline": [{"state": "detected", "at": inc.get("detected_at") or ns_to_iso(now_ns()), "actor": "system",
                        "note": "created by anomaly detector"}]}
    if state != "detected":
        lc["timeline"].append({"state": state, "at": ns_to_iso(now_ns()), "actor": "system",
                               "note": "state derived from pipeline status " + status})
    if status == "resolved":
        t["resolved_ns"] = now_ns()
        lc["recovery"] = {"verified": None, "basis": "pipeline status 'resolved' (auto-resolve or manual); not verified by lifecycle check"}
    inc["lifecycle"] = lc
    return lc


def transition(inc: dict, to_state: str, actor: str, note: str = "", now: int | None = None, override: bool = False) -> dict:
    lc = ensure(inc)
    now = now or now_ns()
    if to_state not in STATES:
        raise LifecycleError(f"unknown state {to_state!r}")
    if to_state not in TRANSITIONS[lc["state"]]:
        raise LifecycleError(f"cannot move incident from {lc['state']} to {to_state} (allowed: {sorted(TRANSITIONS[lc['state']])})")
    if to_state == "assigned" and not lc.get("owner"):
        raise LifecycleError("assign an owner before moving to 'assigned'")
    if to_state == "recovery_verified" and not (lc.get("recovery") or {}).get("verified"):
        raise LifecycleError("recovery is not verified by telemetry; run recovery verification first")
    if to_state == "resolved" and not (lc.get("recovery") or {}).get("verified") and not override:
        raise LifecycleError("recovery is not verified by telemetry; run recovery verification first (or resolve with an explicit override note)")
    if override and not note.strip():
        raise LifecycleError("an override requires a justification note")
    if to_state == "resolved" and override:
        lc["recovery"] = {**(lc.get("recovery") or {}), "overridden_by": actor, "override_note": note}
    prev = lc["state"]
    lc["state"] = to_state
    ts = lc["timestamps"]
    ts[f"{to_state}_ns"] = now
    lc["timeline"].append({"state": to_state, "at": ns_to_iso(now), "actor": actor, "note": note, "from": prev,
                           **({"override": True} if override else {})})
    if to_state == "resolved":
        inc["status"] = "resolved"; inc["resolved_at"] = ns_to_iso(now)
    elif prev in ("resolved", "postmortem") and to_state == "investigating":       # reopen
        inc["status"] = "rca_complete"; inc["last_anomaly_ns"] = now
        inc.pop("resolved_at", None); ts.pop("resolved_ns", None); ts.pop("recovery_verified_ns", None)
        lc["recovery"] = None
        lc.setdefault("reopened", []).append({"at": ns_to_iso(now), "by": actor, "note": note})
    return lc


def assign(inc: dict, owner: str, actor: str, now: int | None = None) -> dict:
    lc = ensure(inc)
    if not owner.strip():
        raise LifecycleError("owner must not be empty")
    lc["owner"] = owner.strip()
    lc["timeline"].append({"state": lc["state"], "at": ns_to_iso(now or now_ns()), "actor": actor, "note": f"owner set to {owner.strip()}", "event": "owner"})
    return lc


def set_severity(inc: dict, severity: str, actor: str, now: int | None = None) -> dict:
    lc = ensure(inc)
    if severity not in SEVERITIES:
        raise LifecycleError(f"severity must be one of {SEVERITIES}")
    old, lc["severity"] = lc["severity"], severity
    lc["timeline"].append({"state": lc["state"], "at": ns_to_iso(now or now_ns()), "actor": actor,
                           "note": f"severity {old} -> {severity}", "event": "severity"})
    return lc


def add_note(inc: dict, author: str, text: str, now: int | None = None) -> dict:
    lc = ensure(inc)
    if not text.strip():
        raise LifecycleError("note must not be empty")
    lc["notes"].append({"at": ns_to_iso(now or now_ns()), "author": author, "text": text.strip()[:2000]})
    return lc


# ------------------------------------------------------------------ recovery verification (telemetry-supported)
def verify_recovery(store, settings, inc: dict, now: int | None = None) -> dict:
    """Healthy = in each of the last N windows: enough requests, error rate below the alert threshold and p95 below the
    latency limit, for EVERY affected service. No traffic -> NOT verified (silence is not recovery)."""
    now = now or now_ns()
    w = int(settings.detect_window_s * 1e9)
    n = settings.detect_recovery_windows
    services = sorted(set(inc.get("affected_services") or []) | {a["service"] for a in inc.get("anomalies", [])})
    base_p95 = {}
    for a in inc.get("anomalies", []):
        if a["type"] == "latency_spike" and a["details"].get("baseline_p95_ms"):
            base_p95[a["service"]] = a["details"]["baseline_p95_ms"]
    per_service, ok_all, reasons = {}, True, []
    for svc in services:
        flags, rows = [], []
        for i in range(n, 0, -1):                              # oldest .. newest
            st = store.entry_span_stats(now - i * w, now - (i - 1) * w).get(svc)
            if not st or st["count"] < settings.detect_min_requests:
                flags.append(False); rows.append({"requests": st["count"] if st else 0, "healthy": False, "why": "not enough traffic to verify"})
                continue
            er = st["errors"] / st["count"]
            p95 = percentile(st["durations"], 0.95)
            lim = max(settings.detect_latency_min_ms, settings.detect_latency_factor * base_p95.get(svc, 0.0))
            ok = er < settings.detect_error_rate and p95 < lim
            flags.append(ok)
            rows.append({"requests": st["count"], "error_rate": round(er, 4), "p95_ms": round(p95, 1), "p95_limit_ms": round(lim, 1), "healthy": ok})
        good = recovered(flags, n)
        per_service[svc] = {"healthy": good, "windows": rows}
        if not good:
            ok_all = False
            reasons.append(f"{svc}: not healthy in the last {n} window(s) of {settings.detect_window_s:.0f}s")
    if not services:
        ok_all, reasons = False, ["no affected service to verify"]
    return {"verified": ok_all, "checked_at": ns_to_iso(now), "windows_required": n, "window_s": settings.detect_window_s,
            "services": per_service, "reason": "; ".join(reasons) or "all affected services healthy in every required window"}


def record_recovery(inc: dict, result: dict, actor: str, now: int | None = None):
    lc = ensure(inc)
    lc["recovery"] = result
    if result["verified"]:
        lc["timestamps"]["recovery_verified_ns"] = now or now_ns()


# ------------------------------------------------------------------ metrics
def first_failure_ns(inc: dict, report: dict | None) -> tuple[int | None, str]:
    cands = [c for c in (report or {}).get("candidates", []) if c.get("timestamp_ns")]
    direct = [c["timestamp_ns"] for c in cands]
    if direct and (report or {}).get("verdict") == "suspected":
        return min(direct), "first failure evidence (error/slow span or error log)"
    if inc.get("anomalies"):
        return min(a["window_start_ns"] for a in inc["anomalies"]), "approximation: start of first anomalous window (no confident failure evidence)"
    return None, "unavailable"


def metrics(inc: dict, report: dict | None = None) -> dict:
    lc = ensure(inc)
    ts = lc["timestamps"]
    det = ts.get("detected_ns") or inc.get("detected_ns")
    ff, basis = first_failure_ns(inc, report)
    out = {"definitions": DEFINITIONS, "first_failure_basis": basis, "mttd_s": None, "mttr_s": None, "time_to_resolve_s": None}
    if det and ff:
        out["mttd_s"] = round(max(0, det - ff) / 1e9, 1)
    if det and ts.get("recovery_verified_ns"):
        out["mttr_s"] = round((ts["recovery_verified_ns"] - det) / 1e9, 1)
    if det and ts.get("resolved_ns"):
        out["time_to_resolve_s"] = round((ts["resolved_ns"] - det) / 1e9, 1)
    return out


def aggregate(items: list[dict]) -> dict:
    """items: outputs of metrics(). Only incidents where a value is defined are counted (n is reported)."""
    out = {}
    for k in ("mttd_s", "mttr_s", "time_to_resolve_s"):
        v = [i[k] for i in items if i.get(k) is not None]
        out[k] = {"n": len(v), "mean": round(mean(v), 1) if v else None, "median": round(median(v), 1) if v else None}
    out["definitions"] = DEFINITIONS
    return out


# ------------------------------------------------------------------ postmortem
def postmortem_draft(inc: dict, report: dict | None, similar: dict | None = None, remediations: list[dict] | None = None) -> str:
    lc, report = ensure(inc), report or {}
    m = metrics(inc, report)
    L = [f"# Postmortem DRAFT - {inc['id']}", "",
         "> Generated from recorded telemetry and lifecycle history. Every statement below is either an observation with "
         "evidence ids or is marked as a suspected cause. **A human must review, complete and approve this before it is published.**", "",
         "## Summary", f"- Severity: **{lc['severity']}**   Owner: {lc.get('owner') or 'unassigned'}   State: {lc['state']}",
         f"- Primary service: {inc.get('service')}   Affected: {', '.join(inc.get('affected_services', [])) or 'n/a'}",
         f"- Detected: {inc.get('detected_at')}   Resolved: {inc.get('resolved_at') or 'not resolved'}", "",
         "## Detection and timing",
         f"- MTTD: {m['mttd_s'] if m['mttd_s'] is not None else 'n/a'} s   ({DEFINITIONS['MTTD']})",
         f"- MTTR: {m['mttr_s'] if m['mttr_s'] is not None else 'n/a'} s   ({DEFINITIONS['MTTR']})",
         f"- First-failure basis: {m['first_failure_basis']}",
         "- Anomalies: " + "; ".join(f"{a['type']} ({a['severity']}) on {a['service']} [{a['id']}]" for a in inc.get("anomalies", [])), "",
         "## Timeline"]
    ev = [(t.get("ts", ""), f"{t['service']}: {t['text']} " + "[" + ", ".join(t.get("evidence_ids", [])) + "]") for t in report.get("timeline", [])]
    ev += [(t["at"], f"lifecycle: {t['state']}" + (f" - {t['note']}" if t.get("note") else "") + f" (by {t['actor']})") for t in lc["timeline"]]
    L += [f"- {a}  {b}" for a, b in sorted(ev)]
    L += ["", "## Root cause"]
    if report.get("verdict") == "suspected" and report.get("candidates"):
        c = report["candidates"][0]
        L += [f"- **Suspected** (engine, not confirmed): {c['event']} - evidence strength {c['confidence']} ({c['strength']}; not a probability)",
              f"- Supporting evidence ids: {', '.join(c['evidence_ids'][:10])}"]
    else:
        L += ["- The engine could not determine a cause confidently: " + (report.get("inconclusive_reason") or "no report")]
    L += [f"- Human-confirmed cause: {lc.get('confirmed_cause') or '**TO BE COMPLETED by the owner**'}", "",
          "## Deployments (association only, not proof)"]
    deps = report.get("related_deployments", [])
    L += [f"- {d['service']} {d.get('version') or ''} at {d['ts']} - {d['note']}" for d in deps] or ["- none recorded"]
    L += ["", "## Resolution", f"- Recovery: {(lc.get('recovery') or {}).get('reason') or (lc.get('recovery') or {}).get('basis') or 'not recorded'}",
          f"- Verified resolution: {lc.get('resolution') or '**TO BE COMPLETED by the owner**'}", "",
          "## Remediation proposals (approval-gated; v1 executes dry-run only)"]
    L += [f"- {r['title']} - status: {r['status']}" for r in (remediations or [])] or ["- none"]
    if similar and similar.get("matches"):
        L += ["", "## Similar past incidents (leads, not confirmed matches)"]
        L += [f"- {x['incident_id']} similarity {x['similarity']}: prior resolution - {x.get('prior_resolution') or 'n/a'}" for x in similar["matches"][:3]]
    L += ["", "## Telemetry gaps"] + ([f"- {g}" for g in (report.get("correlation") or {}).get("gaps", []) and
                                      [g["detail"] for g in report["correlation"]["gaps"]]] or ["- none reported"])
    L += ["", "## What went well / what went poorly / action items", "- **TO BE COMPLETED in the postmortem review**", ""]
    if lc["notes"]:
        L += ["## Responder notes"] + [f"- {n['at']} {n['author']}: {n['text']}" for n in lc["notes"]]
    return "\n".join(L)


def set_resolution(inc: dict, actor: str, resolution: str = "", confirmed_cause: str = "", now: int | None = None) -> dict:
    """Record what a HUMAN verified fixed the incident and (optionally) the confirmed cause. This is the only source
    for the 'verified resolution' used by postmortems and incident memory - LLM suggestions never populate it."""
    lc = ensure(inc)
    if resolution.strip():
        lc["resolution"] = resolution.strip()[:2000]
    if confirmed_cause.strip():
        lc["confirmed_cause"] = confirmed_cause.strip()[:1000]
    lc["timeline"].append({"state": lc["state"], "at": ns_to_iso(now or now_ns()), "actor": actor, "event": "resolution_recorded",
                           "note": "resolution/confirmed cause recorded by a human"})
    return lc


def mark_resolved_by_pipeline(inc: dict, note: str, now: int | None = None) -> dict:
    """Keep the lifecycle consistent when the pipeline resolves an incident itself (auto-resolve / legacy resolve API).
    Recovery is NOT claimed to be verified by the lifecycle check; the basis is recorded instead."""
    lc = ensure(inc)
    if lc["state"] in ("resolved", "postmortem"):
        return lc
    now = now or now_ns()
    lc["state"] = "resolved"
    lc["timestamps"]["resolved_ns"] = now
    lc["recovery"] = lc.get("recovery") or {"verified": None, "basis": note}
    lc["timeline"].append({"state": "resolved", "at": ns_to_iso(now), "actor": "system", "note": note})
    return lc
