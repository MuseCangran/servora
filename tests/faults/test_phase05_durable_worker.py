import os, sys, subprocess, sqlite3, asyncio
from pathlib import Path
import pytest
from servora.application.service import ApplicationService
from servora.application.jobs import Jobs
from servora.contracts import Scope,RunInput

@pytest.mark.asyncio
async def test_real_worker_crash_after_commit_and_two_recovery_workers_never_redispatch(tmp_path):
    service=ApplicationService(tmp_path)
    state=service.create(Scope(tenant_id='demo',actor_id='alice',conversation_id='c',case_id='c'))
    await service.message(state.run_id,state.scope,'alice@example.com','id')
    proposal=(await service.message(state.run_id,state.scope,'取消 A100 不再需要','prepare'))['proposal']
    jobs=Jobs(service)
    jobs.enqueue(state.run_id,state.scope,RunInput(event_id='yes',kind='approval',payload={'proposal':proposal}))
    env={**os.environ,'PYTHONPATH':str(Path.cwd())}
    command=[sys.executable,'-m','tests.faults.phase05_queue_worker',str(tmp_path)]
    crashed=await asyncio.to_thread(subprocess.run,command+['crash'],env=env,capture_output=True,timeout=30)
    assert crashed.returncode==73,crashed.stderr.decode()
    assert jobs.response(state.run_id,state.scope,'yes')[0]==202
    results=await asyncio.gather(*[asyncio.to_thread(subprocess.run,command,env=env,capture_output=True,timeout=30) for _ in range(2)])
    assert all(r.returncode==0 for r in results)
    code,receipt=jobs.response(state.run_id,state.scope,'yes')
    assert code==200 and receipt['status']=='completed'
    with sqlite3.connect(service.business_path) as db:
        assert db.execute('SELECT count(*) FROM operations').fetchone()[0]==1
    assert service.store.load(state.run_id,state.scope).operations[proposal['operation_id']]['status']=='succeeded'
