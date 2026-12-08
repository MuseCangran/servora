import asyncio
import json
import os
import time
import sqlite3
import subprocess
import sys
import pytest
from fastapi.testclient import TestClient
from api.servora import create_app
from servora.application.service import ApplicationService
from servora.runtime.provider import ScriptedProvider
from servora.contracts import Scope, RunInput
from servora.application.jobs import Jobs
from tests.integration.test_run_api import ALICE, OPS, BOB, ASYNC, new, wait

class BlockingProvider(ScriptedProvider):
    async def generate(self,request):
        if any(m.get('content')=='block' for m in request.messages):
            await asyncio.sleep(100)
        return await super().generate(request)


def test_cancel_running_model_does_not_kill_worker(tmp_path):
    with TestClient(create_app(service=ApplicationService(tmp_path,provider=BlockingProvider()))) as c:
        run=new(c)
        c.post(f'/runs/{run}/messages',headers=ASYNC,json={'message':'block','client_request_id':'blocked'})
        for _ in range(100):
            if c.get(f'/runs/{run}',headers=ALICE).json()['status']=='running':break
            time.sleep(.03)
        c.post(f'/runs/{run}/cancel',headers=ASYNC,json={'client_request_id':'cancel'})
        time.sleep(.3)
        other=c.post('/runs',headers=ALICE,json={'client_request_id':'other'}).json()['run_id']
        c.post(f'/runs/{other}/messages',headers=ASYNC,json={'message':'alice@example.com','client_request_id':'id'})
        assert wait(c,other,'id').status_code==200
        assert wait(c,run,'cancel').status_code==200


def test_expired_approval_and_artifact_acl(tmp_path):
    app=create_app(tmp_path)
    with TestClient(app) as c:
        r=c.post('/chat',headers=ALICE,json={'message':'alice@example.com','client_request_id':'id'}).json()
        r=c.post('/chat',headers=ALICE,json={'message':'取消 A100 不再需要','conv_id':r['conv_id'],'client_request_id':'prepare'}).json()
        s=app.state.service
        with s.store.db() as db:
            state=json.loads(db.execute('SELECT state FROM runs WHERE id=?',(r['run_id'],)).fetchone()[0])
            state['proposal']['expires_at']=1
            db.execute('UPDATE runs SET state=? WHERE id=?',(json.dumps(state),r['run_id']))
        res=c.post(f"/runs/{r['run_id']}/approvals",headers=ASYNC,json={'client_request_id':'yes','proposal':state['proposal']})
        assert res.status_code==409 and 'expired' in res.text
        scope=Scope.model_validate(state['scope'])
        ref=s.harness.compiler.artifacts.put(scope,{'secret':'secret-canary'})
        path=f"/runs/{r['run_id']}/artifacts/read"
        assert c.post(path,headers=ALICE,json=ref).status_code==403
        assert c.post(path,headers=BOB,json=ref).status_code==403
        assert 'secret-canary' not in c.post(path,headers=OPS,json=ref).text


def test_export_removes_unstructured_private_messages(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        r=c.post('/chat',headers=ALICE,json={'message':'my address is PRIVATE_STREET_CANARY; phone PRIVATE_PHONE_CANARY','client_request_id':'private'}).json()
        exported=c.get(f"/runs/{r['run_id']}/trace/export",headers=OPS)
        assert exported.status_code==200
        assert 'PRIVATE_STREET_CANARY' not in exported.text
        assert 'PRIVATE_PHONE_CANARY' not in exported.text


def test_eval_query_persists_real_job_status_and_tenant_acl(tmp_path):
    app=create_app(tmp_path)
    app.state.evaluations.record('demo',{'id':'failed-real-job','manifest':{'code':'commit'},'status':'failed','error':'missing frozen manifest configuration'})
    app.state.evaluations.record('another',{'id':'other','manifest':{'code':'other'},'status':'running'})
    with TestClient(create_app(tmp_path)) as c:
        result=c.get('/eval/jobs',headers=OPS).json()
        assert [r['id'] for r in result['items']]==['failed-real-job']
        assert c.get('/eval/jobs/other',headers=OPS).status_code==403
        assert c.get('/eval/jobs/failed-real-job',headers=ALICE).status_code==403
        assert c.get('/eval/jobs/failed-real-job',headers=OPS).json()['status']=='failed'
