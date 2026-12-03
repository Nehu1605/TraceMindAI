"""Real Chromium regression checks; run against a local TraceMind backend.
Install playwright and Chromium, or set CHROMIUM_PATH to a system executable.
"""
import os
from playwright.sync_api import sync_playwright, expect

base = os.getenv('BASE', 'http://127.0.0.1:8000')
with sync_playwright() as pw:
    options = {'headless': True}
    if os.getenv('CHROMIUM_PATH'):
        options['executable_path'] = os.environ['CHROMIUM_PATH']
    browser = pw.chromium.launch(**options)
    page = browser.new_page()
    errors = []
    page.on('pageerror', lambda e: errors.append(str(e)))
    page.goto(base + '/#/chaos')
    expect(page.locator('#sim-run')).to_be_enabled()
    expect(page.locator('#file-upload')).to_be_disabled()
    page.locator('#sim-run').click()
    expect(page.locator('#sim-result')).to_contain_text('suspected root cause: database-service', timeout=30000)
    # Real HTML input selection then explicit analysis, and change service before upload.
    page.locator('#file-input').set_input_files({'name':'billing.log','mimeType':'text/plain','buffer':b'2026-12-03T10:00:00Z ERROR connection refused'})
    expect(page.locator('#file-selected')).to_contain_text('billing.log')
    page.locator('#file-svc').fill('billing-api')
    page.locator('#file-upload').click()
    expect(page.locator('#file-result')).to_contain_text('billing-api', timeout=30000)
    expect(page.locator('#file-result')).to_contain_text('RCA report')
    expect(page.locator('#sim-result')).to_contain_text('database-service')
    # Real browser DataTransfer drop, same service/time but healthy.
    dt = page.evaluate_handle("""() => { const dt = new DataTransfer(); dt.items.add(new File(['2026-12-03T10:00:00Z INFO OK'], 'healthy.log', {type:'text/plain'})); return dt; }""")
    page.locator('#dropzone').dispatch_event('drop', {'dataTransfer':dt})
    expect(page.locator('#file-selected')).to_contain_text('healthy.log')
    page.locator('#file-upload').click()
    expect(page.locator('#file-result')).to_contain_text('No anomalies detected')
    expect(page.locator('#file-result')).not_to_contain_text('RCA report')
    page.locator('#file-remove').click()
    expect(page.locator('#file-selected')).to_have_text('No file selected')
    page.locator('#sim-service').select_option('payment-service')
    page.locator('#sim-mode').select_option('latency')
    page.locator('#sim-delay').fill('40000')  # irrelevant invalid input must not affect another scenario
    page.locator('#sim-mode').select_option('error500')
    page.locator('#sim-run').click()
    expect(page.locator('#sim-result')).to_contain_text('suspected root cause: payment-service', timeout=30000)
    page.locator('#sim-result').get_by_role('link', name='RCA report').click()
    expect(page.locator('#tabbody')).to_contain_text('Suspected root cause: payment-service')
    page.get_by_role('tab', name='Causality graph').click()
    expect(page.locator('#gsvg')).to_be_visible()
    assert not errors, errors
    print('PASS: no-file simulation, file picker, upload, drag/drop, healthy result, removal, second simulation, RCA and graph navigation')
    browser.close()
