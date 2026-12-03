# TraceMind AI
**Distributed OpenTelemetry log-trace correlation & evidence-based Root Cause Analysis.**
*The LLM explains evidence; it does not replace evidence.*

```
Microservices ─ OTLP traces/logs/metrics ─► Ingestion ─► Anomaly detection ─► Incident (auto-created)
        Prometheus ──────────────────────────►    │                                   │
        GitHub/GitLab commits + deployments ─►    ▼                                   ▼
                                           SQLite telemetry store ─► Correlation ─► Neo4j temporal graph
                                                                          │                 │
                                                          RCA ranking ◄───┴── backward traversal
                                                               │
                                              Graph-RAG retrieval (evidence ids verified in the graph)
                                                               │
                                        LLM (any OpenAI-compatible, validated) or deterministic explainer
                                                               │
                                   RCA report ─► Remediation recommendations ─► Human approval (dry-run only)
```

## What's new in this version
* **Live now** page: plain-language description of the telemetry arriving *right now* (rates, healthy/failing services, busiest failing
  operations, latest error log, deployments, active incidents, early warnings), refreshed every 2 s. Every service is badged **LIVE** or **SIMULATED**.
* **Ollama / any OpenAI-compatible LLM** with model auto-detect and a model picker: RCA explanation, **validated solution suggestions**,
  live summary and churn insights. Runs in the background so reports appear instantly. See `docs/OLLAMA.md`.
* **Churn-risk prediction** from real request traces (per customer, traced to the root-cause service) + **early-warning prediction**
  (error-rate / latency / CPU / memory trends) before an incident fires. Transparent heuristics, labelled as such.
* **Runbook-style solutions** for every cause type (concrete steps) in addition to AI suggestions - approval-gated, never auto-run.
* **10 failure-injection modes** + a **Chaos lab** page: latency, 500s, intermittent failures, DB down, pool exhaustion, hung dependency
  (timeouts), CPU burn, memory leak, bad deployment (auto-records a deployment event).
* **Connect your real application**: `tracemind.instrument.init("my-app")` (one line), zero-code auto-instrumentation, Node/Java/Collector
  recipes, a log-file tailer, plain-JSON log ingestion, and a **real sample app** (`examples/real_app`) with a genuine SQLite lock failure.
  See `docs/CONNECT_YOUR_APP.md`.

## Quick start (about 2 minutes, no Docker needed)

```bash
python -m venv .venv && source .venv/bin/activate        # Windows: .venv\Scripts\activate
pip install -r requirements.txt

# Terminal 1 - TraceMind (in-memory graph so you need no Neo4j for a first look)
GRAPH_BACKEND=memory DB_PATH=demo.db python -m tracemind.app          # http://localhost:8000

# Terminal 2 - four real OpenTelemetry-instrumented demo services + simulated customer traffic
python demo/run_demo.py --rps 5

# Terminal 3 - break something, wait ~40 s for detection (or click "Run anomaly detection now")
python demo/faults.py database-service db_down      # heal with: ... none
# more: payment-service error500|latency|flaky 0.5|cpu_burn|memory_leak|timeout|bad_deploy  database-service pool_exhaustion 0.6
# ...or click buttons in the dashboard: restart TraceMind with CHAOS_ENABLED=true and open "Chaos lab"
```
Open <http://localhost:8000>. Everything the demo emits is tagged **simulated**.

Windows PowerShell: set variables with `$env:GRAPH_BACKEND="memory"; $env:DB_PATH="demo.db"; python -m tracemind.app`.

### Chaos Lab — no file or demo processes required

Open `http://localhost:8000/#/chaos`. Choose a built-in service and scenario, then click **Run simulation**. The backend generates bounded, labelled synthetic telemetry (healthy baseline followed by the selected scenario) and runs the existing anomaly detector and RCA pipeline. No actual resource stress is performed. All ten catalogue modes are available, including Healthy. `CHAOS_ENABLED` is only required for optional live-demo injection.

The same page has an independent **Analyze your own telemetry file** section. Drop a supported file or choose it, optionally set the service name for plain logs, and click **Upload & analyze**. Use `examples/chaos_lab/healthy.log`, `faulty.log`, and `failing_traces.json` to test. Removing the file clears its selection/result, not saved incident reports. Files are parsed as telemetry, not executed; supported formats are OTLP JSON/protobuf, TraceMind JSON, JSONL/NDJSON, text logs and gzip (20 MB compressed and decompressed limit). Metrics-only or deployment-only data is marked insufficient for the current detector. Log-only failures can be detected without confidently identifying their cause.

Successful uploads (from Chaos Lab, Overview or Connect) and built-in runs select a new isolated dataset across the entire monitoring dashboard. The data-source banner lets you return to the last simulation or real live telemetry; removing a file restores the prior simulation if available. Overview, Live now, Incidents, Customer impact & predictions, and the Telemetry & dependencies page read the selected dataset, including historical logs, traces and actual metric points when no incident exists. No live data is overwritten. See [dataset-scoped dashboard notes](docs/DATASET_DASHBOARD.md). For live service fault injection, start the demo services with traffic and explicitly set `CHAOS_ENABLED=true` on the backend. See [Chaos Lab fix notes](docs/CHAOS_LAB_FIX.md) for validation and limitations.

### With real Neo4j (recommended; persistent graph)
```bash
export NEO4J_PASSWORD=change-me-please
docker compose up -d neo4j                      # (+ prometheus if you want it)
GRAPH_BACKEND=neo4j python -m tracemind.app
python scripts/verify_neo4j.py                  # runs the Neo4j round-trip test against your server
```
If Neo4j is down TraceMind falls back to an in-memory graph **and the dashboard says so** (System status → neo4j: degraded/fallback).

### With Ollama (optional, recommended)
```bash
ollama pull llama3.1          # then just start TraceMind: the model is auto-detected, pick another on "System & AI"
```
Without a model, reports use the deterministic engine + runbooks and say so. All LLM output is validated against retrieved evidence
(see `docs/OLLAMA.md`).

### Connect a REAL application (not simulated)
```bash
python examples/real_app/app.py                 # real bookstore app on a real SQLite DB, instrumented with one line
python examples/real_app/traffic.py --rps 4     # real traffic
curl -X POST "localhost:8200/admin/lock?seconds=10"   # a REAL failure: the DB file gets locked -> real 500s -> incident + RCA
```
Open **Live now** and **Connect an app**. To connect your own app see `docs/CONNECT_YOUR_APP.md`.

### Instrument your own services
Point any OTLP/HTTP exporter at TraceMind (JSON or protobuf): `OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:8000`
(`/v1/traces`, `/v1/logs`, `/v1/metrics`). Add `X-API-Key` via `OTEL_EXPORTER_OTLP_HEADERS` if `API_KEY` is set.
Record deployments with `POST /api/deployments` or configure `VCS_REPOS` + `GITHUB_TOKEN`/`GITLAB_TOKEN`.

## How the RCA reasons (and what it refuses to do)
* **Spans:** the *deepest failing span* in each failing trace is an error origin; callers that merely received a failure from
  below get no origin credit. A failing outbound call whose callee exported no telemetry earns only partial credit and raises an
  `unobserved_callee` gap.
* **Time:** failure *end* time is compared (callers start before callees, so start time would mislead). Ties within 0.5 ms are ties.
* **Logs:** exact `trace_id+span_id` link = 1.0; trace-only 0.8/0.6; no trace id → weak time/service heuristic 0.4 or unlinked 0.2.
* **Signals** (weights): origin .30, logs .20, temporal .15, anomaly .15, deployment .10, topology .10 → multiplied by a
  correlation-quality factor that drops when telemetry is missing. Result is **evidence strength**, not probability.
* Candidates are always `suspected`. A deployment only adds evidence if it preceded the first failure *in that service*, and is
  labelled "association, not proof". Verdict is **inconclusive** when evidence is too weak, has <2 independent signals, no direct
  evidence, or two origins are indistinguishable.
* Remediation is **proposal only**: approve → execute is a **dry run** in v1 (no infrastructure is ever touched).

## Tests
```bash
python -m pytest                       # 119 unit/integration/API/security tests (1 needs real Neo4j: skipped unless NEO4J_URI set)
python scripts/run_e2e.py              # LIVE end-to-end: real OTel demo services, 13 scenarios, ~10 min (E2E_ONLY=s2,s4 to select)
python scripts/run_real_app_check.py   # REAL (non-simulated) app + real DB lock failure through the whole pipeline, ~60 s
bash scripts/run_ui_tests.sh           # dashboard DOM tests in jsdom (needs node >= 18)
NEO4J_URI=bolt://localhost:7687 NEO4J_PASSWORD=... python scripts/verify_neo4j.py
```
See `docs/TEST_REPORT.md` for what was actually run, results, and what is BLOCKED / NOT TESTED.

## Layout
```
tracemind/  instrument.py (one-line app instrumentation) · live.py · predict.py · churn.py · ai.py · chaos.py · runbooks.py · logtail.py
            app.py (API) · otlp.py · normalize.py · store.py · anomaly.py · correlator.py · rca.py · evidence.py
            graph/{base,memory,neo4j_store,builder}.py · graphrag.py · llm.py · remediation.py · vcs.py · prometheus.py
            pipeline.py · static/ (dashboard: index.html, app.js, style.css - no framework, no CDN)
examples/   real_app/ (real bookstore + traffic)
demo/       shop.py (4 OTel-instrumented services, 10 fault modes) · run_demo.py · loadgen.py · faults.py
scripts/    run_e2e.py · run_ui_tests.sh · seed_simulated.py · verify_neo4j.py
tests/      pytest suite + ui/ui.test.js
docs/       ARCHITECTURE.md · CONNECT_YOUR_APP.md · OLLAMA.md · TEST_REPORT.md · e2e_results.json
```

## Demonstrating to faculty (10 minutes)
1. `docs/ARCHITECTURE.md` diagram, state the principle: *evidence first, LLM explains*.
2. Start TraceMind + demo (above). Overview shows 4 healthy services (live numbers).
3. `faults.py database-service db_down` → incident appears; open it: **RCA report** names `database-service` although `user`, `checkout`
   and `payment` errored too; show why (origin / failure-end-time signals) and the **Facts vs Interpretation** panels.
4. **Causality graph** tab: swimlanes by service, time on x; click nodes to see source ids/timestamps.
5. Open **Live now** during a fault: the narrative describes what is happening in plain words. Open **Churn & predictions**: customers hurt by the failure, traced to the guilty service.
5b. Heal; `faults.py payment-service latency` → latency incident, cause = self time in payment (not callers).
6. Show an **inconclusive** case (stop traffic) and the **unobserved callee** gap (honesty over guessing).
7. Try to *Execute* a remediation without approval (blocked, 409) → approve → dry-run only.
8. System status tab: real component health (LLM/Prometheus "not configured" shown as such).
9. Run `python -m pytest` and show `docs/TEST_REPORT.md`.

## Known limitations (also in the test report)
Detection baseline is the preceding window, so a *long-running* incident gradually becomes its own baseline; no seasonality models.
Neo4j adapter and GitHub/GitLab/Prometheus clients are not verified against live servers here. Graph holds the 25 earliest relevant traces per
incident (sampling is disclosed in the report). No user accounts (single optional API key). Remediation executors beyond dry-run
are deliberately not implemented. Dashboard verified in jsdom, not a real browser. Single-process SQLite store: not for high volume.


## Roadmap additions (explainable AIOps)

See **docs/ROADMAP_STATUS.md** for the item-by-item status (what is tested, what is not, what needs your environment).

New capabilities: score breakdown per RCA candidate (`/api/incidents/{id}/rca/explanation`), graph investigation (`.../graph/analysis`),
similar past incidents (`.../similar`), incident lifecycle with MTTD/MTTR and postmortem drafts (`.../lifecycle`, `.../postmortem`),
background jobs (`POST .../investigate?background=true`, `/api/jobs`), forecasting (`/api/forecast`), retention, notifications,
optional authentication with roles, TOTP, per-workspace isolation and ingestion keys (`AUTH_ENABLED=true`), and a measured benchmark
(`python scripts/run_benchmark.py`).

```bash
pytest -v                                   # existing + new tests (tests/test_roadmap_*.py)
python scripts/run_benchmark.py --seeds 5   # regenerates docs/benchmark_results.json
# verification you must run against real services (NOT run in the build environment):
python scripts/verify_ollama.py --models qwen2.5:7b
python scripts/verify_prometheus.py ; python scripts/verify_vcs.py ; python scripts/verify_neo4j.py
python scripts/browser_test.py ; python scripts/load_test.py --probe ; python scripts/soak_test.py --hours 4
```

Production-shaped deployment with HTTPS: `docker-compose.prod.yml` + `deploy/Caddyfile` (see docs/DEPLOYMENT.md).
