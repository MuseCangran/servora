import asyncio
import json
import pytest
from servora.contracts import RunState, Scope, ModelReply, GoalState, ToolOutcome
from servora.runtime.budget import Budget, BudgetLedger, ModelGateway
from servora.agents.coordinator import Coordinator, RoleTask, RoleResult


class Provider:
    model = "role-script"

    def __init__(self, write=False):
        self.write = write

    async def generate(self, request):
        await asyncio.sleep(0.01)
        if self.write:
            return ModelReply(tool_calls=[dict(name="execute_operation", arguments={})])
        return ModelReply(
            text=json.dumps(
                dict(
                    facts=[],
                    evidence_refs=[],
                    uncertainties=["no evidence"],
                    recommendations=["ask for details"],
                    status="insufficient",
                )
            )
        )


class Backend:
    async def execute(self, call):
        raise AssertionError("no undeclared tool")


def setup(tmp_path, enabled=True, write=False, calls=10):
    state = RunState(
        scope=Scope(
            tenant_id="demo",
            actor_id="alice",
            conversation_id="c",
            case_id="c",
            customer_id="alice",
        )
    )
    state.active_request = {"id": "turn", "model_calls": 0, "tool_calls": 0}
    budget = Budget(model_calls=calls)
    ledger = BudgetLedger(tmp_path / "budget.db", max_calls=10, max_tokens=100000)
    return (
        state,
        Coordinator(
            ModelGateway(Provider(write), ledger, budget), Backend(), enabled=enabled
        ),
        ledger,
    )


def task(role="product_support"):
    return RoleTask(role=role, goal_ids=[], query="size", allowed_tools=["get_product"])


@pytest.mark.asyncio
async def test_simple_query_and_off_switch_use_primary(tmp_path):
    s, c, b = setup(tmp_path, enabled=False)
    assert await c.dispatch(s, [task()]) == [] and b.report(s.run_id)["calls"] == 0


@pytest.mark.asyncio
async def test_support_role_cannot_write_or_bind_identity(tmp_path):
    s, c, b = setup(tmp_path, write=True)
    results = await c.dispatch(s, [task()])
    assert results[0].status == "rejected" and not results[0].facts
    with pytest.raises(ValueError):
        await c.dispatch(
            s, [task().model_copy(update={"allowed_tools": ["verify_identity"]})]
        )


@pytest.mark.asyncio
async def test_two_read_tasks_share_turn_budget(tmp_path):
    s, c, b = setup(tmp_path, calls=1)
    results = await c.dispatch(s, [task(), task("aftersales_billing")])
    assert b.report(s.run_id)["calls"] == 1
    assert any(r.status == "budget_exhausted" for r in results)


@pytest.mark.asyncio
async def test_failed_write_never_falls_back_or_recurses(tmp_path):
    s, c, b = setup(tmp_path)
    s.operations = {"op": {"status": "unknown"}}
    with pytest.raises(ValueError):
        await c.dispatch(s, [task()])
    s.operations = {}
    with pytest.raises(ValueError):
        await c.dispatch(s, [task()], depth=1)
    with pytest.raises(ValueError):
        await c.dispatch(s, [task(), task(), task()])


@pytest.mark.asyncio
async def test_canonical_provider_tool_finish_reason_executes_read(tmp_path):
    class RealShape:
        model = "real-shaped-script"

        async def generate(self, request):
            reads = [m for m in request.messages if m["role"] == "tool"]
            if not reads:
                return ModelReply(
                    tool_calls=[
                        dict(name="get_product", arguments={"product_id": "shirt"})
                    ],
                    finish_reason="tool_use",
                )
            m = reads[-1]
            return ModelReply(
                text=json.dumps(
                    dict(
                        facts=[
                            dict(
                                evidence_ref=m["tool_call_id"],
                                path=["id"],
                                value="shirt",
                            )
                        ],
                        evidence_refs=[m["tool_call_id"]],
                        uncertainties=[],
                        recommendations=[],
                        status="ok",
                    )
                )
            )

    class ReadBackend:
        async def execute(self, call):
            return ToolOutcome(call_id=call.call_id, status="ok", data={"id": "shirt"})

    s, c, b = setup(tmp_path)
    c.gateway.provider = RealShape()
    c.backend = ReadBackend()
    result = (await c.dispatch(s, [task()]))[0]
    assert result.status == "ok" and result.facts[0]["value"] == "shirt"


@pytest.mark.asyncio
async def test_restart_uses_frozen_multi_agent_configuration(tmp_path):
    from servora.application.service import ApplicationService

    enabled = ApplicationService(tmp_path, multi_agent=True)
    r = enabled.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    restarted = ApplicationService(tmp_path)
    state = restarted.store.load(r.run_id, r.scope)
    request = await restarted.harness.compiler.build(state)
    assert "delegate_reads" in {t["name"] for t in request.tools}
    assert restarted.harness.coordinator.enabled
    new = restarted.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="d", case_id="d")
    )
    request = await restarted.harness.compiler.build(new)
    assert "delegate_reads" not in {t["name"] for t in request.tools}


@pytest.mark.asyncio
async def test_unvalidated_extra_fact_fields_are_rejected(tmp_path):
    class Extra:
        model = "extra-fact-script"

        async def generate(self, request):
            reads = [m for m in request.messages if m["role"] == "tool"]
            if not reads:
                return ModelReply(
                    tool_calls=[
                        dict(name="get_product", arguments={"product_id": "shirt"})
                    ]
                )
            m = reads[-1]
            return ModelReply(
                text=json.dumps(
                    dict(
                        facts=[
                            dict(
                                evidence_ref=m["tool_call_id"],
                                path=["id"],
                                value="shirt",
                                statement="退款已到账999",
                            )
                        ],
                        evidence_refs=[m["tool_call_id"]],
                        status="ok",
                    )
                )
            )

    class Read:
        async def execute(self, call):
            return ToolOutcome(call_id=call.call_id, status="ok", data={"id": "shirt"})

    s, c, b = setup(tmp_path)
    c.gateway.provider = Extra()
    c.backend = Read()
    result = (await c.dispatch(s, [task()]))[0]
    assert result.status == "rejected" and not result.facts
