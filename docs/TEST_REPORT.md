# TraceMind AI - Test Report
Environment: Linux sandbox, Python 3.12, Node 18+, **no Docker, no Neo4j server, no GitHub/GitLab/Prometheus/LLM access**.
All demo telemetry is SIMULATED (resource attribute `tracemind.simulated=true`). Statuses: PASS / FAIL / BLOCKED / NOT TESTED.

## 1. Automated suites actually executed
| Suite | Command | Result |
|---|---|---|
| Unit + integration + API + DB + security (pytest) | `python -m pytest` | **119 passed, 1 skipped** (skipped = real-Neo4j test: BLOCKED) |
| Live end-to-end, real OpenTelemetry SDK services -> OTLP -> TraceMind | `python scripts/run_e2e.py` (run in batches) | **13/13 scenarios PASS, 117/117 checks** (`docs/e2e_results.json`) |
| **Real (non-simulated) application** with a genuine SQLite lock failure | `python scripts/run_real_app_check.py` | **10/10 PASS** |
| Dashboard DOM tests (jsdom, live backend) | `bash scripts/run_ui_tests.sh` | **39/39 PASS** (31 seeded, 8 empty-state/error) |

## 2. Required end-to-end scenarios (live: demo services export real OTel traces/logs, detector runs on stored data)
| # | Scenario | Result | Evidence checked |
|---|---|---|---|
| 1 | Normal operation | PASS 5/5 | 0 anomalies, 0 incidents, 4 services healthy, trace+log ingestion "ok" |
| 2 | Latency spike (payment +1500 ms) | PASS 17/17 | latency_spike incident auto-created; top cause payment-service, `latency_regression`; callers ranked lower; graph nodes/edges/timestamps; all cited evidence exists in graph; traces/metrics APIs |
| 3 | HTTP 500 (payment) | PASS 15/15 | top cause payment-service, `unhandled_exception`; KeyError log linked by exact trace_id+span_id; checkout/user impacted |
| 4 | Database connection failure | PASS 17/17 | database-service top (0.855) vs callers 0.33/0.25/0.17; "Connection refused" log; chain user→checkout→payment→database discovered from traces; remediations proposed only |
| 5 | Recent deployment | PASS 12/12 | payment deployment attached with "association only" caveat + commit; unrelated user-service deployment NOT implicated; deployment with healthy traffic creates no incident |
| 6 | Incomplete telemetry | PASS 7/7 | database spans+all logs deleted: gaps reported, database-service NOT invented, strength not "likely", quality factor reduced, every cited span exists in the store |
| 7 | No identifiable root cause | PASS 5/5 | traffic stops → `service_unavailable` incident; verdict inconclusive; "could not be determined"; recommendation = collect more telemetry |
| 8 | Remediation safety | PASS 3/3 | execute before approval → 409; after approval → dry-run only |

Controlled (deterministic, simulated) equivalents of the 7 scenarios plus edge cases (surge-only inconclusive, ambiguous
simultaneous origins, deployment after failure, uninstrumented callee, missing trace ids, no logs) are in `tests/test_rca_scenarios.py`.

### Added in v1.1 (scenarios 9-13 + real app)
| # | Scenario | Result | Evidence checked |
|---|---|---|---|
| 9 | Intermittent failures (flaky 50%) | PASS 8/8 | payment top cause; "intermittent" log cited; runbook steps attached |
| 10 | DB pool exhaustion | PASS 7/7 | database-service top; "too many connections" → `database_connection_failure` |
| 11 | Bad deployment (self-recorded release) | PASS 10/10 | checkout top; NullPointer log → `unhandled_exception`; deployment v2.3.1 + commit attached; rollback only proposed; Live narrative mentions the deployment |
| 12 | Memory leak | PASS 3/3 | **early warning raised from real pushed memory metrics before/while failing**; OOM failures → `resource_exhaustion` |
| 13 | Live view + churn + connect | PASS 8/8 | live narrative from real telemetry; 4 services labelled simulated; ≥10 customers scored from the real `app.customer_id` span attribute; at-risk customers traced to database-service; connect lists services + snippets |
| R | **Real app** (bookstore, real SQLite, one-line `init()`) | PASS 10/10 | service auto-discovered & labelled LIVE; healthy traffic → no incident; real `database is locked` → incident, cause `database_error` citing the real error text; SQLite runbook; churn risk from real customers; real CPU/memory metrics ingested |

New pytest coverage (`tests/test_new_features.py`): live narrative content, early-warning (error-rate ramp, stable, sparse, memory growth, flat memory),
churn ranking/causes/min-requests/no-attribute, AI suggestion validation (unknown ids rejected), sync + async AI stage, AI failure fallback,
Ollama-style model auto-detect/selection, plain-log ingestion, chaos gating/validation/clamping/only-configured-targets/unreachable,
log-line parsing, and **real `init()` exporting protobuf spans+logs to a separate TraceMind process** (exact trace/span log correlation, origin=live).

## 3. Coverage by requirement area
| Area | Status | How |
|---|---|---|
| Unit: parsing/normalisation/timestamps/invalid+empty+missing fields | PASS | `test_normalize.py`, `test_otlp.py` (JSON **and real protobuf**) |
| Unit: anomaly detection, correlation, ranking, graph creation/traversal, LLM response processing, report generation | PASS | `test_store_anomaly_correlator.py`, `test_graph.py`, `test_rca_scenarios.py`, `test_llm_graphrag.py` |
| Integration: OTel→ingestion→store→detector→correlation→graph→Graph-RAG→report | PASS | live E2E with real OTel SDK exporters |
| Integration: Prometheus | PARTIAL | parsing + real HTTP client path vs a **local stub**; NOT TESTED against a real Prometheus |
| Integration: GitHub/GitLab | PARTIAL | API-shaped fixtures + HTTP client vs a **local stub**; NOT TESTED against real GitHub/GitLab |
| Integration: Neo4j | **BLOCKED** | adapter written (parameterised Cypher, label allow-list, uniqueness constraints) but never run against a server. Memory backend implements the same interface and is what all graph tests ran on. Run `scripts/verify_neo4j.py` |
| Integration: LLM / **Ollama** | PARTIAL | contract, JSON-mode fallback, model list/auto-detect/select, async stage, anti-hallucination validation vs **stub** OpenAI-compatible servers; **NOT TESTED against a real Ollama/model** (none available in the build sandbox), so explanation/suggestion *quality* is unverified |
| API: responses, invalid/missing params, formats, errors, service unavailable, API-key auth | PASS | `test_remediation_api_security.py` |
| DB: persistence across restart, dedup, timestamps, retrieval; graph idempotent MERGE | PASS (SQLite, memory graph) | Neo4j persistence BLOCKED |
| DB: behaviour when Neo4j unavailable | PASS | explicit fallback flagged in health; graph-build failure reported in pipeline steps, RCA still runs (`topology_source=correlation_edges`) |
| UI: pages load, filters, incident open, graph renders + node inspect + type filter, RCA, traces/logs/metrics/deployments, approve flow, empty/error states, XSS payload inert | PASS in jsdom | **not a real browser**: pixel layout, CSS rendering, real SVG hit-testing not verified |
| Reliability: garbage/invalid/gzip/oversized telemetry, partial success, LLM/graph/Prom/VCS failures | PASS | tests above |
| Security: secrets masked, none hardcoded (source scan), SQL injection inert, reset endpoint off by default, API key constant-time compare | PASS | no TLS/user accounts/rate-limits (out of scope) |
| No production remediation without approval | PASS | state machine + only `dry_run` executor exists |

## 4. Bugs found by testing and fixed
1. **Every service looked like a failure origin** (live data): FastAPI's internal ASGI `http send` spans mirror 5xx and are leaf spans. Now excluded from error/origin evidence; the 5xx rule applies only to SERVER/CLIENT spans. (Controlled synthetic data had hidden this.)
2. Incident subgraph lacked `CHILD_OF` edges: only error/slow spans were linked to the incident. All spans of graphed traces are now linked.
3. Cited evidence could fall outside the sampled graph (Graph-RAG verification failed): trace sampling now follows failure time, and unverified evidence triggers an automatic re-graph + re-retrieval.
4. A **deployment of an unrelated service was marked "implicated"** because it belonged to rank-3 candidate: only the top candidate's deployments are implicated.
5. OTLP protobuf `severityNumber` arrives as an enum name; logs without `severityText` were misread as INFO.
6. A caller whose callee exported **no telemetry** was ranked "likely" as the origin: now partial credit + `unobserved_callee` gap, never "likely".
7. Simultaneous independent failures were separated by sort order: 0.5 ms temporal ties.
8. Incident list filter matched only the primary service, not affected ones.
9. (v1.1) A latency false-positive appeared once in the normal-operation scenario on a CPU-starved host: added `DETECT_LATENCY_MIN_MS` (500 ms) absolute floor + unit test.
10. (v1.1) DB client spans (e.g. SQLite) were treated like an HTTP call to an *unobserved* service (partial credit); `db.*` spans now count as the real failing operation. New `database_error` cause + runbook.
11. (v1.1) Test harness: instrumenting TraceMind inside its own process created a self-tracing feedback loop (hang) - the test now uses a separate process; documented "never init() inside the TraceMind process".
12. Test-harness issues (not product bugs): detection window shorter than the fault burst polluted the baseline; cold-start requests polluted the first baseline (warm-up added); the originally planned "traffic surge" live scenario was host-CPU dependent and was **redesigned** (surge-only inconclusive case kept in pytest). No assertion was weakened to pass.

## 5. Known limitations / not done
* **Churn prediction is a heuristic risk indicator** from service experience only (no billing/engagement data, not a trained ML model).
* **Early-warning prediction is linear trend extrapolation**; it can miss sudden failures and may warn on benign drift.
* Chaos lab only drives the bundled demo services; it intentionally cannot target your own apps.
* Ollama/LLM quality (explanations, suggestions) not evaluated with a real model; small models may fall back to the deterministic template.
* No gRPC OTLP receiver (use `http/protobuf`).
* Baseline = preceding window: a long-lasting incident gradually becomes its own baseline; no seasonality.
* RCA weights are hand-set heuristics (not learned/calibrated); "evidence strength" is not a probability.
* Graph stores the 25 earliest relevant traces per incident (disclosed in the report), not every span.
* No GitHub webhook receiver (polling sync + `POST /api/deployments` only). No real remediation executors (by design).
* Not a high-volume system: single SQLite file, synchronous investigation.
* Real-browser UI testing, load testing, and long-duration soak not performed.


## Addendum: roadmap additions (build-sandbox results)

Environment: Python 3.12, **no FastAPI, no pytest, no network, no Neo4j/Ollama/Prometheus/GitHub/browser**.

| Suite | Result | How it was run |
|---|---|---|
| `tests/test_roadmap_rca_graph.py` | 13 passed | plain runner |
| `tests/test_roadmap_ml.py` | 13 passed | plain runner |
| `tests/test_roadmap_ops.py` | 18 passed | plain runner |
| Existing engine-level tests (graph, integrations, llm/graphrag, new_features, normalize, rca scenarios, remediation, store/anomaly/correlator) | 63 executed: 55 passed; 8 not passable here (live Neo4j, FastAPI HTTP client x5, OpenTelemetry SDK, `pytest.approx` in my shim) ; 26 skipped (HTTP client / parametrized) | pytest shim |
| `tests/test_roadmap_api.py` | **not executed** (needs FastAPI) | - |
| `tests/ui/ui.test.js` (jsdom) | **not executed**; dashboard JS syntax-checked with `node --check`; new tabs untested in any DOM | - |
| Real Neo4j, Ollama, Prometheus, GitHub/GitLab, real browser, load, soak | **not run** - scripts provided in `scripts/` | - |

One real regression was found and fixed during this run (an LLM client without `last_injection_findings`). Re-run the whole `pytest` suite in your environment.
