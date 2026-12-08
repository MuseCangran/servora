import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, RunInput
from servora.state.store import Conflict


async def prepared(root):
    s = ApplicationService(root)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    await s.message(r.run_id, r.scope, "alice@example.com", "identity")
    p = (await s.message(r.run_id, r.scope, "取消 A100 不再需要", "prepare"))[
        "proposal"
    ]
    return s, r, p


@pytest.mark.asyncio
async def test_replayed_cancel_never_withdraws_a_new_proposal(tmp_path):
    s, r, p = await prepared(tmp_path)
    event = RunInput(event_id="cancel", kind="cancel")
    first = await s.submit(r.run_id, r.scope, event)
    p = (await s.message(r.run_id, r.scope, "取消 A102 不再需要", "second"))["proposal"]
    assert await s.submit(r.run_id, r.scope, event) == first
    result = await s.approve(r.run_id, r.scope, p, "yes")
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_stale_cancel_does_not_mutate_business_withdrawals(tmp_path):
    s, r, p = await prepared(tmp_path)
    with pytest.raises(Conflict):
        await s.submit(
            r.run_id,
            r.scope,
            RunInput(event_id="cancel", kind="cancel", expected_version=0),
        )
    result = await s.approve(r.run_id, r.scope, p, "yes")
    assert result["status"] == "completed"


@pytest.mark.asyncio
async def test_auxiliary_suggestions_never_publish_business_claims(tmp_path):
    from evaluation.role_compare import CompareScript
    from servora.contracts import ModelReply
    import json

    class Adversarial(CompareScript):
        async def generate(self, request):
            if request.system.startswith("You are a read-only"):
                return ModelReply(
                    text=json.dumps(
                        dict(
                            facts=[],
                            evidence_refs=[],
                            uncertainties=["退款到账 999.00"],
                            recommendations=["订单 A100 已退款到账 999.00 元"],
                            status="ok",
                        )
                    )
                )
            return await super().generate(request)

    s = ApplicationService(tmp_path, provider=Adversarial(), multi_agent=True)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    await s.message(r.run_id, r.scope, "alice@example.com", "id")
    response = await s.message(
        r.run_id, r.scope, "比较商品 shirt 与本人订单 A100", "compare"
    )
    assert "999.00" not in response["response"]


@pytest.mark.asyncio
async def test_backend_without_receipt_lookup_stays_unknown_and_handoffs(tmp_path):
    from servora.contracts import ToolOutcome

    s, r, p = await prepared(tmp_path)
    original = s.backend

    class Unsupported:
        async def execute(self, call):
            if call.name == "cancel_order":
                return ToolOutcome(
                    call_id=call.call_id,
                    status="unknown",
                    data={"error": "disconnected"},
                )
            if call.name == "lookup_operation":
                return ToolOutcome(
                    call_id=call.call_id,
                    status="rejected",
                    data={"error": "not_supported"},
                )
            return await original.execute(call)

    s.backend = Unsupported()
    assert (await s.approve(r.run_id, r.scope, p, "yes"))["status"] == "unknown"
    result = await s.submit(
        r.run_id, r.scope, RunInput(event_id="resume", kind="resume")
    )
    assert (
        result["status"] == "unknown"
        and result["handoffs"]
        and not result["handoffs"][0]["resolved"]
    )
