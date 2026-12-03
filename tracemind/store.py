"""SQLite telemetry + incident store. All queries are parameterised."""
from __future__ import annotations
import json
import sqlite3
import threading
from typing import Any

from .normalize import span_is_error

SCHEMA = """
CREATE TABLE IF NOT EXISTS spans(
  trace_id TEXT NOT NULL, span_id TEXT NOT NULL, parent_span_id TEXT, service TEXT NOT NULL,
  name TEXT, kind TEXT, start_ns INTEGER NOT NULL, end_ns INTEGER NOT NULL, duration_ms REAL,
  status_code TEXT, status_message TEXT, http_status INTEGER, attrs TEXT, events TEXT,
  simulated INTEGER DEFAULT 0, PRIMARY KEY(trace_id, span_id));
CREATE INDEX IF NOT EXISTS ix_spans_time ON spans(start_ns);
CREATE INDEX IF NOT EXISTS ix_spans_svc ON spans(service, start_ns);
CREATE TABLE IF NOT EXISTS logs(
  id TEXT PRIMARY KEY, ts_ns INTEGER NOT NULL, service TEXT NOT NULL, severity TEXT, body TEXT,
  trace_id TEXT, span_id TEXT, attrs TEXT, simulated INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_logs_time ON logs(ts_ns);
CREATE TABLE IF NOT EXISTS metrics(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ns INTEGER NOT NULL, service TEXT NOT NULL, name TEXT NOT NULL,
  value REAL, labels TEXT, source TEXT, simulated INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_metrics_time ON metrics(ts_ns);
CREATE TABLE IF NOT EXISTS deployments(
  id TEXT PRIMARY KEY, service TEXT NOT NULL, ts_ns INTEGER NOT NULL, version TEXT, commit_sha TEXT,
  description TEXT, source TEXT, simulated INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS commits(
  sha TEXT PRIMARY KEY, repo TEXT, service TEXT, ts_ns INTEGER NOT NULL, author TEXT, message TEXT,
  url TEXT, source TEXT, simulated INTEGER DEFAULT 0);
CREATE TABLE IF NOT EXISTS incidents(
  id TEXT PRIMARY KEY, created_ns INTEGER NOT NULL, status TEXT, severity TEXT, service TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS analysis_inputs(
  incident_id TEXT PRIMARY KEY, data TEXT NOT NULL, graph TEXT);
CREATE TABLE IF NOT EXISTS reports(incident_id TEXT PRIMARY KEY, updated_ns INTEGER, data TEXT);
CREATE TABLE IF NOT EXISTS remediations(
  id TEXT PRIMARY KEY, incident_id TEXT, status TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS ingest_stats(kind TEXT PRIMARY KEY, accepted INTEGER DEFAULT 0,
  rejected INTEGER DEFAULT 0, last_ns INTEGER, last_error TEXT);
CREATE TABLE IF NOT EXISTS incident_memory(
  incident_id TEXT PRIMARY KEY, saved_ns INTEGER, method TEXT, embedding TEXT, data TEXT);
CREATE TABLE IF NOT EXISTS audit_log(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ns INTEGER NOT NULL, actor TEXT, action TEXT NOT NULL,
  subject TEXT, detail TEXT);
CREATE INDEX IF NOT EXISTS ix_audit_subject ON audit_log(subject, ts_ns);
CREATE TABLE IF NOT EXISTS jobs(
  id TEXT PRIMARY KEY, kind TEXT NOT NULL, dedupe_key TEXT, status TEXT NOT NULL, attempts INTEGER DEFAULT 0,
  payload TEXT, result TEXT, error TEXT, created_ns INTEGER, updated_ns INTEGER, run_after_ns INTEGER DEFAULT 0);
CREATE INDEX IF NOT EXISTS ix_jobs_status ON jobs(status, run_after_ns);
CREATE TABLE IF NOT EXISTS notifications(
  id INTEGER PRIMARY KEY AUTOINCREMENT, ts_ns INTEGER, incident_id TEXT, channel TEXT, status TEXT, detail TEXT);
"""


def _j(v: Any) -> str:
    return json.dumps(v, default=str)


class Store:
    def __init__(self, path: str = ":memory:"):
        self.path = path
        self._lock = threading.RLock()
        self._conn = sqlite3.connect(path, check_same_thread=False)
        self._conn.row_factory = sqlite3.Row
        if path != ":memory:":
            self._conn.execute("PRAGMA journal_mode=WAL")
        self._conn.executescript(SCHEMA)
        self._conn.commit()

    def close(self):
        with self._lock:
            self._conn.close()

    def ping(self) -> tuple[bool, str]:
        try:
            with self._lock:
                self._conn.execute("SELECT 1").fetchone()
            return True, f"sqlite:{self.path}"
        except Exception as e:  # noqa: BLE001
            return False, str(e)

    def reset(self):
        with self._lock:
            for t in ("spans", "logs", "metrics", "deployments", "commits", "incidents",
                      "reports", "remediations", "ingest_stats", "incident_memory", "audit_log", "jobs",
                      "notifications", "analysis_inputs"):
                self._conn.execute(f"DELETE FROM {t}")
            self._conn.commit()

    def _rows(self, sql: str, params: tuple = ()) -> list[sqlite3.Row]:
        with self._lock:
            return self._conn.execute(sql, params).fetchall()

    # ---------------- generic helpers for the roadmap modules (lifecycle, jobs, memory, audit) ----------------
    def run(self, sql: str, params: tuple = ()) -> int:
        """Execute one parameterised write statement and commit. Returns rowcount."""
        with self._lock:
            cur = self._conn.execute(sql, params)
            self._conn.commit()
            return cur.rowcount

    def query(self, sql: str, params: tuple = ()) -> list[dict]:
        return [dict(r) for r in self._rows(sql, params)]

    def audit(self, actor: str, action: str, subject: str = "", detail: dict | str | None = None, ts_ns: int | None = None):
        import time
        self.run("INSERT INTO audit_log(ts_ns,actor,action,subject,detail) VALUES(?,?,?,?,?)",
                 (ts_ns or time.time_ns(), actor, action, subject, detail if isinstance(detail, str) else _j(detail or {})))

    def audit_for(self, subject: str, limit: int = 200) -> list[dict]:
        rows = self.query("SELECT * FROM audit_log WHERE subject=? ORDER BY id DESC LIMIT ?", (subject, limit))
        for r in rows:
            try:
                r["detail"] = json.loads(r["detail"])
            except (TypeError, ValueError):
                pass
        return rows

    # ---------------- retention ----------------
    def purge_before(self, cutoff_ns: int, protected: list[tuple[int, int]] | None = None) -> dict:
        """Delete raw telemetry older than cutoff_ns EXCEPT rows that fall inside a protected [start,end] window
        (windows of incidents that must stay explainable). Returns deleted row counts."""
        out = {}
        prot = protected or []
        for table, col in (("spans", "start_ns"), ("logs", "ts_ns"), ("metrics", "ts_ns")):
            sql, p = f"DELETE FROM {table} WHERE {col} < ?", [cutoff_ns]
            for a, b in prot:
                sql += f" AND NOT ({col} >= ? AND {col} <= ?)"; p += [a, b]
            out[table] = self.run(sql, tuple(p))
        return out

    # ---------------- ingest ----------------
    def record_ingest(self, kind: str, accepted: int, rejected: int, last_error: str = "", ts_ns: int = 0):
        with self._lock:
            self._conn.execute(
                "INSERT INTO ingest_stats(kind,accepted,rejected,last_ns,last_error) VALUES(?,?,?,?,?) "
                "ON CONFLICT(kind) DO UPDATE SET accepted=accepted+excluded.accepted, "
                "rejected=rejected+excluded.rejected, last_ns=excluded.last_ns, "
                "last_error=CASE WHEN excluded.last_error<>'' THEN excluded.last_error ELSE last_error END",
                (kind, accepted, rejected, ts_ns, last_error))
            self._conn.commit()

    def ingest_stats(self) -> dict:
        return {r["kind"]: dict(r) for r in self._rows("SELECT * FROM ingest_stats")}

    def insert_spans(self, spans: list[dict]) -> int:
        n = 0
        with self._lock:
            for s in spans:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO spans VALUES(?,?,?,?,?,?,?,?,?,?,?,?,?,?,?)",
                    (s["trace_id"], s["span_id"], s["parent_span_id"], s["service"], s["name"], s["kind"],
                     s["start_ns"], s["end_ns"], s["duration_ms"], s["status_code"], s["status_message"],
                     s["http_status"], _j(s["attrs"]), _j(s["events"]), int(s["simulated"])))
                n += cur.rowcount
            self._conn.commit()
        return n

    def insert_logs(self, logs: list[dict]) -> int:
        n = 0
        with self._lock:
            for l in logs:
                cur = self._conn.execute(
                    "INSERT OR IGNORE INTO logs VALUES(?,?,?,?,?,?,?,?,?)",
                    (l["id"], l["ts_ns"], l["service"], l["severity"], l["body"], l["trace_id"],
                     l["span_id"], _j(l["attrs"]), int(l["simulated"])))
                n += cur.rowcount
            self._conn.commit()
        return n

    def insert_metrics(self, metrics: list[dict]) -> int:
        with self._lock:
            for m in metrics:
                self._conn.execute(
                    "INSERT INTO metrics(ts_ns,service,name,value,labels,source,simulated) VALUES(?,?,?,?,?,?,?)",
                    (m["ts_ns"], m["service"], m["name"], m["value"], _j(m["labels"]), m["source"],
                     int(m["simulated"])))
            self._conn.commit()
        return len(metrics)

    # ---------------- reads ----------------
    @staticmethod
    def _span(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["attrs"] = json.loads(d["attrs"] or "{}")
        d["events"] = json.loads(d["events"] or "[]")
        d["simulated"] = bool(d["simulated"])
        d["is_error"] = span_is_error(d)
        return d

    @staticmethod
    def _log(r: sqlite3.Row) -> dict:
        d = dict(r)
        d["attrs"] = json.loads(d["attrs"] or "{}")
        d["simulated"] = bool(d["simulated"])
        return d

    def spans_in_window(self, t0: int, t1: int, service: str | None = None, limit: int = 20000) -> list[dict]:
        sql, p = "SELECT * FROM spans WHERE start_ns>=? AND start_ns<=?", [t0, t1]
        if service:
            sql += " AND service=?"; p.append(service)
        sql += " ORDER BY start_ns LIMIT ?"; p.append(limit)
        return [self._span(r) for r in self._rows(sql, tuple(p))]

    def spans_for_trace(self, trace_id: str) -> list[dict]:
        return [self._span(r) for r in self._rows(
            "SELECT * FROM spans WHERE trace_id=? ORDER BY start_ns", (trace_id,))]

    def spans_by_trace_ids(self, ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            out += [self._span(r) for r in self._rows(
                f"SELECT * FROM spans WHERE trace_id IN ({q}) ORDER BY start_ns", tuple(chunk))]
        return out

    def logs_in_window(self, t0: int, t1: int, service: str | None = None, limit: int = 20000) -> list[dict]:
        sql, p = "SELECT * FROM logs WHERE ts_ns>=? AND ts_ns<=?", [t0, t1]
        if service:
            sql += " AND service=?"; p.append(service)
        sql += " ORDER BY ts_ns LIMIT ?"; p.append(limit)
        return [self._log(r) for r in self._rows(sql, tuple(p))]

    def logs_by_trace_ids(self, ids: list[str]) -> list[dict]:
        out: list[dict] = []
        for i in range(0, len(ids), 500):
            chunk = ids[i:i + 500]
            q = ",".join("?" * len(chunk))
            out += [self._log(r) for r in self._rows(
                f"SELECT * FROM logs WHERE trace_id IN ({q}) ORDER BY ts_ns", tuple(chunk))]
        return out

    def metrics_in_window(self, t0: int, t1: int, service: str | None = None) -> list[dict]:
        sql, p = "SELECT * FROM metrics WHERE ts_ns>=? AND ts_ns<=?", [t0, t1]
        if service:
            sql += " AND service=?"; p.append(service)
        sql += " ORDER BY ts_ns LIMIT 20000"
        out = []
        for r in self._rows(sql, tuple(p)):
            d = dict(r); d["labels"] = json.loads(d["labels"] or "{}"); d["simulated"] = bool(d["simulated"])
            out.append(d)
        return out

    def entry_span_stats(self, t0: int, t1: int) -> dict[str, dict]:
        """Per-service request stats over SERVER spans (RED metrics derived from traces)."""
        res: dict[str, dict] = {}
        for r in self._rows(
                "SELECT service,duration_ms,status_code,http_status FROM spans "
                "WHERE kind='SERVER' AND start_ns>=? AND start_ns<?", (t0, t1)):
            s = res.setdefault(r["service"], {"count": 0, "errors": 0, "durations": []})
            s["count"] += 1
            s["durations"].append(r["duration_ms"] or 0.0)
            if r["status_code"] == "ERROR" or (r["http_status"] is not None and r["http_status"] >= 500):
                s["errors"] += 1
        return res

    def spans_with_attrs(self, t0: int, t1: int, keys: list[str], limit: int = 60000) -> list[dict]:
        """SERVER spans whose attributes mention any of `keys` (used for per-customer analysis)."""
        if not keys:
            return []
        cond = " OR ".join("attrs LIKE ?" for _ in keys)
        sql = (f"SELECT * FROM spans WHERE kind='SERVER' AND start_ns>=? AND start_ns<=? AND ({cond}) "
               "ORDER BY start_ns LIMIT ?")
        return [self._span(r) for r in self._rows(sql, (t0, t1, *[f'%"{k}"%' for k in keys], limit))]

    def recent_logs(self, since_ns: int, min_sev: tuple = ("WARN", "ERROR", "FATAL"), limit: int = 25) -> list[dict]:
        q = ",".join("?" * len(min_sev))
        return [self._log(r) for r in self._rows(
            f"SELECT * FROM logs WHERE ts_ns>=? AND severity IN ({q}) ORDER BY ts_ns DESC LIMIT ?",
            (since_ns, *min_sev, limit))]

    def operation_stats(self, t0: int, t1: int) -> list[dict]:
        """Per (service, operation) request/error/latency stats over SERVER spans."""
        res: dict[tuple, dict] = {}
        for r in self._rows("SELECT service,name,duration_ms,status_code,http_status,simulated FROM spans "
                            "WHERE kind='SERVER' AND start_ns>=? AND start_ns<=?", (t0, t1)):
            d = res.setdefault((r["service"], r["name"]), {"service": r["service"], "operation": r["name"], "count": 0,
                                                            "errors": 0, "durations": [], "simulated": bool(r["simulated"])})
            d["count"] += 1; d["durations"].append(r["duration_ms"] or 0.0)
            if r["status_code"] == "ERROR" or (r["http_status"] is not None and r["http_status"] >= 500):
                d["errors"] += 1
        return list(res.values())

    def service_sources(self) -> dict[str, dict]:
        """For each service: first/last seen and whether its telemetry is simulated or live."""
        out = {}
        for r in self._rows("SELECT service, MIN(start_ns) f, MAX(start_ns) l, MAX(simulated) sim, MIN(simulated) simmin, COUNT(*) n "
                            "FROM spans GROUP BY service"):
            out[r["service"]] = {"first_seen_ns": r["f"], "last_seen_ns": r["l"], "spans": r["n"],
                                 "origin": "simulated" if r["simmin"] == 1 else "mixed" if r["sim"] == 1 else "live"}
        return out

    def count_since(self, table: str, col: str, since_ns: int) -> int:
        assert table in ("spans", "logs", "metrics") and col in ("start_ns", "ts_ns")
        return self._rows(f"SELECT COUNT(*) c FROM {table} WHERE {col}>=?", (since_ns,))[0]["c"]

    def services(self) -> list[str]:
        names = {r[0] for r in self._rows("SELECT DISTINCT service FROM spans")}
        names |= {r[0] for r in self._rows("SELECT DISTINCT service FROM logs")}
        names |= {r[0] for r in self._rows("SELECT DISTINCT service FROM metrics")}
        return sorted(names)

    def last_seen(self, service: str) -> int | None:
        r = self._rows("SELECT MAX(start_ns) m FROM spans WHERE service=?", (service,))
        return r[0]["m"] if r else None

    def dependency_edges(self, t0: int, t1: int) -> list[dict]:
        """Cross-service parent->child edges derived from traces."""
        rows = self._rows(
            "SELECT p.service AS caller, c.service AS callee, COUNT(*) AS calls, "
            "SUM(CASE WHEN c.status_code='ERROR' OR c.http_status>=500 THEN 1 ELSE 0 END) AS errors "
            "FROM spans c JOIN spans p ON c.trace_id=p.trace_id AND c.parent_span_id=p.span_id "
            "WHERE c.service<>p.service AND c.start_ns>=? AND c.start_ns<=? GROUP BY p.service,c.service",
            (t0, t1))
        return [dict(r) for r in rows]

    # ---------------- deployments / commits ----------------
    def upsert_deployment(self, d: dict):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO deployments VALUES(?,?,?,?,?,?,?,?)",
                (d["id"], d["service"], d["ts_ns"], d.get("version"), d.get("commit_sha"),
                 d.get("description"), d.get("source", "api"), int(d.get("simulated", False))))
            self._conn.commit()

    def deployments_in_window(self, t0: int, t1: int) -> list[dict]:
        return [dict(r) | {"simulated": bool(r["simulated"])} for r in self._rows(
            "SELECT * FROM deployments WHERE ts_ns>=? AND ts_ns<=? ORDER BY ts_ns", (t0, t1))]

    def list_deployments(self, limit: int = 200) -> list[dict]:
        return [dict(r) | {"simulated": bool(r["simulated"])} for r in self._rows(
            "SELECT * FROM deployments ORDER BY ts_ns DESC LIMIT ?", (limit,))]

    def upsert_commit(self, c: dict):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO commits VALUES(?,?,?,?,?,?,?,?,?)",
                (c["sha"], c.get("repo"), c.get("service"), c["ts_ns"], c.get("author"), c.get("message"),
                 c.get("url"), c.get("source", "api"), int(c.get("simulated", False))))
            self._conn.commit()

    def get_commit(self, sha: str) -> dict | None:
        r = self._rows("SELECT * FROM commits WHERE sha=?", (sha,))
        return dict(r[0]) if r else None

    def commits_in_window(self, t0: int, t1: int) -> list[dict]:
        return [dict(r) for r in self._rows(
            "SELECT * FROM commits WHERE ts_ns>=? AND ts_ns<=? ORDER BY ts_ns", (t0, t1))]

    # ---------------- incidents / reports / remediations ----------------
    def save_incident(self, inc: dict):
        with self._lock:
            self._conn.execute(
                "INSERT OR REPLACE INTO incidents VALUES(?,?,?,?,?,?)",
                (inc["id"], inc["created_ns"], inc["status"], inc["severity"], inc["service"], _j(inc)))
            self._conn.commit()

    def get_incident(self, iid: str) -> dict | None:
        r = self._rows("SELECT data FROM incidents WHERE id=?", (iid,))
        return json.loads(r[0]["data"]) if r else None

    def list_incidents(self, status=None, severity=None, service=None, limit=500) -> list[dict]:
        sql, p = "SELECT data FROM incidents WHERE 1=1", []
        for col, val in (("status", status), ("severity", severity), ("service", service)):
            if val:
                sql += f" AND {col}=?"; p.append(val)
        sql += " ORDER BY created_ns DESC LIMIT ?"; p.append(limit)
        return [json.loads(r["data"]) for r in self._rows(sql, tuple(p))]

    def save_analysis_input(self, iid: str, data: dict):
        self.run("INSERT OR REPLACE INTO analysis_inputs(incident_id,data) VALUES(?,?)", (iid, _j(data)))

    def get_analysis_input(self, iid: str) -> dict | None:
        rows = self._rows("SELECT data FROM analysis_inputs WHERE incident_id=?", (iid,))
        return json.loads(rows[0]["data"]) if rows else None

    def save_analysis_graph(self, iid: str, graph: dict):
        self.run("UPDATE analysis_inputs SET graph=? WHERE incident_id=?", (_j(graph), iid))

    def get_analysis_graph(self, iid: str) -> dict | None:
        rows = self._rows("SELECT graph FROM analysis_inputs WHERE incident_id=?", (iid,))
        return json.loads(rows[0]["graph"]) if rows and rows[0]["graph"] else None

    def save_report(self, iid: str, report: dict, ts_ns: int):
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO reports VALUES(?,?,?)", (iid, ts_ns, _j(report)))
            self._conn.commit()

    def get_report(self, iid: str) -> dict | None:
        r = self._rows("SELECT data FROM reports WHERE incident_id=?", (iid,))
        return json.loads(r[0]["data"]) if r else None

    def save_remediation(self, rem: dict):
        with self._lock:
            self._conn.execute("INSERT OR REPLACE INTO remediations VALUES(?,?,?,?)",
                               (rem["id"], rem["incident_id"], rem["status"], _j(rem)))
            self._conn.commit()

    def get_remediation(self, rid: str) -> dict | None:
        r = self._rows("SELECT data FROM remediations WHERE id=?", (rid,))
        return json.loads(r[0]["data"]) if r else None

    def list_remediations(self, incident_id: str | None = None) -> list[dict]:
        if incident_id:
            rows = self._rows("SELECT data FROM remediations WHERE incident_id=?", (incident_id,))
        else:
            rows = self._rows("SELECT data FROM remediations")
        return [json.loads(r["data"]) for r in rows]
