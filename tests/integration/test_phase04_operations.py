import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, ModelReply, ToolCall, uid
from servora.domains.retail.actions import SKILLS
from test_retail_semantics import CASES


class ActionProvider:
    model = "action-script"

    def __init__(self, action, args):
        self.action, self.args = action, args

    async def generate(self, request):
        name = SKILLS[self.action]
        if f"name: {name}" not in request.system:
            return ModelReply(
                tool_calls=[
                    dict(name="load_skill", arguments=dict(name=name, version="1"))
                ]
            )
        return ModelReply(
            tool_calls=[
                dict(
                    name="prepare_operation",
                    arguments=dict(action=self.action, arguments=self.args),
                )
            ]
        )


@pytest.mark.asyncio
@pytest.mark.parametrize("action,args,status", CASES)
async def test_six_actions_through_service_and_real_mcp(tmp_path, action, args, status):
    s = ApplicationService(tmp_path)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id=uid(), case_id="c")
    )
    await s.message(r.run_id, r.scope, "alice@example.com", "identity")
    provider = ActionProvider(action, args)
    # Test explicitly freezes scripted provider before run creation, then bind identity via core.
    s = ApplicationService(tmp_path, provider=provider)
    r = s.create(r.scope)
    state = s.store.load(r.run_id, r.scope)
    state.scope.customer_id = "alice"
    s.store.commit(state, state.version)
    p = await s.message(r.run_id, r.scope, "办理 " + str(args), "prepare")
    assert p["status"] == "waiting_confirmation", p
    result = await s.approve(r.run_id, r.scope, p["proposal"], "yes")
    assert result["status"] == "completed", result
    duplicate = await s.approve(r.run_id, r.scope, p["proposal"], "yes-again")
    assert duplicate["result"] == result["result"]
    state = s.store.load(r.run_id, r.scope)
    assert state.goals[-1].status == "completed"
    assert state.operations[p["proposal"]["operation_id"]]["status"] == "succeeded"
