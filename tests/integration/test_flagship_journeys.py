import sqlite3
import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, ToolOutcome, RunInput, uid
from servora.domains.retail.store import RetailStore


async def new(root):
    s = ApplicationService(root)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id=uid(), case_id="case")
    )
    return s, r


@pytest.mark.asyncio
async def test_consult_to_exchange(tmp_path):
    s, r = await new(tmp_path)
    info = await s.message(r.run_id, r.scope, "查询商品目录 shirt", "catalog")
    assert "shirt-l" in info["response"]
    await s.message(r.run_id, r.scope, "alice@example.com", "id")
    response = await s.message(
        r.run_id,
        r.scope,
        "A101 shirt-m 换成 shirt-l，使用 credit_card，有货就换",
        "exchange",
    )
    assert response["status"] == "waiting_confirmation", response
    result = await s.approve(r.run_id, r.scope, response["proposal"], "yes")
    assert result["status"] == "completed"
    assert result["result"]["order"]["exchange_new_items"] == ["shirt-l"]
    assert "尚未退款到账" in result["response"]


@pytest.mark.asyncio
async def test_two_orders_multiple_goals_and_correction(tmp_path):
    s, r = await new(tmp_path)
    await s.message(r.run_id, r.scope, "alice@example.com", "id")
    response = await s.message(
        r.run_id,
        r.scope,
        "A101 shirt-m 退货，使用 credit_card；A100 修改配送地址",
        "goals",
    )
    old = response["proposal"]
    response = await s.message(
        r.run_id,
        r.scope,
        "第一笔先别退货，有货就换 shirt-m 到 shirt-l，使用 credit_card；第二笔先不改地址",
        "correction",
    )
    assert response["proposal"]["action"] == "exchange_delivered_order_items", response
    assert sum(g["status"] == "withdrawn" for g in response["goals"]) == 2
    from servora.state.store import Conflict

    with pytest.raises(Conflict):
        await s.approve(r.run_id, r.scope, old, "old-confirm")
    result = await s.approve(r.run_id, r.scope, response["proposal"], "yes")
    assert result["status"] == "completed"
    state = s.store.load(r.run_id, r.scope)
    business = RetailStore(s.business_path, s.secret)
    assert business.get_order(state.scope, "A100")["version"] == 1
    assert business.get_order(state.scope, "A101")["status"] == "exchange requested"


@pytest.mark.asyncio
async def test_write_timeout_then_service_restart(tmp_path):
    s, r = await new(tmp_path)
    await s.message(r.run_id, r.scope, "alice@example.com", "id")
    p = (await s.message(r.run_id, r.scope, "取消 A100 不再需要", "prepare"))[
        "proposal"
    ]
    backend = s.backend

    class Lose:
        async def execute(self, call):
            result = await backend.execute(call)
            if call.name == "cancel_order":
                return ToolOutcome(
                    call_id=call.call_id,
                    status="unknown",
                    data={"error": "response_lost_after_commit"},
                )
            return result

    s.backend = Lose()
    result = await s.approve(r.run_id, r.scope, p, "yes")
    assert result["status"] == "unknown"
    restarted = ApplicationService(tmp_path)
    result = await restarted.submit(
        r.run_id, r.scope, RunInput(event_id="recover", kind="resume")
    )
    assert result["status"] == "completed"
    with sqlite3.connect(s.business_path) as db:
        assert db.execute("select count(*) from operations").fetchone()[0] == 1


@pytest.mark.asyncio
async def test_two_live_proposals_are_reprepared_without_stranding_other_goal(tmp_path):
    import json
    from test_retail_semantics import ADDRESS
    from servora.state.store import Conflict

    s, r = await new(tmp_path)
    await s.message(r.run_id, r.scope, "alice@example.com", "id")
    first = (
        await s.message(
            r.run_id, r.scope, "A101 shirt-m 换成 shirt-l，使用 credit_card", "first"
        )
    )["proposal"]
    second = (
        await s.message(
            r.run_id, r.scope, "A100 修改配送地址 " + json.dumps(ADDRESS), "second"
        )
    )["proposal"]
    with pytest.raises(Conflict):
        await s.approve(r.run_id, r.scope, first, "stale")
    result = await s.approve(r.run_id, r.scope, second, "yes-second")
    assert result["status"] == "waiting_user"
    again = await s.message(r.run_id, r.scope, "继续处理剩余诉求", "continue")
    assert (
        again["status"] == "waiting_confirmation"
        and again["proposal"]["arguments"]["order_id"] == "A101"
    )
    final = await s.approve(r.run_id, r.scope, again["proposal"], "yes-first")
    assert final["status"] == "completed" and all(
        g["status"] == "completed" for g in final["goals"]
    )
