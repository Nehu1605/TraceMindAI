# Chaos Lab dual-mode repair

> Historical repair notes. The current dashboard behavior and final test results supersede the older isolation/UI descriptions below: see [DATASET_DASHBOARD.md](DATASET_DASHBOARD.md).

## Start on Windows (PowerShell)

From the extracted `tracemind-ai` folder:

```powershell
python -m pip install -r requirements.txt
$env:GRAPH_BACKEND="memory"
$env:LLM_AUTO_DETECT="false"
python -m tracemind.app
```

Open `http://localhost:8000/#/chaos`. These optional environment settings are for the simplest standalone test, not required to use the lab. For your regular deployment retain your Neo4j and Ollama settings. Restart the backend after replacing files; refresh the browser with Ctrl+F5. Back up the old project and database before replacing your code. The new SQLite table is created automatically; do not delete your existing database.

## Three independent paths

1. Built-in simulation: choose one of the four services and any of the ten modes; click **Run simulation**. No file, external demo process, or `CHAOS_ENABLED` required. This is a bounded synthetic scenario, not a fault injected into a real running service. The existing RCA engine computes the verdict.
2. File analysis: choose or drop a telemetry file, optionally set its service name, and click **Upload & analyze**. The response shows the actual accepted/rejected record counts, services, time range and resulting incidents. Open an incident to inspect RCA, graph, traces, logs and metrics. Remove the file to clear its result; the simulation remains available regardless of selection. Use supported telemetry files only, not arbitrary source code, ZIP archives, PDF or CSV.
3. Existing live demo: set `CHAOS_ENABLED=true` on the backend and run `python demo/run_demo.py --rps 5` in a separate terminal. This still uses the existing `/api/chaos` endpoint and configured demo targets. It remains disabled by default and never silently falls back to simulation.

## Changes and design decisions

- New `/api/chaos/catalog` and `/api/chaos/simulate` endpoints; catalog is independent of external service probes.
- File upload UI selects first, then explicitly uploads; selection, errors, busy state and results are independent of simulation. Both file picker and drag/drop use the same selection path. Added remove/reset and rejected record details.
- `/api/ingest/file?isolated=true` runs the standard anomaly detector on a temporary store using only the supplied file, then applies the existing small-file fallback. Lab results are not mixed into live ingestion. Overview/Connect retain legacy import behavior but analyze the uploaded file independently. File upload now uses a worker thread, bounded gzip decompression, upload size validation and the multipart dependency.
- New `analysis_inputs` table retains incident-specific normalized, masked telemetry and graph snapshots. Scoped RCA builds a fresh memory graph and saves it in SQLite to prevent global graph relationships from leaking into a report. Scoped re-investigation, trace/log/metrics tabs and graph retrieval use that original input. Live investigations continue using the configured graph backend (Neo4j or memory). Scoped incidents are not merged with streaming incidents or auto-resolved by live telemetry, and do not send external notifications. No live recovery is inferred from an isolated snapshot. Healthy runs do not create an incident/snapshot.
- This intentionally creates a separate incident per anomalous lab run rather than merging unrelated uploads. Existing raw-import behavior on Overview/Connect still makes imported records visible to live monitoring; use the Chaos Lab upload for isolation.
- Retained existing weighted RCA, anomaly rules and optional LLM configuration. A log-only upload can produce an inconclusive verdict; metrics-only/deployment-only data does not establish health or a cause under current rules. Synthetic scenarios are not evidence of real-world RCA accuracy. Long files use sampled detection windows; mixed independent faults in a single file may still be reported as one incident. The new snapshot data follows incident/report retention (not raw telemetry purge); stored analysis inputs remain until reset or explicit database maintenance.

## Verification performed

- `pytest -q tests/test_chaos_dual_mode.py tests/test_file_ingest.py`: **21 passed** (13 new cases and 8 existing cases).
- Full Python suite: **189 passed, 1 skipped, 2 failed**. Both failures were independently reproduced in the untouched uploaded ZIP: `test_lifecycle_endpoints_validate_and_audit` (premature recovery transition accepted) and `test_auth_required_rbac_and_workspace_isolation` (one-character username rejected). They are outside this fix and have not been hidden or changed.
- All 40 combinations of four services and ten modes were exercised directly with default detector settings and a memory graph. The four healthy runs returned healthy; all 36 fault runs produced the selected service as suspected cause under default parameters.
- All three bundled sample files were exercised using the actual API. Healthy log: no incident. Faulty log: detected, inconclusive. Failing trace file: detected, suspected database-service.
- `node --check tracemind/static/app.js` and Python compile checks passed.
- Existing live demo proxy test passed using a local HTTP test service. Real OTel demo services, Neo4j and Ollama were not verified in this environment. Real Chromium navigation was blocked by the environment's browser policy (`ERR_BLOCKED_BY_ADMINISTRATOR`); frontend interaction is not independently browser-verified. The script below can check it on your own machine.

## Follow-up minimal-code audit

- Removed duplicate file-selection label rendering; the existing refresh handler is the sole renderer. Simulation requests now send only parameters supported by the selected mode, avoiding stale invalid values from hidden fields. Added a regression case for switching from an invalid latency delay to an HTTP 500 simulation. No new application modules or dependencies were introduced in this follow-up.
- Re-ran the full Python suite before these frontend-only changes: 189 passed, 2 pre-existing failures, 1 skipped. After the changes, all 21 Chaos Lab/file-ingest tests and the JavaScript syntax check passed. Exercised all 40 combinations through the FastAPI endpoint using the default detector configuration; all four healthy and 36 faulty runs returned the expected results. All three bundled sample uploads returned the expected results, with no contamination of live telemetry.
- Chromium interactions passed with the actual HTML/CSS/JS loaded inline and a fetch bridge to the real FastAPI TestClient: no-file simulation, file picker, upload, DataTransfer drop, healthy output, removal, switching away from an invalid hidden field, another simulation, RCA report and graph navigation. The bridge replaces browser HTTP transport and session storage only for this offline test; direct browser navigation to the running server remains blocked by the environment. Full local network/browser verification, live demo processes, Neo4j and Ollama are still not verified here.

## Local browser regression

With TraceMind running, in a second terminal:

```powershell
python -m pip install playwright
python -m playwright install chromium
python scripts/test_chaos_browser.py
```

The script tests file picker, drag/drop, healthy/faulty output, file removal, no-file simulation, RCA and graph navigation. Run against a local test instance (it creates simulated incidents). If your server uses a different port set `BASE` to its URL. It assumes authentication is disabled for the test instance.
