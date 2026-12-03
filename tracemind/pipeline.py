"""Orchestrates: anomaly -> incident -> correlation -> graph -> RCA -> Graph-RAG/LLM -> report -> recommendations."""
from __future__ import annotations
import logging
import threading
import time
import uuid
from datetime import datetime, timezone

from . import ai
from . import evidence as ev
from . import explain as explain_mod
from . import graphrag, rca, retention
from . import lifecycle as lifecycle_mod
from .anomaly import SEV_RANK, AnomalyDetector
from .config import Settings
from .correlator import correlate
from .graph import make_graph
from .graph.builder import build_incident_graph
from .incident_memory import IncidentMemory, make_embedder
from .jobs import JobManager
from .notify import Notifier
from .llm import LLMClient
from .normalize import now_ns, ns_to_iso, percentile
from .prometheus import PrometheusClient
from .remediation import recommend
from .store import Store
from .vcs import VCSClient

log = logging.getLogger("tracemind.pipeline")
ACTIVE = ("detected", "investigating", "rca_complete", "rca_failed")


class Pipeline:
    def __init__(self, settings: Settings, store: Store | None = None, graph=None, llm: LLMClient | None = None):
        self.s = settings
        self.dataset = None
        self.store = store or Store(settings.db_path)
        if graph is None:
            self.graph, self.graph_info = make_graph(settings)
        else:
            self.graph, self.graph_info = graph, {"backend": graph.name, "fallback": False, "note": "injected"}
        self.llm = llm or LLMClient(settings.llm_base_url, settings.llm_model, settings.llm_api_key, settings.llm_timeout_s,
                                    settings.llm_auto_detect, settings.llm_json_mode)
        self.detector = AnomalyDetector(self.store, settings)
        self.prom = PrometheusClient(settings.prometheus_url)
        self.vcs = VCSClient(settings)
        self.started_ns = now_ns()
        self._lock = threading.RLock()
        self.memory = IncidentMemory(self.store, make_embedder(settings))      # resolved-incident memory (similar incidents)
        self.notifier = Notifier(settings, self.store)
        self.jobs = JobManager(self.store, {"investigate": lambda p: {"verdict": self.investigate(p["incident_id"])["verdict"]},
                                            "detect": lambda p: self.detect_and_investigate()},
                               workers=settings.jobs_workers, max_queue=settings.jobs_max_queue,
                               max_attempts=settings.jobs_max_attempts)
        self._last_retention = 0.0
        self.runtime = {"detector": {"runs": 0, "errors": 0, "last_run_ns": None, "last_error": ""},
                        "correlation": {"ok": 0, "failed": 0, "last_error": "", "last_ns": None},
                        "graph_rag": {"ok": 0, "failed": 0, "last_error": "", "last_ns": None},
                        "llm": {"ok": 0, "fallback": 0, "last_status": "", "last_ns": None}}

    # ------------------------------------------------------------------ detection
    def detect_and_investigate(self, now: int | None = None) -> dict:
        with self._lock:
            now = now or now_ns()
            rt = self.runtime["detector"]
            try:
                anomalies = self.detector.detect(now)
                rt["runs"] += 1; rt["last_run_ns"] = now_ns()
            except Exception as e:  # noqa: BLE001
                rt["errors"] += 1; rt["last_error"] = str(e)[:200]
                log.exception("detector failed")
                raise
            self._auto_resolve(now)
            active = [i for i in self.store.list_incidents() if i["status"] in ACTIVE and not i.get("analysis_source")
                      and now - i["detected_ns"] <= self.s.incident_cooldown_s * 1e9 + self.s.detect_window_s * 1e9]
            known = {(a["service"], a["type"]) for i in active for a in i["anomalies"]}
            fresh = [a for a in anomalies if (a["service"], a["type"]) not in known]
            touched = []
            for i in active:  # still anomalous -> keep incident alive
                if any((a["service"], a["type"]) in {(x["service"], x["type"]) for x in i["anomalies"]} for a in anomalies):
                    i["last_anomaly_ns"] = now
                    self.store.save_incident(i)
            if fresh:
                if active:
                    inc = max(active, key=lambda i: i["detected_ns"])
                    inc["anomalies"] += fresh
                    inc["window_end_ns"] = max(inc["window_end_ns"], now + int(self.s.window_after_s * 1e9))
                    inc["last_anomaly_ns"] = now
                    inc["severity"] = max([inc["severity"]] + [a["severity"] for a in fresh], key=SEV_RANK.get)
                    inc["status_history"].append({"status": "reinvestigating", "at": ns_to_iso(now_ns()),
                                                  "note": f"{len(fresh)} new anomaly(ies) joined"})
                    self.store.save_incident(inc)
                else:
                    inc = self._new_incident(fresh, now)
                touched.append(inc["id"])
            reports = [self.investigate(i) for i in touched]
            return {"anomalies_detected": len(anomalies), "new_anomalies": len(fresh),
                    "incidents_investigated": touched, "reports": len(reports)}

    def _new_incident(self, anomalies: list[dict], now: int) -> dict:
        top = sorted(anomalies, key=lambda a: (-SEV_RANK[a["severity"]], a["service"]))[0]
        iid = f"INC-{datetime.now(timezone.utc).strftime('%Y%m%d')}-{uuid.uuid4().hex[:5].upper()}"
        inc = {
            "id": iid, "created_ns": now_ns(), "created_at": ns_to_iso(now_ns()), "status": "detected",
            "severity": max((a["severity"] for a in anomalies), key=SEV_RANK.get), "service": top["service"],
            "detected_ns": now, "detected_at": ns_to_iso(now), "anomalies": anomalies, "last_anomaly_ns": now,
            "window_start_ns": min(a["window_start_ns"] for a in anomalies) - int(self.s.window_before_s * 1e9),
            "window_end_ns": now + int(self.s.window_after_s * 1e9),
            "window_start": None, "window_end": None,
            "anomaly_types": sorted({a["type"] for a in anomalies}),
            "status_history": [{"status": "detected", "at": ns_to_iso(now_ns()), "note": "created by anomaly detector"}],
        }
        lifecycle_mod.ensure(inc)
        self.store.save_incident(inc)
        return inc

    def notify(self, event: str, inc: dict, extra: dict | None = None):
        """Best-effort notification; external channels run in a thread so they can never slow the pipeline."""
        if inc.get("analysis_source"):
            return
        try:
            if len(self.notifier.channels) == 1:
                self.notifier.notify(event, inc, extra)
            else:
                threading.Thread(target=self.notifier.notify, args=(event, dict(inc), extra), daemon=True).start()
        except Exception:  # noqa: BLE001
            log.exception("notification failed")

    def _auto_resolve(self, now: int):
        if self.s.auto_resolve_s <= 0:
            return
        for i in self.store.list_incidents():
            if not i.get("analysis_source") and i["status"] in ("rca_complete", "rca_failed") and now - i.get("last_anomaly_ns", i["detected_ns"]) > self.s.auto_resolve_s * 1e9:
                self.set_status(i["id"], "resolved", "auto-resolved: no anomalies for %ds" % self.s.auto_resolve_s)

    def set_status(self, iid: str, status: str, note: str = "") -> dict | None:
        inc = self.store.get_incident(iid)
        if not inc:
            return None
        inc["status"] = status
        inc["status_history"].append({"status": status, "at": ns_to_iso(now_ns()), "note": note})
        if status == "resolved":
            inc["resolved_at"] = ns_to_iso(now_ns())
            lifecycle_mod.mark_resolved_by_pipeline(inc, note or "resolved")
        self.store.save_incident(inc)
        if status == "resolved":
            self.notify("incident_resolved", inc, {"note": note})
        try:
            if inc.get("analysis_source"):
                graph = self.store.get_analysis_graph(iid)
                if graph:
                    for n in graph["nodes"]:
                        if n["label"] == "Incident" and n["id"] == iid:
                            n["props"]["status"] = status
                    self.store.save_analysis_graph(iid, graph)
            else:
                self.graph.merge_node("Incident", iid, {"status": status})
        except Exception:  # noqa: BLE001
            log.warning("could not update incident status in graph")
        return inc

    # ------------------------------------------------------------------ investigation
    def investigate(self, inc_or_id) -> dict:
        inc = inc_or_id if isinstance(inc_or_id, dict) else self.store.get_incident(inc_or_id)
        if inc is None:
            raise KeyError("incident not found")
        steps: list[dict] = []
        started = now_ns()
        inc["status"] = "investigating"
        inc["window_start"], inc["window_end"] = ns_to_iso(inc["window_start_ns"]), ns_to_iso(inc["window_end_ns"])
        self.store.save_incident(inc)

        def step(name, fn):
            t = time.time()
            try:
                out = fn()
                steps.append({"step": name, "status": "ok", "ms": round((time.time() - t) * 1000)})
                return out
            except Exception as e:  # noqa: BLE001
                log.exception("investigation step %s failed", name)
                steps.append({"step": name, "status": "failed", "error": f"{type(e).__name__}: {e}"[:300],
                              "ms": round((time.time() - t) * 1000)})
                return None

        corr = step("correlate", lambda: correlate(self.store, inc, self.s))
        rt = self.runtime["correlation"]
        if corr is None:
            rt["failed"] += 1; rt["last_error"] = steps[-1]["error"]; rt["last_ns"] = now_ns()
            inc["status"] = "rca_failed"
            inc["status_history"].append({"status": "rca_failed", "at": ns_to_iso(now_ns()), "note": steps[-1]["error"]})
            self.store.save_incident(inc)
            report = {"incident_id": inc["id"], "verdict": "failed", "pipeline": steps,
                      "error": steps[-1]["error"], "generated_at": ns_to_iso(now_ns())}
            self.store.save_report(inc["id"], report, now_ns())
            return report
        rt["ok"] += 1; rt["last_ns"] = now_ns()

        # File and built-in lab runs use a fresh graph so historical/live edges cannot leak into RCA.
        scoped = bool(inc.get("analysis_source"))
        if scoped:
            from .graph import MemoryGraphStore
            analysis_graph = MemoryGraphStore()
        else:
            analysis_graph = self.graph
        graph_written = step("graph_build", lambda: build_incident_graph(analysis_graph, inc, corr))
        graph_ok = graph_written is not None
        res = step("rca_rank", lambda: rca.rank(inc, corr, self.s, analysis_graph if graph_ok else None))
        if res is None:
            inc["status"] = "rca_failed"; self.store.save_incident(inc)
            report = {"incident_id": inc["id"], "verdict": "failed", "pipeline": steps, "error": steps[-1]["error"],
                      "generated_at": ns_to_iso(now_ns())}
            self.store.save_report(inc["id"], report, now_ns())
            return report
        core = ev.build_core(inc, corr, res)
        rca_expl = step("rca_explain", lambda: explain_mod.build(core, res, corr))
        retrieval = step("graph_rag_retrieve", lambda: graphrag.retrieve(analysis_graph, inc, core, res)) if graph_ok else None
        gr = self.runtime["graph_rag"]
        if retrieval:
            gr["ok"] += 1; gr["last_ns"] = now_ns()
        else:
            gr["failed"] += 1; gr["last_ns"] = now_ns()
            gr["last_error"] = "graph unavailable" if not graph_ok else steps[-1].get("error", "")
        if retrieval and retrieval["unverified_evidence_ids"]:
            # evidence cited by the RCA fell outside the sampled graph: add those traces and re-retrieve
            extra = set()
            for eid in retrieval["unverified_evidence_ids"]:
                e = core["evidence_index"].get(eid, {})
                if e.get("trace_id"):
                    extra.add(e["trace_id"])
            if extra:
                gw2 = step("graph_build_extra_traces", lambda: build_incident_graph(analysis_graph, inc, corr, extra))
                if gw2:
                    graph_written = gw2
                    retrieval = step("graph_rag_retrieve_recheck", lambda: graphrag.retrieve(analysis_graph, inc, core, res)) or retrieval
        context = graphrag.build_context(inc, core, res, corr, retrieval)
        llm_on = self.llm.configured
        explained = {"source": "deterministic_template", "model": None, "rejected_claims": [],
                     "llm_status": ("pending: AI analysis is running in the background" if (llm_on and self.s.llm_async)
                                    else "not_configured: deterministic template used (no LLM was called)"),
                     "explanation": graphrag.deterministic_explanation(context, core, res)}
        if llm_on and not self.s.llm_async:
            explained = self._llm_explain(context, core, res, steps)

        # recommendations (keep existing approvals if re-investigating)
        existing = {(r["title"]): r for r in self.store.list_remediations(inc["id"])}
        recs = []
        for r in recommend(inc, core, res):
            old = existing.get(r["title"])
            recs.append(old or r)
            if not old:
                self.store.save_remediation(r)

        report = {
            "incident_id": inc["id"], "generated_at": ns_to_iso(now_ns()), "verdict": res["verdict"],
            "inconclusive_reason": res["inconclusive_reason"], "root_cause_service": core["root_cause_service"],
            "summary": explained["explanation"].get("summary", ""),
            "candidates": core["candidates"], "observations": core["observations"], "timeline": core["timeline"],
            "impacted_services": core["impacted_services"], "related_deployments": core["related_deployments"],
            "evidence_index": core["evidence_index"],
            "correlation": {"window": corr["window"], "quality": corr["quality"], "gaps": corr["gaps"],
                            "spans": len(corr["spans"]), "logs": len(corr["logs"]), "traces": len(corr["trace_ids"]),
                            "failing_traces": len(corr["failing_traces"]), "metrics": len(corr["metrics"]),
                            "edges": corr["edges"],
                            "log_link_methods": _count([v["method"] for v in corr["log_links"].values()])},
            "graph": {"status": "ok" if graph_ok else "error", "backend": analysis_graph.name,
                      "fallback": False if scoped else self.graph_info.get("fallback", False), "isolated": scoped, "written": graph_written,
                      "retrieval": ({k: retrieval[k] for k in ("subgraph_nodes", "subgraph_edges", "relationship_counts",
                                                                "unverified_evidence_ids", "dependency_paths")} if retrieval else None),
                      "topology_source": res["topology_source"]},
            "rca_explanation": rca_expl, "explanation": explained, "recommendations": recs,
            "evidence_vs_interpretation": ("observations/evidence_index are recorded telemetry; candidates[].explanation and "
                                           "explanation.* are interpretation"),
            "ai": {"status": "pending" if (llm_on and self.s.llm_async) else "disabled" if not llm_on else "running"},
            "ai_suggestions": [], "pipeline": steps, "duration_ms": round((now_ns() - started) / 1e6),
        }
        if llm_on and not self.s.llm_async:
            self._apply_ai(report, context, core, res)
        self.store.save_report(inc["id"], report, now_ns())
        if llm_on and self.s.llm_async:
            threading.Thread(target=self._ai_background, args=(inc["id"], report["generated_at"], context, core, res),
                             daemon=True, name=f"ai-{inc['id']}").start()
        inc["status"] = "rca_complete"
        inc["affected_services"] = res["affected_services"]
        inc["investigation"] = {"verdict": res["verdict"], "root_cause_service": core["root_cause_service"],
                                "finished_at": ns_to_iso(now_ns())}
        inc["status_history"].append({"status": "rca_complete", "at": ns_to_iso(now_ns()), "note": f"verdict={res['verdict']}"})
        lc = lifecycle_mod.ensure(inc)
        if lc["state"] == "detected":              # automated RCA finished: the incident is now under investigation
            lifecycle_mod.transition(inc, "investigating", "system", "automated RCA completed")
        first_note = not inc.get("notified_detected")
        inc["notified_detected"] = True
        self.store.save_incident(inc)
        if first_note and not scoped:
            self.notify("incident_detected", inc, {"note": f"verdict={res['verdict']}"
                                                   + (f", suspected {core['root_cause_service']}" if core["root_cause_service"] else "")})
        try:
            analysis_graph.merge_node("Incident", inc["id"], {"status": "rca_complete", "verdict": res["verdict"],
                                                         "root_cause_service": core["root_cause_service"] or "inconclusive"})
        except Exception:  # noqa: BLE001
            pass
        if scoped:
            self.store.save_analysis_graph(inc["id"], analysis_graph.incident_subgraph(inc["id"]))
        return report

    # ------------------------------------------------------------------ AI stage (Ollama / OpenAI-compatible)
    def _llm_explain(self, context, core, res, steps=None) -> dict:
        t = time.time()
        try:
            explained = graphrag.explain(self.llm, context, core, res)
        except Exception as e:  # noqa: BLE001
            explained = {"source": "deterministic_template", "model": None, "rejected_claims": [],
                         "llm_status": f"failed: {type(e).__name__}: {e}"[:300],
                         "explanation": graphrag.deterministic_explanation(context, core, res)}
        if steps is not None:
            steps.append({"step": "llm_explain", "status": "ok" if explained["source"] == "llm" else "fallback",
                          "ms": round((time.time() - t) * 1000)})
        lr = self.runtime["llm"]
        lr["last_status"] = explained["llm_status"]; lr["last_ns"] = now_ns()
        lr["ok" if explained["source"] == "llm" else "fallback"] += 1
        return explained

    def _apply_ai(self, report: dict, context: dict, core: dict, res: dict):
        """Mutates `report` with the LLM explanation and validated solution suggestions."""
        explained = report["explanation"] if report["explanation"]["source"] == "llm" else self._llm_explain(context, core, res)
        report["explanation"] = explained
        report["summary"] = explained["explanation"].get("summary", "") or report.get("summary", "")
        allowed = set(context["evidence"]) | {e for t in context["timeline"] for e in t["evidence_ids"]}
        sug = ai.suggest_solutions(self.llm, context, allowed) if explained["source"] == "llm" else \
            {"status": "skipped: LLM unavailable", "model": None, "suggestions": [], "rejected": []}
        report["ai_suggestions"] = sug["suggestions"]
        report["ai"] = {"status": "done" if explained["source"] == "llm" else "fallback", "model": explained.get("model"),
                        "suggestions_status": sug["status"], "suggestions_rejected": sug["rejected"]}
        for sg in sug["suggestions"]:     # also expose as (non-executable, approval-gated) recommendations
            title = "AI suggestion: " + sg["title"]
            if not any(r["title"] == title for r in report["recommendations"]):
                rem = {"id": f"REM-{uuid.uuid4().hex[:8]}", "incident_id": report["incident_id"], "title": title,
                       "description": sg["description"], "steps": sg["steps"], "source": "llm", "action_type": "investigate",
                       "service": report.get("root_cause_service"), "evidence_ids": sg["evidence_ids"], "risk": sg["risk"],
                       "requires_approval": True, "executable": False, "status": "proposed",
                       "uncertain": sg.get("uncertain", False), "needs_extra_review": sg.get("needs_extra_review", False),
                       "created_at": ns_to_iso(now_ns()), "history": []}
                self.store.save_remediation(rem); report["recommendations"].append(rem)

    def _ai_background(self, iid: str, token: str, context, core, res):
        try:
            report = self.store.get_report(iid)
            if not report or report.get("generated_at") != token:
                return
            report["ai"] = {"status": "running"}
            self.store.save_report(iid, report, now_ns())
            self._apply_ai(report, context, core, res)
            cur = self.store.get_report(iid)
            if cur and cur.get("generated_at") == token:      # not superseded by a re-investigation
                self.store.save_report(iid, report, now_ns())
        except Exception as e:  # noqa: BLE001
            log.exception("background AI stage failed")
            r = self.store.get_report(iid)
            if r and r.get("generated_at") == token:
                r["ai"] = {"status": f"failed: {type(e).__name__}: {e}"[:300]}
                self.store.save_report(iid, r, now_ns())

    # ------------------------------------------------------------------ views
    def analysis_now(self) -> int:
        return (self.dataset or {}).get("end_ns") or now_ns()

    def service_health(self, now: int | None = None) -> list[dict]:
        now = now or self.analysis_now()
        w = int(self.s.detect_window_s * 1e9)
        start = (self.dataset or {}).get("start_ns") or now - w
        cur = self.store.entry_span_stats(start, now + 1)
        active_by_svc: dict[str, list] = {}
        for i in self.store.list_incidents():
            if i["status"] in ACTIVE:
                for a in i["anomalies"]:
                    active_by_svc.setdefault(a["service"], []).append(i["id"])
        out = []
        for svc in self.store.services():
            st = cur.get(svc)
            last = self.store.last_seen(svc)
            row = {"service": svc, "requests": st["count"] if st else 0,
                   "error_rate": round(st["errors"] / st["count"], 4) if st and st["count"] else None,
                   "p95_ms": round(percentile(st["durations"], 0.95), 1) if st and st["count"] else None,
                   "last_seen": ns_to_iso(last) if last else None, "active_incidents": sorted(set(active_by_svc.get(svc, [])))}
            if row["active_incidents"]:
                row["status"] = "degraded"
            elif not st or not st["count"]:
                row["status"] = "no_recent_traffic"
            else:
                row["status"] = "healthy"
            if row["error_rate"] is not None and row["error_rate"] >= self.s.detect_error_rate:
                row["status"] = "failing"
            out.append(row)
        return out

    def overview(self) -> dict:
        incs = self.store.list_incidents()
        active = [i for i in incs if i["status"] in ACTIVE]
        anomalies = sorted((a | {"incident_id": i["id"]} for i in incs for a in i["anomalies"]),
                           key=lambda a: -a["detected_ns"])[:15]
        return {"incidents": {"total": len(incs), "active": len(active),
                              "resolved": sum(1 for i in incs if i["status"] == "resolved"),
                              "critical": sum(1 for i in active if i["severity"] == "critical"),
                              "critical_total": sum(1 for i in incs if i["severity"] == "critical")},
                "services": self.service_health(), "recent_anomalies": anomalies,
                "ingest": self.store.ingest_stats()}

    def health(self) -> dict:
        now = now_ns()
        ing = self.store.ingest_stats()

        def ingest(kind):
            r = ing.get(kind)
            if not r:
                return {"status": "no_data", "detail": f"no {kind} received yet", "accepted": 0, "rejected": 0}
            age = (now - (r["last_ns"] or 0)) / 1e9
            return {"status": "ok" if age < 120 else "idle", "accepted": r["accepted"], "rejected": r["rejected"],
                    "detail": f"last batch {age:.0f}s ago" + (f"; last error: {r['last_error']}" if r["last_error"] else "")}

        ok_db, db_detail = self.store.ping()
        ok_g, g_detail = self.graph.ping()
        ok_p, p_detail = self.prom.ping()
        ok_l, l_detail = self.llm.ping()
        ok_v, v_detail = self.vcs.ping()
        det = self.runtime["detector"]
        loop = self.s.detector_interval_s > 0
        comps = {
            "backend_api": {"status": "ok", "detail": f"uptime {(now - self.started_ns) / 1e9:.0f}s"},
            "database": {"status": "ok" if ok_db else "down", "detail": db_detail},
            "otlp_traces_ingestion": ingest("traces"),
            "log_ingestion": ingest("logs"),
            "otlp_metrics_ingestion": ingest("metrics"),
            "prometheus": {"status": "ok" if ok_p else ("not_configured" if not self.prom.configured else "down"), "detail": p_detail},
            "neo4j": {"status": ("ok" if ok_g and self.graph.name == "neo4j" else
                                 "degraded" if ok_g else "down"),
                      "detail": (g_detail if self.graph.name == "neo4j" else
                                 self.graph_info.get("note", g_detail)), "backend": self.graph.name,
                      "fallback": self.graph_info.get("fallback", False)},
            "correlation_engine": {"status": "failing" if self.runtime["correlation"]["failed"] and not self.runtime["correlation"]["ok"] else "ok",
                                   "detail": f"{self.runtime['correlation']['ok']} ok / {self.runtime['correlation']['failed']} failed"
                                             + (f"; last error: {self.runtime['correlation']['last_error']}" if self.runtime['correlation']['last_error'] else "")},
            "anomaly_detection": {"status": ("failing" if det["errors"] and not det["runs"] else "ok") if (loop or det["runs"]) else "disabled",
                                  "detail": f"{det['runs']} runs, {det['errors']} errors" + ("" if loop else "; background loop disabled")
                                            + (f"; last error: {det['last_error']}" if det["last_error"] else "")},
            "graph_rag": {"status": "failing" if self.runtime["graph_rag"]["failed"] and not self.runtime["graph_rag"]["ok"] else "ok",
                          "detail": f"{self.runtime['graph_rag']['ok']} ok / {self.runtime['graph_rag']['failed']} failed"},
            "llm": {"status": "ok" if ok_l else ("not_configured" if not self.llm.configured else "down"),
                    "detail": l_detail + ("; reports use deterministic template" if not ok_l else ""),
                    "last_explanation": self.runtime["llm"]["last_status"] or None},
            "vcs": {"status": "ok" if ok_v else ("not_configured" if not self.vcs.configured else "down"), "detail": v_detail},
        }
        overall = "ok" if all(c["status"] in ("ok", "no_data", "idle", "not_configured", "disabled") for c in comps.values()) else "degraded"
        return {"status": overall, "components": comps, "time": ns_to_iso(now), "version": "1.0.0"}

    # ------------------------------------------------------------------ background
    def loop(self, stop: threading.Event):
        last_prom = last_vcs = 0.0
        while not stop.wait(self.s.detector_interval_s):
            try:
                self.detect_and_investigate()
            except Exception:  # noqa: BLE001
                log.exception("detector loop error")
            try:
                if self.s.retention_days > 0 and time.time() - self._last_retention > 3600:
                    self._last_retention = time.time(); retention.purge(self.store, self.s)
            except Exception:  # noqa: BLE001
                log.exception("retention error")
            try:
                if self.prom.configured and time.time() - last_prom > 15:
                    last_prom = time.time(); self.prom.collect(self.store)
                if self.vcs.configured and time.time() - last_vcs > 120:
                    last_vcs = time.time(); self.vcs.sync(self.store, now_ns() - int(3600e9))
            except Exception:  # noqa: BLE001
                log.exception("collector error")


def _count(items):
    out: dict[str, int] = {}
    for i in items:
        out[i] = out.get(i, 0) + 1
    return out
