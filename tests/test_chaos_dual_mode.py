"""Regression coverage for independent built-in and uploaded-file Chaos Lab runs."""
import json
import pytest
from fastapi.testclient import TestClient
from tests.rm_helpers import make_settings
from tracemind.app import create_app
from tracemind.chaos import MODES
from tracemind.graph import MemoryGraphStore
from tracemind.pipeline import Pipeline


def client(**kw):
    settings = make_settings(**kw)
    p = Pipeline(settings, graph=MemoryGraphStore())
    return TestClient(create_app(settings, p)), p


@pytest.mark.parametrize('mode', MODES)
def test_builtin_modes_without_demo_services(mode):
    c, p = client(chaos_enabled=False, chaos_targets='')
    with c:
        r = c.post('/api/chaos/simulate', json={'service': 'database-service', 'mode': mode})
        assert r.status_code == 200, r.text
        d = r.json()
        assert d['simulated'] and d['isolated'] and d['accepted']['spans'] > 0
        assert d['status'] == ('healthy' if mode == 'none' else 'incident_detected')
        if mode != 'none':
            i = d['incidents'][0]
            assert i['root_cause_service'] == 'database-service'
            assert c.get(f"/api/incidents/{i['id']}/graph").json()['nodes']
        assert not p.store.query('SELECT * FROM spans')  # no pollution of live telemetry


def test_file_and_simulation_independence_and_reinvestigation():
    c, p = client(chaos_enabled=False, chaos_targets='')
    with c:
        bad = c.post('/api/ingest/file?filename=billing.log&isolated=true', content=b'2026-12-03T10:00:00Z ERROR billing database failed').json()
        assert bad['status'] == 'incident_detected'
        iid = bad['incidents'][0]['id']
        # Another file with SAME service and timestamp must not inherit the first file's errors.
        good = c.post('/api/ingest/file?filename=billing.log&isolated=true', content=b'2026-12-03T10:00:00Z INFO billing OK').json()
        assert good['status'] == 'healthy' and not good['incidents']
        sim = c.post('/api/chaos/simulate', json={'service':'payment-service','mode':'error500'}).json()
        assert sim['incidents'][0]['root_cause_service'] == 'payment-service'
        rep = c.post(f'/api/incidents/{iid}/investigate').json()
        assert rep['correlation']['spans'] == 0
        logs = c.get(f'/api/incidents/{iid}/logs').json()['items']
        assert logs and {x['service'] for x in logs} == {'billing'}
        assert not p.store.query('SELECT * FROM logs')
        assert c.post('/api/detect').json()['incidents_investigated'] == []
        assert c.get(f'/api/incidents/{iid}/graph').json()['isolated']


def test_invalid_upload_and_metrics_only_and_zero_rate():
    c, _ = client(chaos_targets='')
    with c:
        assert c.post('/api/ingest/file?filename=broken.json&isolated=true',content=b'{bad').status_code == 400
        assert c.post('/api/ingest/file?filename=empty.log&isolated=true',content=b'').status_code == 400
        d = c.post('/api/ingest/file?filename=metrics.json&isolated=true',json={'metrics':[{'service':'test','name':'cpu','value':99,'timestamp':'2026-12-03T10:00:00Z'}]}).json()
        assert d['status'] == 'insufficient_data'
        assert c.post('/api/chaos/simulate',json={'service':'payment-service','mode':'flaky','rate':0}).json()['status'] == 'healthy'
        assert c.post('/api/chaos/simulate',json={'service':'unknown','mode':'flaky'}).status_code == 422
        assert c.post('/api/chaos/simulate',json={'service':'payment-service','mode':'flaky','rate':2}).status_code == 422


def test_scoped_file_jsonl_with_trace_and_span_ids():
    c, _ = client()
    with c:
        log = {'message':'database failed','level':'ERROR','service':'billing','timestamp':'2026-12-03T10:00:00Z','trace_id':'a'*32,'span_id':'b'*16}
        d = c.post('/api/ingest/file?filename=linked.jsonl&isolated=true',content=json.dumps(log).encode()).json()
        assert d['status'] == 'incident_detected' and d['accepted']['logs'] == 1
        assert d['accepted']['spans'] == 0
