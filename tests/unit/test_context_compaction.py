import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, GoalState, canonical
from servora.runtime.budget import Budget, BudgetExceeded


def setup(tmp_path, limit=9000):
    service = ApplicationService(tmp_path, budget=Budget(context_limit=limit))
    run = service.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    assert hasattr(service.harness, "compiler"), "missing event compiler"
    return service, run


@pytest.mark.asyncio
async def test_full_request_fits_budget_preserves_goals_withdrawals_and_pairs(tmp_path):
    s, r = setup(tmp_path)
    r.goals = [GoalState(subject_ref="A100", status="pending")]
    r.messages = [
        {"role": "user", "content": "取消 A100"},
        {"role": "user", "content": "先别取消，撤回 A100"},
    ]
    for n in range(30):
        r.messages += [
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": str(n),
                        "name": "get_order",
                        "arguments": {"order_id": "A100"},
                    }
                ],
            },
            {
                "role": "tool",
                "name": "get_order",
                "tool_call_id": str(n),
                "content": {"detail": "x" * 5000},
            },
        ]
    r.messages.append({"role": "user", "content": "现在只查询 A100"})
    s.harness.save(r)
    req = await s.harness.compiler.build(r, "primary")
    assert s.harness.budget.check_request(req) <= 9000
    assert "撤回 A100" in canonical(
        req.model_dump()
    ) and "现在只查询 A100" in canonical(req.model_dump())
    assert "A100" in req.system and "event:" in canonical(req.model_dump())
    calls = {c["id"] for m in req.messages for c in m.get("tool_calls", [])}
    results = {m["tool_call_id"] for m in req.messages if m["role"] == "tool"}
    assert calls == results
    assert len(s.store.events(r.run_id, r.scope)) >= 63


@pytest.mark.asyncio
async def test_write_result_is_read_not_reexecuted_and_artifact_scope_enforced(
    tmp_path,
):
    s, r = setup(tmp_path)
    r.messages = [
        {
            "role": "assistant",
            "content": "",
            "tool_calls": [{"id": "write", "name": "cancel_order", "arguments": {}}],
        },
        {
            "role": "tool",
            "name": "cancel_order",
            "tool_call_id": "write",
            "content": {"receipt": "x" * 6000},
        },
    ]
    s.harness.save(r)
    req = await s.harness.compiler.build(r, "primary")
    result = next(m for m in req.messages if m["role"] == "tool")["content"]
    ref = result["artifact"]
    assert s.harness.compiler.artifacts.read(r.scope, ref)["receipt"] == "x" * 6000
    with pytest.raises(ValueError):
        s.harness.compiler.artifacts.read(
            r.scope.model_copy(update={"actor_id": "other"}), ref
        )
    forged = dict(
        ref, scope=r.scope.model_copy(update={"actor_id": "other"}).model_dump()
    )
    with pytest.raises(ValueError):
        s.harness.compiler.artifacts.read(r.scope, forged)
    assert s.store.load(r.run_id, r.scope).pending is None


@pytest.mark.asyncio
async def test_summary_failure_is_bounded_and_rules_reload_pinned(tmp_path):
    s, r = setup(tmp_path, 8000)
    s.skills.activate(r, "retail-cancel", "1", "source")
    original = r.loaded_skills["retail-cancel"]["body"]
    r.loaded_skills["retail-cancel"].pop(
        "body"
    )  # context eviction; activation survives
    r.messages = [
        {"role": "assistant", "content": "old detail " * 5000},
        {"role": "user", "content": "仅查询"},
    ]
    s.harness.save(r)
    count = 0

    async def fail(*args):
        nonlocal count
        count += 1
        raise RuntimeError("summary failed")

    s.harness.compiler.summarizer = fail
    req = await s.harness.compiler.build(r, "primary")
    assert count == 1 and original in req.system
    assert s.harness.budget.check_request(req) <= 8000
    # Essential current request cannot be silently truncated.
    r.messages.append({"role": "user", "content": "关键需求" * 10000})
    s.harness.save(r)
    with pytest.raises(BudgetExceeded):
        await s.harness.compiler.build(r, "primary")


@pytest.mark.asyncio
async def test_event_truth_not_mutable_message_cache_and_orphan_rejected(tmp_path):
    s, r = setup(tmp_path)
    r.messages = [{"role": "user", "content": "真实输入"}]
    s.harness.save(r)
    r.messages = [{"role": "user", "content": "伪造缓存"}]
    req = await s.harness.compiler.build(r, "primary")
    assert "真实输入" in canonical(req.messages) and "伪造缓存" not in canonical(
        req.messages
    )
    r.messages = [
        {"role": "user", "content": "真实输入"},
        {"role": "tool", "tool_call_id": "orphan", "name": "x", "content": {}},
    ]
    s.harness.save(r)
    with pytest.raises(ValueError, match="tool_protocol"):
        await s.harness.compiler.build(r, "primary")
