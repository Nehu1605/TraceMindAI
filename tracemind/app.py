"""FastAPI backend: OTLP ingestion, incident/RCA APIs, remediation approvals, and the static dashboard."""
from __future__ import annotations
import dataclasses
import gzip
import hmac
import logging
import os
import threading
import tempfile
from contextvars import ContextVar
import uuid
from contextlib import asynccontextmanager
from pathlib import Path

from fastapi import FastAPI, HTTPException, Request
from fastapi.responses import FileResponse, JSONResponse
from fastapi.staticfiles import StaticFiles
from pydantic import BaseModel, Field

from . import ai, auth as authmod, chaos, churn, evaluation, file_ingest, forecast as forecastmod, graph_analysis, lifecycle as lc_mod
from . import live as livemod, masking, otlp, predict, remediation, retention, lab_simulation
from starlette.concurrency import run_in_threadpool
from .jobs import QueueFull
from .config import Settings
from .correlator import correlate
from .normalize import now_ns, ns_to_iso, to_ns
from .pipeline import Pipeline

log = logging.getLogger("tracemind.api")
STATIC = Path(__file__).parent / "static"
MAX_BODY = 20 * 1024 * 1024


class DeploymentIn(BaseModel):
    service: str = Field(min_length=1, max_length=200)
    version: str | None = None
    commit_sha: str | None = None
    timestamp: str | float | int | None = None
    description: str | None = None
    id: str | None = None
    simulated: bool = False
    commit_message: str | None = None
    commit_author: str | None = None


class ApprovalIn(BaseModel):
    actor: str = Field(min_length=1, max_length=100)
    note: str = ""


class ModelIn(BaseModel):
    model: str = Field(min_length=1, max_length=200)


class ChaosIn(BaseModel):
    service: str = Field(min_length=1, max_length=100)
    mode: str = Field(min_length=1, max_length=40)
    delay_ms: int | None = None
    rate: float | None = None


class LogLine(BaseModel):
    timestamp: str | float | int | None = None
    level: str | None = None
    message: str | None = None
    body: str | None = None
    trace_id: str | None = None
    span_id: str | None = None
    attrs: dict | None = None


class LogBatch(BaseModel):
    service: str = Field(min_length=1, max_length=200)
    logs: list[LogLine] = Field(max_length=5000)
    simulated: bool = False


class LoginIn(BaseModel):
    username: str = Field(min_length=1, max_length=64)
    password: str = Field(min_length=1, max_length=256)
    totp: str | None = None


class UserIn(BaseModel):
    username: str
    password: str
    role: str = "viewer"


class WorkspaceIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    id: str | None = None


class KeyIn(BaseModel):
    name: str = Field(min_length=1, max_length=80)
    ttl_days: float | None = None


class CodeIn(BaseModel):
    code: str


class TransitionIn(BaseModel):
    to: str
    actor: str = Field(min_length=1, max_length=100)
    note: str = ""
    override: bool = False


class AssignIn(BaseModel):
    owner: str = Field(min_length=1, max_length=100)
    actor: str = Field(min_length=1, max_length=100)


class SeverityIn(BaseModel):
    severity: str
    actor: str = Field(min_length=1, max_length=100)


class NoteIn(BaseModel):
    author: str = Field(min_length=1, max_length=100)
    text: str = Field(min_length=1, max_length=2000)


class ResolutionIn(BaseModel):
    actor: str = Field(min_length=1, max_length=100)
    resolution: str = ""
    confirmed_cause: str = ""
    remember: bool = True


class DetectIn(BaseModel):
    now: str | float | int | None = None


def create_app(settings: Settings | None = None, pipeline: Pipeline | None = None) -> FastAPI:
    settings = settings or Settings.from_env()
    base = pipeline or Pipeline(settings)
    stop = threading.Event()
    auth_svc = None
    if settings.auth_enabled:
        # multi-workspace mode: each workspace gets its own pipeline (own SQLite file + own graph) => hard isolation
        auth_svc = authmod.AuthService(settings.auth_db_path, settings.auth_secret, settings.session_ttl_s)
        auth_svc.bootstrap_admin(settings.admin_username, settings.admin_password)

        def _factory(wid: str):
            if wid == "default":
                return base
            os.makedirs(settings.workspace_db_dir, exist_ok=True)
            ws = dataclasses.replace(settings, db_path=os.path.join(settings.workspace_db_dir, f"{wid}.db"),
                                     neo4j_database=f"tm{wid}")
            pp = Pipeline(ws)
            if ws.detector_interval_s > 0:
                threading.Thread(target=pp.loop, args=(stop,), daemon=True, name=f"tracemind-detector-{wid}").start()
            if ws.jobs_workers > 0:
                pp.jobs.start()
            return pp
        pipe = authmod.WorkspaceProxy(authmod.WorkspaceManager(_factory))
    else:
        pipe = base
    # A browser selects a dataset per request; never switch the live pipeline globally.
    workspace_pipe = pipe
    dataset_context = ContextVar("dataset_pipeline", default=None)
    temporary_datasets = tempfile.TemporaryDirectory(prefix="tracemind-datasets-") if base.store.path == ":memory:" else None

    class DatasetProxy:
        def __getattr__(self, name):
            return getattr(dataset_context.get() or workspace_pipe, name)

    pipe = DatasetProxy()
    scoped_paths = {"/api/dataset", "/api/telemetry", "/api/connect", "/api/overview", "/api/services", "/api/anomalies",
                    "/api/incidents", "/api/live", "/api/live/ai", "/api/predictions", "/api/churn", "/api/churn/ai",
                    "/api/customer-impact", "/api/forecast", "/api/deployments", "/api/remediations", "/api/metrics/incidents",
                    "/api/jobs", "/api/memory", "/api/notifications"}
    limiter = authmod.RateLimiter()
    inflight = {"n": 0}

    @asynccontextmanager
    async def lifespan(app: FastAPI):
        t = None
        if settings.detector_interval_s > 0:
            t = threading.Thread(target=base.loop, args=(stop,), daemon=True, name="tracemind-detector")
            t.start()
        if settings.jobs_workers > 0:
            base.jobs.start()
        yield
        stop.set()
        base.jobs.stop()

    app = FastAPI(title="TraceMind AI", version="1.0.0", lifespan=lifespan)
    app.state.pipe, app.state.settings, app.state.auth = pipe, settings, auth_svc

    @app.middleware("http")
    async def guard(request: Request, call_next):
        p = request.url.path
        ctx_token = dataset_token = None
        scoped = db = None
        creating = False
        keep = False
        if auth_svc is not None:
            principal = authmod.authenticate(auth_svc, request.headers)
            ok, status, reason = authmod.decide(principal, request.method, p)
            ip = request.client.host if request.client else "?"
            if not ok:
                auth_svc.audit(principal.name if principal else ip, "denied", principal.workspace_id if principal else "",
                               {"method": request.method, "path": p, "status": status})
                return JSONResponse({"error": "unauthorized" if status == 401 else "forbidden", "detail": reason}, status_code=status)
            if authmod.required_permission(request.method, p) is not None:
                limit = settings.ingest_rate_limit_per_min if p.startswith("/v1/") else settings.rate_limit_per_min
                allowed, retry = limiter.allow(f"{'i' if p.startswith('/v1/') else 'a'}:{principal.name if principal else ip}", limit)
                if not allowed:
                    return JSONResponse({"error": "rate_limited", "detail": f"retry in {retry}s"}, status_code=429,
                                        headers={"Retry-After": str(int(retry) + 1)})
            if principal:
                ctx_token = authmod.current_workspace.set(principal.workspace_id)
                request.state.principal = principal
        elif settings.api_key and (p.startswith("/api/") or p.startswith("/v1/")) and p != "/api/health":
            supplied = request.headers.get("x-api-key", "")
            if not hmac.compare_digest(supplied, settings.api_key):
                return JSONResponse({"error": "unauthorized", "detail": "missing or invalid X-API-Key"}, status_code=401)
        try:
            # Only explicit dataset creation and analytics endpoints can use a dataset DB.
            creating = request.method == "POST" and p in ("/api/chaos/simulate", "/api/ingest/file") and request.query_params.get("dataset") == "true"
            selected = request.headers.get("x-tracemind-dataset")
            if creating or selected:
                if not creating and not (p in scoped_paths or p.startswith(("/api/incidents/", "/api/traces/", "/api/remediations/"))):
                    return JSONResponse({"detail": "This endpoint operates on live data only"}, status_code=409)
                if not creating and request.method != "GET" and (p in ("/api/deployments", "/api/jobs") or p.endswith("/execute") or request.query_params.get("background") == "true"):
                    return JSONResponse({"detail": "This operation is not available for a stored dataset"}, status_code=409)
                try:
                    did = uuid.uuid4().hex if creating else uuid.UUID(selected).hex
                    if not creating and did != selected:
                        raise ValueError("noncanonical id")
                except (ValueError, TypeError, AttributeError):
                    return JSONResponse({"detail": "Invalid dataset ID"}, status_code=400)
                ws = workspace_pipe.store.path
                folder = (Path(temporary_datasets.name) / authmod.current_workspace.get() if ws == ":memory:"
                          else Path(str(ws) + ".datasets"))
                db = folder / (did + ".db")
                if not creating and not db.is_file():
                    return JSONResponse({"detail": "Dataset not found in this workspace; select another source"}, status_code=404)
                folder.mkdir(parents=True, exist_ok=True)
                from .graph import MemoryGraphStore
                scoped = Pipeline(dataclasses.replace(workspace_pipe.s, db_path=str(db), graph_backend="memory",
                                  detector_interval_s=0, jobs_workers=0, llm_async=False),
                                  graph=MemoryGraphStore(), llm=workspace_pipe.llm)
                scoped.dataset = {"dataset_id": did} if creating else scoped.store.get_analysis_input("__dataset__")
                if not scoped.dataset:
                    return JSONResponse({"detail": "Dataset is incomplete"}, status_code=404)
                dataset_token = dataset_context.set(scoped)
            resp = await call_next(request)
            keep = resp.status_code < 400
            if auth_svc is not None and request.method not in ("GET", "HEAD", "OPTIONS") and not p.startswith("/v1/") \
                    and getattr(request.state, "principal", None):
                pr = request.state.principal
                try:
                    workspace_pipe.store.audit(pr.name, f"{request.method} {p}", pr.workspace_id, {"status": resp.status_code, "dataset_id": (pipe.dataset or {}).get("dataset_id")})
                except Exception:  # noqa: BLE001
                    pass
            return resp
        except Exception:  # noqa: BLE001
            log.exception("unhandled error on %s", p)
            return JSONResponse({"error": "internal_error", "detail": "unexpected server error (see logs)"}, status_code=500)
        finally:
            if dataset_token is not None:
                dataset_context.reset(dataset_token)
            if scoped is not None:
                scoped.store.close()
            if creating and db is not None and not keep:
                for suffix in ("", "-wal", "-shm"):
                    Path(str(db) + suffix).unlink(missing_ok=True)
            if ctx_token is not None:
                authmod.current_workspace.reset(ctx_token)

    # ---------------------------------------------------------------- OTLP ingestion
    async def _ingest(kind: str, request: Request):
        if inflight["n"] >= settings.max_inflight_ingest:      # backpressure: tell exporters to retry later
            return JSONResponse({"error": "overloaded", "detail": "too many concurrent ingest requests"}, status_code=503,
                                headers={"Retry-After": "2"})
        inflight["n"] += 1
        try:
            return await _ingest_inner(kind, request)
        finally:
            inflight["n"] -= 1

    async def _ingest_inner(kind: str, request: Request):
        raw = await request.body()
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "payload too large")
        if request.headers.get("content-encoding", "").lower() == "gzip":
            try:
                raw = gzip.decompress(raw)
            except Exception:  # noqa: BLE001
                raise HTTPException(400, "invalid gzip body")
        ctype = request.headers.get("content-type", "")
        proto = "protobuf" in ctype
        try:
            if proto:
                payload = otlp.parse_protobuf(kind, raw)
            else:
                import json
                payload = json.loads(raw or b"{}")
                if not isinstance(payload, dict):
                    raise ValueError("body must be a JSON object")
        except Exception as e:  # noqa: BLE001
            pipe.store.record_ingest(kind, 0, 1, f"unparseable body: {type(e).__name__}", now_ns())
            raise HTTPException(400, f"could not parse OTLP {kind} payload: {type(e).__name__}: {e}")
        decode = {"traces": otlp.decode_traces, "logs": otlp.decode_logs, "metrics": otlp.decode_metrics}[kind]
        records, errors = decode(payload, proto)
        if settings.mask_telemetry:
            records = masking.mask_records(kind, records, settings.mask_pii)
        ins = {"traces": pipe.store.insert_spans, "logs": pipe.store.insert_logs, "metrics": pipe.store.insert_metrics}[kind]
        ins(records)
        pipe.store.record_ingest(kind, len(records), len(errors), errors[0] if errors else "", now_ns())
        body = {}
        if errors:
            body["partialSuccess"] = {"rejected": len(errors), "errorMessage": errors[0]}
        return JSONResponse(body)

    @app.post("/v1/traces")
    async def v1_traces(request: Request): return await _ingest("traces", request)

    @app.post("/v1/logs")
    async def v1_logs(request: Request): return await _ingest("logs", request)

    @app.post("/v1/metrics")
    async def v1_metrics(request: Request): return await _ingest("metrics", request)

    # ---------------------------------------------------------------- system
    @app.get("/api/health")
    def health(): return pipe.health()

    @app.get("/api/config")
    def config(): return settings.public_dict()

    @app.get("/api/overview")
    def overview(): return pipe.overview()

    @app.get("/api/services")
    def services(): return pipe.service_health()

    @app.get("/api/dataset")
    def dataset_info():
        return pipe.dataset or {"source": "live"}

    @app.get("/api/telemetry")
    def telemetry(service: str | None = None):
        end = pipe.analysis_now()
        start = (pipe.dataset or {}).get("start_ns") or end - int(120e9)
        store = pipe.store
        logs = store.logs_in_window(start, end, service, limit=501)
        spans = store.spans_in_window(start, end, service, limit=501)
        metrics = store.metrics_in_window(start, end, service)
        series = {}
        for m in metrics:
            series.setdefault((m["service"], m["name"]), []).append([m["ts_ns"] // 1_000_000, m["value"]])
        deps = store.deployments_in_window(start, end)
        if service:
            deps = [d for d in deps if d["service"] == service]
        return {"time_range": {"start": ns_to_iso(start), "end": ns_to_iso(end)},
                "services": store.services(), "logs": logs[:500], "spans": spans[:500],
                "truncated": {"logs": len(logs) > 500, "spans": len(spans) > 500},
                "metrics": [{"service": k[0], "name": k[1], "points": v[-500:], "count": len(v)} for k, v in series.items()],
                "deployments": deps, "edges": store.dependency_edges(start, end)}

    @app.post("/api/detect")
    def detect(body: DetectIn | None = None):
        now = to_ns(body.now) if body and body.now else None
        return pipe.detect_and_investigate(now)

    @app.get("/api/anomalies")
    def anomalies():
        incs = pipe.store.list_incidents()
        return sorted((a | {"incident_id": i["id"]} for i in incs for a in i["anomalies"]), key=lambda a: -a["detected_ns"])

    # ---------------------------------------------------------------- incidents
    @app.get("/api/incidents")
    def incidents(status: str | None = None, severity: str | None = None, service: str | None = None):
        items = pipe.store.list_incidents(status, severity, None)
        if service:   # match the primary service OR any affected service
            items = [i for i in items if service == i["service"] or service in i.get("affected_services", [])
                     or any(a["service"] == service for a in i["anomalies"])]
        return {"count": len(items), "items": items}

    def _inc(iid: str) -> dict:
        inc = pipe.store.get_incident(iid)
        if not inc:
            raise HTTPException(404, f"incident {iid} not found")
        return inc

    @app.get("/api/incidents/{iid}")
    def incident(iid: str):
        inc = _inc(iid)
        return {**inc, "has_report": pipe.store.get_report(iid) is not None}

    @app.post("/api/incidents/{iid}/investigate")
    def investigate(iid: str, background: bool = False):
        _inc(iid)
        if background:      # queued, deduplicated, retried with backoff; poll /api/jobs/{id}
            try:
                return JSONResponse(pipe.jobs.submit("investigate", {"incident_id": iid}, dedupe_key=f"investigate:{iid}"), status_code=202)
            except QueueFull as e:
                raise HTTPException(429, str(e))
        return pipe.investigate(iid)

    @app.post("/api/incidents/{iid}/resolve")
    def resolve(iid: str, body: ApprovalIn):
        _inc(iid)
        return pipe.set_status(iid, "resolved", f"resolved by {body.actor}: {body.note}")

    @app.get("/api/incidents/{iid}/rca")
    def rca_report(iid: str):
        _inc(iid)
        r = pipe.store.get_report(iid)
        if not r:
            raise HTTPException(404, "no RCA report yet for this incident")
        r["recommendations"] = pipe.store.list_remediations(iid)  # current approval state
        return r

    @app.get("/api/incidents/{iid}/graph")
    def graph(iid: str):
        inc = _inc(iid)
        if inc.get("analysis_source"):
            sub = pipe.store.get_analysis_graph(iid) or {"nodes": [], "edges": []}
            return {"backend": "memory", "fallback": False, "isolated": True, **sub}
        try:
            sub = pipe.graph.incident_subgraph(iid)
        except Exception as e:  # noqa: BLE001
            raise HTTPException(503, f"graph store unavailable: {type(e).__name__}: {e}")
        return {"backend": pipe.graph.name, "fallback": pipe.graph_info.get("fallback", False), **sub}

    @app.get("/api/incidents/{iid}/logs")
    def inc_logs(iid: str, severity: str | None = None, service: str | None = None):
        inc = _inc(iid)
        from .correlator import correlate
        corr = correlate(pipe.store, inc, settings)
        out = []
        for l in corr["logs"]:
            if severity and l["severity"] != severity.upper():
                continue
            if service and l["service"] != service:
                continue
            lk = corr["log_links"][l["id"]]
            out.append({**l, "ts": ns_to_iso(l["ts_ns"]), "link": {k: lk[k] for k in ("method", "confidence", "span_id")}})
        return {"count": len(out), "items": out[-300:]}

    @app.get("/api/incidents/{iid}/traces")
    def inc_traces(iid: str):
        inc = _inc(iid)
        from .correlator import correlate
        corr = correlate(pipe.store, inc, settings)
        failing = set(corr["failing_traces"])
        slow = set(corr.get("slow_traces", []))
        picked = [t for t in corr["trace_ids"] if t in failing or t in slow][:30] or corr["trace_ids"][-10:]
        res = []
        for tid in picked:
            sp = [s for s in corr["spans"] if s["trace_id"] == tid]
            sp.sort(key=lambda s: s["start_ns"])
            t0 = sp[0]["start_ns"]
            res.append({"trace_id": tid, "failing": tid in failing, "slow": tid in slow,
                        "duration_ms": round((max(s["end_ns"] for s in sp) - t0) / 1e6, 2),
                        "services": sorted({s["service"] for s in sp}),
                        "spans": [{"span_id": s["span_id"], "parent_span_id": s["parent_span_id"], "service": s["service"],
                                   "name": s["name"], "kind": s["kind"], "offset_ms": round((s["start_ns"] - t0) / 1e6, 2),
                                   "duration_ms": round(s["duration_ms"], 2), "self_ms": round(s["self_ms"], 2),
                                   "status": s["status_code"], "http_status": s["http_status"], "is_error": s["is_error"],
                                   "message": s["status_message"]} for s in sp]})
        return {"count": len(res), "total_traces_in_window": len(corr["trace_ids"]), "items": res}

    @app.get("/api/incidents/{iid}/metrics")
    def inc_metrics(iid: str):
        inc = _inc(iid)
        from .correlator import correlate
        corr = correlate(pipe.store, inc, settings)
        series: dict = {}
        for m in corr["metrics"]:
            series.setdefault(f"{m['service']}|{m['name']}", []).append([m["ts_ns"] // 1_000_000, m["value"]])
        return {"anomalies": inc["anomalies"], "stored_series": [
            {"service": k.split("|")[0], "name": k.split("|")[1], "points": v[-200:]} for k, v in series.items()],
                "dependency_edges": corr["edges"], "note": "request/latency/error stats are derived from traces; "
                "stored_series come from OTLP metrics and Prometheus when configured"}

    @app.get("/api/incidents/{iid}/deployments")
    def inc_deps(iid: str):
        r = pipe.store.get_report(iid)
        return {"items": (r or {}).get("related_deployments", [])}

    @app.get("/api/traces/{trace_id}")
    def trace(trace_id: str):
        sp = pipe.store.spans_for_trace(trace_id.lower())
        if not sp:
            raise HTTPException(404, "trace not found")
        return {"trace_id": trace_id, "spans": sp}

    # ---------------------------------------------------------------- deployments / vcs
    @app.post("/api/deployments", status_code=201)
    def add_deployment(d: DeploymentIn):
        try:
            ts = to_ns(d.timestamp) if d.timestamp is not None else now_ns()
        except ValueError as e:
            raise HTTPException(422, str(e))
        did = d.id or f"dep-{uuid.uuid4().hex[:8]}"
        pipe.store.upsert_deployment({"id": did, "service": d.service, "ts_ns": ts, "version": d.version,
                                      "commit_sha": d.commit_sha, "description": d.description, "source": "api",
                                      "simulated": d.simulated})
        if d.commit_sha and (d.commit_message or d.commit_author):
            pipe.store.upsert_commit({"sha": d.commit_sha, "service": d.service, "ts_ns": ts, "author": d.commit_author,
                                      "message": d.commit_message, "source": "api", "simulated": d.simulated})
        return {"id": did}

    @app.get("/api/deployments")
    def deployments(): return {"items": pipe.store.list_deployments()}

    @app.post("/api/vcs/sync")
    def vcs_sync():
        return pipe.vcs.sync(pipe.store, now_ns() - int(24 * 3600e9))

    @app.post("/api/prometheus/collect")
    def prom_collect(): return pipe.prom.collect(pipe.store)

    # ---------------------------------------------------------------- remediation
    @app.get("/api/remediations")
    def remediations(incident_id: str | None = None):
        return {"items": pipe.store.list_remediations(incident_id)}

    def _rem(rid):
        r = pipe.store.get_remediation(rid)
        if not r:
            raise HTTPException(404, "remediation not found")
        return r

    def _do(rid, fn):
        r = _rem(rid)
        try:
            fn(r)
        except remediation.RemediationError as e:
            raise HTTPException(409, str(e))
        pipe.store.save_remediation(r)
        return r

    @app.post("/api/remediations/{rid}/approve")
    def approve(rid: str, b: ApprovalIn): return _do(rid, lambda r: remediation.transition(r, "approved", b.actor, b.note))

    @app.post("/api/remediations/{rid}/reject")
    def reject(rid: str, b: ApprovalIn): return _do(rid, lambda r: remediation.transition(r, "rejected", b.actor, b.note))

    @app.post("/api/remediations/{rid}/execute")
    def execute(rid: str, b: ApprovalIn):
        return _do(rid, lambda r: remediation.execute(r, settings.remediation_executor, b.actor))

    # ---------------------------------------------------------------- live view / predictions
    _cache: dict = {}

    @app.get("/api/live")
    def live():
        return livemod.snapshot(pipe, pipe.analysis_now())

    @app.post("/api/live/ai")
    def live_ai():
        if not pipe.llm.configured:
            raise HTTPException(409, "No LLM configured. Start Ollama with a pulled model or set LLM_MODEL.")
        cache_key = (authmod.current_workspace.get(), (pipe.dataset or {}).get("dataset_id", "live"))
        c = _cache.get(cache_key)
        if c and now_ns() - c[0] < 15e9:
            return c[1]
        r = ai.live_summary(pipe.llm, livemod.snapshot(pipe, pipe.analysis_now()))
        _cache[cache_key] = (now_ns(), r)
        return r

    @app.get("/api/predictions")
    def predictions(): return {"items": predict.forecast(pipe.store, pipe.s, pipe.analysis_now()),
                               "method": "linear trend extrapolation (transparent heuristic, not a trained model)"}

    @app.get("/api/churn")
    def churn_api(window_s: float | None = None):
        if window_s is not None and not (10 <= window_s <= 90 * 86400):
            raise HTTPException(422, "window_s must be between 10 and 7776000")
        return churn.analyze(pipe.store, pipe.s, pipe.analysis_now(), window_s)

    @app.post("/api/churn/ai")
    def churn_ai(window_s: float | None = None):
        if not pipe.llm.configured:
            raise HTTPException(409, "No LLM configured. Start Ollama with a pulled model or set LLM_MODEL.")
        a = churn.analyze(pipe.store, pipe.s, pipe.analysis_now(), window_s)
        if a["status"] != "ok":
            raise HTTPException(409, a.get("hint", "no customer data"))
        return churn_ai_cached(a)

    def churn_ai_cached(a):
        return ai.churn_insights(pipe.llm, a)

    # ---------------------------------------------------------------- LLM (Ollama) management
    @app.get("/api/llm")
    def llm_info():
        ok, detail = pipe.llm.ping()
        try:
            models = pipe.llm.list_models()
        except Exception as e:  # noqa: BLE001
            models = []
        return {"configured": pipe.llm.configured, "reachable": ok, "model": pipe.llm.model or None, "model_source": pipe.llm.model_source,
                "base_url": pipe.llm.base_url, "detail": detail, "models": models, "async": settings.llm_async,
                "help": "Install Ollama (https://ollama.com), run `ollama pull llama3.1`, then refresh. The model can be chosen here or via LLM_MODEL."}

    @app.post("/api/llm/model")
    def llm_set_model(b: ModelIn):
        try:
            models = pipe.llm.list_models()
        except Exception as e:  # noqa: BLE001
            raise HTTPException(503, f"LLM endpoint unreachable: {type(e).__name__}")
        if b.model not in models:
            raise HTTPException(422, f"model {b.model!r} is not served by the endpoint (available: {models})")
        pipe.llm.set_model(b.model)
        return {"model": pipe.llm.model}

    # ---------------------------------------------------------------- chaos lab (demo services only)
    @app.get("/api/chaos")
    def chaos_state():
        return {**chaos.state(settings), "simulation_services": list(lab_simulation.SERVICES)}

    @app.get("/api/chaos/catalog")
    def chaos_catalog():
        return {"modes": chaos.MODES, "simulation_services": list(lab_simulation.SERVICES)}

    @app.post("/api/chaos/simulate")
    def chaos_simulate(b: ChaosIn):
        # No real endpoints are called; existing CHAOS_ENABLED gate still protects live injection.
        try:
            return lab_simulation.run(pipe, b.service, b.mode, b.delay_ms, b.rate)
        except ValueError as e:
            raise HTTPException(422, str(e))

    @app.post("/api/chaos")
    def chaos_apply(b: ChaosIn):
        if not settings.chaos_enabled:
            raise HTTPException(403, "Chaos lab is disabled. Start the server with CHAOS_ENABLED=true (demo services only).")
        try:
            return chaos.apply(settings, b.service, b.mode, b.delay_ms, b.rate)
        except KeyError as e:
            raise HTTPException(404, str(e))
        except ValueError as e:
            raise HTTPException(422, str(e))
        except Exception as e:  # noqa: BLE001
            raise HTTPException(502, f"could not reach the target service: {type(e).__name__}")

    # ---------------------------------------------------------------- connect a real application
    @app.post("/api/ingest/logs")
    def ingest_logs(b: LogBatch):
        """Plain JSON log ingestion for apps/agents that do not speak OTLP (see scripts/tail_logs.py)."""
        from .normalize import normalize_log
        ok, errs = [], []
        for l in b.logs:
            try:
                ok.append(normalize_log({"service": b.service, "timestamp": l.timestamp if l.timestamp is not None else now_ns(),
                                         "body": l.message if l.message is not None else l.body, "severity": l.level,
                                         "trace_id": l.trace_id or "", "span_id": l.span_id or "", "attrs": l.attrs or {},
                                         "simulated": b.simulated}))
            except ValueError as e:
                errs.append(str(e))
        if settings.mask_telemetry:
            ok = masking.mask_records("logs", ok, settings.mask_pii)
        pipe.store.insert_logs(ok)
        pipe.store.record_ingest("logs", len(ok), len(errs), errs[0] if errs else "", now_ns())
        return {"accepted": len(ok), "rejected": len(errs), "first_error": errs[0] if errs else None}

    @app.post("/api/ingest/file")
    async def ingest_file(request: Request, filename: str = "", service: str = "", isolated: bool = False):
        """Upload a telemetry or log file (OTLP JSON/protobuf, TraceMind JSON, JSONL, plain logs, .gz) and run RCA."""
        ctype = (request.headers.get("content-type") or "").lower()
        if "multipart/form-data" in ctype:
            form = await request.form()
            up = form.get("file")
            if up is None or not hasattr(up, "read"):
                raise HTTPException(400, "missing 'file' field in multipart upload")
            raw = await up.read(MAX_BODY + 1)
            await up.close()
            filename = filename or getattr(up, "filename", "") or "upload"
            if not service and isinstance(form.get("service"), str):
                service = form.get("service") or ""
        else:
            chunks = bytearray()
            async for chunk in request.stream():
                if len(chunks) + len(chunk) > MAX_BODY:
                    raise HTTPException(413, "payload too large")
                chunks.extend(chunk)
            raw = bytes(chunks)
            filename = filename or request.headers.get("x-filename", "") or "upload"
        if len(raw) > MAX_BODY:
            raise HTTPException(413, "payload too large")
        try:
            return await run_in_threadpool(file_ingest.ingest_and_analyze, raw, filename, service, pipe, pipe.s, isolated=isolated or bool(pipe.dataset))
        except ValueError as e:
            raise HTTPException(400, str(e))

    @app.get("/api/connect")
    def connect(request: Request):
        base = str(request.base_url).rstrip("/")
        key_hdr = ',x-api-key=<YOUR_KEY>' if settings.api_key else ""
        src = pipe.store.service_sources()
        return {
            "otlp_http_endpoint": base, "traces_url": f"{base}/v1/traces", "logs_url": f"{base}/v1/logs",
            "metrics_url": f"{base}/v1/metrics", "plain_logs_url": f"{base}/api/ingest/logs", "api_key_required": bool(settings.api_key),
            "services": [{"service": k, **v, "first_seen": ns_to_iso(v["first_seen_ns"]), "last_seen": ns_to_iso(v["last_seen_ns"]),
                          "origin": "upload" if pipe.dataset and pipe.dataset["source"] == "file_upload" else "simulated" if pipe.dataset else v["origin"]}
                         for k, v in sorted(src.items())],
            "ingest": pipe.store.ingest_stats(),
            "snippets": {
                "python_zero_code": ("pip install opentelemetry-distro opentelemetry-exporter-otlp-proto-http\n"
                                     "opentelemetry-bootstrap -a install\n"
                                     f"export OTEL_SERVICE_NAME=my-app OTEL_EXPORTER_OTLP_ENDPOINT={base} OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf\n"
                                     f"export OTEL_TRACES_EXPORTER=otlp OTEL_LOGS_EXPORTER=otlp OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED=true"
                                     + (f"\nexport OTEL_EXPORTER_OTLP_HEADERS=\"x-api-key=<YOUR_KEY>\"" if settings.api_key else "")
                                     + "\nopentelemetry-instrument python your_app.py"),
                "python_sdk": "from tracemind.instrument import init\ninit('my-app', endpoint='%s')   # then run your app normally" % base,
                "node": (f"npm i @opentelemetry/auto-instrumentations-node\nexport OTEL_SERVICE_NAME=my-app OTEL_EXPORTER_OTLP_ENDPOINT={base} OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf\n"
                         "node --require @opentelemetry/auto-instrumentations-node/register app.js"),
                "java": (f"java -javaagent:opentelemetry-javaagent.jar -Dotel.service.name=my-app -Dotel.exporter.otlp.endpoint={base} "
                         "-Dotel.exporter.otlp.protocol=http/protobuf -jar app.jar"),
                "log_file_tailer": f"python scripts/tail_logs.py --file /var/log/my-app.log --service my-app --url {base}",
                "collector_exporter": f"exporters:\n  otlphttp/tracemind:\n    endpoint: {base}\n    headers: {{x-api-key: <YOUR_KEY>}}" if settings.api_key else
                                      f"exporters:\n  otlphttp/tracemind:\n    endpoint: {base}",
            }}

    # ---------------------------------------------------------------- roadmap: explainability, graph, memory
    def _report(iid: str) -> dict:
        _inc(iid)
        rep = pipe.store.get_report(iid)
        if not rep:
            raise HTTPException(404, "no RCA report yet for this incident; run /investigate first")
        return rep

    @app.get("/api/incidents/{iid}/rca/explanation")
    def rca_explanation(iid: str):
        rep = _report(iid)
        if not rep.get("rca_explanation"):
            raise HTTPException(404, "report predates explainable RCA; re-run /investigate")
        return rep["rca_explanation"]

    @app.get("/api/incidents/{iid}/graph/analysis")
    def graph_analysis_api(iid: str, q: str = "", buckets: int = 12):
        rep = _report(iid)
        inc = _inc(iid)
        pad = int(settings.detect_baseline_s * 1e9)
        healthy = [] if inc.get("analysis_source") else [{"caller": a, "callee": b, "calls": c, "errors": e} for (a, b), (c, e) in
                   _dep_edges(inc["window_start_ns"] - pad, inc["window_start_ns"]).items()]
        spans, window = None, (inc["window_start_ns"], inc["window_end_ns"])
        try:
            spans = correlate(pipe.store, inc, settings)["spans"]
        except Exception:  # noqa: BLE001
            log.exception("timeline correlation failed")
        return graph_analysis.analyze(rep, healthy, spans, window, q, max(1, min(buckets, 60)))

    def _dep_edges(t0: int, t1: int) -> dict:
        edges: dict = {}
        spans = pipe.store.spans_in_window(t0, t1, limit=100000)
        by = {(x["trace_id"], x["span_id"]): x for x in spans}
        for x in spans:
            par = by.get((x["trace_id"], x["parent_span_id"]))
            if par and par["service"] != x["service"]:
                c, e = edges.get((par["service"], x["service"]), (0, 0))
                edges[(par["service"], x["service"])] = (c + 1, e + (1 if x["is_error"] else 0))
        return edges

    @app.get("/api/incidents/{iid}/similar")
    def similar_incidents(iid: str, k: int = 5):
        rep = _report(iid)
        return pipe.memory.similar(_inc(iid), rep, k=max(1, min(k, 20)))

    @app.get("/api/memory")
    def memory_list():
        return {"count": len(pipe.memory.list()), "items": pipe.memory.list()}

    # ---------------------------------------------------------------- roadmap: lifecycle
    def _lifecycle_view(inc: dict, rep: dict | None) -> dict:
        lc = lc_mod.ensure(inc)
        return {"incident_id": inc["id"], **lc, "allowed_transitions": sorted(lc_mod.TRANSITIONS[lc["state"]]),
                "states": list(lc_mod.STATES), "severities": list(lc_mod.SEVERITIES), "metrics": lc_mod.metrics(inc, rep)}

    def _save_lc(inc: dict, actor: str, action: str, detail: dict):
        pipe.store.save_incident(inc)
        pipe.store.audit(actor, action, inc["id"], detail)

    @app.get("/api/incidents/{iid}/lifecycle")
    def lifecycle_get(iid: str):
        inc = _inc(iid)
        return _lifecycle_view(inc, pipe.store.get_report(iid))

    def _lc_call(fn, *a, **kw):
        try:
            return fn(*a, **kw)
        except lc_mod.LifecycleError as e:
            raise HTTPException(409, str(e))

    @app.post("/api/incidents/{iid}/lifecycle/transition")
    def lifecycle_transition(iid: str, body: TransitionIn):
        inc = _inc(iid)
        prev = lc_mod.ensure(inc)["state"]
        _lc_call(lc_mod.transition, inc, body.to, body.actor, body.note, None, body.override)
        _save_lc(inc, body.actor, "lifecycle_transition", {"from": prev, "to": body.to, "override": body.override, "note": body.note})
        pipe.notify("state_changed", inc, {"note": f"{prev} -> {body.to}"})
        if body.to == "resolved" and inc["lifecycle"].get("resolution"):
            rep = pipe.store.get_report(iid)
            if rep:
                try:
                    pipe.memory.remember(inc, rep, inc["lifecycle"]["resolution"], inc["lifecycle"].get("confirmed_cause", ""), body.actor)
                except Exception:  # noqa: BLE001
                    log.exception("incident memory save failed")
        return _lifecycle_view(inc, pipe.store.get_report(iid))

    @app.post("/api/incidents/{iid}/lifecycle/assign")
    def lifecycle_assign(iid: str, body: AssignIn):
        inc = _inc(iid)
        _lc_call(lc_mod.assign, inc, body.owner, body.actor)
        _save_lc(inc, body.actor, "assigned", {"owner": body.owner})
        pipe.notify("assigned", inc, {"note": f"owner {body.owner}"})
        return _lifecycle_view(inc, pipe.store.get_report(iid))

    @app.post("/api/incidents/{iid}/lifecycle/severity")
    def lifecycle_severity(iid: str, body: SeverityIn):
        inc = _inc(iid)
        _lc_call(lc_mod.set_severity, inc, body.severity, body.actor)
        _save_lc(inc, body.actor, "severity_changed", {"severity": body.severity})
        return _lifecycle_view(inc, pipe.store.get_report(iid))

    @app.post("/api/incidents/{iid}/lifecycle/notes")
    def lifecycle_note(iid: str, body: NoteIn):
        inc = _inc(iid)
        _lc_call(lc_mod.add_note, inc, body.author, body.text)
        _save_lc(inc, body.author, "note_added", {})
        return _lifecycle_view(inc, pipe.store.get_report(iid))

    @app.post("/api/incidents/{iid}/lifecycle/verify-recovery")
    def lifecycle_verify(iid: str):
        inc = _inc(iid)
        res = ({"verified": False, "reason": "Isolated historical/simulated telemetry cannot establish live recovery.",
                "checked_at": ns_to_iso(now_ns()), "windows_required": settings.detect_recovery_windows,
                "window_s": settings.detect_window_s, "services": {}}
               if inc.get("analysis_source") else lc_mod.verify_recovery(pipe.store, settings, inc, now_ns()))
        lc_mod.record_recovery(inc, res, "system")
        if res["verified"] and inc["lifecycle"]["state"] == "mitigation_proposed":
            lc_mod.transition(inc, "recovery_verified", "system", "telemetry shows healthy windows")
        _save_lc(inc, "system", "recovery_check", {"verified": res["verified"]})
        return {"result": res, "lifecycle": _lifecycle_view(inc, pipe.store.get_report(iid))}

    @app.post("/api/incidents/{iid}/lifecycle/resolution")
    def lifecycle_resolution(iid: str, body: ResolutionIn):
        inc = _inc(iid)
        _lc_call(lc_mod.set_resolution, inc, body.actor, body.resolution, body.confirmed_cause)
        _save_lc(inc, body.actor, "resolution_recorded", {})
        return _lifecycle_view(inc, pipe.store.get_report(iid))

    @app.get("/api/incidents/{iid}/postmortem")
    def postmortem(iid: str):
        inc = _inc(iid)
        rep = pipe.store.get_report(iid)
        sim = pipe.memory.similar(inc, rep) if rep else None
        rems = [r for r in pipe.store.list_remediations() if r.get("incident_id") == iid]
        md = lc_mod.postmortem_draft(inc, rep, sim, rems)
        return {"incident_id": iid, "draft": True, "requires_human_review": True, "markdown": md}

    @app.get("/api/metrics/incidents")
    def incident_metrics():
        items = [lc_mod.metrics(i, pipe.store.get_report(i["id"])) for i in pipe.store.list_incidents(limit=500)]
        return lc_mod.aggregate(items)

    @app.get("/api/notifications")
    def notifications(incident_id: str | None = None):
        return {"channels": pipe.notifier.channels, "items": pipe.notifier.history(incident_id)}

    # ---------------------------------------------------------------- roadmap: jobs, retention, forecast, benchmark
    @app.get("/api/jobs")
    def jobs_list(status: str | None = None):
        return {"stats": pipe.jobs.stats(), "items": pipe.jobs.list(status)}

    @app.get("/api/jobs/{jid}")
    def jobs_get(jid: str):
        j = pipe.jobs.get(jid)
        if not j:
            raise HTTPException(404, "job not found")
        return j

    @app.post("/api/jobs/{jid}/retry")
    def jobs_retry(jid: str):
        try:
            return pipe.jobs.retry(jid)
        except KeyError:
            raise HTTPException(404, "job not found")
        except ValueError as e:
            raise HTTPException(409, str(e))

    @app.post("/api/retention/run")
    def retention_run():
        return retention.purge(pipe.store, settings)

    @app.get("/api/forecast")
    def forecast_api(service: str, signal: str = "error_rate", bucket_s: float = 10.0, history: int = 60,
                     horizon: int = 6, season: int = 0):
        if not (1 <= bucket_s <= 3600 and 8 <= history <= 2000 and 1 <= horizon <= 100 and 0 <= season <= 500):
            raise HTTPException(422, "parameter out of range")
        try:
            return forecastmod.forecast_signal(pipe.store, pipe.analysis_now(), service, signal, bucket_s, history, horizon, season)
        except ValueError as e:
            raise HTTPException(422, str(e))

    @app.get("/api/benchmark/detectors")
    def benchmark_detectors(seeds: int = 10):
        from .bench_scenarios import run_benchmark
        return run_benchmark(max(1, min(seeds, 50)))

    @app.get("/api/benchmark/results")
    def benchmark_results():
        f = Path(__file__).resolve().parent.parent / "docs" / "benchmark_results.json"
        if not f.exists():
            raise HTTPException(404, "no benchmark has been run yet: python scripts/run_benchmark.py")
        import json as _json
        return _json.loads(f.read_text(encoding="utf-8"))

    @app.get("/api/customer-impact")
    def customer_impact(window_s: float | None = None):
        return churn_api(window_s)

    # ---------------------------------------------------------------- roadmap: auth (multi-workspace mode only)
    if auth_svc is not None:
        def _me(request: Request):
            return request.state.principal

        @app.post("/api/auth/login")
        def login(body: LoginIn):
            try:
                return auth_svc.login(body.username, body.password, body.totp)
            except authmod.AuthError as e:
                raise HTTPException(e.status, str(e))

        @app.get("/api/auth/me")
        def me(request: Request):
            pr = _me(request)
            return {"username": pr.username, "role": pr.role, "workspace_id": pr.workspace_id, "kind": pr.kind}

        @app.post("/api/auth/logout")
        def logout(request: Request):
            h = request.headers.get("authorization", "")
            auth_svc.logout(h[7:].strip())
            return {"ok": True}

        @app.get("/api/auth/users")
        def users(request: Request):
            return {"items": auth_svc.users(_me(request).workspace_id)}

        @app.post("/api/auth/users")
        def add_user(body: UserIn, request: Request):
            pr = _me(request)
            try:
                return auth_svc.create_user(body.username, body.password, body.role, pr.workspace_id, pr.name)
            except authmod.AuthError as e:
                raise HTTPException(e.status, str(e))

        @app.post("/api/auth/users/{uid}/disable")
        def disable_user(uid: str, request: Request):
            pr = _me(request)
            if not any(u["id"] == uid for u in auth_svc.users(pr.workspace_id)):
                raise HTTPException(404, "user not found in this workspace")
            auth_svc.set_disabled(uid, True, pr.name)
            return {"ok": True}

        @app.get("/api/auth/workspaces")
        def workspaces():
            return {"items": auth_svc.workspaces()}

        @app.post("/api/auth/workspaces")
        def add_workspace(body: WorkspaceIn):
            try:
                return auth_svc.create_workspace(body.name, body.id)
            except authmod.AuthError as e:
                raise HTTPException(e.status, str(e))

        @app.get("/api/auth/ingest-keys")
        def ingest_keys(request: Request):
            return {"items": auth_svc.ingest_keys(_me(request).workspace_id)}

        @app.post("/api/auth/ingest-keys")
        def new_ingest_key(body: KeyIn, request: Request):
            pr = _me(request)
            return auth_svc.create_ingest_key(pr.workspace_id, body.name, body.ttl_days, pr.name)

        @app.post("/api/auth/ingest-keys/{kid}/rotate")
        def rotate_key(kid: str, request: Request):
            pr = _me(request)
            if not any(k["id"] == kid for k in auth_svc.ingest_keys(pr.workspace_id)):
                raise HTTPException(404, "key not found in this workspace")
            return auth_svc.rotate_ingest_key(kid, actor=pr.name)

        @app.delete("/api/auth/ingest-keys/{kid}")
        def revoke_key(kid: str, request: Request):
            pr = _me(request)
            if not any(k["id"] == kid for k in auth_svc.ingest_keys(pr.workspace_id)):
                raise HTTPException(404, "key not found in this workspace")
            auth_svc.revoke_ingest_key(kid, pr.name)
            return {"ok": True}

        @app.post("/api/auth/totp/setup")
        def totp_setup(request: Request):
            return auth_svc.totp_setup(_me(request).user_id)

        @app.post("/api/auth/totp/enable")
        def totp_enable(body: CodeIn, request: Request):
            if not auth_svc.totp_enable(_me(request).user_id, body.code):
                raise HTTPException(422, "invalid code")
            return {"ok": True}

        @app.get("/api/audit")
        def audit(request: Request):
            pr = _me(request)
            return {"control_plane": auth_svc.list_audit(pr.workspace_id), "workspace": pipe.store.query(
                "SELECT * FROM audit_log ORDER BY id DESC LIMIT 200")}

    # ---------------------------------------------------------------- test-only
    if settings.allow_reset:
        @app.post("/api/admin/reset")
        def reset():
            pipe.store.reset()
            try:
                pipe.graph.clear()
            except Exception:  # noqa: BLE001
                pass
            return {"status": "reset"}

    @app.get("/")
    def index(): return FileResponse(STATIC / "index.html")

    app.mount("/static", StaticFiles(directory=STATIC), name="static")
    return app


def main():
    import uvicorn
    logging.basicConfig(level=logging.INFO, format="%(asctime)s %(levelname)s %(name)s: %(message)s")
    s = Settings.from_env()
    # TLS: either terminate here (SSL_CERTFILE / SSL_KEYFILE) or, preferably, behind a reverse proxy (deploy/Caddyfile).
    tls = {}
    if os.getenv("SSL_CERTFILE") and os.getenv("SSL_KEYFILE"):
        tls = {"ssl_certfile": os.getenv("SSL_CERTFILE"), "ssl_keyfile": os.getenv("SSL_KEYFILE")}
    if s.auth_enabled and not tls and not os.getenv("BEHIND_TLS_PROXY"):
        logging.getLogger("tracemind").warning("AUTH_ENABLED without TLS: credentials travel in clear text. Set SSL_CERTFILE/SSL_KEYFILE "
                                               "or run behind an HTTPS reverse proxy and set BEHIND_TLS_PROXY=true.")
    uvicorn.run(create_app(s), host=os.getenv("HOST", "0.0.0.0"), port=int(os.getenv("PORT", "8000")),
                proxy_headers=True, forwarded_allow_ips=os.getenv("FORWARDED_ALLOW_IPS", "127.0.0.1"), **tls)


if __name__ == "__main__":
    main()
