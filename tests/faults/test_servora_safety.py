import asyncio
import json
import sqlite3
import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, ModelReply, ToolOutcome, RunInput, uid, ToolCall
from servora.runtime.budget import Budget
from servora.state.store import Conflict


async def setup(service):
    run = service.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id=uid(), case_id="case")
    )
    await service.message(run.run_id, run.scope, "alice@example.com", "id")
    return run


async def prepare(service, run):
    r = await service.message(
        run.run_id, run.scope, "取消订单 A100，不再需要", "prepare"
    )
    assert r["status"] == "waiting_confirmation"
    return r["proposal"]


def count(service):
    with sqlite3.connect(service.business_path) as db:
        return db.execute("select count(*) from operations").fetchone()[0]


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["object", "policy", "expiry", "arguments", "withdraw"]
)
async def test_changed_binding_never_writes(tmp_path, change):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    p = await prepare(s, r)
    if change in ("object", "policy"):
        with sqlite3.connect(s.business_path) as db:
            if change == "policy":
                db.execute("update settings set value='v2' where key='policy'")
            else:
                o = json.loads(
                    db.execute("select data from orders where id='A100'").fetchone()[0]
                )
                o["version"] += 1
                db.execute("update orders set data=? where id='A100'", (json.dumps(o),))
        reply = await s.approve(r.run_id, r.scope, p, "yes")
        assert reply["status"] == "rejected"
    else:
        if change == "expiry":
            state = s.store.load(r.run_id, r.scope)
            state.proposal["expires_at"] = 0
            s.store.commit(state, state.version)
        elif change == "arguments":
            p["arguments"]["reason"] = "ordered by mistake"
        else:
            await s.submit(
                r.run_id, r.scope, RunInput(event_id="withdraw", kind="cancel")
            )
        with pytest.raises(Conflict):
            await s.approve(r.run_id, r.scope, p, "yes")
    assert count(s) == 0


@pytest.mark.asyncio
async def test_write_lost_response_reconciles_without_reexecution(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    p = await prepare(s, r)
    backend = s.backend

    class LoseResponse:
        async def execute(self, call):
            result = await backend.execute(call)
            if call.name == "cancel_order":
                return ToolOutcome(
                    call_id=call.call_id,
                    status="unknown",
                    data={"error": "lost_response"},
                )
            return result

    s.backend = LoseResponse()
    reply = await s.approve(r.run_id, r.scope, p, "yes")
    assert reply["status"] == "unknown" and count(s) == 1
    restarted = ApplicationService(tmp_path)
    result = await restarted.submit(
        r.run_id, r.scope, RunInput(event_id="recover", kind="resume")
    )
    assert result["status"] == "completed" and count(s) == 1


@pytest.mark.asyncio
async def test_crash_after_dispatch_before_local_result_never_redispatches(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    p = await prepare(s, r)
    step = await s.harness.advance(
        r.run_id,
        RunInput(event_id="yes", kind="approval", payload={"proposal": p}),
        scope=r.scope,
    )
    assert step.status == "waiting_tool"
    await s.backend.execute(
        step.tool_calls[0]
    )  # business commit then process dies before tool_result
    restarted = ApplicationService(tmp_path)
    backend = restarted.backend

    class NoWriteAgain:
        async def execute(self, call):
            assert call.name != "cancel_order", "recovery must query, not dispatch"
            return await backend.execute(call)

    restarted.backend = NoWriteAgain()
    result = await restarted.approve(r.run_id, r.scope, p, "yes")
    assert result["status"] == "completed" and count(s) == 1


@pytest.mark.asyncio
async def test_skill_gate_budget_and_model_forgery(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)

    class BadModel:
        model = "bad-script"

        async def generate(self, request):
            return ModelReply(
                tool_calls=[
                    {
                        "name": "prepare_cancel",
                        "arguments": {"order_id": "A100", "reason": "no longer needed"},
                    }
                ]
            )

    s.harness.provider = BadModel()
    reply = await s.message(r.run_id, r.scope, "取消订单 A100，不再需要", "x")
    assert reply["status"] == "rejected" and count(s) == 0
    s.harness.budget = Budget(context_limit=1)
    reply = await s.message(r.run_id, r.scope, "查询订单", "limit")
    assert reply["status"] == "budget_exhausted"
    assert any(
        e["kind"] == "budget_exhausted" for e in s.store.events(r.run_id, r.scope)
    )


@pytest.mark.asyncio
async def test_unverified_fake_scope_and_unsigned_direct_mcp_write(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    fake = r.scope.model_copy(
        update={"conversation_id": "other", "customer_id": "alice"}
    )
    outcome = await s.backend.execute(
        ToolCall(name="get_order", scope=fake, arguments={"order_id": "A100"})
    )
    assert outcome.status == "rejected"
    real = s.store.load(r.run_id, r.scope).scope
    outcome = await s.backend.execute(
        ToolCall(
            name="cancel_order",
            scope=real,
            arguments={
                "order_id": "A100",
                "reason": "no longer needed",
                "operation_id": "forged",
                "approval": {},
                "signature": "",
            },
        )
    )
    assert outcome.status == "rejected" and count(s) == 0


@pytest.mark.asyncio
async def test_sessions_and_tenants_do_not_share_customer_binding(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    other = s.create(
        Scope(tenant_id="demo", actor_id="bob", conversation_id="b", case_id="b")
    )
    results = await asyncio.gather(
        s.message(other.run_id, other.scope, "查询订单 A100", "1"),
        s.message(r.run_id, r.scope, "查询订单 A100", "2"),
    )
    assert results[0]["status"] == "rejected" and results[1]["status"] == "waiting_user"
    changed = await s.message(r.run_id, r.scope, "bob@example.com", "change")
    assert changed["status"] == "rejected"
    cross = r.scope.model_copy(update={"tenant_id": "foreign"})
    o = await s.backend.execute(
        ToolCall(
            name="verify_identity",
            scope=cross,
            arguments={"email": "alice@example.com"},
        )
    )
    assert o.status == "rejected"


@pytest.mark.asyncio
async def test_customer_identity_is_bound_across_cases_in_conversation(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    scope = r.scope.model_copy(update={"case_id": "another"})
    o = await s.backend.execute(
        ToolCall(
            name="verify_identity", scope=scope, arguments={"email": "bob@example.com"}
        )
    )
    assert o.status == "rejected"


@pytest.mark.asyncio
async def test_crash_after_tool_result_commit_can_finish_original_request(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    p = await prepare(s, r)
    original_commit = s.store.commit

    def crash(state, expected, events=(), receipt=None, **kw):
        result = original_commit(state, expected, events, receipt, **kw)
        if any(
            kind == "tool_result" and payload.get("receipt_ref") == p["operation_id"]
            for kind, payload in events
        ):
            raise RuntimeError("process died after outcome commit")
        return result

    s.store.commit = crash
    with pytest.raises(RuntimeError):
        await s.approve(r.run_id, r.scope, p, "yes")
    restarted = ApplicationService(tmp_path)
    result = await restarted.approve(r.run_id, r.scope, p, "yes")
    assert result["status"] == "completed" and count(s) == 1


@pytest.mark.asyncio
async def test_gift_card_refund_changes_real_balance_once(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    with sqlite3.connect(s.business_path) as db:
        before = json.loads(
            db.execute("select data from users where id='alice'").fetchone()[0]
        ).get("gift_card_balance", "0.00")
    reply = await s.message(r.run_id, r.scope, "取消订单 A102，不再需要", "gift")
    result = await s.approve(r.run_id, r.scope, reply["proposal"], "yes")
    await s.approve(r.run_id, r.scope, reply["proposal"], "again")
    from decimal import Decimal

    with sqlite3.connect(s.business_path) as db:
        after = json.loads(
            db.execute("select data from users where id='alice'").fetchone()[0]
        ).get("gift_card_balance", "0.00")
    assert Decimal(after) - Decimal(before) == Decimal("29.00")
    assert result["result"]["receipt"]["result"]["gift_card_balance"] == after
    assert count(s) == 1


@pytest.mark.asyncio
async def test_model_cannot_invent_identity_proof(tmp_path):
    from servora.contracts import ModelReply

    class InventedIdentity:
        model = "untrusted-script"

        async def generate(self, request):
            return ModelReply(
                tool_calls=[
                    {
                        "name": "verify_identity",
                        "arguments": {"email": "alice@example.com"},
                    }
                ]
            )

    s = ApplicationService(tmp_path, provider=InventedIdentity())
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    result = await s.message(r.run_id, r.scope, "查询 A100", "x")
    assert result["status"] == "rejected"
    assert s.store.load(r.run_id, r.scope).scope.customer_id is None


@pytest.mark.asyncio
async def test_readback_failure_preserves_committed_unknown_state(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    p = await prepare(s, r)
    backend = s.backend

    class LostRead:
        async def execute(self, call):
            if call.name == "get_order":
                return ToolOutcome(
                    call_id=call.call_id, status="error", data={"error": "TimeoutError"}
                )
            return await backend.execute(call)

    s.backend = LostRead()
    result = await s.approve(r.run_id, r.scope, p, "yes")
    assert result["status"] == "unknown" and "未办理" not in result["response"]
    assert count(s) == 1
    restarted = ApplicationService(tmp_path)
    recovered = await restarted.submit(
        r.run_id, r.scope, RunInput(event_id="resume", kind="resume")
    )
    assert recovered["status"] == "completed" and count(s) == 1


@pytest.mark.asyncio
async def test_write_budget_reserves_readback_before_commit(tmp_path):
    s = ApplicationService(tmp_path)
    r = await setup(s)
    p = await prepare(s, r)
    s.harness.budget = Budget(tool_calls=1)
    result = await s.approve(r.run_id, r.scope, p, "yes")
    assert result["status"] == "budget_exhausted" and count(s) == 0


@pytest.mark.asyncio
async def test_mcp_error_after_commit_is_unknown_and_recoverable(tmp_path, monkeypatch):
    from mcp import ClientSession

    s = ApplicationService(tmp_path)
    r = await setup(s)
    p = await prepare(s, r)
    original = ClientSession.call_tool

    async def lose(self, name, *args, **kwargs):
        result = await original(self, name, *args, **kwargs)
        if name == "cancel_order":
            result.isError = True
        return result

    monkeypatch.setattr(ClientSession, "call_tool", lose)
    result = await s.approve(r.run_id, r.scope, p, "yes")
    assert result["status"] == "unknown" and count(s) == 1
    result = await s.submit(
        r.run_id, r.scope, RunInput(event_id="recover", kind="resume")
    )
    assert result["status"] == "completed" and count(s) == 1
