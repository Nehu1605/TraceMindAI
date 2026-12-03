/* TraceMind dashboard - vanilla JS, no build step, no external requests.
   All dynamic text goes through esc(): telemetry (log bodies, span names) is untrusted input. */
"use strict";
const $ = (s, r = document) => r.querySelector(s);
const esc = (v) => String(v ?? "").replace(/[&<>"']/g, (c) => ({ "&": "&amp;", "<": "&lt;", ">": "&gt;", '"': "&quot;", "'": "&#39;" }[c]));
const view = () => $("#view");
let timer = null, graphState = { hidden: new Set(["Trace"]), hiddenRel: new Set(["ASSOCIATED_WITH_INCIDENT", "PRODUCED_SPAN", "HAS_SPAN"]) };

// The data source belongs to this browser tab, not to global server state.
const stored = (key) => { try { return JSON.parse(sessionStorage.getItem(key)); } catch { return null; } };
let activeDataset = stored("tm_dataset"), lastSimulation = stored("tm_simulation"), telemetryService = "";
const scopedPath = (p) => /^\/api\/(?:dataset|telemetry|connect|overview|services|anomalies|incidents|live|predictions|churn|customer-impact|forecast|deployments|remediations|metrics\/incidents|jobs|memory|notifications|traces)(?:[/?]|$)/.test(p);
function sourceBar() {
  const el = $("#dataset-bar"); if (!el) return;
  const d = activeDataset;
  el.innerHTML = `<div class="panel row" style="margin-bottom:16px;justify-content:space-between"><div><b>Data source: ${d ? (d.source === "chaos_lab" ? "BUILT-IN SIMULATION" : "UPLOADED FILE") : "LIVE / DEMO TELEMETRY"}</b>${d ? ` · ${esc(d.filename)}<div class="muted">Historical snapshot. Monitoring views use this source only.</div>` : '<div class="muted">Connect an app or run a default scenario in Chaos Lab.</div>'}</div><div class="row"><a href="#/overview">Overview</a><a href="#/telemetry">Telemetry</a><a href="#/chaos">Chaos Lab</a>${d || lastSimulation ? '<button id="source-default">Default simulation</button>' : ''}${d ? '<button id="source-live">Live data</button>' : ''}</div></div>`;
  const switchTo = (r) => { chooseDataset(r); if (location.hash.startsWith("#/incidents/")) location.hash = "#/overview"; else route(); };
  const live = $("#source-live"); if (live) live.onclick = () => switchTo(null);
  const def = $("#source-default"); if (def) def.onclick = () => { if (lastSimulation) switchTo(lastSimulation); else { chooseDataset(null); if (location.hash === "#/chaos") route(); else location.hash = "#/chaos"; } };
}
function chooseDataset(result) {
  activeDataset = result?.dataset_id ? {dataset_id: result.dataset_id, filename: result.filename, source: result.source} : null;
  if (activeDataset) sessionStorage.setItem("tm_dataset", JSON.stringify(activeDataset)); else sessionStorage.removeItem("tm_dataset");
  if (activeDataset?.source === "chaos_lab") { lastSimulation = activeDataset; sessionStorage.setItem("tm_simulation", JSON.stringify(lastSimulation)); }
  liveAI = ""; churnAI = null; telemetryService = ""; listFilter = {status:"", severity:"", service:""}; sourceBar();
}
function leaveUpload(result) {
  if (activeDataset?.source === "file_upload" && (!result || activeDataset.dataset_id === result.dataset_id)) chooseDataset(lastSimulation);
}
function toast(msg) {
  const t = $("#toast"); t.textContent = msg; t.classList.add("show");
  clearTimeout(toast._t); toast._t = setTimeout(() => t.classList.remove("show"), 3500);
}

async function api(path, opts = {}) {
  const headers = { ...(opts.headers || {}) };
  if (!("Content-Type" in headers) && !(opts.body instanceof Blob)) headers["Content-Type"] = "application/json";
  if (activeDataset && scopedPath(path)) headers["X-TraceMind-Dataset"] = activeDataset.dataset_id;
  const key = sessionStorage.getItem("tm_api_key"), tok = sessionStorage.getItem("tm_token");
  if (tok) headers["Authorization"] = "Bearer " + tok; else if (key) headers["X-API-Key"] = key;
  let res;
  try { res = await fetch(path, { ...opts, headers }); }
  catch (e) { throw new Error("Backend unreachable: " + e.message); }
  if (res.status === 401 && path !== "/api/auth/login") {
    const peek = await res.clone().json().catch(() => ({}));
    if (/Bearer/.test(peek.detail || "")) { sessionStorage.removeItem("tm_token"); lastSimulation = null; sessionStorage.removeItem("tm_simulation"); chooseDataset(null); if (location.hash !== "#/login") location.hash = "#/login"; throw new Error("Sign in required"); }
    const k = window.prompt("This TraceMind server requires an API key (X-API-Key):");
    if (k) { sessionStorage.setItem("tm_api_key", k); return api(path, opts); }
    throw new Error("Unauthorized (API key required)");
  }
  const text = await res.text();
  let body; try { body = text ? JSON.parse(text) : {}; } catch { body = { detail: text }; }
  if (!res.ok) throw new Error(body.detail || body.error || ("HTTP " + res.status));
  return body;
}
const post = (p, b = {}) => api(p, { method: "POST", body: JSON.stringify(b) });

const sev = (s) => `<span class="pill sev-${esc(s)}">${esc(s)}</span>`;
const st = (s) => `<span class="pill st-${esc(s)}">${esc(String(s).replace(/_/g, " "))}</span>`;
const fmtTs = (iso) => iso ? esc(iso.replace("T", " ").replace("+00:00", "Z")) : "-";
const pct = (v) => v == null ? "-" : (v * 100).toFixed(1) + "%";
const loading = () => (view().innerHTML = '<p class="loading">Loading…</p>');
const fail = (e) => (view().innerHTML = `<div class="error-box" role="alert"><b>Could not load data.</b> ${esc(e.message)}<br><button id="retry">Retry</button></div>`, $("#retry").onclick = route);

/* ------------------------------------------------------------------ file drop & upload */
const newUpload = () => ({ busy: false, file: null, service: "", result: null, error: null });
const uploadState = newUpload(), labUploadState = newUpload();
const simState = { busy: false, result: null, error: null, service: "database-service", mode: "db_down", delay: 1500, rate: 0.5 };

function renderUploadResult(state = uploadState, clearId = "file-clear") {
  if (state.error) return `<div class="error-box" role="alert"><b>Analysis failed.</b> ${esc(state.error)}</div>`;
  const r = state.result;
  if (!r) return "";
  const a = r.accepted || {};
  const parts = [`${a.spans || 0} span(s)`, `${a.logs || 0} log(s)`, `${a.metrics || 0} metric(s)`];
  if (a.deployments) parts.push(`${a.deployments} deployment(s)`);
  const sourceAttr = r.dataset_id ? `data-dataset="${esc(r.dataset_id)}"` : "";
  const incs = (r.incidents || []).map((i) => `<div class="ev ${i.severity === "critical" || i.severity === "high" ? "err" : ""}">
    <div><a ${sourceAttr} href="#/incidents/${enc(i.id)}/rca"><b>${esc(i.id)}</b></a> ${sev(i.severity)} ${st(i.status)}
      ${i.verdict ? `· verdict: <b>${esc(i.verdict)}</b>` : ""}${i.root_cause_service ? ` · suspected root cause: <b>${esc(i.root_cause_service)}</b>` : ""}</div>
    ${i.summary ? `<div>${esc(i.summary)}</div>` : ""}
    <div class="meta"><a ${sourceAttr} href="#/incidents/${enc(i.id)}/rca">RCA report</a> · <a ${sourceAttr} href="#/incidents/${enc(i.id)}/graph">Causality graph</a> · <a ${sourceAttr} href="#/incidents/${enc(i.id)}/traces">Traces</a> · <a ${sourceAttr} href="#/incidents/${enc(i.id)}/logs">Logs</a></div>
  </div>`).join("");
  const cls = r.incidents && r.incidents.length ? "banner suspected" : "facts";
  return `<div class="${cls}">
    <div class="row" style="justify-content:space-between">
      <div><b>${esc(r.filename)}</b> ${r.simulated ? `<span class="badge sim">SIMULATED</span>` : ""} <span class="pill st-detected">${esc(r.format)}</span> · accepted ${parts.join(", ")}${r.rejected ? ` · rejected ${r.rejected}` : ""}</div>
      <button type="button" id="${clearId}">Clear</button>
    </div>
    <div class="muted" style="margin:4px 0">Services: ${r.services && r.services.length ? r.services.map(esc).join(", ") : "none"}${r.time_range && r.time_range.start ? ` · window ${fmtTs(r.time_range.start)} → ${fmtTs(r.time_range.end)}` : ""}</div>
    ${r.dataset_id ? `<div class="row" style="margin:6px 0"><a ${sourceAttr} href="#/overview">View dataset overview</a><a ${sourceAttr} href="#/telemetry">View all logs, traces, metrics &amp; dependencies</a><a ${sourceAttr} href="#/live">Service activity</a></div>` : ""}
    ${incs || (r.status === "healthy" ? `<p style="margin:6px 0 0">No anomalies detected in the supplied telemetry using the current rules.</p>` : r.status === "insufficient_data" ? `<p>Insufficient evidence: metrics or deployment records alone are not enough for the current RCA detector. Add traces or logs.</p>` : `<p style="margin:6px 0 0" class="muted">No usable telemetry records found.</p>`)}
    ${(r.errors || []).length ? `<details><summary>Rejected record details (${r.rejected})</summary>${r.errors.map((e) => `<div class="ev err">${esc(e)}</div>`).join("")}</details>` : ""}
  </div>`;
}

function fileUploadSection(isolated = false) {
  const state = isolated ? labUploadState : uploadState;
  const f = state.file;
  return `<h2>${isolated ? "2. Analyze your own telemetry file" : "Add file"}</h2>
    <div class="panel">
      ${isolated ? `<p class="muted">Optional: select or drop a telemetry file, then click Upload &amp; analyze. Successful analysis switches all monitoring views to this file. Remove it to return to the previous default simulation or live data.</p>` : ""}
      <div id="dropzone" class="dropzone" tabindex="0" role="button" aria-label="Drop a telemetry or log file here or click to choose a file">
        <input id="file-input" type="file" accept=".json,.jsonl,.ndjson,.log,.txt,.pb,.bin,.gz" hidden>
        <p style="margin:0 0 6px"><b>Drop a file here</b> or <button type="button" id="file-browse">Choose file</button></p>
        <p class="muted" style="margin:0;font-size:12.5px">Supports OTLP JSON / Protobuf (<span class="mono">.json</span>, <span class="mono">.pb</span>), TraceMind log batches (<span class="mono">.json</span>), JSONL (<span class="mono">.jsonl</span>, <span class="mono">.ndjson</span>), plain logs (<span class="mono">.log</span>, <span class="mono">.txt</span>), and <span class="mono">.gz</span>.</p>
      </div>
      <div class="row" style="margin-top:10px">
        <label>Service name <input id="file-svc" placeholder="optional (for plain logs)" value="${esc(state.service)}"></label>
        <button type="button" id="file-upload" class="primary" ${f && !state.busy ? "" : "disabled"}>Upload &amp; analyze</button>
        <button type="button" id="file-remove" ${f && !state.busy ? "" : "disabled"}>Remove file</button>
        <span id="file-selected" class="muted"></span>
      </div>
      <div id="file-result" style="margin-top:12px">${renderUploadResult(state)}</div>
    </div>`;
}

function wireFileUpload(isolated = false) {
  const state = isolated ? labUploadState : uploadState;
  const dz = $("#dropzone"), fi = $("#file-input"), br = $("#file-browse"), btn = $("#file-upload"), svc = $("#file-svc");
  if (!dz || !fi) return;
  const selected = $("#file-selected"), result = $("#file-result"), remove = $("#file-remove");
  const refresh = () => {
    if (!dz.isConnected) return;
    const f = state.file;
    selected.textContent = state.busy ? `Analyzing ${f.name}…` : f ? `${f.name} (${(f.size / 1024).toFixed(1)} KB)` : "No file selected";
    btn.disabled = !f || state.busy; remove.disabled = (!f && activeDataset?.source !== "file_upload") || state.busy;
    br.disabled = fi.disabled = svc.disabled = state.busy;
    result.innerHTML = renderUploadResult(state);
    const clear = $("#file-clear", result);
    if (clear) clear.onclick = () => { leaveUpload(state.result); state.result = state.error = null; refresh(); if (!isolated) route(); };
  };
  const select = (file) => {
    if (!file || state.busy) return;
    state.file = file; state.result = state.error = null;
    if (file.size > 20 * 1024 * 1024 || !file.size) {
      state.error = file.size ? "File exceeds the 20 MB limit" : "File is empty";
      state.file = null;
    }
    refresh();
  };
  const run = async () => {
    if (state.busy || !state.file || (isolated && simState.busy)) return;
    const file = state.file;
    state.busy = true; state.error = state.result = null;
    state.service = svc.value.trim(); refresh();
    try {
      const q = `filename=${enc(file.name)}&service=${enc(state.service)}&isolated=true&dataset=true`;
      state.result = await api(`/api/ingest/file?${q}`, { method: "POST", body: file, headers: { "Content-Type": "application/octet-stream" } });
      chooseDataset(state.result);
      toast("File analyzed: " + file.name + " — monitoring views updated");
    } catch (err) { state.error = err.message; toast("Upload failed: " + err.message); }
    finally {
      state.busy = false;
      if (dz.isConnected) { refresh(); if (!isolated && state.result) route(); }
      else if (state.result || location.hash === (isolated ? "#/chaos" : "#/connect") || (!isolated && location.hash === "#/overview")) route();
    }
  };
  svc.oninput = () => { state.service = svc.value; };
  br.onclick = (e) => { e.stopPropagation(); if (!state.busy) fi.click(); };
  dz.onclick = (e) => { if (e.target !== fi && e.target !== br && !state.busy) fi.click(); };
  dz.onkeydown = (e) => { if (e.target === dz && (e.key === "Enter" || e.key === " ") && !state.busy) { e.preventDefault(); fi.click(); } };
  dz.ondragover = (e) => { e.preventDefault(); if (!state.busy) dz.classList.add("dragover"); };
  dz.ondragleave = () => dz.classList.remove("dragover");
  dz.ondrop = (e) => { e.preventDefault(); dz.classList.remove("dragover"); select(e.dataTransfer?.files?.[0]); };
  fi.onchange = () => { select(fi.files?.[0]); fi.value = ""; };
  btn.onclick = run;
  remove.onclick = () => { leaveUpload(state.result); state.file = state.result = state.error = null; fi.value = ""; refresh(); if (!isolated) route(); };
  refresh();
}

/* ------------------------------------------------------------------ overview */
async function pageOverview() {
  const o = await api("/api/overview");
  const i = o.incidents;
  view().innerHTML = `
    <h1>Overview</h1><p class="sub">${activeDataset ? "Service and incident statistics from the selected dataset (entire recorded window)." : "Live state from the TraceMind backend. Nothing on this page is static."}</p>
    <div class="grid4">
      <div class="stat"><b>${i.total}</b><span>Total incidents</span></div>
      <div class="stat"><b>${i.active}</b><span>Active incidents</span></div>
      <div class="stat"><b>${i.resolved}</b><span>Resolved</span></div>
      <div class="stat ${i.critical ? "hot" : ""}"><b>${i.critical}</b><span>Critical (active)</span></div>
    </div>
    ${activeDataset ? `<h2>Dataset telemetry</h2><div class="grid4"><div class="stat"><b>${(o.ingest.traces || {}).accepted || 0}</b><span>Spans accepted</span></div><div class="stat"><b>${(o.ingest.logs || {}).accepted || 0}</b><span>Logs accepted</span></div><div class="stat"><b>${(o.ingest.metrics || {}).accepted || 0}</b><span>Metric points accepted</span></div><div class="stat"><b>${o.services.length}</b><span>Services observed</span></div></div><p><a href="#/telemetry">Inspect actual logs, traces, metric trends and dependency graph →</a></p>` : ""}
    <h2>Service health</h2>
    ${o.services.length ? `<table><thead><tr><th>Service</th><th>Status</th><th>Requests (window)</th><th>5xx rate</th><th>p95 latency</th><th>Last span</th><th>Active incidents</th></tr></thead><tbody>
      ${o.services.map((s) => `<tr><td><b>${esc(s.service)}</b></td><td>${st(s.status)}</td><td>${s.requests}</td><td>${pct(s.error_rate)}</td><td>${s.p95_ms == null ? "-" : s.p95_ms + " ms"}</td><td class="mono">${fmtTs(s.last_seen)}</td>
      <td>${s.active_incidents.map((x) => `<a href="#/incidents/${esc(x)}">${esc(x)}</a>`).join("<br>") || "-"}</td></tr>`).join("")}</tbody></table>`
      : `<div class="empty">No telemetry received yet. Point an OpenTelemetry OTLP/HTTP exporter at <span class="mono">/v1/traces</span> and <span class="mono">/v1/logs</span> of this server.</div>`}
    <h2>Recent anomalies</h2>
    ${o.recent_anomalies.length ? `<table><thead><tr><th>Detected</th><th>Service</th><th>Type</th><th>Severity</th><th>Incident</th></tr></thead><tbody>
      ${o.recent_anomalies.map((a) => `<tr><td class="mono">${fmtTs(a.detected_at)}</td><td>${esc(a.service)}</td><td>${esc(a.type)}</td><td>${sev(a.severity)}</td><td><a href="#/incidents/${esc(a.incident_id)}">${esc(a.incident_id)}</a></td></tr>`).join("")}</tbody></table>`
      : '<div class="empty">No anomalies detected.</div>'}
    <h2>Actions</h2>
    <div class="row"><button id="run-detect" class="primary" ${activeDataset ? "disabled" : ""}>Run anomaly detection now</button><span class="muted">${activeDataset ? "This snapshot was analyzed on import. Run another scenario or upload another file to refresh the evidence." : "Detection also runs automatically in the background."}</span></div>
    <p id="detect-out" class="muted"></p>
    ${fileUploadSection()}`;
  wireFileUpload();
  $("#run-detect").onclick = async (e) => {
    e.target.disabled = true;
    try { const r = await post("/api/detect"); $("#detect-out").textContent = `Detected ${r.anomalies_detected} anomaly(ies); ${r.new_anomalies} new; investigated ${r.incidents_investigated.length} incident(s).`; toast("Detection finished"); route(); }
    catch (err) { toast("Detection failed: " + err.message); } finally { e.target.disabled = false; }
  };
}

/* ------------------------------------------------------------------ incidents list */
let listFilter = { status: "", severity: "", service: "" };
async function pageIncidents() {
  const q = new URLSearchParams(Object.entries(listFilter).filter(([, v]) => v)).toString();
  const d = await api("/api/incidents" + (q ? "?" + q : ""));
  view().innerHTML = `
    <h1>Incidents</h1><p class="sub">Created automatically by anomaly detection; each one triggers an investigation.</p>
    <div class="filters">
      <label>Status <select id="f-status"><option value="">all</option>${["detected", "investigating", "rca_complete", "rca_failed", "resolved"].map((s) => `<option ${listFilter.status === s ? "selected" : ""}>${s}</option>`).join("")}</select></label>
      <label>Severity <select id="f-sev"><option value="">all</option>${["critical", "high", "medium", "low"].map((s) => `<option ${listFilter.severity === s ? "selected" : ""}>${s}</option>`).join("")}</select></label>
      <label>Service <input id="f-svc" placeholder="exact name" value="${esc(listFilter.service)}"></label>
      <button id="f-apply">Apply</button><button id="f-clear">Clear</button>
    </div>
    ${d.items.length ? `<table><thead><tr><th>Incident</th><th>Severity</th><th>Affected service(s)</th><th>Detected</th><th>Status</th><th>Verdict</th></tr></thead><tbody>
    ${d.items.map((i) => `<tr class="click" tabindex="0" data-id="${esc(i.id)}"><td><a href="#/incidents/${esc(i.id)}">${esc(i.id)}</a></td><td>${sev(i.severity)}</td>
      <td>${esc(i.service)}${(i.affected_services || []).length > 1 ? ` <span class="muted">+${i.affected_services.length - 1} more</span>` : ""}</td>
      <td class="mono">${fmtTs(i.detected_at)}</td><td>${st(i.status)}</td><td>${esc((i.investigation || {}).verdict || "-")}</td></tr>`).join("")}</tbody></table>`
      : `<div class="empty">${q ? "No incidents match these filters." : "No incidents yet."}</div>`}`;
  const apply = () => { listFilter = { status: $("#f-status").value, severity: $("#f-sev").value, service: $("#f-svc").value.trim() }; route(); };
  $("#f-apply").onclick = apply;
  $("#f-clear").onclick = () => { listFilter = { status: "", severity: "", service: "" }; route(); };
  document.querySelectorAll("tr.click").forEach((r) => { r.onclick = () => (location.hash = "#/incidents/" + r.dataset.id); r.onkeydown = (e) => { if (e.key === "Enter") r.onclick(); }; });
}

/* ------------------------------------------------------------------ incident detail */
const TABS = [["rca", "RCA report"], ["graph", "Causality graph"], ["traces", "Traces"], ["logs", "Logs"], ["metrics", "Metrics"], ["deployments", "Deployments & commits"], ["explain", "Score breakdown"], ["analysis", "Investigate"], ["lifecycle", "Lifecycle"]];
async function pageIncident(id, tab) {
  const inc = await api("/api/incidents/" + encodeURIComponent(id));
  const head = `
    <p class="muted"><a href="#/incidents">Incidents</a> / ${esc(inc.id)}</p>
    <div class="row" style="justify-content:space-between"><div><h1>${esc(inc.id)} ${sev(inc.severity)} ${st(inc.status)}</h1>
      <p class="sub">Primary service <b>${esc(inc.service)}</b>${(inc.affected_services || []).length ? " · affected: " + inc.affected_services.map(esc).join(", ") : ""} ${inc.analysis_source ? ` · ${inc.analysis_source === "chaos_lab" ? "SIMULATED lab" : "File analysis"}: ${esc(inc.analysis_name)}` : ""} · detected ${fmtTs(inc.detected_at)} · window ${fmtTs(inc.window_start)} → ${fmtTs(inc.window_end)}</p></div>
      <div class="row"><button id="reinv">Re-run investigation</button><button id="resolve" ${inc.status === "resolved" ? "disabled" : ""}>Mark resolved</button></div></div>
    <div class="tabs" role="tablist">${TABS.map(([k, n]) => `<a role="tab" href="#/incidents/${esc(id)}/${k}" class="${k === tab ? "active" : ""}">${n}</a>`).join("")}</div>
    <div id="tabbody"><p class="loading">Loading…</p></div>`;
  view().innerHTML = head;
  $("#reinv").onclick = async (e) => { e.target.disabled = true; try { await post(`/api/incidents/${encodeURIComponent(id)}/investigate`); toast("Investigation re-run"); route(); } catch (x) { toast(x.message); e.target.disabled = false; } };
  $("#resolve").onclick = async () => { const a = window.prompt("Your name (recorded in the audit trail):"); if (!a) return; try { await post(`/api/incidents/${encodeURIComponent(id)}/resolve`, { actor: a, note: "resolved from dashboard" }); toast("Marked resolved"); route(); } catch (x) { toast(x.message); } };
  try { await ({ rca: tabRca, graph: tabGraph, traces: tabTraces, logs: tabLogs, metrics: tabMetrics, deployments: tabDeployments, explain: tabExplain, analysis: tabAnalysis, lifecycle: tabLifecycle }[tab] || tabRca)(id); }
  catch (e) { $("#tabbody").innerHTML = `<div class="error-box" role="alert">${esc(e.message)}</div>`; }
}

function evBlock(ev, idx) {
  const e = idx[ev] || {};
  return `<div class="ev ${/error|ERROR|5\d\d/.test(e.text || "") ? "err" : ""}"><div>${esc(e.text || ev)}</div><div class="meta mono">${esc(ev)} · ${fmtTs(e.ts)}${e.link_method ? " · log link: " + esc(e.link_method) + " (" + esc(e.link_confidence) + ")" : ""}${e.simulated ? " · SIMULATED" : ""}</div></div>`;
}

async function tabRca(id) {
  let r;
  try { r = await api(`/api/incidents/${encodeURIComponent(id)}/rca`); }
  catch (e) { $("#tabbody").innerHTML = `<div class="empty">No RCA report yet. ${esc(e.message)}</div>`; return; }
  if (r.verdict === "failed") { $("#tabbody").innerHTML = `<div class="banner failed"><b>Investigation failed.</b> ${esc(r.error)}</div>`; return; }
  const ex = r.explanation, x = ex.explanation, idx = r.evidence_index || {};
  const sources = ex.source === "llm" ? `LLM <span class="mono">${esc(ex.model)}</span> (output validated against evidence ids)` : `Deterministic template - no LLM was used. <span class="muted">${esc(ex.llm_status)}</span>`;
  const ai = r.ai || {};
  const pending = ai.status === "pending" || ai.status === "running";
  const aiBanner = pending ? `<div class="aibox"><span class="spin"></span><b>AI analysis is running</b> (Ollama / LLM) - the evidence-based report below is already complete; the AI explanation and suggested solutions will appear automatically.</div>`
    : ai.status === "done" ? `<div class="aibox">AI explanation and solutions generated by <b>${esc(ai.model)}</b>. All cited evidence ids were validated against the graph${(ai.suggestions_rejected || []).length ? "; " + ai.suggestions_rejected.length + " unsupported suggestion(s) were rejected" : ""}.</div>`
    : ai.status === "disabled" ? `<div class="aibox muted">No LLM is connected - showing the deterministic explanation. Start <b>Ollama</b> and pick a model on the <a href="#/system">System &amp; AI</a> page for AI explanations and solution suggestions.</div>`
    : `<div class="aibox muted">AI status: ${esc(ai.status || "n/a")}</div>`;
  if (pending) { clearTimeout(tabRca._t); tabRca._t = setTimeout(() => { if (location.hash.includes(id + "/rca") || location.hash.endsWith(id)) tabRca(id); }, 4000); }
  const banner = r.verdict === "suspected"
    ? `<div class="banner suspected"><b>Suspected root cause: ${esc(r.root_cause_service)}</b> - evidence-ranked hypothesis, not a confirmed cause.<br>${esc(r.summary)}</div>`
    : `<div class="banner inconclusive"><b>Root cause inconclusive.</b> ${esc(r.inconclusive_reason)}</div>`;
  const cands = r.candidates.map((c, n) => `
    <div class="cand ${n === 0 && r.verdict === "suspected" ? "top" : ""}"><header><span class="rankno">#${c.rank}</span><h3>${esc(c.service)}</h3><span>${esc(c.event)}</span>
      <span class="pill st-${c.strength === "likely" ? "ok" : c.strength === "possible" ? "detected" : "idle"}">${esc(c.strength)}</span><span class="muted">evidence strength</span><b>${c.confidence}</b>
      <div class="bar" style="width:140px"><i style="width:${Math.round(c.confidence * 100)}%"></i></div></header>
      <p class="muted mono">first failure evidence ${fmtTs(c.timestamp)} · status: ${esc(c.status)}</p>
      <div class="sig">${Object.entries(c.signals).map(([k, v]) => `<div>${esc(k)} ${v}<div class="bar"><i style="width:${Math.round(v * 100)}%"></i></div></div>`).join("")}</div>
      <p>${esc(c.explanation)}</p>
      <details><summary>Supporting spans (${c.supporting_spans.length})</summary>${c.supporting_spans.map((s) => evBlock(s.evidence_id, idx)).join("") || '<span class="muted">none</span>'}</details>
      <details><summary>Supporting logs (${c.supporting_logs.length})</summary>${c.supporting_logs.map((l) => evBlock(l.evidence_id, idx)).join("") || '<span class="muted">none</span>'}</details>
      <details><summary>Metrics / anomalies (${c.anomaly_ids.length + c.metric_ids.length})</summary>${[...c.anomaly_ids, ...c.metric_ids].map((m) => evBlock(m, idx)).join("") || '<span class="muted">none</span>'}</details>
      <details><summary>Deployments / commits (${c.deployments.length})</summary>${c.deployments.map((d) => `${evBlock(d.evidence_id, idx)}${d.commit_evidence_id ? evBlock(d.commit_evidence_id, idx) : ""}<div class="muted">${esc(d.minutes_before_first_failure)} min before first failure. ${esc(d.caveat)}</div>`).join("") || '<span class="muted">none associated</span>'}
        ${c.late_deployments.map((d) => `<div class="muted">${esc(d.evidence_id)}: ${esc(d.note)}</div>`).join("")}</details>
    </div>`).join("");
  const rems = (r.recommendations || []).map((m) => `
    <div class="panel" data-rem="${esc(m.id)}"><div class="row" style="justify-content:space-between"><b>${esc(m.title)}</b><span>${st(m.status)} ${m.risk && m.risk !== "none" ? `<span class="pill sev-${m.risk === "medium" ? "medium" : "low"}">risk ${esc(m.risk)}</span>` : ""}</span></div>
      <p>${esc(m.description)}</p>${(m.steps || []).length ? `<div class="step"><b>Steps</b><ol>${m.steps.map((x) => `<li>${esc(x)}</li>`).join("")}</ol></div>` : ""}<div class="muted mono">${m.source === "llm" ? '<span class="badge sim">AI-SUGGESTED</span> ' : ""}evidence: ${(m.evidence_ids || []).slice(0, 4).map(esc).join(", ") || "-"}</div>
      ${(m.history || []).map((h) => `<div class="muted">${fmtTs(h.at)} ${esc(h.actor)}: ${esc(h.from)} → ${esc(h.to)} ${esc(h.note)}</div>`).join("")}
      <div class="row" style="margin-top:8px">
        ${m.status === "proposed" ? `<button data-act="approve">Approve</button><button data-act="reject" class="danger">Reject</button>` : ""}
        ${m.status === "approved" && m.executable ? `<button data-act="execute" class="primary">Execute (dry run)</button>` : ""}
        ${!m.executable ? `<span class="muted">Manual guidance - nothing to execute</span>` : ""}</div></div>`).join("");
  $("#tabbody").innerHTML = `
    ${aiBanner}${banner}
    <div class="two"><div class="interp"><div class="tag">INTERPRETATION - ${sources}</div>
      <p><b>What happened.</b> ${esc(x.what_happened)}</p><p><b>Root cause.</b> ${esc(x.root_cause)}</p><p><b>Confidence.</b> ${esc(x.confidence_statement)}</p>
      ${(x.next_steps || []).length ? `<b>Investigate next</b><ul>${x.next_steps.map((s) => `<li>${esc(s)}</li>`).join("")}</ul>` : ""}</div>
      <div class="facts"><div class="tag">CONFIRMED OBSERVATIONS (recorded telemetry)</div>${r.observations.map((o) => `<div class="ev"><div>${esc(o.text)}</div><div class="meta mono">${o.evidence_ids.map(esc).join(", ")}</div></div>`).join("") || "none"}</div></div>
    <h2>Ranked root-cause candidates</h2>${cands || '<div class="empty">No candidate had failure evidence.</div>'}
    <div class="two"><div><h2>Event timeline</h2>${r.timeline.map((t) => `<div class="ev"><span class="mono">${fmtTs(t.ts)}</span> <b>${esc(t.service)}</b> ${esc(t.text)}</div>`).join("") || '<div class="empty">No events.</div>'}</div>
      <div><h2>Impacted services</h2>${r.impacted_services.map((s) => `<div class="ev"><b>${esc(s.service)}</b> - ${s.error_spans} error span(s), ${s.slow_spans} slow span(s)</div>`).join("") || '<div class="empty">None besides the suspected service.</div>'}
      <h2>Correlation quality</h2><p>Quality factor <b>${r.correlation.quality}</b> · ${r.correlation.spans} spans · ${r.correlation.logs} logs · ${r.correlation.traces} traces (${r.correlation.failing_traces} failing)</p>
      ${r.correlation.gaps.map((g) => `<div class="ev err"><b>${esc(g.type)}</b> ${esc(g.detail)}</div>`).join("") || '<p class="muted">No telemetry gaps detected.</p>'}
      <p class="muted">Graph: ${esc(r.graph.backend)}${r.graph.fallback ? " (FALLBACK - not persistent)" : ""}, status ${esc(r.graph.status)}${r.graph.written ? `, ${r.graph.written.traces_in_graph}/${r.graph.written.traces_relevant_total} relevant traces graphed` : ""}</p></div></div>
    <h2>Remediation recommendations <span class="muted">(nothing runs without explicit human approval)</span></h2>${rems || '<div class="empty">No recommendations.</div>'}
    ${(ex.rejected_claims || []).length ? `<h2>LLM claims rejected by validation</h2>${ex.rejected_claims.map((c) => `<div class="ev err">${esc(c.reason)}</div>`).join("")}` : ""}
    <details><summary>Investigation pipeline</summary>${r.pipeline.map((p) => `<div class="ev ${p.status === "ok" ? "" : "err"}">${esc(p.step)}: ${esc(p.status)} (${p.ms} ms) ${esc(p.error || "")}</div>`).join("")}</details>`;
  document.querySelectorAll("[data-rem] button[data-act]").forEach((b) => {
    b.onclick = async () => {
      const remId = b.closest("[data-rem]").dataset.rem, act = b.dataset.act;
      const actor = window.prompt(`Your name (recorded for ${act}):`); if (!actor) return;
      if (act === "execute" && !window.confirm("Execute as DRY RUN? (v1 never changes infrastructure)")) return;
      try { await post(`/api/remediations/${encodeURIComponent(remId)}/${act}`, { actor, note: "" }); toast(act + " recorded"); route(); } catch (e) { toast(e.message); }
    };
  });
}

/* ------------------------------------------------------------------ causality graph (SVG swimlanes: x = time, lane = service) */
const GCOL = { Incident: "#7A3FD1", Service: "#0E6B73", Span: "#5B8DB8", Error: "#B3261E", LogEvent: "#8A8F98", Anomaly: "#E08A00", Deployment: "#2E7D4F", Commit: "#1F5F3A", Trace: "#B7B7B7" };
const RCOL = { SERVICE_CALLS: "#0E6B73", DEPENDS_ON: "#9BC4C8", CHILD_OF: "#B9C4CF", GENERATED_LOG: "#D3D7DC", EXPERIENCED_ERROR: "#B3261E", DETECTED_ANOMALY: "#E08A00", DEPLOYED_CHANGE: "#2E7D4F", INCLUDES_COMMIT: "#2E7D4F", OCCURRED_BEFORE: "#CC5A12", ASSOCIATED_WITH_INCIDENT: "#D8C9EE", PRODUCED_SPAN: "#DDE3E8", HAS_SPAN: "#DDE3E8" };
async function tabGraph(id) {
  const g = await api(`/api/incidents/${encodeURIComponent(id)}/graph`);
  if (!g.nodes.length) { $("#tabbody").innerHTML = '<div class="empty">No graph data for this incident yet.</div>'; return; }
  const rca = await api(`/api/incidents/${encodeURIComponent(id)}/rca`).catch(() => null);
  const root = rca && rca.root_cause_service;
  const labels = [...new Set(g.nodes.map((n) => n.label))], rels = [...new Set(g.edges.map((e) => e.type))];
  $("#tabbody").innerHTML = `
    <p class="muted">Backend: <b>${esc(g.backend)}</b>${g.isolated ? " (isolated incident graph, saved in SQLite)" : g.fallback ? " (in-memory FALLBACK - Neo4j unavailable)" : ""} · ${g.nodes.length} nodes · ${g.edges.length} relationships. Horizontal axis is time; each lane is a service. Click a node to inspect its source evidence. Order (OCCURRED_BEFORE) is not causation.</p>
    <div class="filters" id="gf-nodes"><b>Nodes</b>${labels.map((l) => `<label><input type="checkbox" data-l="${esc(l)}" ${graphState.hidden.has(l) ? "" : "checked"}>${esc(l)}</label>`).join("")}</div>
    <div class="filters" id="gf-rels"><b>Relationships</b>${rels.map((l) => `<label><input type="checkbox" data-r="${esc(l)}" ${graphState.hiddenRel.has(l) ? "" : "checked"}>${esc(l)}</label>`).join("")}</div>
    <div class="legend">${Object.entries(GCOL).map(([k, c]) => `<span><i style="background:${c}"></i>${k}</span>`).join("")}</div>
    <div class="graphwrap"><div class="gscroll"><svg id="gsvg" role="img" aria-label="Temporal causality graph"></svg></div><div class="insp" id="insp"><p class="muted">Select a node.</p></div></div>`;
  const draw = () => renderGraph(g, root);
  $("#gf-nodes").onchange = (e) => { const l = e.target.dataset.l; e.target.checked ? graphState.hidden.delete(l) : graphState.hidden.add(l); draw(); };
  $("#gf-rels").onchange = (e) => { const l = e.target.dataset.r; e.target.checked ? graphState.hiddenRel.delete(l) : graphState.hiddenRel.add(l); draw(); };
  draw();
}

function renderGraph(g, rootSvc) {
  const nodes = g.nodes.filter((n) => !graphState.hidden.has(n.label));
  const svcOf = (n) => n.label === "Service" ? n.props.name : n.props.service;
  const services = [...new Set(g.nodes.filter((n) => n.label === "Service").map((n) => n.props.name))];
  // order lanes: callers first (by SERVICE_CALLS depth)
  const callees = Object.create(null); g.edges.filter((e) => e.type === "SERVICE_CALLS").forEach((e) => (callees[e.source] = (callees[e.source] || []).concat(e.target)));
  const depth = Object.create(null); const callersOf = new Set(g.edges.filter((e) => e.type === "SERVICE_CALLS").map((e) => e.target));
  const walk = (s, d) => { if (s in depth) return; depth[s] = d; (callees[s] || []).forEach((t) => walk(t, d + 1)); };
  services.forEach((s) => { if (!callersOf.has("service:" + s)) walk("service:" + s, 0); });
  services.sort((a, b) => (depth["service:" + a] ?? 99) - (depth["service:" + b] ?? 99) || a.localeCompare(b));
  const LANE = 74, LEFT = 150, TOP = 56, W = 1300, ROW = { Span: 0, Error: 0, LogEvent: 1, Anomaly: 2, Deployment: 2, Commit: 2 };
  const ts = nodes.map((n) => n.props.ts_ns).filter((v) => typeof v === "number");
  const t0 = ts.length ? Math.min(...ts) : 0, t1 = ts.length ? Math.max(...ts) : 0, span = Math.max(1, t1 - t0);
  const pos = Object.create(null);
  nodes.forEach((n, i) => {
    const lane = n.label === "Incident" || n.label === "Trace" ? -1 : Math.max(0, services.indexOf(svcOf(n)));
    let x = typeof n.props.ts_ns === "number" ? LEFT + 20 + ((n.props.ts_ns - t0) / span) * (W - LEFT - 60) : LEFT - 60;
    let y;
    if (n.label === "Service") { x = 70; y = TOP + lane * LANE + 30; }
    else if (n.label === "Incident") { y = 24; if (typeof n.props.ts_ns !== "number") x = LEFT; }
    else if (n.label === "Trace") { y = TOP + services.length * LANE + 20; }
    else y = TOP + lane * LANE + 14 + (ROW[n.label] ?? 0) * 20 + ((i * 7) % 5);
    pos[n.id] = { x, y, n };
  });
  const H = TOP + services.length * LANE + 50;
  let svg = `<rect width="${W}" height="${H}" fill="#fff"/>`;
  services.forEach((s, i) => { svg += `<rect x="0" y="${TOP + i * LANE}" width="${W}" height="${LANE}" fill="${s === rootSvc ? "#E6F3F1" : i % 2 ? "#FAFBFC" : "#fff"}" stroke="#E3E9EE"/><text x="8" y="${TOP + i * LANE + 18}" font-size="12" font-weight="600" fill="#0F1B2A">${esc(s)}${s === rootSvc ? " (suspected)" : ""}</text>`; });
  if (ts.length) svg += `<text x="${LEFT}" y="${H - 8}" font-size="11" fill="#566678">time → ${esc(new Date(t0 / 1e6).toISOString().slice(11, 23))} … ${esc(new Date(t1 / 1e6).toISOString().slice(11, 23))} UTC</text>`;
  g.edges.filter((e) => !graphState.hiddenRel.has(e.type) && pos[e.source] && pos[e.target]).slice(0, 2500).forEach((e) => {
    const a = pos[e.source], b = pos[e.target], mx = (a.x + b.x) / 2, my = (a.y + b.y) / 2 - (e.type === "OCCURRED_BEFORE" ? 28 : 0);
    svg += `<path d="M${a.x},${a.y} Q${mx},${my} ${b.x},${b.y}" fill="none" stroke="${RCOL[e.type] || "#ccc"}" stroke-width="${e.type === "SERVICE_CALLS" ? 2 : 1}" ${e.type === "OCCURRED_BEFORE" ? 'stroke-dasharray="4 3"' : ""} opacity=".85"><title>${esc(e.type)}</title></path>`;
  });
  Object.values(pos).forEach(({ x, y, n }) => {
    const err = n.label === "Span" && n.props.is_error;
    const col = err ? GCOL.Error : GCOL[n.label] || "#888", r = n.label === "Service" || n.label === "Incident" ? 9 : 5;
    svg += `<circle class="gnode" tabindex="0" data-id="${esc(n.id)}" cx="${x}" cy="${y}" r="${r}" fill="${col}" stroke="#fff"><title>${esc(n.label)}: ${esc(n.props.name || n.props.body || n.props.type || n.id)}</title></circle>`;
    if (n.label === "Service" || n.label === "Incident") svg += `<text x="${x + 12}" y="${y + 4}" font-size="11" fill="#0F1B2A">${esc(n.label === "Incident" ? n.id : "")}</text>`;
  });
  const el = $("#gsvg"); el.setAttribute("viewBox", `0 0 ${W} ${H}`); el.setAttribute("width", W); el.setAttribute("height", H); el.innerHTML = svg;
  const pick = (id) => inspect(g, id, root => renderGraph(g, rootSvc));
  el.querySelectorAll(".gnode").forEach((c) => { c.onclick = () => pick(c.dataset.id); c.onkeydown = (e) => { if (e.key === "Enter") pick(c.dataset.id); }; });
}

function inspect(g, id) {
  const n = g.nodes.find((x) => x.id === id); if (!n) return;
  const out = g.edges.filter((e) => e.source === id), inc = g.edges.filter((e) => e.target === id);
  const rows = Object.entries(n.props).map(([k, v]) => `<tr><th>${esc(k)}</th><td>${esc(typeof v === "object" ? JSON.stringify(v) : v)}</td></tr>`).join("");
  const rel = (e, dir) => `<div class="mono"><span class="pill" style="color:${RCOL[e.type] || "#666"}">${esc(e.type)}</span> ${dir} <a href="#" data-goto="${esc(dir === "→" ? e.target : e.source)}">${esc(dir === "→" ? e.target : e.source)}</a>${e.props && e.props.method ? " (" + esc(e.props.method) + " " + esc(e.props.confidence) + ")" : ""}${e.props && e.props.delta_ms != null ? " +" + esc(e.props.delta_ms) + " ms" : ""}</div>`;
  $("#insp").innerHTML = `<h3>${esc(n.label)}</h3><div class="mono">${esc(n.id)}</div><table>${rows}</table>
    <h3 style="margin-top:10px">Outgoing (${out.length})</h3>${out.slice(0, 25).map((e) => rel(e, "→")).join("") || "-"}
    <h3 style="margin-top:10px">Incoming (${inc.length})</h3>${inc.slice(0, 25).map((e) => rel(e, "←")).join("") || "-"}`;
  $("#insp").querySelectorAll("[data-goto]").forEach((a) => (a.onclick = (ev) => { ev.preventDefault(); inspect(g, a.dataset.goto); }));
}

/* ------------------------------------------------------------------ traces / logs / metrics / deployments */
async function tabTraces(id) {
  const d = await api(`/api/incidents/${encodeURIComponent(id)}/traces`);
  if (!d.items.length) { $("#tabbody").innerHTML = '<div class="empty">No traces in the incident window.</div>'; return; }
  $("#tabbody").innerHTML = `<p class="muted">Showing ${d.count} of ${d.total_traces_in_window} traces in the window (failing/slow first). Bars show offset and duration; red = error, amber = slow self time.</p>` +
    d.items.map((t) => { const total = Math.max(t.duration_ms, 1); return `<details ${t === d.items[0] ? "open" : ""}><summary><span class="mono">${esc(t.trace_id)}</span> · ${t.duration_ms} ms · ${t.failing ? "failing" : t.slow ? "slow" : "ok"} · ${t.services.map(esc).join(" → ")}</summary>
      ${t.spans.map((s) => `<div class="wfrow"><div class="lbl" title="${esc(s.name)}"><b>${esc(s.service)}</b> ${esc(s.name)}</div><div class="wf"><i class="${s.is_error ? "err" : s.self_ms > 500 ? "slow" : ""}" style="left:${(s.offset_ms / total) * 100}%;width:${Math.max(0.4, (s.duration_ms / total) * 100)}%" title="${esc(s.duration_ms)} ms (self ${esc(s.self_ms)}), HTTP ${esc(s.http_status)}"></i></div></div>`).join("")}</details>`; }).join("");
}
async function tabLogs(id) {
  const d = await api(`/api/incidents/${encodeURIComponent(id)}/logs`);
  $("#tabbody").innerHTML = d.items.length ? `<p class="muted">${d.count} relevant log(s) (WARN+ and logs on failing traces). "Link" shows how each log was tied to a span and how confident that link is.</p>
    <table><thead><tr><th>Time</th><th>Service</th><th>Level</th><th>Message</th><th>Link</th></tr></thead><tbody>${d.items.map((l) => `<tr><td class="mono">${fmtTs(l.ts)}</td><td>${esc(l.service)}</td><td>${esc(l.severity)}</td><td>${esc(l.body)}${l.simulated ? ' <span class="muted">(simulated)</span>' : ""}</td><td class="mono">${esc(l.link.method)} ${esc(l.link.confidence)}</td></tr>`).join("")}</tbody></table>` : '<div class="empty">No logs for this incident window.</div>';
}
function spark(points) {
  if (points.length < 2) return "";
  const xs = points.map((p) => p[0]), ys = points.map((p) => p[1]), x0 = Math.min(...xs), x1 = Math.max(...xs), y0 = Math.min(...ys), y1 = Math.max(...ys);
  const d = points.map((p, i) => `${i ? "L" : "M"}${((p[0] - x0) / Math.max(1, x1 - x0)) * 200},${28 - ((p[1] - y0) / Math.max(1e-9, y1 - y0)) * 26}`).join("");
  return `<svg width="200" height="30"><path d="${d}" fill="none" stroke="#0E6B73" stroke-width="1.5"/></svg>`;
}
async function tabMetrics(id) {
  const d = await api(`/api/incidents/${encodeURIComponent(id)}/metrics`);
  $("#tabbody").innerHTML = `<p class="muted">${esc(d.note)}</p><h2>Anomaly metrics</h2>
    <table><thead><tr><th>Service</th><th>Type</th><th>Severity</th><th>Details</th></tr></thead><tbody>${d.anomalies.map((a) => `<tr><td>${esc(a.service)}</td><td>${esc(a.type)}</td><td>${sev(a.severity)}</td><td class="mono">${Object.entries(a.details).map(([k, v]) => `${esc(k)}=${esc(v)}`).join(" · ")}</td></tr>`).join("")}</tbody></table>
    <h2>Service dependencies (from traces)</h2>${d.dependency_edges.length ? `<table><thead><tr><th>Caller</th><th>Callee</th><th>Calls</th><th>Errors</th></tr></thead><tbody>${d.dependency_edges.map((e) => `<tr><td>${esc(e.caller)}</td><td>${esc(e.callee)}</td><td>${e.calls}</td><td>${e.errors}</td></tr>`).join("")}</tbody></table>` : '<div class="empty">No cross-service calls observed.</div>'}
    <h2>Stored metric series (OTLP / Prometheus)</h2>${d.stored_series.length ? `<table><tbody>${d.stored_series.map((s) => `<tr><td>${esc(s.service)}</td><td class="mono">${esc(s.name)}</td><td>${spark(s.points)}</td></tr>`).join("")}</tbody></table>` : '<div class="empty">No stored metrics in this window (configure Prometheus or an OTLP metrics exporter).</div>'}`;
}
async function tabDeployments(id) {
  const d = await api(`/api/incidents/${encodeURIComponent(id)}/deployments`);
  $("#tabbody").innerHTML = d.items.length ? `<table><thead><tr><th>Time</th><th>Service</th><th>Version</th><th>Commit</th><th>Source</th><th>Assessment</th></tr></thead><tbody>${d.items.map((x) => `<tr><td class="mono">${fmtTs(x.ts)}</td><td>${esc(x.service)}</td><td>${esc(x.version)}</td><td class="mono">${esc((x.commit_sha || "").slice(0, 10))}</td><td>${esc(x.source)}${x.simulated ? " (simulated)" : ""}</td><td>${x.implicated ? '<span class="pill sev-medium">implicated (association)</span> ' : ""}${esc(x.note)}</td></tr>`).join("")}</tbody></table>` : '<div class="empty">No deployments or commits found around this incident.</div>';
}

/* Recorded evidence, including healthy datasets. */
async function pageTelemetry() {
  const d = await api("/api/telemetry" + (telemetryService ? "?service=" + encodeURIComponent(telemetryService) : ""));
  const stamp = (ns) => fmtTs(new Date(ns / 1e6).toISOString());
  const table = (headers, rows, empty) => rows.length ? `<div style="overflow:auto"><table><thead><tr>${headers.map(h => `<th>${esc(h)}</th>`).join("")}</tr></thead><tbody>${rows.join("")}</tbody></table></div>` : `<div class="empty">${esc(empty)}</div>`;
  const row = (...cells) => `<tr>${cells.map(v => `<td>${esc(v)}</td>`).join("")}</tr>`;
  view().innerHTML = `<h1>Telemetry &amp; dependencies</h1><p class="sub">${activeDataset ? "Recorded evidence from the selected dataset, even if no incident was detected." : "Recent evidence from the live database."} ${fmtTs(d.time_range.start)} → ${fmtTs(d.time_range.end)}</p>
    <div class="row"><label>Service <select id="telemetry-service"><option value="">All services</option>${d.services.map(s => `<option value="${esc(s)}" ${s === telemetryService ? "selected" : ""}>${esc(s)}</option>`).join("")}</select></label></div>
    <h2>Observed service dependencies (entire window)</h2>${table(["Caller", "Callee", "Calls", "Errors"], d.edges.map(e => row(e.caller,e.callee,e.calls,e.errors)), "No cross-service dependencies observed in traces.")}
    <h2>Telemetry graph</h2><p class="muted">Observed topology and a sample of recorded spans and logs, not proof of causation. Select a node for evidence.</p>
    <div class="graphwrap"><div class="gscroll"><svg id="gsvg" role="img" aria-label="Dataset telemetry graph"></svg></div><div class="insp" id="insp"><p class="muted">Select a node.</p></div></div>
    <h2>Logs (${d.logs.length}${d.truncated.logs ? "+; first 500 shown" : ""})</h2>${table(["Time", "Service", "Level", "Message", "Trace ID"], d.logs.map(l => row(stamp(l.ts_ns),l.service,l.severity,l.body,l.trace_id)), "No logs recorded in this selection.")}
    <h2>Metric series</h2>${table(["Service", "Metric", "Points", "Trend", "Latest value"], d.metrics.map(m => `<tr><td>${esc(m.service)}</td><td>${esc(m.name)}</td><td>${m.count}${m.count > 500 ? " (last 500 plotted)" : ""}</td><td>${spark(m.points)}</td><td>${esc(m.points.at(-1)?.[1])}</td></tr>`), "No metric records in this selection. Trace-derived request statistics are on Overview.")}
    <h2>Spans (${d.spans.length}${d.truncated.spans ? "+; first 500 shown" : ""})</h2>${table(["Time", "Service", "Operation", "Status", "Duration ms", "Trace ID"], d.spans.map(s => row(stamp(s.start_ns),s.service,s.name,s.status_code,s.duration_ms,s.trace_id)), "No trace spans recorded in this selection.")}
    <h2>Deployments</h2>${table(["Time", "Service", "Version", "Description"], d.deployments.map(x => row(stamp(x.ts_ns),x.service,x.version,x.description)), "No deployments recorded in this selection.")}`;
  $("#telemetry-service").onchange = e => { telemetryService = e.target.value; route(); };
  const services = d.services.map(name => ({id:"service:"+name,label:"Service",props:{name}}));
  const spans = d.spans.slice(-150).map(s => ({id:`span:${s.trace_id}:${s.span_id}`,label:"Span",props:{...s,ts_ns:s.start_ns}}));
  const logs = d.logs.slice(-100).map(l => ({id:"log:"+l.id,label:"LogEvent",props:l}));
  const graph = {nodes:[...services,...spans,...logs], edges:d.edges.map(e => ({source:"service:"+e.caller,target:"service:"+e.callee,type:"SERVICE_CALLS",props:e}))};
  for (const n of spans) if (n.props.parent_span_id) graph.edges.push({source:n.id,target:`span:${n.props.trace_id}:${n.props.parent_span_id}`,type:"CHILD_OF",props:{}});
  for (const n of logs) graph.edges.push({source:"service:"+n.props.service,target:n.id,type:"GENERATED_LOG",props:{}});
  if (graph.nodes.length) renderGraph(graph, null); else $("#insp").textContent = "No recorded telemetry nodes.";
}

/* ------------------------------------------------------------------ system */
async function pageSystem() {
  const h = await api("/api/health"), cfg = await api("/api/config"), llm = await api("/api/llm");
  view().innerHTML = `<h1>System status</h1><p class="sub">Actual server/component checks (independent of the selected dataset). Overall: ${st(h.status)} · v${esc(h.version)} · ${fmtTs(h.time)}</p>
    <div class="cards">${Object.entries(h.components).map(([k, c]) => `<div class="panel"><div class="row" style="justify-content:space-between"><b>${esc(k.replace(/_/g, " "))}</b>${st(c.status)}</div><p class="muted">${esc(c.detail)}</p>${c.fallback ? '<p class="error-box">Running on the in-memory fallback graph: data is not persistent.</p>' : ""}</div>`).join("")}</div>
    <h2>AI model (Ollama / OpenAI-compatible)</h2>
    <div class="panel"><p>Endpoint <span class="mono">${esc(llm.base_url)}</span> · ${llm.reachable ? st("ok") : st("down")} · ${esc(llm.detail)}</p>
      ${llm.models.length ? `<div class="row"><label>Model <select id="llm-model">${llm.models.map((m) => `<option ${m === llm.model ? "selected" : ""}>${esc(m)}</option>`).join("")}</select></label><button id="llm-set" class="primary">Use this model</button></div>` : `<p class="error-box" style="background:#FFF7E0;border-color:#E2C675;color:#5A4300">${esc(llm.help)}</p>`}
      <p class="muted">Used for: RCA explanation, solution suggestions, live summary and churn insights. All output is validated against known evidence; without a model the deterministic engine still works. Analysis runs ${llm.async ? "in the background (reports appear instantly)" : "synchronously"}.</p></div>
    <h2>Effective configuration (secrets masked)</h2><details><summary>Show</summary><table><tbody>${Object.entries(cfg).map(([k, v]) => `<tr><th>${esc(k)}</th><td class="mono">${esc(v)}</td></tr>`).join("")}</tbody></table></details>`;
  const setBtn = $("#llm-set");
  if (setBtn) setBtn.onclick = async () => { try { await post("/api/llm/model", { model: $("#llm-model").value }); toast("Model selected"); route(); } catch (e) { toast(e.message); } };
}

/* ------------------------------------------------------------------ live now */
let liveAI = "";
const origin = (o) => `<span class="badge ${o === "live" ? "live" : "sim"}">${o === "live" ? "LIVE" : o === "upload" ? "UPLOADED" : "SIMULATED"}</span>`;
async function pageLive() {
  const d = await api("/api/live");
  const cls = (t) => /FAILING|Early warning|Active incident/.test(t) ? "bad" : /SLOW|gone quiet/.test(t) ? "warn" : "";
  view().innerHTML = `
    <h1>${activeDataset ? "Dataset activity" : "Live now"} <span class="muted" style="font-size:13px;font-weight:400">· ${activeDataset ? "recorded through" : "updated"} ${fmtTs(d.time)}${activeDataset ? " · fixed snapshot" : " · refreshes every 2 s"}</span></h1>
    <p class="sub">${activeDataset ? "Evidence from the selected dataset, not current live traffic." : `What the telemetry arriving at TraceMind says about the last ${d.window_s} seconds, in plain language.`}</p>
    <div class="grid4"><div class="stat"><b>${d.rates.spans_per_s}</b><span>spans / s</span></div><div class="stat"><b>${d.rates.logs_per_s}</b><span>logs / s</span></div>
      <div class="stat"><b>${d.rates.metrics_per_s}</b><span>metric points / s</span></div><div class="stat"><b>${d.last_data_age_s == null ? "-" : d.last_data_age_s + " s"}</b><span>since last span</span></div></div>
    <h2>Situation</h2><div class="narr">${d.narrative.map((t) => `<p class="${cls(t)}">${esc(t)}</p>`).join("")}</div>
    <div class="row" style="margin:10px 0"><button id="ai-live">Summarise with AI (Ollama)</button><span id="ai-live-state" class="muted"></span></div>
    <div id="ai-live-out">${liveAI ? `<div class="aibox"><b>AI summary</b> <span class="muted">(generated from the numbers on this page)</span><br>${esc(liveAI)}</div>` : ""}</div>
    ${d.predictions.length ? `<h2>Early warnings (trend-based prediction)</h2>${d.predictions.map((p) => `<div class="ev err"><b>${esc(p.service)}</b> ${esc(p.message)}<div class="meta">${esc(p.method)} · confidence ${esc(p.confidence)}</div></div>`).join("")}` : ""}
    <h2>Services</h2>${d.services.length ? `<table><thead><tr><th>Service</th><th>Source</th><th>State</th><th>Requests</th><th>req/s</th><th>5xx rate</th><th>p95</th><th>Normal p95</th></tr></thead><tbody>
      ${d.services.map((s) => `<tr><td><b>${esc(s.service)}</b></td><td>${origin(s.origin)}</td><td>${st(s.state === "failing" ? "failing" : s.state === "degraded" ? "degraded" : s.state === "quiet" ? "no_recent_traffic" : "healthy")}</td><td>${s.requests}</td><td>${s.rps}</td><td>${pct(s.error_rate)}</td><td>${s.p95_ms == null ? "-" : s.p95_ms.toFixed(0) + " ms"}</td><td>${s.baseline_p95_ms == null ? "-" : s.baseline_p95_ms.toFixed(0) + " ms"}</td></tr>`).join("")}</tbody></table>` : '<div class="empty">No services yet. See <a href="#/connect">Connect an app</a>.</div>'}
    <div class="two"><div><h2>Busiest / failing operations</h2>${d.operations.length ? `<table><thead><tr><th>Service</th><th>Operation</th><th>Req</th><th>Errors</th><th>p95</th></tr></thead><tbody>${d.operations.map((o) => `<tr><td>${esc(o.service)}</td><td class="mono">${esc(o.operation)}</td><td>${o.count}</td><td>${o.errors}</td><td>${o.p95_ms} ms</td></tr>`).join("")}</tbody></table>` : '<div class="empty">No requests in the window.</div>'}</div>
    <div><h2>${activeDataset ? "Recent logs (all levels)" : "Log tail (WARN and above, last 2 min)"}</h2><div class="logtail">${d.recent_logs.map((l) => `<div class="${l.severity === "WARN" ? "w" : ["ERROR","FATAL"].includes(l.severity) ? "e" : ""}">${esc(l.ts.slice(11, 23))} ${esc(l.service)} ${esc(l.severity)} ${esc(l.body)}</div>`).join("") || (activeDataset ? "No logs in this dataset" : "no warnings or errors")}</div></div></div>`;
  $("#ai-live").onclick = async (e) => {
    e.target.disabled = true; $("#ai-live-state").innerHTML = '<span class="spin"></span>asking the model…';
    try { const r = await post("/api/live/ai"); liveAI = r.status === "ok" ? r.text : "AI summary failed: " + r.status; }
    catch (x) { liveAI = "AI unavailable: " + x.message; } e.target.disabled = false; route();
  };
}

/* ------------------------------------------------------------------ churn & predictions */
let churnWin = 3600, churnAI = null;
async function pageChurn() {
  const [c, p] = await Promise.all([api("/api/churn?window_s=" + churnWin), api("/api/predictions")]);
  const sm = c.summary || {};
  view().innerHTML = `
    <h1>Customer impact &amp; risk analysis</h1>
    <p class="sub">Customer experience risk (failure ratio, latency, incident exposure) computed from real request traces, plus trend-based early warnings. This is not a churn probability.</p>
    <div class="error-box" style="background:#FFF7E0;border-color:#E2C675;color:#5A4300"><b>How to read this:</b> ${esc(c.disclaimer || "")} <span class="muted">Method: ${esc(c.method)}. ${esc(c.churn_probability_note || "")}</span></div>
    <div class="row" style="margin:12px 0"><label>Window <select id="cw">${[[900, "15 min"], [3600, "1 hour"], [86400, "24 hours"], [604800, "7 days"]].map(([v, n]) => `<option value="${v}" ${v == churnWin ? "selected" : ""}>${n}</option>`).join("")}</select></label><button id="ai-churn">AI insights (Ollama)</button><span id="ai-churn-state" class="muted"></span></div>
    ${c.status !== "ok" ? `<div class="empty">${esc(c.hint || "No customer data")}</div>` : `
    <div class="grid4"><div class="stat hot"><b>${sm.high}</b><span>High experience risk</span></div><div class="stat"><b>${sm.medium}</b><span>Medium risk</span></div><div class="stat"><b>${sm.low}</b><span>Low risk</span></div><div class="stat"><b>${sm.total_failures}/${sm.total_requests}</b><span>failed / total requests</span></div></div>
    <h2>At-risk customers by root-cause service</h2>${Object.keys(sm.at_risk_by_root_cause_service).length ? `<table><tbody>${Object.entries(sm.at_risk_by_root_cause_service).map(([k, v]) => `<tr><td><b>${esc(k)}</b></td><td>${v} customer(s) at medium/high risk had their failed requests originate here</td></tr>`).join("")}</tbody></table>` : '<div class="empty">No at-risk customers traced to a failing service.</div>'}
    <div id="churn-ai">${churnAI ? renderChurnAI(churnAI) : ""}</div>
    <h2>Customers</h2><table><thead><tr><th>Customer</th><th>Risk</th><th>Requests</th><th>Failed</th><th>p95 ms</th><th>Incidents</th><th>Why</th><th>Root-cause service</th><th>Last request</th></tr></thead><tbody>
    ${c.customers.slice(0, 60).map((r) => `<tr><td class="mono">${esc(r.customer_id)}</td><td><span class="riskbar"><i style="width:${Math.round(r.risk * 100)}%;background:${r.level === "high" ? "var(--critical)" : r.level === "medium" ? "var(--high)" : "var(--ok)"}"></i></span> ${sev(r.level === "high" ? "critical" : r.level === "medium" ? "medium" : "low")} ${r.risk}</td><td>${r.requests}</td><td>${r.failures}</td><td>${esc(r.p95_ms)}</td><td class="mono">${(r.incident_exposure || []).map(esc).join(", ") || "-"}</td><td>${r.reasons.map(esc).join("; ")}</td><td>${esc(r.top_cause_service || "-")}</td><td class="mono">${fmtTs(r.last_request)}</td></tr>`).join("")}</tbody></table>`}
    <h2>Early warnings (before an incident fires)</h2>${p.items.length ? p.items.map((x) => `<div class="ev err"><b>${esc(x.service)}</b> ${esc(x.message)}<div class="meta">${esc(x.method)} · confidence ${esc(x.confidence)} · horizon ${x.horizon_s}s</div></div>`).join("") : '<div class="empty">No services are trending toward a threshold right now. (Needs ~1 min of traffic; method: ' + esc(p.method) + ")</div>"}`;
  $("#cw").onchange = (e) => { churnWin = +e.target.value; route(); };
  $("#ai-churn").onclick = async (e) => {
    e.target.disabled = true; $("#ai-churn-state").innerHTML = '<span class="spin"></span>asking the model…';
    try { churnAI = await post("/api/churn/ai?window_s=" + churnWin); } catch (x) { churnAI = { status: "unavailable: " + x.message }; }
    e.target.disabled = false; route();
  };
}
function renderChurnAI(a) {
  if (a.status !== "ok") return `<div class="aibox muted">AI insights: ${esc(a.status)}</div>`;
  return `<div class="aibox"><b>AI insights</b> <span class="muted">(${esc(a.model)}; only customers present in the data are kept)</span><p>${esc(a.summary)}</p>
    ${a.at_risk_insights.length ? "<ul>" + a.at_risk_insights.map((i) => `<li><b>${esc(i.customer_id)}</b>: ${esc(i.insight)}</li>`).join("") + "</ul>" : ""}
    ${a.retention_actions.length ? "<b>Retention actions</b><ul>" + a.retention_actions.map((i) => `<li>${esc(i)}</li>`).join("") + "</ul>" : ""}
    ${a.engineering_actions.length ? "<b>Engineering actions</b><ul>" + a.engineering_actions.map((i) => `<li>${esc(i)}</li>`).join("") + "</ul>" : ""}</div>`;
}

/* ------------------------------------------------------------------ chaos lab */
async function pageChaos() {
  view().innerHTML = `<h1>Chaos lab</h1><p class="sub">Run built-in simulations or analyze an optional uploaded file. Neither mode injects real faults.</p>
    <h2>1. Built-in simulation (no file needed)</h2><div id="simulation-panel" class="panel">Loading scenarios…</div>
    ${fileUploadSection(true)}
    <h2>3. Live demo service controls (optional)</h2><div id="live-chaos">Checking demo services…</div>`;
  wireFileUpload(true);
  const panel = $("#simulation-panel"), live = $("#live-chaos");
  let c;
  try { c = await api("/api/chaos/catalog"); }
  catch (err) { if (panel.isConnected) { panel.textContent = "Could not load scenarios: " + err.message; live.textContent = "Demo service state unavailable."; } return; }
  if (!panel.isConnected) return;
  panel.innerHTML = `<p class="muted">Generates bounded, labelled simulated traces, logs and relevant metrics, then runs the actual RCA engine. No separate demo processes or file required.</p>
    <div class="row"><label>Service <select id="sim-service">${c.simulation_services.map(s => `<option ${simState.service === s ? "selected" : ""} value="${esc(s)}">${esc(s)}</option>`).join("")}</select></label>
    <label>Scenario <select id="sim-mode">${Object.entries(c.modes).map(([k,m]) => `<option value="${esc(k)}" ${simState.mode === k ? "selected" : ""}>${esc(m.label)}</option>`).join("")}</select></label>
    <label id="sim-delay-label">Delay (ms) <input id="sim-delay" type="number" min="0" max="30000" value="${simState.delay}"></label>
    <label id="sim-rate-label">Failure rate (0–1) <input id="sim-rate" type="number" min="0" max="1" step="0.05" value="${simState.rate}"></label>
    <button type="button" id="sim-run" class="primary">Run simulation</button></div>
    <p id="sim-expect" class="muted"></p><div id="sim-result">${renderUploadResult(simState, "sim-clear")}</div>`;
  const simSvc = $("#sim-service"), mode = $("#sim-mode"), delay = $("#sim-delay"), rate = $("#sim-rate"), run = $("#sim-run"), out = $("#sim-result");
  const update = () => {
    const params = c.modes[mode.value].params;
    $("#sim-delay-label").hidden = !params.includes("delay_ms"); $("#sim-rate-label").hidden = !params.includes("rate");
    $("#sim-expect").textContent = "Scenario description (not the RCA verdict): " + c.modes[mode.value].expect;
    for (const el of [simSvc,mode,delay,rate,run]) el.disabled = simState.busy;
    run.textContent = simState.busy ? "Analyzing…" : "Run simulation";
    out.innerHTML = renderUploadResult(simState, "sim-clear");
    const clear = $("#sim-clear", out); if (clear) clear.onclick = () => { simState.result = simState.error = null; update(); };
  };
  mode.onchange = () => { simState.mode = mode.value; if (mode.value === "bad_deploy") { rate.value = "0.6"; simState.rate = 0.6; } update(); };
  simSvc.onchange = () => { simState.service = simSvc.value; };
  delay.oninput = () => { simState.delay = +delay.value; }; rate.oninput = () => { simState.rate = +rate.value; };
  run.onclick = async () => {
    if (simState.busy || labUploadState.busy) return;
    const body = { service: simSvc.value, mode: mode.value };
    for (const [key, input] of [["delay_ms", delay], ["rate", rate]]) {
      if (!c.modes[mode.value].params.includes(key)) continue;
      if (!input.value || !input.checkValidity()) { toast("Check delay and rate values"); return; }
      body[key] = +input.value;
    }
    simState.busy = true; simState.result = simState.error = null; update();
    try { simState.result = await post("/api/chaos/simulate?dataset=true", body); chooseDataset(simState.result); }
    catch (err) { simState.error = err.message; }
    finally { simState.busy = false; if (panel.isConnected) update(); else if (simState.result || location.hash === "#/chaos") route(); }
  };
  update();
  let demo;
  try { demo = await api("/api/chaos"); }
  catch (err) { if (live.isConnected) live.textContent = "Demo service state unavailable: " + err.message; return; }
  if (!live.isConnected) return;
  live.innerHTML = `<p class="muted">Optional: inject faults into separately running demo services only.</p>
    ${demo.enabled ? "" : `<div class="error-box" style="background:#FFF7E0;border-color:#E2C675;color:#5A4300">Live demo injection is <b>disabled</b>. Restart the server with <span class="mono">CHAOS_ENABLED=true</span> (and run <span class="mono">python demo/run_demo.py</span>).</div>`}
    <div class="row" style="margin:12px 0"><button id="heal" ${demo.enabled ? "" : "disabled"}>Heal all services</button></div>
    <div class="cards">${demo.targets.map((t) => `<div class="chaos" data-svc="${esc(t.service)}"><div class="row" style="justify-content:space-between"><b>${esc(t.service)}</b>${t.reachable ? st(t.fault.mode === "none" ? "healthy" : "failing") : st("down")}</div>
      <p class="muted">${t.reachable ? "current fault: <b>" + esc(t.fault.mode) + "</b>" : "not reachable (" + esc(t.error) + ") - start python demo/run_demo.py"}</p>
      <select class="mode" ${demo.enabled && t.reachable ? "" : "disabled"}>${Object.entries(demo.modes).map(([k, m]) => `<option value="${esc(k)}" ${t.reachable && t.fault.mode === k ? "selected" : ""}>${esc(m.label)}</option>`).join("")}</select>
      <div class="row" style="margin:6px 0"><label>delay ms <input class="delay" type="number" min="0" max="30000" value="${t.reachable ? t.fault.delay_ms : 1500}" style="width:80px"></label><label>rate <input class="rate" type="number" step="0.1" min="0" max="1" value="${t.reachable ? t.fault.rate : 0.5}" style="width:64px"></label></div>
      <div class="exp"></div><button class="primary apply" ${demo.enabled && t.reachable ? "" : "disabled"}>Inject</button></div>`).join("")}</div>`;
  document.querySelectorAll(".chaos").forEach((card) => {
    const sel = card.querySelector(".mode"), exp = card.querySelector(".exp");
    const upd = () => { exp.textContent = (demo.modes[sel.value] || {}).expect || ""; }; sel.onchange = upd; upd();
    card.querySelector(".apply").onclick = async () => {
      try { await post("/api/chaos", { service: card.dataset.svc, mode: sel.value, delay_ms: +card.querySelector(".delay").value, rate: +card.querySelector(".rate").value }); chooseDataset(null); toast(`${card.dataset.svc}: ${sel.value} injected. Watch Live now / Incidents.`); route(); } catch (e) { toast(e.message); }
    };
  });
  $("#heal").onclick = async () => {
    const failed = []; let cleared = 0;
    for (const t of demo.targets) if (t.reachable) { try { await post("/api/chaos", { service: t.service, mode: "none" }); cleared++; } catch (e) { failed.push(t.service); } }
    toast(`${cleared} demo service(s) healed${failed.length ? "; failed: " + failed.join(", ") : ""}`); route();
  };
}

/* ------------------------------------------------------------------ connect a real application */
async function pageConnect() {
  const c = await api("/api/connect");
  const snip = (t, k) => `<h3 style="margin-top:14px">${esc(t)}</h3><pre class="code">${esc(c.snippets[k])}</pre>`;
  view().innerHTML = `<h1>Connect an application</h1><p class="sub">${activeDataset ? "Discovery counts below come from your selected dataset. The connection endpoints still receive real live telemetry." : 'Send real OpenTelemetry traces, logs and metrics from your own app. Anything not flagged simulated is shown as <span class="badge live">LIVE</span>.'}</p>
    <div class="grid4"><div class="stat"><b>${c.services.length}</b><span>services discovered</span></div><div class="stat"><b>${(c.ingest.traces || {}).accepted || 0}</b><span>spans accepted</span></div><div class="stat"><b>${(c.ingest.logs || {}).accepted || 0}</b><span>logs accepted</span></div><div class="stat"><b>${(c.ingest.metrics || {}).accepted || 0}</b><span>metric points</span></div></div>
    <h2>Discovered services</h2>${c.services.length ? `<table><thead><tr><th>Service</th><th>Source</th><th>Spans</th><th>First seen</th><th>Last seen</th></tr></thead><tbody>${c.services.map((s) => `<tr><td><b>${esc(s.service)}</b></td><td>${origin(s.origin)}</td><td>${s.spans}</td><td class="mono">${fmtTs(s.first_seen)}</td><td class="mono">${fmtTs(s.last_seen)}</td></tr>`).join("")}</tbody></table>` : '<div class="empty">Nothing received yet. Use one of the options below, then this table fills in within seconds.</div>'}
    <h2>Endpoints</h2><table><tbody><tr><th>OTLP/HTTP base</th><td class="mono">${esc(c.otlp_http_endpoint)}</td></tr><tr><th>Traces / Logs / Metrics</th><td class="mono">${esc(c.traces_url)} · ${esc(c.logs_url)} · ${esc(c.metrics_url)}</td></tr><tr><th>Plain JSON logs</th><td class="mono">${esc(c.plain_logs_url)}</td></tr><tr><th>API key</th><td>${c.api_key_required ? "required: send X-API-Key" : "not required"}</td></tr></tbody></table>
    ${fileUploadSection()}
    <h2>Options</h2><p class="muted">Include <span class="mono">trace_id</span>/<span class="mono">span_id</span> in logs (the OpenTelemetry logging bridge does this automatically) for exact log-to-trace correlation. Add <span class="mono">app.customer_id</span> to spans to enable churn-risk analysis.</p>
    ${snip("Python - zero code", "python_zero_code")}${snip("Python - one line (tracemind.instrument)", "python_sdk")}${snip("Node.js", "node")}${snip("Java", "java")}${snip("Any app: tail a log file", "log_file_tailer")}${snip("Existing OpenTelemetry Collector", "collector_exporter")}`;
  wireFileUpload();
}

/* ------------------------------------------------------------------ router + health beacon */

/* ===================== roadmap additions: explainability, investigation, lifecycle, evaluation, login ===================== */
const li = (arr) => (arr && arr.length ? `<ul>${arr.map((x) => `<li>${esc(x)}</li>`).join("")}</ul>` : '<p class="muted">none</p>');
const enc = encodeURIComponent;

async function tabExplain(id) {
  let e;
  try { e = await api(`/api/incidents/${enc(id)}/rca/explanation`); } catch (x) { $("#tabbody").innerHTML = `<div class="empty">${esc(x.message)}</div>`; return; }
  const ok = e.all_reproduce_engine_score;
  $("#tabbody").innerHTML = `
    <div class="error-box" style="background:#EEF6FF;border-color:#9DBDE8;color:#12365E"><b>How to read this:</b> ${esc(e.label)}. Each row below is copied from the RCA engine and re-added here as a self-check: <b>${ok ? "contributions reproduce the engine score ✓" : "MISMATCH with engine score"}</b>.</div>
    <p class="muted">Verdict <b>${esc(e.verdict)}</b>${e.inconclusive_reason ? " - " + esc(e.inconclusive_reason) : ""} · correlation-quality factor ${esc(e.correlation_quality_factor)} · weights ${Object.entries(e.weights).map(([k, v]) => `${esc(k)} ${Math.round(v * 100)}%`).join(", ")}</p>
    ${e.ambiguity ? `<div class="banner failed"><b>Near tie:</b> ${esc(e.ambiguity.note)} (${e.ambiguity.services.map(esc).join(" vs ")})</div>` : ""}
    ${e.telemetry_gaps.length ? `<h2>Telemetry gaps</h2>${li(e.telemetry_gaps)}` : ""}
    ${e.candidates.map((c) => `<h2>#${esc(c.rank)} ${esc(c.service)} <span class="muted">evidence strength ${esc(c.evidence_strength)} (${esc(c.strength_label)})</span></h2>
      <table><thead><tr><th>Signal</th><th>Raw</th><th>Weight</th><th>Contribution</th><th>Evidence</th></tr></thead><tbody>
      ${c.signals.map((r) => `<tr><td title="${esc(r.meaning)}"><b>${esc(r.signal)}</b></td><td>${esc(r.raw_value)}</td><td>${Math.round(r.weight * 100)}%</td><td>${esc(r.contribution)}</td>
        <td class="mono">${r.evidence_links.slice(0, 3).map((l) => `<a href="#/incidents/${esc(id)}/rca" title="open the RCA tab to see this evidence">${esc(l.evidence_id.slice(0, 28))}</a>${l.resolves ? "" : " ⚠"}`).join("<br>") || `<span class="muted">${esc(r.evidence_note || "no evidence item")}</span>`}</td></tr>`).join("")}
      <tr><td colspan="3"><b>Sum × correlation quality (${esc(c.correlation_quality_factor)})</b></td><td colspan="2"><b>${esc(c.weighted_sum)} × ${esc(c.correlation_quality_factor)} = ${esc(c.evidence_strength)}</b></td></tr></tbody></table>
      <div class="grid4" style="margin-top:8px"><div><b>Supporting</b>${li(c.supporting)}</div><div><b>Contradicting / weak</b>${li(c.contradicting)}</div><div><b>Missing telemetry</b>${li(c.missing_telemetry)}</div></div>`).join("")}
    ${e.comparison.length ? `<h2>Why lower-ranked candidates ranked lower</h2>${e.comparison.map((c) => `<div class="ev"><b>${esc(c.service)}</b> is ${esc(c.strength_gap_vs_top)} below the top candidate. ${li(c.reasons_ranked_lower.map((r) => `${r.signal}: ${r.this_contribution} vs ${r.top_contribution} (${r.delta}) - ${r.why}`))}</div>`).join("")}` : ""}`;
}

async function tabAnalysis(id) {
  const q = (tabAnalysis.q || "");
  const [a, sim] = await Promise.all([api(`/api/incidents/${enc(id)}/graph/analysis?q=${enc(q)}`), api(`/api/incidents/${enc(id)}/similar`).catch(() => null)]);
  const pr = a.propagation, br = a.blast_radius, io = a.independent_origins, sc = a.snapshot_comparison, tl = a.timeline || [];
  $("#tabbody").innerHTML = `
    <p class="muted">${esc(a.basis)}</p><p class="muted">${esc(a.sampling.note)}</p>
    <div class="row" style="margin:8px 0"><input id="gq" placeholder="search services or evidence" value="${esc(q)}" aria-label="graph search"><button id="gqb">Search</button></div>
    ${a.search.length ? `<table><tbody>${a.search.map((r) => `<tr><td>${esc(r.kind)}</td><td class="mono">${esc(r.id.slice(0, 40))}</td><td>${esc(r.label)}</td></tr>`).join("")}</tbody></table>` : (q ? '<div class="empty">No matches.</div>' : "")}
    ${pr ? `<h2>Failure propagation from <b>${esc(pr.origin)}</b></h2>
      <p>Observed failing callers: <b>${pr.propagated_to.map(esc).join(", ") || "none"}</b> · dependent but no failure observed: ${pr.at_risk_not_failing.map(esc).join(", ") || "none"}</p>
      <table><thead><tr><th>Affected caller</th><th>Request path (caller → callee)</th><th>Impact path (callee → caller)</th><th>Status</th></tr></thead><tbody>
      ${pr.paths.map((x) => `<tr><td><b>${esc(x.affected_caller)}</b></td><td class="mono">${x.request_path.map(esc).join(" → ")}</td><td class="mono">${x.impact_path.map(esc).join(" → ")}</td><td>${esc(x.status.replace(/_/g, " "))}</td></tr>`).join("")}</tbody></table>
      <h2>Blast radius</h2><p>${br.radius} service(s) sit upstream of ${esc(br.service)}: ${br.impacted_callers.map((x) => esc(x.service) + " (" + x.hops + " hop)").join(", ") || "none"}.</p>`
      : `<div class="banner failed">${esc(a.inconclusive_note || "No origin highlighted.")}</div>`}
    <h2>Critical dependencies</h2><table><thead><tr><th>Service</th><th>Transitive callers</th><th>Direct callers</th><th>Single-point-of-failure risk</th></tr></thead><tbody>${a.critical_dependencies.map((c) => `<tr><td>${esc(c.service)}</td><td>${c.transitive_callers}</td><td>${c.direct_callers}</td><td>${esc(c.single_point_of_failure_risk)}</td></tr>`).join("")}</tbody></table>
    <h2>Independent origins</h2><p>${esc(io.note)}</p>${io.pairs.length ? `<p class="muted">${io.pairs.map((p) => esc(p.a) + " / " + esc(p.b) + ": " + esc(p.relation)).join(" · ")}</p>` : ""}
    ${sc ? `<h2>Healthy vs incident snapshot</h2><p class="muted">${esc(sc.note)}</p>${li(sc.new_edges.map((e) => "new edge " + e.caller + " → " + e.callee).concat(sc.missing_edges.map((e) => "missing edge " + e.caller + " → " + e.callee), sc.error_rate_changed.map((e) => `${e.caller} → ${e.callee}: error rate ${e.healthy_error_rate} → ${e.incident_error_rate}`)))}` : ""}
    ${tl.length ? `<h2>History slider</h2><input id="tls" type="range" min="0" max="${tl.length - 1}" value="${tl.length - 1}" aria-label="incident timeline"><div id="tlv"></div>` : ""}
    <h2>Similar past incidents</h2>${sim ? `<p class="muted">${esc(sim.label)} · embedding: ${esc(sim.embedding_method)}</p>${sim.matches.length ? sim.matches.map((m) => `<div class="ev"><b>${esc(m.incident_id)}</b> similarity ${esc(m.similarity)} (${esc(m.status)})<br>Prior cause: ${esc(m.prior_confirmed_cause || "not recorded")} · prior resolution: ${esc(m.prior_resolution)}<br>${m.differences.length ? "<span class=\"muted\">Differences: " + m.differences.map((d) => esc(d.field)).join(", ") + "</span>" : ""}</div>`).join("") : '<div class="empty">No similar resolved incidents on record.</div>'}` : '<div class="empty">Unavailable.</div>'}`;
  const go = () => { tabAnalysis.q = $("#gq").value; tabAnalysis(id); };
  $("#gqb").onclick = go; $("#gq").onkeydown = (e) => { if (e.key === "Enter") go(); };
  if (tl.length) { const draw = () => { const b = tl[+$("#tls").value]; $("#tlv").innerHTML = `<p class="muted">${fmtTs(new Date(b.start_ns / 1e6).toISOString())} · failing: ${b.failing_services.map(esc).join(", ") || "none"}</p>` + li(b.edges.map((e) => `${e.caller} → ${e.callee}: ${e.calls} calls, ${e.errors} errors`)); }; $("#tls").oninput = draw; draw(); }
}

async function tabLifecycle(id) {
  const L = await api(`/api/incidents/${enc(id)}/lifecycle`), m = L.metrics;
  const ask = (t) => window.prompt(t);
  $("#tabbody").innerHTML = `
    <div class="grid4"><div class="stat"><b>${esc(L.state.replace(/_/g, " "))}</b><span>state</span></div><div class="stat"><b>${esc(L.severity)}</b><span>severity</span></div><div class="stat"><b>${esc(L.owner || "unassigned")}</b><span>owner</span></div>
      <div class="stat"><b>${m.mttd_s ?? "-"}s / ${m.mttr_s ?? "-"}s</b><span>MTTD / MTTR</span></div></div>
    <p class="muted">MTTD: ${esc(m.definitions.MTTD)}. MTTR: ${esc(m.definitions.MTTR)}.</p>
    <div class="row" style="margin:10px 0;flex-wrap:wrap;gap:6px">${L.allowed_transitions.map((s) => `<button data-to="${esc(s)}">→ ${esc(s.replace(/_/g, " "))}</button>`).join("")}
      <button id="lc-assign">Assign owner</button><select id="lc-sev">${L.severities.map((s) => `<option ${s === L.severity ? "selected" : ""}>${esc(s)}</option>`).join("")}</select><button id="lc-sevb">Set severity</button>
      <button id="lc-note">Add note</button><button id="lc-verify">Verify recovery from telemetry</button><button id="lc-res">Record resolution</button><button id="lc-pm">Postmortem draft</button></div>
    ${L.recovery ? `<p class="muted">Recovery: ${L.recovery.verified === true ? "✓ verified - " : L.recovery.verified === false ? "✗ not verified - " : ""}${esc(L.recovery.reason || L.recovery.basis || "")}</p>` : ""}
    ${L.resolution ? `<p><b>Verified resolution:</b> ${esc(L.resolution)}${L.confirmed_cause ? " · <b>cause:</b> " + esc(L.confirmed_cause) : ""}</p>` : ""}
    <h2>Timeline (audited)</h2>${L.timeline.map((t) => `<div class="ev"><b>${esc(t.state.replace(/_/g, " "))}</b> ${esc(t.note || "")}<div class="meta">${fmtTs(t.at)} · ${esc(t.actor)}${t.override ? " · OVERRIDE" : ""}</div></div>`).join("")}
    ${L.notes.length ? `<h2>Notes</h2>${L.notes.map((n) => `<div class="ev"><div>${esc(n.text)}</div><div class="meta">${fmtTs(n.at)} · ${esc(n.author)}</div></div>`).join("")}` : ""}
    <div id="pm"></div>`;
  const base = `/api/incidents/${enc(id)}/lifecycle`;
  const run = async (fn) => { try { await fn(); route(); } catch (x) { toast(x.message); } };
  document.querySelectorAll("[data-to]").forEach((b) => b.onclick = () => run(async () => { const a = ask("Your name (audit trail):"); if (!a) return; const note = ask("Note (optional):") || ""; const override = b.dataset.to === "resolved" && !(L.recovery && L.recovery.verified) ? window.confirm("Recovery is not verified by telemetry. Resolve anyway with an override note?") : false; await post(base + "/transition", { to: b.dataset.to, actor: a, note, override }); }));
  $("#lc-assign").onclick = () => run(async () => { const o = ask("Owner:"), a = ask("Your name (audit trail):"); if (o && a) await post(base + "/assign", { owner: o, actor: a }); });
  $("#lc-sevb").onclick = () => run(async () => { const a = ask("Your name (audit trail):"); if (a) await post(base + "/severity", { severity: $("#lc-sev").value, actor: a }); });
  $("#lc-note").onclick = () => run(async () => { const a = ask("Your name:"), t = ask("Note:"); if (a && t) await post(base + "/notes", { author: a, text: t }); });
  $("#lc-verify").onclick = () => run(async () => { const r = await post(base + "/verify-recovery"); toast(r.result.verified ? "Recovery verified" : "Not verified: " + r.result.reason); });
  $("#lc-res").onclick = () => run(async () => { const a = ask("Your name:"), r = ask("What fixed it (verified resolution):"); if (a && r) await post(base + "/resolution", { actor: a, resolution: r, confirmed_cause: ask("Confirmed cause (optional):") || "" }); });
  $("#lc-pm").onclick = async () => { try { const p = await api(`/api/incidents/${enc(id)}/postmortem`); $("#pm").innerHTML = `<h2>Postmortem draft <span class="muted">(requires human review)</span></h2><pre class="mono" style="white-space:pre-wrap">${esc(p.markdown)}</pre>`; } catch (x) { toast(x.message); } };
}

async function pageEvaluation() {
  const [m, j, b] = await Promise.all([api("/api/metrics/incidents"), api("/api/jobs").catch(() => null), api("/api/benchmark/results").catch(() => null)]);
  const row = (k, v) => `<tr><td>${esc(k)}</td><td>${v.n}</td><td>${v.mean ?? "-"}</td><td>${v.median ?? "-"}</td></tr>`;
  view().innerHTML = `<h1>Evaluation</h1><p class="sub">Measured results only. Nothing on this page is invented: empty means not measured yet.</p>
    <h2>Incident response (from recorded incidents)</h2><table><thead><tr><th>Metric</th><th>n</th><th>mean (s)</th><th>median (s)</th></tr></thead><tbody>${row("MTTD", m.mttd_s)}${row("MTTR", m.mttr_s)}${row("Time to resolve", m.time_to_resolve_s)}</tbody></table>
    <h2>Background jobs</h2>${j ? `<p>queued ${j.stats.queued} · running ${j.stats.running} · succeeded ${j.stats.succeeded} · failed ${j.stats.failed} (workers ${j.stats.workers}, queue limit ${j.stats.max_queue})</p>` : '<div class="empty">Unavailable.</div>'}
    <h2>RCA &amp; detector benchmark</h2>${b ? `<p class="muted">${esc(b.generated_at || "")} · ${esc(b.environment || "")}</p><pre class="mono" style="white-space:pre-wrap;max-height:420px;overflow:auto">${esc(JSON.stringify(b.rca || b, null, 1))}</pre>` : '<div class="empty">No benchmark has been run yet. Run <span class="mono">python scripts/run_benchmark.py</span>.</div>'}`;
}

function pageLogin() {
  view().innerHTML = `<h1>Sign in</h1><div style="max-width:340px"><label>Username<br><input id="lu" autocomplete="username"></label><br><label>Password<br><input id="lp" type="password" autocomplete="current-password"></label><br><label>Authenticator code (if enabled)<br><input id="lt" inputmode="numeric" autocomplete="one-time-code"></label><br><button id="lb">Sign in</button><p id="le" class="muted" role="alert"></p></div>`;
  $("#lb").onclick = async () => { try { const r = await post("/api/auth/login", { username: $("#lu").value, password: $("#lp").value, totp: $("#lt").value || null }); sessionStorage.setItem("tm_token", r.token); lastSimulation = null; sessionStorage.removeItem("tm_simulation"); chooseDataset(null); location.hash = "#/overview"; } catch (x) { $("#le").textContent = x.message; } };
}

async function route(fromTimer = false) {
  clearTimeout(timer); sourceBar();
  if (fromTimer && (uploadState.busy || (document.activeElement && document.activeElement.id === "file-svc"))) {
    timer = setTimeout(() => route(true), 4000);
    return;
  }
  const parts = (location.hash || "#/overview").replace(/^#\//, "").split("/");
  const page = parts[0] || "overview";
  document.querySelectorAll(".rail a[data-nav]").forEach((a) => a.classList.toggle("active", a.dataset.nav === (page === "incidents" ? "incidents" : page)));
  try {
    if (page === "incidents" && parts[1]) { await pageIncident(decodeURIComponent(parts[1]), parts[2] || "rca"); }
    else if (page === "incidents") { await pageIncidents(); timer = setTimeout(() => route(true), 8000); }
    else if (page === "system") { await pageSystem(); timer = setTimeout(() => route(true), 15000); }
    else if (page === "live") { await pageLive(); if (!activeDataset) timer = setTimeout(() => route(true), 2000); }
    else if (page === "telemetry") { await pageTelemetry(); }
    else if (page === "churn") { await pageChurn(); timer = setTimeout(() => route(true), 20000); }
    else if (page === "chaos") { await pageChaos(); }
    else if (page === "evaluation") { await pageEvaluation(); timer = setTimeout(() => route(true), 15000); }
    else if (page === "login") { pageLogin(); }
    else if (page === "connect") { await pageConnect(); timer = setTimeout(() => route(true), 8000); }
    else { await pageOverview(); if (!activeDataset) timer = setTimeout(() => route(true), 6000); }
  } catch (e) { fail(e); }
}
async function beacon() {
  try { const h = await api("/api/health"); $("#health-dot").className = "dot dot-" + (h.status === "ok" ? "ok" : "degraded"); $("#health-text").textContent = "backend " + h.status; }
  catch { $("#health-dot").className = "dot dot-down"; $("#health-text").textContent = "backend unreachable"; }
}
document.addEventListener("click", e => {
  const a = e.target.closest?.("a[data-dataset]"); if (!a) return;
  const selected = [labUploadState.result, uploadState.result, simState.result, activeDataset, lastSimulation].find(r => r?.dataset_id === a.dataset.dataset);
  if (selected) { chooseDataset(selected); if (a.hash === location.hash) route(); }
});
window.addEventListener("hashchange", () => { loading(); route(); });
window.addEventListener("DOMContentLoaded", () => { route(); beacon(); setInterval(beacon, 10000); });
if (document.readyState !== "loading") { route(); beacon(); }
