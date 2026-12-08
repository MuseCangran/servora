import asyncio
import json
import pytest
from fastapi.testclient import TestClient
from api.servora import create_app
from servora.application.service import ApplicationService
from servora.application.jobs import Jobs
from servora.contracts import Scope, RunInput
from servora.runtime.provider import ScriptedProvider
from tests.integration.test_run_api import ALICE, OPS

@pytest.mark.asyncio
async def test_cancel_bypasses_all_eight_busy_worker_slots(tmp_path):
    entered=set()
    class Slow(ScriptedProvider):
        async def generate(self,request):
            entered.add(asyncio.current_task())
            await asyncio.sleep(100)
    s=ApplicationService(tmp_path,provider=Slow());jobs=Jobs(s);runs=[]
    for n in range(8):
        state=s.create(Scope(tenant_id='demo',actor_id='alice',conversation_id=str(n),case_id=str(n)))
        runs.append(state)
        jobs.enqueue(state.run_id,state.scope,RunInput(event_id='slow',kind='user_message',payload={'text':'slow'}))
    worker=asyncio.create_task(jobs.serve())
    try:
        for _ in range(200):
            if len(entered)==8:break
            await asyncio.sleep(.01)
        assert len(entered)==8
        r=runs[0];jobs.enqueue(r.run_id,r.scope,RunInput(event_id='cancel',kind='cancel'))
        for _ in range(100):
            if jobs.response(r.run_id,r.scope,'cancel')[0]==200:break
            await asyncio.sleep(.01)
        assert jobs.response(r.run_id,r.scope,'cancel')[0]==200
        assert s.harness.ledger.is_cancelled(r.run_id)
        assert s.store.load(r.run_id,r.scope).active_request is None
    finally:
        worker.cancel();await asyncio.gather(worker,return_exceptions=True)


def test_export_redacts_identity_name_and_handoff_free_text(tmp_path):
    app=create_app(tmp_path)
    with TestClient(app) as c:
        r=c.post('/chat',headers=ALICE,json={'message':'姓名 Alice Chen 邮编 10001','client_request_id':'name'}).json()
        s=app.state.service
        with s.store.db() as db:
            scope=Scope.model_validate_json(db.execute('SELECT scope FROM runs WHERE id=?',(r['run_id'],)).fetchone()[0])
        state=s.store.load(r['run_id'],scope)
        s.store.commit(state,state.version,[('handoff_created',{'reason':'PRIVATE_HANDOFF_CANARY street'})])
        result=c.get(f"/runs/{r['run_id']}/trace/export",headers=OPS)
        assert 'Alice Chen' not in result.text
        assert 'PRIVATE_HANDOFF_CANARY' not in result.text
        assert 'verify_identity' in result.text  # keep tool identity while redacting person identity


def test_chat_confirmation_retries_original_receipt_after_new_proposal(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        r=c.post('/chat',headers=ALICE,json={'message':'alice@example.com','client_request_id':'id'}).json()
        conv=r['conv_id']
        def chat(text,id,**kw):return c.post('/chat',headers=ALICE,json={'message':text,'conv_id':conv,'client_request_id':id,**kw})
        prepared=chat('取消 A100 不再需要','cancel').json()
        body={'message':'确认','conv_id':conv,'client_request_id':'yes','expected_version':prepared['state_version']}
        first=c.post('/chat',headers=ALICE,json=body)
        assert first.status_code==200
        assert chat('A101 shirt-m 退货，使用 credit_card','next').json()['proposal']['arguments']['order_id']=='A101'
        again=c.post('/chat',headers=ALICE,json=body)
        assert again.status_code==200 and again.json()==first.json()
        assert c.post('/chat',headers=ALICE,json={**body,'message':'取消 A102 不再需要'}).status_code==409


def test_model_events_link_to_exact_ledger_reservation(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        r=c.post('/chat',headers=ALICE,json={'message':'alice@example.com','client_request_id':'id'}).json()
        trace=c.get(f"/runs/{r['run_id']}/trace",headers=OPS).json()
        spans={x['span_id'] for x in trace['billing_spans']}
        replies=[e for e in trace['events'] if e['kind']=='model_reply']
        assert len(replies)==1
        assert replies[0]['span_id'] in spans
        assert trace['billing_spans'][0]['versions'] == trace['versions']
        assert replies[0]['goal_ids'] == []
        assert trace['billing_spans'][0]['goal_ids'] == []


def test_terminal_failed_job_allows_explicit_reconcile_after_committed_write(tmp_path):
    from tests.integration.test_run_api import ASYNC
    s=ApplicationService(tmp_path)
    backend=s.backend
    class CrashResponse:
        async def execute(self,call):
            result=await backend.execute(call)
            if call.name=='cancel_order':raise RuntimeError('response lost')
            return result
    s.backend=CrashResponse()
    with TestClient(create_app(service=s)) as c:
        r=c.post('/chat',headers=ALICE,json={'message':'alice@example.com','client_request_id':'id'}).json()
        r=c.post('/chat',headers=ALICE,json={'message':'取消 A100 不再需要','conv_id':r['conv_id'],'client_request_id':'prepare'}).json()
        result=c.post(f"/runs/{r['run_id']}/approvals",headers=ALICE,json={'proposal':r['proposal'],'client_request_id':'yes'})
        assert result.status_code==503
        assert result.json()['terminal'] is True
        assert result.json()['delivery_status']=='failed'
        trace=c.get(f"/runs/{r['run_id']}/trace",headers=OPS).json()
        assert trace['delivery_spans'][0]['error']['category']=='infrastructure'
        recovered=c.post(f"/runs/{r['run_id']}/resume",headers=ALICE,json={'client_request_id':'recover'})
        assert recovered.status_code==200 and recovered.json()['status']=='completed'


def test_graceful_worker_shutdown_is_not_user_cancellation(tmp_path):
    import threading
    from tests.integration.test_run_api import ASYNC, wait
    entered=threading.Event()
    class Slow(ScriptedProvider):
        async def generate(self,request):
            entered.set()
            await asyncio.sleep(100)
    with TestClient(create_app(service=ApplicationService(tmp_path,provider=Slow()))) as c:
        run=c.post('/runs',headers=ALICE,json={'client_request_id':'shutdown'}).json()['run_id']
        assert c.post(f'/runs/{run}/messages',headers=ASYNC,json={'message':'hello','client_request_id':'inflight'}).status_code==202
        assert entered.wait(2)
    with TestClient(create_app(tmp_path)) as c:
        receipt=wait(c,run,'inflight')
        assert receipt.status_code==200
        assert receipt.json()['status']=='waiting_user'
        assert '调用已取消' not in receipt.json()['response']
