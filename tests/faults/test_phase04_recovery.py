import asyncio
import sqlite3
from concurrent.futures import ThreadPoolExecutor
import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, RunInput, ToolCall, uid
from servora.domains.retail.store import RetailStore, sign, Rejected
from test_retail_semantics import setup, approve, CASES


@pytest.mark.parametrize("action,args,status", CASES)
def test_cancel_commit_race_linearizes_in_business_database(
    tmp_path, action, args, status
):
    store, scope = setup(tmp_path)
    with ThreadPoolExecutor(2) as pool:
        write = pool.submit(approve, store, scope, action, args)
        cancel = pool.submit(store.withdraw_operation, scope, "op")
        withdrawal = cancel.result()
        if withdrawal["withdrawn"]:
            with pytest.raises(Rejected):
                write.result()
            assert store.lookup_operation(scope, "op")["receipt"] is None
        else:
            assert write.result() == withdrawal["receipt"]


@pytest.mark.asyncio
async def test_two_service_instances_double_confirmation_one_effect(tmp_path):
    s = ApplicationService(tmp_path)
    run = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    await s.message(run.run_id, run.scope, "alice@example.com", "id")
    p = (await s.message(run.run_id, run.scope, "取消 A102 不再需要", "p"))["proposal"]
    other = ApplicationService(tmp_path)
    results = await asyncio.gather(
        s.approve(run.run_id, run.scope, p, "yes-1"),
        other.approve(run.run_id, run.scope, p, "yes-2"),
    )
    assert all(x["status"] == "completed" for x in results)
    with sqlite3.connect(s.business_path) as db:
        assert db.execute("select count(*) from operations").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_resume_new_request_recovers_crashed_active_write(tmp_path):
    s = ApplicationService(tmp_path)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    await s.message(r.run_id, r.scope, "alice@example.com", "id")
    p = (await s.message(r.run_id, r.scope, "取消 A100 不再需要", "p"))["proposal"]
    step = await s.harness.advance(
        r.run_id,
        RunInput(event_id="yes", kind="approval", payload={"proposal": p}),
        scope=r.scope,
    )
    await s.backend.execute(step.tool_calls[0])
    s = ApplicationService(tmp_path)
    result = await s.submit(
        r.run_id, r.scope, RunInput(event_id="recover", kind="resume")
    )
    assert result["status"] == "completed"
