# Architecture

| Stage | Module | Notes |
|---|---|---|
| Ingestion | `otlp.py`, `app.py` | OTLP/HTTP JSON + protobuf (gzip ok) for traces/logs/metrics; invalid records are counted and rejected, never fatal |
| Normalisation | `normalize.py` | ns timestamps (s/ms/us/ns/ISO), severities, hex ids, validation; ASGI plumbing spans never count as errors |
| Store | `store.py` | SQLite (WAL), parameterised SQL, dedup by (trace,span)/log hash; incidents, reports, remediations persisted |
| Detection | `anomaly.py` | per-service RED stats from SERVER spans: 5xx spike, p95 latency vs baseline, volume change, unavailability |
| Incident | `pipeline.py` | anomalies grouped into one incident per episode; detection **triggers** investigation; auto-resolve optional |
| Correlation | `correlator.py` | log↔span links with method+confidence, span tree (self time, error children), dependencies from traces, deployments/commits, gaps + quality factor |
| Graph | `graph/` | Neo4j (`neo4j_store.py`) or identical in-memory store; builder writes Service, Incident, Trace, Span, LogEvent, Anomaly, Deployment, Commit, Error and 12 relationship types incl. OCCURRED_BEFORE; MERGE = idempotent |
| RCA | `rca.py`, `evidence.py` | multi-signal ranking, verdict rules, evidence index, facts separated from interpretation |
| Graph-RAG | `graphrag.py` | retrieves incident subgraph, verifies every cited evidence id exists in the graph (re-graphs missing traces), builds JSON context |
| LLM | `llm.py` | OpenAI-compatible; model/URL/key from env; output validated (unknown ids rejected, overconfidence corrected); deterministic fallback |
| Remediation | `remediation.py` | proposed → approved/rejected → executed_dry_run; audit history; never touches infrastructure |
| Dashboard | `static/` | vanilla JS SPA; custom SVG swimlane graph; every value escaped |

Graph schema: `(Service)-[SERVICE_CALLS|DEPENDS_ON]->(Service)`, `(Service)-[PRODUCED_SPAN]->(Span)`, `(Trace)-[HAS_SPAN]->(Span)`,
`(Span)-[CHILD_OF]->(Span)`, `(Span)-[EXPERIENCED_ERROR]->(Error)`, `(Service|Span)-[GENERATED_LOG]->(LogEvent)`,
`(Service)-[DETECTED_ANOMALY]->(Anomaly)`, `(Service)-[DEPLOYED_CHANGE]->(Deployment)-[INCLUDES_COMMIT]->(Commit)`,
`(event)-[OCCURRED_BEFORE {delta_ms}]->(event)` (ordering, **not** causation), `(x)-[ASSOCIATED_WITH_INCIDENT {method,confidence}]->(Incident)`.


## Roadmap additions (module map)

`explain.py` score breakdown · `graph_analysis.py` propagation/blast radius/snapshots · `llm_guard.py` redaction, injection screen, claim checks ·
`incident_memory.py` similar-incident retrieval · `detectors.py` / `forecast.py` / `bench_scenarios.py` / `evaluation.py` detection, forecasting, metrics ·
`lifecycle.py` / `notify.py` incident workflow · `auth.py` / `masking.py` security · `jobs.py` / `retention.py` scalability ·
`impact_model.py` optional trained churn comparison. Data flow with workers: ingestion API -> SQLite (per workspace) -> detector loop / `jobs` workers ->
correlation -> RCA (+ explanation) -> graph + Graph-RAG/Ollama (redacted, validated) -> dashboard.
