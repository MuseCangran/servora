import asyncio
import sqlite3
import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope
from servora.state.store import Conflict, Forbidden


@pytest.fixture
def service(tmp_path):
    return ApplicationService(tmp_path)


async def send(s, run, text, rid):
    return await s.message(run.run_id, run.scope, text, rid)


async def proposal(s):
    run = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    await send(s, run, "我的邮箱 alice@example.com", "1")
    await send(s, run, "查询订单 A100", "2")
    reply = await send(s, run, "取消订单 A100，不再需要", "3")
    assert reply["status"] == "waiting_confirmation"
    return run, reply["proposal"]


@pytest.mark.asyncio
async def test_real_mcp_cancel_and_duplicate_receipts(service):
    run, p = await proposal(service)
    first, second = await asyncio.gather(
        *[service.approve(run.run_id, run.scope, p, "4") for _ in range(2)]
    )
    assert first == second
    assert first["status"] == "completed"
    assert first["result"]["order"]["status"] == "cancelled"
    assert first["result"]["receipt"]["result"]["refund_amount"] == "79.90"
    again = await service.approve(run.run_id, run.scope, p, "5")
    assert again["result"] == first["result"]
    with sqlite3.connect(service.business_path) as db:
        assert db.execute("select count(*) from operations").fetchone()[0] == 1
    events = service.store.events(run.run_id, run.scope)
    assert any(e["kind"] == "model_request" for e in events)
    assert any(e["kind"] == "skill_loaded" for e in events)
    assert any(e["kind"] == "tool_result" for e in events)


@pytest.mark.asyncio
async def test_unauthorized_and_tampered_confirmation_never_write(service):
    run, p = await proposal(service)
    with pytest.raises(Forbidden):
        await service.approve(
            run.run_id, run.scope.model_copy(update={"actor_id": "mallory"}), p, "wrong"
        )
    with pytest.raises(Conflict):
        await service.approve(
            run.run_id,
            run.scope,
            {**p, "arguments": {**p["arguments"], "order_id": "B200"}},
            "tampered",
        )
    with sqlite3.connect(service.business_path) as db:
        assert db.execute("select count(*) from operations").fetchone()[0] == 0
    denied = await send(service, run, "查询订单 B200", "other")
    assert denied["status"] != "completed"
    with pytest.raises(Conflict):
        await service.approve(run.run_id, run.scope, p, "stale")


@pytest.mark.asyncio
async def test_request_conflicts_and_restart(service):
    run, p = await proposal(service)
    other = ApplicationService(service.root)
    reply = await other.approve(run.run_id, run.scope, p, "4")
    assert reply["status"] == "completed"
    with pytest.raises(Conflict):
        await send(other, run, "different", "1")
