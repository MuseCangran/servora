import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, ModelReply
from servora.runtime.provider import ScriptedProvider


@pytest.mark.asyncio
async def test_repeat_without_progress_stops_before_budget_exhaustion(tmp_path):
    class Repeating(ScriptedProvider):
        model = "repeating-script"

        async def generate(self, request):
            text = next(
                m["content"] for m in reversed(request.messages) if m["role"] == "user"
            )
            if "@" in text:
                return await super().generate(request)
            return ModelReply(
                tool_calls=[{"name": "get_order", "arguments": {"order_id": "A100"}}]
            )

    s = ApplicationService(tmp_path, provider=Repeating())
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    await s.message(r.run_id, r.scope, "alice@example.com", "id")
    result = await s.message(r.run_id, r.scope, "loop", "loop")
    assert result["status"] == "waiting_user" and "重复" in result["response"]
    assert result["tools_used"].count("get_order") == 2
