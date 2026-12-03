const { JSDOM } = require("jsdom");
const BASE = process.env.BASE; const sleep = (ms) => new Promise((r) => setTimeout(r, ms));
let pass = 0, fail = 0; const out = [];
function t(name, ok, detail = "") { (ok ? pass++ : fail++); out.push(`${ok ? "PASS" : "FAIL"}  ${name}${ok ? "" : "  -> " + detail}`); }
async function open(hash) {
  const dom = new JSDOM(await (await fetch(BASE + "/")).text(), { url: BASE + "/" + (hash || ""), runScripts: "dangerously", resources: "usable", pretendToBeVisual: true,
    beforeParse(w) { w.fetch = (u, o) => fetch(new URL(u, BASE), o); w.prompt = () => "tester"; w.confirm = () => true; } });
  await sleep(1500); return dom;
}
const txt = (d) => d.window.document.querySelector("#view").textContent;
const mode = process.env.MODE;
(async () => {
  if (mode === "empty") {
    let d = await open("#/overview");
    t("empty overview shows empty-state guidance", /No telemetry received yet/.test(txt(d)), txt(d).slice(0, 200));
    t("empty overview shows zero totals", d.window.document.querySelectorAll(".stat b")[0].textContent === "0");
    d = await open("#/incidents"); t("empty incidents state", /No incidents yet/.test(txt(d)));
    d = await open("#/live"); t("live page: nothing received yet is stated plainly", /Nothing has ever been received/.test(txt(d)), txt(d).slice(0, 200));
    d = await open("#/connect"); t("connect page: empty state + zero services + snippets", /Nothing received yet/.test(txt(d)) && /opentelemetry-instrument/.test(txt(d)));
    d = await open("#/churn"); t("churn page: explains missing customer attribute", /app\.customer_id/.test(txt(d)) && /How to read this/.test(txt(d)));
    d = await open("#/incidents/INC-NOPE/rca"); t("unknown incident shows error box", !!d.window.document.querySelector(".error-box"), txt(d).slice(0, 120));
    d = await open("#/system"); t("system page lists components incl. neo4j + llm", /neo4j/.test(txt(d)) && /llm/.test(txt(d)));
  } else {
    const incs = await (await fetch(BASE + "/api/incidents")).json(); const inc0 = incs.items[0];
    const evil = '<img src=x onerror="window.__xss=1"><script>window.__xss=2</script>';
    await fetch(BASE + "/v1/logs", { method: "POST", headers: { "content-type": "application/json" }, body: JSON.stringify({ resourceLogs: [{ resource: { attributes: [{ key: "service.name", value: { stringValue: "database-service" } }] },
      scopeLogs: [{ logRecords: [{ timeUnixNano: String(BigInt(inc0.detected_ns) - 1000000000n), severityText: "ERROR", body: { stringValue: evil } }] }] }] }) });
    let d = await open("#/overview"); let doc = d.window.document;
    t("overview renders 4 services", doc.querySelectorAll("tbody tr").length >= 4, txt(d).slice(0, 200));
    t("overview shows active incident count >= 1", +doc.querySelectorAll(".stat b")[1].textContent >= 1);
    d = await open("#/incidents"); doc = d.window.document;
    const rows = doc.querySelectorAll("tr.click"); t("incident list has rows", rows.length >= 1);
    const id = rows[0].dataset.id;
    // filter: severity that cannot match
    doc.querySelector("#f-sev").value = "low"; doc.querySelector("#f-apply").click(); await sleep(800);
    t("filter with no match shows empty state", /No incidents match/.test(txt(d)), txt(d).slice(0, 150));
    doc.querySelector("#f-clear").click(); await sleep(800);
    t("clear filter restores rows", d.window.document.querySelectorAll("tr.click").length >= 1);
    // incident RCA
    d = await open(`#/incidents/${id}/rca`); doc = d.window.document;
    t("RCA banner shows suspected root cause", /Suspected root cause: database-service/.test(txt(d)) || /Suspected root cause/.test(txt(d)), txt(d).slice(0, 300));
    t("RCA separates observations from interpretation", /CONFIRMED OBSERVATIONS/.test(txt(d)) && /INTERPRETATION/.test(txt(d)));
    t("candidate cards rendered with evidence strength", doc.querySelectorAll(".cand").length >= 2);
    t("telemetry gap / quality section rendered", /Correlation quality/.test(txt(d)));
    // remediation approval flow
    t("remediation cards present with approve buttons", doc.querySelectorAll("[data-rem] button[data-act=approve]").length >= 1);
    const exe = doc.querySelectorAll("[data-rem] button[data-act=execute]").length; t("no execute button before approval", exe === 0);
    doc.querySelector("[data-rem] button[data-act=approve]").click(); await sleep(1500);
    t("after approve the UI shows approved state / execute button", /approved/.test(txt(d)), txt(d).slice(-300));
    // graph
    d = await open(`#/incidents/${id}/graph`); doc = d.window.document;
    const nodes = doc.querySelectorAll("#gsvg circle.gnode"); t("graph renders SVG nodes", nodes.length > 10, nodes.length);
    const paths = doc.querySelectorAll("#gsvg path").length; t("graph renders edges", paths > 5, paths);
    t("service lanes labelled", /database-service/.test(doc.querySelector("#gsvg").textContent) && /suspected/.test(doc.querySelector("#gsvg").textContent));
    nodes[0].dispatchEvent(new d.window.Event("click")); await sleep(200);
    t("clicking a node fills the inspector", /Outgoing/.test(doc.querySelector("#insp").textContent));
    const before = doc.querySelectorAll("#gsvg circle.gnode").length;
    const cb = doc.querySelector('#gf-nodes input[data-l="LogEvent"]'); cb.checked = false; cb.dispatchEvent(new d.window.Event("change", { bubbles: true })); await sleep(200);
    t("node-type filter hides nodes", doc.querySelectorAll("#gsvg circle.gnode").length < before, `${before}->${doc.querySelectorAll("#gsvg circle.gnode").length}`);
    d = await open(`#/incidents/${id}/traces`); t("traces tab renders waterfall", d.window.document.querySelectorAll(".wf i").length > 3 && /failing/.test(txt(d)));
    d = await open(`#/incidents/${id}/logs`); t("logs tab renders table with link method", /trace_id\+span_id/.test(txt(d)));
    d = await open(`#/incidents/${id}/metrics`); t("metrics tab shows anomalies + dependencies", /http_5xx_spike/.test(txt(d)) && /database-service/.test(txt(d)));
    d = await open(`#/incidents/${id}/deployments`); t("deployments tab renders (empty state ok)", /No deployments|Assessment/.test(txt(d)));
    d = await open(`#/live`); t("live page: situation narrative + services + log tail", /Situation/.test(txt(d)) && /Log tail/.test(txt(d)) && /Source/.test(txt(d)), txt(d).slice(0, 200));
    t("live page: AI summary button present", !!d.window.document.querySelector("#ai-live"));
    d = await open(`#/connect`); t("connect page: lists discovered services with SIMULATED badge + node/java snippets", /database-service/.test(txt(d)) && /SIMULATED/.test(txt(d)) && /javaagent/.test(txt(d)) && /tail_logs/.test(txt(d)), txt(d).slice(0, 200));
    d = await open(`#/churn`); t("churn page: disclaimer + early-warning section", /not a trained model/.test(txt(d)) && /Early warnings/.test(txt(d)));
    d = await open(`#/chaos`); t("chaos page: shows disabled state, buttons disabled", /disabled/.test(txt(d)) && d.window.document.querySelector("#heal").disabled && d.window.document.querySelectorAll(".chaos").length === 4, txt(d).slice(0, 200));
    d = await open(`#/incidents/${id}/rca`); t("RCA shows runbook steps and AI status box", /Steps/.test(txt(d)) && /No LLM is connected/.test(txt(d)), txt(d).slice(0, 200));
    d = await open(`#/system`); t("system page has AI model panel with Ollama help", /AI model/.test(txt(d)) && /ollama pull/.test(txt(d)), txt(d).slice(0, 200));
    d = await open(`#/system`); t("system page shows real component statuses", /otlp traces ingestion/.test(txt(d)) && doc !== null);
    // XSS: injected telemetry must be escaped
    d = await open(`#/incidents/${id}/logs`);
    t("malicious log shown as literal text", txt(d).includes("<img src=x onerror"), txt(d).slice(0, 200));
    t("no img/script element injected from telemetry", d.window.document.querySelectorAll("#view img, #view script").length === 0 && d.window.__xss === undefined);
  }
  console.log(out.join("\n")); console.log(`\n${pass} passed, ${fail} failed`); process.exit(fail ? 1 : 0);
})();
