# Dataset-aware monitoring dashboard

This revision supersedes the earlier Chaos Lab repair notes. Previously the upload result was isolated, but the dashboard continued querying the live store. The UI now selects a stored telemetry dataset for the entire monitoring experience.

## Try the updated project

Use a fresh test instance, or back up your existing project and database first. In the extracted project folder on Windows PowerShell:

```powershell
python -m pip install -r requirements.txt
$env:GRAPH_BACKEND="memory"
$env:LLM_AUTO_DETECT="false"
python -m tracemind.app
```

Open `http://localhost:8000/#/chaos` and hard refresh (`Ctrl+F5`) after replacing the code. If you use an existing server, stop the old backend before starting this version. The settings above are optional for a simple standalone test; normal live deployment can retain its own Neo4j/Ollama configuration.

1. Run a built-in database failure with no file. The data-source banner displays BUILT-IN SIMULATION. Overview, service activity, Incidents and Telemetry & dependencies now show that run.
2. Drop or select `examples/chaos_lab/payment_failure_telemetry.json`, then click Upload & analyze. The banner changes to UPLOADED FILE and the monitoring pages show the uploaded dataset. Expected: 260 spans, 60 logs, 40 stored metric points, one incident, payment-service as suspected root cause; memory.utilization appears in the metric series.
3. Upload `examples/chaos_lab/healthy_telemetry.json`. Expected: 280 spans, 40 logs, zero metric points and no incident. Overview shows the corresponding service request counts and health. Live now is renamed Dataset activity for the historical snapshot, and includes INFO logs. Telemetry & dependencies shows the actual healthy logs, spans and topology. No fabricated RCA or metric points are generated.
4. Remove the file or use Default simulation to restore the last built-in run. With no previous simulation, use the available Chaos Lab controls to run one; the source otherwise returns to real live/demo telemetry. The Live data button explicitly switches to the real streaming database.

The examples are synthetic, not real-world production telemetry. Customer impact and predictions are recalculated for the selected source and may legitimately show insufficient data when the file does not contain customer attributes or sufficient time-series history.

## Architecture and scope

- The browser's active source is stored per tab in sessionStorage. A successful upload or simulation sets the dataset ID, and analytics API requests include `X-TraceMind-Dataset`. Old result links can reselect their dataset. A bad upload does not change the active source.
- Browser requests use `dataset=true` on `/api/ingest/file` and `/api/chaos/simulate`; legacy callers without that flag retain their previous API behavior. Every dataset has a separate SQLite database in `<workspace-db>.datasets/<dataset-id>.db`. A memory-configured workspace uses an application-owned temporary directory instead. Dataset reads are workspace-scoped and the original authorization rules remain enforced. No shared live records are replaced or duplicated into the live store.
- The existing Pipeline, RCA engine, correlation, anomaly detection, graph renderer, and metric renderer are reused. Healthy datasets are stored even without an incident. Incident graph snapshots remain persisted in SQLite, using the existing isolated memory graph. All dashboard views derive from the selected database. Historical windows are anchored to the dataset's timestamps, not the machine's current time.
- Overview and activity summarize the full dataset; forecast and customer windows remain configurable/limited and end at the dataset's recorded endpoint. The global Telemetry & dependencies view works without an incident; its log/span tables are capped at 500 displayed records per service selection (explicitly labelled); its graph is a sample of up to 150 spans and 100 logs plus the service topology. Metric series plot up to 500 points each from the existing bounded store query. This is an evidence graph, not a new claim of causation. Incident-specific tabs continue using the original RCA inputs.
- Connect shows selected discovery/ingest counts, but its connection endpoints and optional live-demo injection continue operating on live telemetry. System & AI shows actual server health/configuration; the Evaluation benchmark remains a global, separately measured benchmark. Dataset analyses cannot execute real remediation, change live data, or verify live recovery. Scoped investigations use synchronous AI explanation if configured so per-request dataset connections can close safely; the live pipeline's existing AI mode is unchanged.
- File removal changes the active dataset; it does not delete stored snapshots or real telemetry. Stored dataset DBs are not yet covered by the automatic live telemetry retention policy. For long-running deployments, manage disk usage and remove obsolete dataset DBs deliberately while the server is stopped. Do not remove the live database. The browser remembers only the current dataset and last simulation, not a dataset history catalog.

## Verification

- Full Python suite: **194 passed, 0 failed, 1 skipped**. The three new regression tests cover both sample files across views, historical log-only uploads, failed uploads, persistence across a server restart, and authenticated workspace/RBAC isolation.
- All 40 service/scenario combinations passed with default scenario parameters under the test configuration. Each run was checked for scoped Overview counts and available telemetry; the 36 faulty runs ranked the expected service first and the four healthy runs produced no incident.
- Chromium executed actual HTML/CSS/JS using an offline bridge to FastAPI TestClient (not mocked API output). Passed file selection, actual DataTransfer drag-and-drop, healthy/faulty dataset switching, Overview, activity logs, Incidents, telemetry graph, graph inspection, metric changes, RCA/causality graph links, file removal, fallback simulation, and return to live mode. Browser selection was verified in session storage; real browser reload over HTTP was not independently verified because direct navigation is blocked in this environment.
- Python compilation and JavaScript syntax check passed. Live Neo4j remains the one skipped integration test; live Ollama and optional external demo processes were not independently verified.

Run regression tests locally:

```powershell
python -m pytest -q -rs
```

For real-browser checks, use a fresh database, authentication disabled, standalone settings above, and run this in a second terminal (from the project root):

```powershell
python -m pip install playwright
python -m playwright install chromium
python -m scripts.test_dataset_browser
```

The browser test assumes an empty live database. Set `BASE` if your local server URL differs. The test creates isolated simulations and file datasets, and does not inject real faults.
