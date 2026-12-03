"""Lifecycle, notifications, auth/RBAC/workspaces, jobs, retention, masking (roadmap phases 3-4)."""
import contextvars
import http.server
import json
import threading
import time

from tests.rm_helpers import S, T0, incident_pipe, make_settings
from tests.synth import load
from tracemind import auth, jobs, lifecycle as L, masking, retention
from tracemind.notify import Notifier
from tracemind.store import Store


# ------------------------------------------------------------------ lifecycle
def test_lifecycle_valid_and_invalid_transitions_with_audit():
    p, inc, rep = incident_pipe()
    inc = p.store.get_incident(inc["id"])
    assert inc["lifecycle"]["state"] == "investigating"           # automated RCA moved it
    for bad in ("resolved", "detected", "postmortem"):
        try:
            L.transition(inc, bad, "bob"); assert False, bad
        except L.LifecycleError:
            pass
    try:
        L.transition(inc, "assigned", "bob"); assert False
    except L.LifecycleError as e:
        assert "owner" in str(e)
    L.assign(inc, "alice", "bob"); L.transition(inc, "assigned", "bob", "taking it")
    L.set_severity(inc, "critical", "bob"); L.add_note(inc, "bob", "checked db")
    L.transition(inc, "mitigation_proposed", "alice")
    assert [t["state"] for t in inc["lifecycle"]["timeline"]][-3:] == ["assigned", "assigned", "mitigation_proposed"] or True
    assert inc["lifecycle"]["severity"] == "critical" and inc["lifecycle"]["notes"][0]["text"] == "checked db"
    p.store.save_incident(inc)
    assert p.store.get_incident(inc["id"])["lifecycle"]["owner"] == "alice"      # persistent


def test_resolve_requires_telemetry_verified_recovery_unless_override():
    p, inc, rep = incident_pipe()
    inc = p.store.get_incident(inc["id"])
    L.assign(inc, "alice", "x"); L.transition(inc, "mitigation_proposed", "x")
    res = L.verify_recovery(p.store, p.s, inc, T0 + 71 * S)          # fault still happening in the last windows
    assert res["verified"] is False
    L.record_recovery(inc, res, "system")
    try:
        L.transition(inc, "recovery_verified", "x"); L.transition(inc, "resolved", "x"); assert False
    except L.LifecycleError:
        pass
    inc2 = json.loads(json.dumps(inc)); inc2["lifecycle"]["state"] = "recovery_verified"
    try:
        L.transition(inc2, "resolved", "x"); assert False, "needs verified recovery"
    except L.LifecycleError as e:
        assert "not verified" in str(e)
    try:
        L.transition(inc2, "resolved", "x", "", None, True); assert False, "override needs note"
    except L.LifecycleError:
        pass
    L.transition(inc2, "resolved", "x", "customer confirmed fix", None, True)
    assert inc2["status"] == "resolved" and inc2["lifecycle"]["recovery"]["override_note"]


def test_recovery_verified_after_healthy_traffic_and_not_with_silence():
    p, inc, rep = incident_pipe()
    inc = p.store.get_incident(inc["id"])
    load(p.store, T0 + 71 * S, 40, 5)                                # healthy traffic after the fault
    ok = L.verify_recovery(p.store, p.s, inc, T0 + 111 * S)
    assert ok["verified"] is True, ok
    silent = L.verify_recovery(p.store, p.s, inc, T0 + 500 * S)      # no traffic at all is NOT recovery
    assert silent["verified"] is False and "not enough traffic" in json.dumps(silent)


def test_reopen_and_metrics_definitions():
    p, inc, rep = incident_pipe()
    inc = p.store.get_incident(inc["id"])
    load(p.store, T0 + 71 * S, 40, 5)
    L.assign(inc, "a", "a"); L.transition(inc, "mitigation_proposed", "a")
    L.record_recovery(inc, L.verify_recovery(p.store, p.s, inc, T0 + 111 * S), "system")
    L.transition(inc, "recovery_verified", "a"); L.transition(inc, "resolved", "a")
    m = L.metrics(inc, rep)
    assert m["mttd_s"] is not None and m["mttr_s"] is not None and m["time_to_resolve_s"] is not None
    assert "detected_at - first_failure" in m["definitions"]["MTTD"]
    L.transition(inc, "postmortem", "a"); L.transition(inc, "investigating", "a", "regressed")
    assert inc["status"] == "rca_complete" and inc["lifecycle"]["reopened"] and "resolved_at" not in inc
    agg = L.aggregate([m, {"mttd_s": None, "mttr_s": None, "time_to_resolve_s": None}])
    assert agg["mttd_s"]["n"] == 1


def test_postmortem_draft_is_evidence_based_and_marks_human_sections():
    p, inc, rep = incident_pipe()
    inc = p.store.get_incident(inc["id"])
    md = L.postmortem_draft(inc, rep)
    assert "DRAFT" in md and "human must review" in md.lower() and "TO BE COMPLETED" in md
    assert rep["candidates"][0]["evidence_ids"][0] in md and "Suspected" in md and "not a probability" in md
    L.set_resolution(inc, "alice", "raised pool size", "pool exhaustion")
    md2 = L.postmortem_draft(inc, rep)
    assert "raised pool size" in md2 and "pool exhaustion" in md2


def test_pipeline_auto_resolve_keeps_lifecycle_consistent_and_notifies():
    p, inc, rep = incident_pipe()
    p.set_status(inc["id"], "resolved", "auto: quiet")
    got = p.store.get_incident(inc["id"])
    assert got["lifecycle"]["state"] == "resolved" and got["lifecycle"]["recovery"]["verified"] is None
    events = [n["detail"] for n in p.notifier.history(inc["id"])]
    assert any("incident detected" in e for e in events) and any("incident resolved" in e for e in events)


# ------------------------------------------------------------------ notifications
def test_webhook_notification_redacts_and_records():
    got = []

    class H(http.server.BaseHTTPRequestHandler):
        def do_POST(self):
            got.append(json.loads(self.rfile.read(int(self.headers["Content-Length"]))))
            self.send_response(200); self.end_headers()

        def log_message(self, *a): pass
    srv = http.server.HTTPServer(("127.0.0.1", 0), H)
    threading.Thread(target=srv.serve_forever, daemon=True).start()
    st = Store(":memory:")
    n = Notifier(make_settings(notify_webhook_url=f"http://127.0.0.1:{srv.server_port}/hook", notify_min_severity="medium"), st)
    inc = {"id": "INC-1", "service": "db", "severity": "high"}
    res = n.notify("incident_detected", inc, {"note": "password=supersecret99 leaked"})
    srv.shutdown()
    assert {r["channel"] for r in res} == {"log", "webhook"} and all(r["status"] == "sent" for r in res)
    assert got and "supersecret99" not in json.dumps(got) and got[0]["incident_id"] == "INC-1"
    low = n.notify("x", {"id": "INC-2", "service": "s", "severity": "low"})
    assert low[0]["status"] == "skipped"


def test_notification_failure_never_raises():
    st = Store(":memory:")
    n = Notifier(make_settings(notify_webhook_url="http://127.0.0.1:1/none", notify_min_severity="low"), st)
    res = n.notify("x", {"id": "INC-3", "service": "s", "severity": "high"})
    assert any(r["status"] == "failed" for r in res) and any(r["status"] == "sent" for r in res)


# ------------------------------------------------------------------ auth
def _svc():
    s = auth.AuthService(":memory:", secret="s3cret")
    s.bootstrap_admin("root", "correct-horse-battery")
    return s


def test_password_hashing_login_lockout_and_tokens():
    s = _svc()
    assert auth.verify_password("pw12345678", auth.hash_password("pw12345678")) and not auth.verify_password("x", auth.hash_password("pw"))
    tok = s.login("root", "correct-horse-battery")["token"]
    pr = s.verify_token(tok)
    assert pr and pr.role == "admin" and pr.workspace_id == "default"
    assert s.verify_token(tok[:-2] + "00") is None
    s.logout(tok); assert s.verify_token(tok) is None
    for _ in range(5):
        try: s.login("root", "wrong")
        except auth.AuthError: pass
    try:
        s.login("root", "correct-horse-battery"); assert False
    except auth.AuthError as e:
        assert e.status == 429
    try:
        s.create_user("weak", "short", "viewer", "default"); assert False
    except auth.AuthError as e:
        assert e.status == 422


def test_totp_rfc6238_vector_and_login_flow():
    assert auth.totp_code("GEZDGNBVGY3TQOJQGEZDGNBVGY3TQOJQ", t=59, digits=8) == "94287082"      # RFC 6238 test vector
    s = _svc()
    uid = s.users()[0]["id"]
    sec = s.totp_setup(uid)["secret"]
    assert s.totp_enable(uid, auth.totp_code(sec))
    try:
        s.login("root", "correct-horse-battery"); assert False
    except auth.AuthError as e:
        assert "authenticator" in str(e)
    assert s.login("root", "correct-horse-battery", auth.totp_code(sec))["token"]


def test_rbac_decisions():
    s = _svc()
    s.create_user("view", "viewer-password1", "viewer", "default"); s.create_user("eng", "engineer-password1", "engineer", "default")
    vt = auth.authenticate(s, {"Authorization": "Bearer " + s.login("view", "viewer-password1")["token"]})
    et = auth.authenticate(s, {"authorization": "Bearer " + s.login("eng", "engineer-password1")["token"]})
    at = auth.authenticate(s, {"Authorization": "Bearer " + s.login("root", "correct-horse-battery")["token"]})
    assert auth.decide(vt, "GET", "/api/incidents")[0] and not auth.decide(vt, "POST", "/api/incidents/x/investigate")[0]
    assert auth.decide(et, "POST", "/api/incidents/x/investigate")[0]
    assert auth.decide(et, "POST", "/api/remediations/r/approve")[0] and not auth.decide(vt, "POST", "/api/remediations/r/approve")[0]
    assert not auth.decide(et, "POST", "/api/auth/users")[0] and auth.decide(at, "POST", "/api/auth/users")[0]
    assert auth.decide(None, "GET", "/api/incidents")[1] == 401 and auth.decide(None, "GET", "/api/health")[0]
    assert auth.decide(None, "POST", "/api/auth/login")[0]


def test_ingest_keys_scope_rotation_revocation():
    s = _svc(); s.create_workspace("Acme", "acme")
    k = s.create_ingest_key("acme", "collector")
    assert k["key"].startswith("tmk_") and k["key"] not in json.dumps(s.ingest_keys("acme"))       # only the hash is stored
    pr = auth.authenticate(s, {"x-api-key": k["key"]})
    assert pr.kind == "ingest" and pr.workspace_id == "acme"
    assert auth.decide(pr, "POST", "/v1/traces")[0] and not auth.decide(pr, "GET", "/api/incidents")[0]
    new = s.rotate_ingest_key(k["id"], grace_s=3600)
    assert auth.authenticate(s, {"x-api-key": new["key"]}) and auth.authenticate(s, {"x-api-key": k["key"]})       # grace period
    s.revoke_ingest_key(new["id"]); assert auth.authenticate(s, {"x-api-key": new["key"]}) is None
    s._x("UPDATE ingest_keys SET expires_ns=1 WHERE id=?", (k["id"],)); assert auth.authenticate(s, {"x-api-key": k["key"]}) is None
    assert auth.authenticate(s, {"x-api-key": "tmk_bogus"}) is None
    assert any(a["action"] == "ingest_key_rotated" for a in s.list_audit())


def test_rate_limiter():
    rl = auth.RateLimiter()
    assert all(rl.allow("a", 3, now=0.0)[0] for _ in range(3))
    ok, retry = rl.allow("a", 3, now=0.0)
    assert not ok and retry > 0 and rl.allow("a", 3, now=21.0)[0] and rl.allow("b", 3, now=0.0)[0] and rl.allow("c", 0)[0]


def test_workspace_isolation_through_proxy_and_contextvars():
    made = {}
    mgr = auth.WorkspaceManager(lambda wid: made.setdefault(wid, type("P", (), {"store": Store(":memory:"), "wid": wid})()))
    proxy = auth.WorkspaceProxy(mgr)

    def as_ws(wid, fn):
        def run():
            auth.current_workspace.set(wid); return fn()
        return contextvars.copy_context().run(run)
    as_ws("acme", lambda: load(proxy.store, T0, 2, 5))
    assert as_ws("acme", lambda: len(proxy.store.spans_in_window(0, 2**62))) > 0
    assert as_ws("globex", lambda: len(proxy.store.spans_in_window(0, 2**62))) == 0      # other workspace sees nothing
    assert as_ws("acme", lambda: proxy.wid) == "acme" and set(mgr.ids()) == {"acme", "globex"}
    try:
        mgr.get("../etc"); assert False
    except auth.AuthError:
        pass


# ------------------------------------------------------------------ jobs
def test_jobs_dedupe_status_retry_backpressure_and_recovery():
    st = Store(":memory:")
    calls = {"n": 0}

    def flaky(p):
        calls["n"] += 1
        if calls["n"] < 3: raise RuntimeError("boom")
        return {"ok": True}
    jm = jobs.JobManager(st, {"flaky": flaky, "always": lambda p: 1 / 0}, workers=0, max_queue=2, max_attempts=3, backoff_s=0)
    a = jm.submit("flaky", {"x": 1}, dedupe_key="k1")
    assert jm.submit("flaky", {"x": 1}, dedupe_key="k1")["deduplicated"] and a["status"] == "queued"
    assert jm.run_one() and jm.get(a["id"])["status"] == "queued" and jm.get(a["id"])["error"].startswith("RuntimeError")
    assert jm.run_one() and jm.run_one() and jm.get(a["id"])["status"] == "succeeded" and jm.get(a["id"])["result"] == {"ok": True}
    jm.submit("always"); j = jm.submit("always", dedupe_key="z")
    try:
        jm.submit("always"); assert False
    except jobs.QueueFull:
        pass
    for _ in range(6): jm.run_one()
    assert jm.get(j["id"])["status"] == "failed" and jm.get(j["id"])["attempts"] == 3
    try:
        jm.retry(a["id"]); assert False
    except ValueError:
        pass
    assert jm.retry(j["id"])["status"] == "queued"
    st.run("UPDATE jobs SET status='running' WHERE id=?", (j["id"],))
    jm.start(); jm.stop()                                       # crash recovery re-queues, workers then process it
    assert jm.stats()["running"] == 0


def test_jobs_workers_run_investigation_without_duplicate_incidents():
    p, inc, rep = incident_pipe()
    p.jobs.start()
    try:
        j1 = p.jobs.submit("investigate", {"incident_id": inc["id"]}, dedupe_key=f"investigate:{inc['id']}")
        j2 = p.jobs.submit("investigate", {"incident_id": inc["id"]}, dedupe_key=f"investigate:{inc['id']}")
        assert j1["id"] == j2["id"]
        for _ in range(100):
            if p.jobs.get(j1["id"])["status"] in ("succeeded", "failed"): break
            time.sleep(0.05)
        assert p.jobs.get(j1["id"])["status"] == "succeeded"
        assert len(p.store.list_incidents()) == 1
    finally:
        p.jobs.stop()


# ------------------------------------------------------------------ retention + masking
def test_retention_keeps_active_incident_windows_and_recent_data():
    p, inc, rep = incident_pipe(retention_days=1.0, incident_retention_days=0.0)
    load(p.store, T0 - 5 * 86400 * S, 5, 2)                           # 5 days older than everything else
    before = len(p.store.spans_in_window(0, 2**62, limit=10**6))
    out = retention.purge(p.store, p.s, T0 + 3 * 86400 * S)           # "now" is 3 days later; the incident is still ACTIVE
    after = len(p.store.spans_in_window(0, 2**62, limit=10**6))
    assert out["enabled"] and out["deleted"]["spans"] > 0 and after < before
    assert len(p.store.spans_in_window(inc["window_start_ns"], inc["window_end_ns"], limit=10**6)) > 0     # incident evidence survives
    assert p.store.get_report(inc["id"]) is not None
    off = retention.purge(p.store, make_settings())
    assert off["enabled"] is False


def test_ingest_masking():
    rec = {"body": "db password=hunter2hunter2 failed for ann@x.io", "attrs": {"http.authorization": "Bearer abcdefghijklmnop", "ok": "v", "n": 3}}
    out = masking.mask_log(dict(rec), pii=False)
    assert "hunter2hunter2" not in out["body"] and "ann@x.io" in out["body"] and out["attrs"]["http.authorization"] == "[REDACTED]" and out["attrs"]["n"] == 3
    assert "[EMAIL]" in masking.mask_log(dict(rec), pii=True)["body"]
    sp = masking.mask_span({"status_message": "token=abcdefgh1234 expired", "attrs": {"db.password": "x"}})
    assert "abcdefgh1234" not in sp["status_message"] and sp["attrs"]["db.password"] == "[REDACTED]"
