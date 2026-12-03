"""Notifications (webhook / SMTP / log). Optional, best-effort, never raises into the pipeline.
Messages are redacted for secrets before leaving the process and every attempt is recorded in the `notifications` table."""
from __future__ import annotations
import json
import smtplib
import ssl
import urllib.request
from email.message import EmailMessage

from .llm_guard import redact_text
from .normalize import now_ns

SEV = {"low": 0, "medium": 1, "high": 2, "critical": 3}


class Notifier:
    def __init__(self, settings, store):
        self.s, self.store = settings, store

    @property
    def channels(self) -> list[str]:
        ch = ["log"]
        if self.s.notify_webhook_url:
            ch.append("webhook")
        if self.s.notify_smtp_host and self.s.notify_to:
            ch.append("email")
        return ch

    def _record(self, incident_id: str, channel: str, status: str, detail: str = ""):
        try:
            self.store.run("INSERT INTO notifications(ts_ns,incident_id,channel,status,detail) VALUES(?,?,?,?,?)",
                           (now_ns(), incident_id, channel, status, detail[:300]))
        except Exception:  # noqa: BLE001
            pass

    def notify(self, event: str, incident: dict, extra: dict | None = None) -> list[dict]:
        """event: incident_detected | state_changed | incident_resolved | assigned. Returns per-channel results."""
        sev = incident.get("lifecycle", {}).get("severity") or incident.get("severity", "medium")
        if SEV.get(sev, 1) < SEV.get(self.s.notify_min_severity, 2):
            self._record(incident["id"], "all", "skipped", f"severity {sev} below {self.s.notify_min_severity}")
            return [{"channel": "all", "status": "skipped"}]
        x = extra or {}
        text = redact_text(f"[TraceMind] {event.replace('_', ' ')} - {incident['id']} ({sev}) on {incident.get('service')}"
                           + (f": {x['note']}" if x.get("note") else ""), pii=False)
        payload = {"text": text, "event": event, "incident_id": incident["id"], "severity": sev,
                   "service": incident.get("service"), "state": incident.get("lifecycle", {}).get("state"),
                   "owner": incident.get("lifecycle", {}).get("owner")}
        results = []
        for ch in self.channels:
            try:
                if ch == "log":
                    detail = text
                elif ch == "webhook":
                    req = urllib.request.Request(self.s.notify_webhook_url, method="POST", data=json.dumps(payload).encode(),
                                                 headers={"Content-Type": "application/json"})
                    with urllib.request.urlopen(req, timeout=5) as r:       # noqa: S310 (operator-configured URL)
                        detail = f"HTTP {r.status}"
                else:
                    m = EmailMessage()
                    m["Subject"], m["From"], m["To"] = text[:120], self.s.notify_from or self.s.notify_smtp_user, self.s.notify_to
                    m.set_content(text + "\n\nOpen the TraceMind dashboard for evidence and approvals.")
                    with smtplib.SMTP(self.s.notify_smtp_host, self.s.notify_smtp_port, timeout=8) as smtp:
                        smtp.starttls(context=ssl.create_default_context())
                        if self.s.notify_smtp_user:
                            smtp.login(self.s.notify_smtp_user, self.s.notify_smtp_password)
                        smtp.send_message(m)
                    detail = "sent"
                self._record(incident["id"], ch, "sent", detail)
                results.append({"channel": ch, "status": "sent", "detail": detail})
            except Exception as e:  # noqa: BLE001
                self._record(incident["id"], ch, "failed", f"{type(e).__name__}: {e}")
                results.append({"channel": ch, "status": "failed", "detail": f"{type(e).__name__}: {e}"[:200]})
        return results

    def history(self, incident_id: str | None = None, limit: int = 100) -> list[dict]:
        if incident_id:
            return self.store.query("SELECT * FROM notifications WHERE incident_id=? ORDER BY id DESC LIMIT ?", (incident_id, limit))
        return self.store.query("SELECT * FROM notifications ORDER BY id DESC LIMIT ?", (limit,))
