"""Durable background jobs (SQLite-backed, in-process workers) for correlation / RCA / LLM work.

Properties (each covered by tests/test_jobs_retention.py):
  * job status is queryable (`queued|running|succeeded|failed`) and failed jobs can be retried safely;
  * idempotency: a job with the same `dedupe_key` that is still queued/running is returned, not duplicated;
  * backpressure: submit() raises QueueFull when too many jobs are waiting (HTTP layer answers 429);
  * crash recovery: jobs left `running` by a dead process are re-queued at start-up;
  * bounded retries with exponential backoff.
The interface (submit/get/list/retry) is deliberately small so a Redis Streams / Kafka implementation can replace the
SQLite queue if measured load warrants it. Nothing here changes the telemetry store.
"""
from __future__ import annotations
import json
import logging
import threading
import time
import uuid

from .normalize import now_ns

log = logging.getLogger("tracemind.jobs")


class QueueFull(Exception):
    pass


class JobManager:
    def __init__(self, store, handlers: dict, workers: int = 2, max_queue: int = 200, max_attempts: int = 3,
                 backoff_s: float = 2.0):
        self.store, self.handlers = store, handlers
        self.n_workers, self.max_queue, self.max_attempts, self.backoff_s = workers, max_queue, max_attempts, backoff_s
        self._wake, self._stop = threading.Event(), threading.Event()
        self._threads: list[threading.Thread] = []

    # ---------------------------------------------------------------- lifecycle
    def start(self):
        n = self.store.run("UPDATE jobs SET status='queued', updated_ns=? WHERE status='running'", (now_ns(),))
        if n:
            log.warning("re-queued %d job(s) interrupted by a previous shutdown", n)
        for i in range(self.n_workers):
            t = threading.Thread(target=self._loop, daemon=True, name=f"tracemind-job-{i}")
            t.start(); self._threads.append(t)
        self._wake.set()

    def stop(self):
        self._stop.set(); self._wake.set()
        for t in self._threads:
            t.join(timeout=3)
        self._threads.clear()

    # ---------------------------------------------------------------- API
    def submit(self, kind: str, payload: dict | None = None, dedupe_key: str | None = None) -> dict:
        if kind not in self.handlers:
            raise ValueError(f"unknown job kind {kind!r}")
        if dedupe_key:
            ex = self.store.query("SELECT * FROM jobs WHERE dedupe_key=? AND status IN ('queued','running') LIMIT 1", (dedupe_key,))
            if ex:
                return {**self._view(ex[0]), "deduplicated": True}
        depth = self.store.query("SELECT COUNT(*) c FROM jobs WHERE status='queued'")[0]["c"]
        if depth >= self.max_queue:
            raise QueueFull(f"{depth} jobs already queued (limit {self.max_queue})")
        jid = f"job-{uuid.uuid4().hex[:10]}"
        t = now_ns()
        self.store.run("INSERT INTO jobs(id,kind,dedupe_key,status,attempts,payload,created_ns,updated_ns,run_after_ns) "
                       "VALUES(?,?,?,?,0,?,?,?,0)", (jid, kind, dedupe_key, "queued", json.dumps(payload or {}), t, t))
        self._wake.set()
        return self.get(jid)

    def get(self, jid: str) -> dict | None:
        r = self.store.query("SELECT * FROM jobs WHERE id=?", (jid,))
        return self._view(r[0]) if r else None

    def list(self, status: str | None = None, limit: int = 100) -> list[dict]:
        if status:
            rows = self.store.query("SELECT * FROM jobs WHERE status=? ORDER BY created_ns DESC LIMIT ?", (status, limit))
        else:
            rows = self.store.query("SELECT * FROM jobs ORDER BY created_ns DESC LIMIT ?", (limit,))
        return [self._view(r) for r in rows]

    def retry(self, jid: str) -> dict:
        j = self.get(jid)
        if not j:
            raise KeyError(jid)
        if j["status"] != "failed":
            raise ValueError(f"only failed jobs can be retried (job is {j['status']})")
        self.store.run("UPDATE jobs SET status='queued', attempts=0, error=NULL, run_after_ns=0, updated_ns=? WHERE id=? AND status='failed'",
                       (now_ns(), jid))
        self._wake.set()
        return self.get(jid)

    def stats(self) -> dict:
        rows = self.store.query("SELECT status, COUNT(*) c FROM jobs GROUP BY status")
        d = {r["status"]: r["c"] for r in rows}
        return {"queued": d.get("queued", 0), "running": d.get("running", 0), "succeeded": d.get("succeeded", 0),
                "failed": d.get("failed", 0), "max_queue": self.max_queue, "workers": self.n_workers}

    # ---------------------------------------------------------------- internals
    @staticmethod
    def _view(r: dict) -> dict:
        return {"id": r["id"], "kind": r["kind"], "status": r["status"], "attempts": r["attempts"], "error": r["error"],
                "payload": json.loads(r["payload"] or "{}"), "result": json.loads(r["result"]) if r["result"] else None,
                "created_ns": r["created_ns"], "updated_ns": r["updated_ns"]}

    def _claim(self) -> dict | None:
        rows = self.store.query("SELECT * FROM jobs WHERE status='queued' AND run_after_ns<=? ORDER BY created_ns LIMIT 1", (now_ns(),))
        if not rows:
            return None
        r = rows[0]
        if self.store.run("UPDATE jobs SET status='running', attempts=attempts+1, updated_ns=? WHERE id=? AND status='queued'",
                          (now_ns(), r["id"])) != 1:
            return None                                     # another worker claimed it
        r["attempts"] += 1
        return r

    def run_one(self) -> bool:
        """Claim and execute one due job synchronously (used by workers and by tests). Returns True if one ran."""
        job = self._claim()
        if not job:
            return False
        try:
            out = self.handlers[job["kind"]](json.loads(job["payload"] or "{}"))
            self.store.run("UPDATE jobs SET status='succeeded', result=?, error=NULL, updated_ns=? WHERE id=?",
                           (json.dumps(out, default=str)[:20000], now_ns(), job["id"]))
        except Exception as e:  # noqa: BLE001
            msg = f"{type(e).__name__}: {e}"[:300]
            if job["attempts"] < self.max_attempts:
                delay = int(self.backoff_s * (2 ** (job["attempts"] - 1)) * 1e9)
                self.store.run("UPDATE jobs SET status='queued', error=?, run_after_ns=?, updated_ns=? WHERE id=?",
                               (msg, now_ns() + delay, now_ns(), job["id"]))
            else:
                self.store.run("UPDATE jobs SET status='failed', error=?, updated_ns=? WHERE id=?", (msg, now_ns(), job["id"]))
            log.warning("job %s (%s) attempt %d failed: %s", job["id"], job["kind"], job["attempts"], msg)
        return True

    def _loop(self):
        while not self._stop.is_set():
            try:
                if not self.run_one():
                    self._wake.wait(timeout=1.0); self._wake.clear()
            except Exception:  # noqa: BLE001
                log.exception("job worker error"); time.sleep(1)
