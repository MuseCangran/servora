import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, ModelReply, RunInput, ModelRequest
from servora.runtime.budget import Budget, BudgetExceeded
from servora.skills.registry import SkillRegistry
from servora.observability import redact_trace, replay


def test_skill_catalog_body_and_version():
    r = SkillRegistry()
    assert "body" not in r.catalog()[0]
    assert r.load("retail-cancel", "1")["body"]
    with pytest.raises(ValueError):
        r.load("../retail-cancel", "1")


def test_full_request_budget_counts_tools_system_output():
    b = Budget(context_limit=1000)
    r = ModelRequest(
        model="script", system="x" * 1000, messages=[], tools=[], output_limit=512
    )
    with pytest.raises(BudgetExceeded):
        b.check_request(r)


def test_export_redacts_credentials_and_replay_is_read_only():
    events = [
        {
            "seq": 1,
            "payload": {
                "signature": "signed",
                "api_key": "secret",
                "text": "Bearer abc123 alice@example.com",
            },
        }
    ]
    clean = redact_trace(events)
    assert (
        "secret" not in str(clean)
        and "signed" not in str(clean)
        and "alice@" not in str(clean)
        and "abc123" not in str(clean)
    )
    assert replay(clean) == clean


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        ModelReply(tool_calls=[{"name": "cancel_order", "arguments": {}}]),
        ModelReply(
            tool_calls=[{"name": "verify_identity", "arguments": {"email": 123}}]
        ),
        ModelReply(text="已退款成功", finish_reason="max_tokens"),
    ],
)
async def test_untrusted_model_never_dispatches_invalid_calls(tmp_path, reply):
    class Provider:
        model = "malicious"

        async def generate(self, request):
            return reply

    s = ApplicationService(tmp_path, provider=Provider())
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    result = await s.message(r.run_id, r.scope, "hello", "1")
    assert result["status"] == "rejected"
    assert not any(e["kind"] == "tool_call" for e in s.store.events(r.run_id, r.scope))


@pytest.mark.asyncio
async def test_harness_stops_at_real_tool_boundary(tmp_path):
    s = ApplicationService(tmp_path)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    step = await s.harness.advance(
        r.run_id,
        RunInput(
            event_id="1", kind="user_message", payload={"text": "alice@example.com"}
        ),
        scope=r.scope,
    )
    assert (
        step.status == "waiting_tool" and step.tool_calls[0].name == "verify_identity"
    )
    assert s.store.load(r.run_id, r.scope).scope.customer_id is None


@pytest.mark.asyncio
async def test_harness_duplicate_input_returns_original_boundary(tmp_path):
    s = ApplicationService(tmp_path)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    )
    original = await s.message(r.run_id, r.scope, "hello", "1")
    await s.harness.advance(
        r.run_id,
        RunInput(
            event_id="2", kind="user_message", payload={"text": "alice@example.com"}
        ),
        scope=r.scope,
    )
    replayed = await s.harness.advance(
        r.run_id,
        RunInput(event_id="1", kind="user_message", payload={"text": "hello"}),
        scope=r.scope,
    )
    assert not replayed.tool_calls
    assert (
        replayed.public_reply == original["response"]
        and replayed.state_version == original["state_version"]
    )
