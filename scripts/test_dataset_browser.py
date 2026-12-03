"""Verify file/default source changes in Chromium. Run from project root.
Default: running server at BASE. TM_OFFLINE_BROWSER=1 uses the real FastAPI TestClient bridge.
"""
from pathlib import Path
import os
from playwright.sync_api import sync_playwright, expect
from fastapi.testclient import TestClient
from tracemind.app import create_app
from tests.rm_helpers import make_settings
base=os.getenv('BASE','http://127.0.0.1:8000')
offline=os.getenv('TM_OFFLINE_BROWSER')=='1'
with TestClient(create_app(make_settings(chaos_targets=''))) as c, sync_playwright() as pw:
    options={'headless':True}
    if os.getenv('CHROMIUM_PATH'): options['executable_path']=os.environ['CHROMIUM_PATH']
    browser=pw.chromium.launch(**options)
    page=browser.new_page(); errors=[]; page.on('pageerror',lambda e: errors.append(str(e)))
    page.set_default_timeout(6000)
    if offline:
        def bridge(source, path, opts):
            res=c.request(opts.get('method','GET'),path,headers=opts.get('headers',{}),content=bytes(opts.get('body',[])))
            return {'status':res.status_code,'text':res.text}
        page.expose_binding('__tmRequest',bridge)
        page.set_content(Path('tracemind/static/index.html').read_text().replace('<script src="/static/app.js"></script>','').replace('<link rel="stylesheet" href="/static/style.css">',''))
        page.add_style_tag(content=Path('tracemind/static/style.css').read_text())
        page.evaluate("""() => {const data = new Map(); Object.defineProperty(window,'sessionStorage',{value:{getItem:k=>data.get(k)||null,setItem:(k,v)=>data.set(k,v),removeItem:k=>data.delete(k)}}); window.fetch=async (path,opts={})=>{ const b=opts.body; const body=b instanceof Blob ? Array.from(new Uint8Array(await b.arrayBuffer())) : b ? Array.from(new TextEncoder().encode(b)) : []; const r=await window.__tmRequest(path,{method:opts.method||'GET',headers:opts.headers||{},body}); return new Response(r.text,{status:r.status}); }; location.hash='#/chaos';}""")
        page.add_script_tag(content=Path('tracemind/static/app.js').read_text())
    else:
        page.goto(base+'/#/chaos')
    expect(page.locator('#sim-run')).to_be_enabled()
    page.locator('#sim-run').click(); expect(page.locator('#sim-result')).to_contain_text('suspected root cause: database-service',timeout=30000)
    expect(page.locator('#dataset-bar')).to_contain_text('BUILT-IN SIMULATION')
    page.locator('.rail [data-nav=overview]').click(); expect(page.locator('#view .stat b').first).to_have_text('1'); expect(page.locator('#view')).to_contain_text('database-service')
    page.locator('.rail [data-nav=chaos]').click(); expect(page.locator('#file-upload')).to_be_disabled()
    page.locator('#file-input').set_input_files({'name':'payment_failure_telemetry.json','mimeType':'application/json','buffer':Path('examples/chaos_lab/payment_failure_telemetry.json').read_bytes()}); page.locator('#file-upload').click()
    expect(page.locator('#file-result')).to_contain_text('suspected root cause: payment-service',timeout=30000)
    expect(page.locator('#dataset-bar')).to_contain_text('payment_failure_telemetry.json')
    page.locator('#file-result').get_by_role('link',name='RCA report').click(); expect(page.locator('#tabbody')).to_contain_text('Suspected root cause: payment-service')
    page.get_by_role('tab',name='Causality graph').click(); expect(page.locator('#gsvg')).to_be_visible()
    page.locator('.rail [data-nav=telemetry]').click(); expect(page.locator('#view')).to_contain_text('memory.utilization'); expect(page.locator('#view')).to_contain_text('Logs (60)'); expect(page.locator('#view')).to_contain_text('Spans (260)')
    expect(page.locator('#gsvg circle.gnode').first).to_be_visible(); page.locator('#gsvg circle.gnode').first.click(); expect(page.locator('#insp')).to_contain_text('Outgoing')
    page.locator('.rail [data-nav=chaos]').click(); expect(page.locator('#file-upload')).to_be_enabled()
    # Drop the actual healthy sample, not a mock API response.
    data=Path('examples/chaos_lab/healthy_telemetry.json').read_text()
    dt=page.evaluate_handle('(data) => {const dt=new DataTransfer();dt.items.add(new File([data],"healthy_telemetry.json",{type:"application/json"}));return dt;}',data)
    page.locator('#dropzone').dispatch_event('drop',{'dataTransfer':dt}); page.locator('#file-upload').click()
    expect(page.locator('#file-result')).to_contain_text('No anomalies detected',timeout=30000)
    page.locator('.rail [data-nav=overview]').click(); expect(page.locator('#view .stat b').first).to_have_text('0'); expect(page.locator('#view')).to_contain_text('healthy')
    page.locator('.rail [data-nav=live]').click(); expect(page.locator('#view')).to_contain_text('Dataset activity'); expect(page.locator('#view .logtail')).to_contain_text('INFO')
    page.locator('.rail [data-nav=telemetry]').click(); expect(page.locator('#view')).to_contain_text('Logs (40)'); expect(page.locator('#view')).to_contain_text('Spans (280)'); expect(page.locator('#view')).to_contain_text('No metric records'); expect(page.locator('#view')).not_to_contain_text('memory.utilization')
    page.locator('.rail [data-nav=incidents]').click(); expect(page.locator('#view')).to_contain_text('No incidents yet')
    assert page.evaluate("JSON.parse(sessionStorage.getItem('tm_dataset')).filename")=='healthy_telemetry.json'
    if not offline:
        page.reload(); expect(page.locator('#dataset-bar')).to_contain_text('healthy_telemetry.json'); expect(page.locator('#view')).to_contain_text('No incidents yet')
    page.locator('.rail [data-nav=chaos]').click(); expect(page.locator('#file-remove')).to_be_enabled(); page.locator('#file-remove').click(); expect(page.locator('#dataset-bar')).to_contain_text('BUILT-IN SIMULATION')
    page.locator('#sim-service').select_option('payment-service'); page.locator('#sim-mode').select_option('error500'); page.locator('#sim-run').click(); expect(page.locator('#sim-result')).to_contain_text('suspected root cause: payment-service',timeout=30000)
    page.locator('.rail [data-nav=overview]').click(); expect(page.locator('#view .stat b').first).to_have_text('1'); page.locator('#source-live').click(); expect(page.locator('#view .stat b').first).to_have_text('0'); expect(page.locator('#view')).to_contain_text('No telemetry received yet')
    assert not errors,errors
    print("PASS: Chromium source switching, file picker, drag-and-drop, scoped overview/RCA/graph/logs/metrics, removal and simulation fallback" + (" (offline bridge)" if offline else " (live server)"))
    browser.close()
