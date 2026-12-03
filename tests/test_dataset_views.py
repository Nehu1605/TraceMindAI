"""Every dataset is an independent monitoring source, including healthy snapshots."""
from pathlib import Path
from fastapi.testclient import TestClient
from tracemind.app import create_app
from tests.rm_helpers import make_settings
from tests.test_roadmap_api import _auth_client

FILES = Path(__file__).resolve().parents[1] / 'examples' / 'chaos_lab'


def upload(c, name, headers=None):
    r = c.post(f'/api/ingest/file?filename={name}&dataset=true&isolated=true', content=(FILES/name).read_bytes(), headers=headers)
    assert r.status_code == 200, r.text
    return r.json()


def scope(d):
    return {'X-TraceMind-Dataset': d['dataset_id']}


def get(c, endpoint, d):
    r = c.get('/api/' + endpoint, headers=scope(d))
    assert r.status_code == 200, r.text
    return r.json()


def test_file_and_simulation_drive_all_views(tmp_path):
    s = make_settings(db_path=str(tmp_path/'live.db'))
    with TestClient(create_app(s)) as c:
        c.post('/api/ingest/logs',json={'service':'live-only','logs':[{'message':'live sentinel','level':'INFO'}]})
        sim = c.post('/api/chaos/simulate?dataset=true',json={'service':'database-service','mode':'db_down'}).json()
        assert sim['incidents'][0]['root_cause_service']=='database-service'
        bad=upload(c,'payment_failure_telemetry.json')
        good=upload(c,'healthy_telemetry.json')
        for d, expected_spans, expected_logs, expected_incidents in ((bad,260,60,1),(good,280,40,0)):
            assert get(c,'dataset',d)['dataset_id']==d['dataset_id']
            t=get(c,'telemetry',d)
            assert len(t['spans'])==expected_spans and len(t['logs'])==expected_logs
            assert t['edges'] and 'live-only' not in t['services']
            assert get(c,'overview',d)['incidents']['total']==expected_incidents
            assert get(c,'incidents',d)['count']==expected_incidents
            assert get(c,'live',d)['recent_logs']
            assert get(c,'connect',d)['ingest']['traces']['accepted']==expected_spans
            assert get(c,'churn',d)['module'] and 'items' in get(c,'predictions',d)
        assert not get(c,'telemetry',good)['metrics']
        assert sum(m['count'] for m in get(c,'telemetry',bad)['metrics'])==40
        iid=bad['incidents'][0]['id']
        assert get(c,f'incidents/{iid}/rca',bad)['root_cause_service']=='payment-service'
        assert get(c,f'incidents/{iid}/graph',bad)['nodes']
        assert c.get(f'/api/incidents/{iid}/rca',headers=scope(good)).status_code==404
        assert get(c,'incidents',sim)['count']==1
        assert c.get('/api/incidents').json()['count']==0
        assert {x['service'] for x in c.get('/api/services').json()}=={'live-only'}
        assert c.post('/api/detect',headers=scope(good)).status_code==409
    # A saved dataset is still available after a backend restart, not tied to wall clock.
    with TestClient(create_app(s)) as c:
        assert len(get(c,'telemetry',good)['logs'])==40
        assert get(c,'overview',bad)['incidents']['total']==1


def test_uploaded_custom_service_and_bad_file_do_not_contaminate_other_sources():
    with TestClient(create_app(make_settings())) as c:
        r=c.post('/api/ingest/file?filename=custom.log&dataset=true&service=billing-api',content=b'2020-01-01T10:00:00Z INFO unique healthy message')
        d=r.json(); assert r.status_code==200
        assert d['status']=='healthy'
        assert [x['service'] for x in get(c,'services',d)]==['billing-api']
        assert 'unique healthy message' in get(c,'live',d)['recent_logs'][0]['body']
        assert get(c,'telemetry',d)['logs'][0]['service']=='billing-api'
        assert c.post('/api/ingest/file?filename=bad.json&dataset=true',content=b'{bad').status_code==400
        assert get(c,'telemetry',d)['logs']
        assert not c.get('/api/services').json()
        assert c.get('/api/overview',headers={'X-TraceMind-Dataset':'../bad'}).status_code==400


def test_dataset_workspace_and_role_isolation(tmp_path):
    with _auth_client(tmp_path) as c:
        auth=c.app.state.auth
        def login(username,password):
            return {'Authorization':'Bearer '+c.post('/api/auth/login',json={'username':username,'password':password}).json()['token']}
        h=login('root','correct-horse-battery')
        d=upload(c,'healthy_telemetry.json',h)
        auth.create_workspace('Other','other')
        auth.create_user('other-admin','other-password-1','admin','other')
        other=login('other-admin','other-password-1')
        assert c.get('/api/telemetry',headers=other|scope(d)).status_code==404
        assert c.get('/api/telemetry',headers=h|scope(d)).status_code==200
        assert c.get('/api/telemetry',headers=scope(d)).status_code==401
        auth.create_user('viewer','viewer-password-1','viewer','default')
        viewer=login('viewer','viewer-password-1')
        assert c.get('/api/telemetry',headers=viewer|scope(d)).status_code==200
        assert c.post('/api/chaos/simulate?dataset=true',headers=viewer,json={'service':'database-service','mode':'db_down'}).status_code==403
