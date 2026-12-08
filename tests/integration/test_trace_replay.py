from decimal import Decimal
from fastapi.testclient import TestClient
from api.servora import create_app
from tests.integration.test_run_api import ALICE, OPS, BOB


def test_usage_totals_match_spans_and_replay_is_read_only(tmp_path):
    app = create_app(tmp_path)
    with TestClient(app) as c:
        r=c.post('/chat',headers=ALICE,json={'message':'alice@example.com','client_request_id':'id'}).json()
        run=r['run_id']
        trace=c.get(f'/runs/{run}/trace',headers=OPS).json()
        assert trace['billing']['calls'] == len(trace['billing_spans']) == 1
        assert trace['billing']['tokens'] == sum(e['tokens'] for e in trace['billing_spans'])
        assert all(e['case_id'] and e['span_id'] and e['versions'] for e in trace['events'])
        assert trace['billing_spans'][0]['turn_id'] == 'id'
        before=app.state.service.harness.ledger.report(run)
        async def forbidden(*args,**kwargs):
            raise AssertionError('replay invoked runtime')
        app.state.service.provider.generate=forbidden
        app.state.service.backend.execute=forbidden
        exported=c.get(f'/runs/{run}/trace/export',headers=OPS).json()
        assert c.get(f'/runs/{run}/replay',headers=OPS).json()['events'] == exported['events']
        assert app.state.service.harness.ledger.report(run) == before
        assert c.get(f'/runs/{run}/trace/export',headers=ALICE).status_code==403
        assert c.get(f'/runs/{run}',headers=BOB).status_code==403


def test_monitor_separates_business_denial_from_infrastructure(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        r=c.post('/chat',headers=ALICE,json={'message':'alice@example.com','client_request_id':'id'}).json()
        c.post('/chat',headers=ALICE,json={'message':'取消 A101 不再需要','conv_id':r['conv_id'],'client_request_id':'deny'})
        monitor=c.get('/monitor',headers=OPS)
        assert monitor.status_code==200
        assert monitor.json()['infrastructure_errors']==0
        assert monitor.json()['business_rejections']>=1
        assert c.get('/monitor',headers=ALICE).status_code==403
