import asyncio
import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, ModelReply, RunInput


@pytest.mark.asyncio
async def test_internal_resources_and_artifacts_never_leave_core(tmp_path):
    class Provider:
        model = "script"
        n = 0

        async def generate(self, request):
            self.n += 1
            calls = [
                {
                    "name": "load_skill",
                    "arguments": {"name": "retail-cancel", "version": "1"},
                },
                {
                    "name": "read_skill_resource",
                    "arguments": {
                        "name": "retail-cancel",
                        "path": "references/recovery.md",
                    },
                },
            ]
            return (
                ModelReply(tool_calls=[calls[self.n - 1]])
                if self.n <= 2
                else ModelReply()
            )

    s = ApplicationService(tmp_path, provider=Provider())
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    reply = await s.message(r.run_id, r.scope, "hello", "1")
    events = s.store.events(r.run_id, r.scope)
    assert not any(e["kind"] == "tool_call" for e in events)
    assert any(
        e["kind"] == "internal_tool" and e["payload"]["name"] == "read_skill_resource"
        for e in events
    )
    assert s.harness.ledger.report(r.run_id)["calls"] == 3


@pytest.mark.asyncio
async def test_cancel_running_model_persists_bounded_state(tmp_path):
    entered = asyncio.Event()

    class Slow:
        model = "slow"

        async def generate(self, request):
            entered.set()
            await asyncio.Event().wait()

    s = ApplicationService(tmp_path, provider=Slow())
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    task = asyncio.create_task(s.message(r.run_id, r.scope, "hello", "1"))
    await entered.wait()
    s.harness.gateway.cancel_run(r.run_id)
    with pytest.raises(asyncio.CancelledError):
        await task
    state = s.store.load(r.run_id, r.scope)
    assert state.active_request is None and state.status == "cancelled"
    assert any(
        e["kind"] == "model_cancelled" for e in s.store.events(r.run_id, r.scope)
    )


@pytest.mark.asyncio
async def test_invalid_skill_version_is_bounded_rejection(tmp_path):
    class Wrong:
        model = "wrong"

        async def generate(self, req):
            return ModelReply(
                tool_calls=[
                    {
                        "name": "load_skill",
                        "arguments": {"name": "retail-cancel", "version": "999"},
                    }
                ]
            )

    s = ApplicationService(tmp_path, provider=Wrong())
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    result = await s.message(r.run_id, r.scope, "hello", "1")
    assert result["status"] == "rejected"
    assert s.store.load(r.run_id, r.scope).active_request is None


@pytest.mark.asyncio
async def test_context_protocol_error_does_not_strand_active_request(tmp_path):
    s = ApplicationService(tmp_path)
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    r.messages = [
        {"role": "tool", "tool_call_id": "orphan", "name": "x", "content": {}}
    ]
    s.harness.save(r)
    result = await s.message(r.run_id, r.scope, "hello", "1")
    assert result["status"] == "error"
    assert s.store.load(r.run_id, r.scope).active_request is None


@pytest.mark.asyncio
async def test_service_cancel_interrupts_active_model_without_waiting_lock(tmp_path):
    entered = asyncio.Event()

    class Slow:
        model = "slow"

        async def generate(self, request):
            entered.set()
            await asyncio.Event().wait()

    s = ApplicationService(tmp_path, provider=Slow())
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    task = asyncio.create_task(s.message(r.run_id, r.scope, "hello", "1"))
    await entered.wait()
    try:
        result = await asyncio.wait_for(
            s.submit(r.run_id, r.scope, RunInput(event_id="cancel", kind="cancel")), 0.3
        )
        assert result["status"] in {"cancelled", "waiting_user"}
        with pytest.raises(asyncio.CancelledError):
            await task
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_large_artifact_can_be_read_in_bounded_pages(tmp_path):
    class Reader:
        model = "reader"
        ref = None
        seen = []

        async def generate(self, req):
            self.seen.append(req)
            if len(self.seen) == 1:
                return ModelReply(
                    tool_calls=[
                        {
                            "name": "read_artifact",
                            "arguments": {"ref": self.ref, "offset": 0, "limit": 100},
                        }
                    ]
                )
            return ModelReply()

    provider = Reader()
    s = ApplicationService(tmp_path, provider=provider)
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    provider.ref = s.harness.compiler.artifacts.put(
        r.scope, {"detail": "VISIBLE-CONTENT-" * 1000}
    )
    await s.message(r.run_id, r.scope, "read history", "1")
    assert len(provider.seen) == 2
    tool = next(m for m in provider.seen[-1].messages if m["role"] == "tool")
    assert "VISIBLE-CONTENT" in tool["content"]["text"]
    assert tool["content"]["next_offset"] == 100
    assert "artifact" not in tool["content"]


@pytest.mark.asyncio
async def test_cancel_during_summary_clears_request(tmp_path):
    from servora.runtime.budget import Budget

    entered = asyncio.Event()

    class Slow:
        model = "slow"

        async def generate(self, request):
            entered.set()
            await asyncio.Event().wait()

    s = ApplicationService(tmp_path, provider=Slow(), budget=Budget(context_limit=9000))
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    r.messages = [{"role": "assistant", "content": "old detail " * 560}]
    s.harness.save(r)
    s.harness.compiler.summarizer = s.harness.compiler.model_summary
    task = asyncio.create_task(s.message(r.run_id, r.scope, "hello", "1"))
    try:
        await asyncio.wait_for(entered.wait(), 1)
        result = await s.submit(
            r.run_id, r.scope, RunInput(event_id="cancel", kind="cancel")
        )
        assert result
        with pytest.raises(asyncio.CancelledError):
            await task
        assert s.store.load(r.run_id, r.scope).active_request is None
    finally:
        task.cancel()
        await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_duplicate_approval_receipt_precedes_current_proposal_validation(
    tmp_path,
):
    from servora.contracts import digest

    s = ApplicationService(tmp_path)
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    event = RunInput(
        event_id="old-approval", kind="approval", payload={"proposal": {"id": "old"}}
    )
    original = {
        "status": "completed",
        "response": "original receipt",
        "state_version": 1,
    }
    s.store.commit(
        r,
        r.version,
        receipt=(
            event.event_id,
            digest({"kind": event.kind, "payload": event.payload}),
            original,
        ),
    )
    step = await s.harness.advance(r.run_id, event, scope=r.scope)
    assert (
        step.status == "completed"
        and step.public_reply == "original receipt"
        and not step.tool_calls
    )
