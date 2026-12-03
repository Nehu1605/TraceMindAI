# Connect your own (real) application

TraceMind receives standard **OpenTelemetry (OTLP/HTTP)**. Nothing you send is marked *simulated*, so it shows up as **LIVE**
(Dashboard → *Connect an app* lists every service it discovers, with first/last seen).

Endpoint = your TraceMind base URL, e.g. `http://localhost:8000` (the SDK appends `/v1/traces`, `/v1/logs`, `/v1/metrics`).
If you set `API_KEY`, send header `X-API-Key: <key>` (`OTEL_EXPORTER_OTLP_HEADERS="x-api-key=<key>"`).

## Option 1 - Python, one line
```python
from tracemind.instrument import init        # pip install -e /path/to/tracemind-ai  (or copy tracemind/instrument.py)
init("my-app", endpoint="http://localhost:8000")   # call BEFORE creating your FastAPI/Flask/Django app
```
Auto-instruments whatever is installed (FastAPI, Flask, Django, requests, httpx, sqlite3, psycopg2, SQLAlchemy, redis, aiohttp),
ships **traces + logs** (with trace_id/span_id attached automatically) and **process CPU/memory metrics**.
Try it on a real app: `python examples/real_app/app.py` then `python examples/real_app/traffic.py`
(a bookstore on a real SQLite file; `POST /admin/lock` causes a *real* "database is locked" failure).

## Option 2 - Python, zero code change
```bash
pip install opentelemetry-distro opentelemetry-exporter-otlp-proto-http && opentelemetry-bootstrap -a install
export OTEL_SERVICE_NAME=my-app OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:8000 OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf
export OTEL_TRACES_EXPORTER=otlp OTEL_LOGS_EXPORTER=otlp OTEL_PYTHON_LOGGING_AUTO_INSTRUMENTATION_ENABLED=true
opentelemetry-instrument python your_app.py
```
## Node.js / Java / others
```bash
# Node
npm i @opentelemetry/auto-instrumentations-node
OTEL_SERVICE_NAME=my-app OTEL_EXPORTER_OTLP_ENDPOINT=http://localhost:8000 OTEL_EXPORTER_OTLP_PROTOCOL=http/protobuf \
  node --require @opentelemetry/auto-instrumentations-node/register app.js
# Java
java -javaagent:opentelemetry-javaagent.jar -Dotel.service.name=my-app -Dotel.exporter.otlp.endpoint=http://localhost:8000 \
     -Dotel.exporter.otlp.protocol=http/protobuf -jar app.jar
```
Go/.NET/Ruby/PHP: use the language's OTel SDK with the **OTLP/HTTP** exporter (protobuf or JSON) pointed at TraceMind.
**gRPC is not supported** - choose `http/protobuf`.

## Option 3 - you already run an OpenTelemetry Collector
```yaml
exporters:
  otlphttp/tracemind: {endpoint: http://localhost:8000}       # add headers: {x-api-key: ...} if API_KEY is set
service:
  pipelines:
    traces: {exporters: [otlphttp/tracemind]}
    logs:   {exporters: [otlphttp/tracemind]}
    metrics: {exporters: [otlphttp/tracemind]}
```
## Option 4 - logs only from any app (file tailer)
```bash
python scripts/tail_logs.py --file /var/log/my-app.log --service my-app --url http://localhost:8000
```
JSON-lines and plain-text logs are parsed; lines that contain `trace_id=<32 hex>` / `span_id=<16 hex>` are correlated exactly,
all others are stored and only weakly linked (confidence 0.4, clearly labelled). Raw JSON ingestion: `POST /api/ingest/logs`.

## Make the results much better
* **Propagate trace context** between services (W3C `traceparent`) - the auto-instrumentations do this for HTTP clients/servers.
  Without it TraceMind can still detect incidents but reports an *unobserved callee* gap instead of guessing the cause.
* **Put trace ids in logs** (Option 1/2 do it automatically) for exact log↔span correlation.
* **Add business context:** `span.set_attribute("app.customer_id", user_id)` on the request span → enables **churn-risk analysis**.
* **Record deployments:** `curl -X POST :8000/api/deployments -d '{"service":"my-app","version":"v1.4.2","commit_sha":"<sha>"}' -H 'content-type: application/json'`
  from your CI/CD, or set `VCS_REPOS`/`GITHUB_TOKEN` to pull commits and deployments.
* **Prometheus:** set `PROMETHEUS_URL`; CPU/memory/latency series become evidence and feed the early-warning predictor.

## Verify the connection
1. *Connect an app* page: your service appears with a green **LIVE** badge within seconds.
2. *Live now* page: the narrative says how many spans/logs per second arrive and what is healthy/failing.
3. *System & AI*: OTLP ingestion shows `ok`.
4. Rejected telemetry is counted, never fatal: `GET /api/health` → `otlp_traces_ingestion.rejected`.

Never run `tracemind.instrument.init()` **inside** the TraceMind server process (it would trace its own database writes).
