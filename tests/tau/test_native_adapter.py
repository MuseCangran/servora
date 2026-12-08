"""Run only with the pinned tau venv; no model/network/GPU."""

import importlib.util
import json
from copy import deepcopy
from pathlib import Path
import pytest

pytest.importorskip(
    "tau2", reason="use scripts/tau_smoke.sh with pinned tau environment"
)
from tau2.domains.retail.environment import get_environment
from tau2.data_model.message import UserMessage, ToolMessage, AssistantMessage
from tau2.agent.base_agent import HalfDuplexAgent


def adapter(tmp_path, env, **kw):
    assert importlib.util.find_spec("evaluation.tau_adapter"), "missing native adapter"
    from evaluation.tau_adapter import ServoraTauAgent

    return ServoraTauAgent(
        tools=env.get_tools(), domain_policy=env.get_policy(), root=tmp_path, **kw
    )


def fixture(env):
    order = next(
        o
        for o in env.tools.db.orders.values()
        if o.status == "pending" and len(o.payment_history) == 1
    )
    user = env.tools.db.users[order.user_id]
    return order, user


def drive(agent, state, env, text):
    msg, state = agent.generate_next_message(
        UserMessage(role="user", content=text), state
    )
    calls = []
    for _ in range(15):
        if not msg.tool_calls:
            return msg, state, calls
        assert not msg.content and len(msg.tool_calls) == 1
        call = msg.tool_calls[0]
        calls.append(call.name)
        try:
            raw = env.make_tool_call(call.name, **call.arguments)
            if hasattr(raw, "model_dump"):
                raw = raw.model_dump(mode="json")
            tool = ToolMessage(role="tool", id=call.id, content=json.dumps(raw))
        except Exception as e:
            tool = ToolMessage(role="tool", id=call.id, content=str(e), error=True)
        msg, state = agent.generate_next_message(tool, state)
    raise AssertionError("unbounded tool loop")


def test_official_protocol_same_core_no_mirror_and_cancel_reference_parity(tmp_path):
    env = get_environment()
    order, user = fixture(env)
    initial = deepcopy(env.tools.db)
    a = adapter(tmp_path, env)
    assert isinstance(a, HalfDuplexAgent)
    state = a.get_init_state()
    _, state, calls = drive(a, state, env, user.email)
    assert calls == ["find_user_id_by_email"]
    msg, state, calls = drive(
        a, state, env, f"cancel {order.order_id} no longer needed"
    )
    assert "cancel_pending_order" not in calls and "prepare_cancel" not in calls
    assert order.status == "pending" and state.run_id
    msg, state, calls = drive(a, state, env, "yes")
    assert calls == ["get_order_details", "cancel_pending_order", "get_order_details"]
    assert a.store.load(state.run_id, state.scope).status == "completed"
    reference = get_environment(db=initial)
    reference.make_tool_call(
        "cancel_pending_order", order_id=order.order_id, reason="no longer needed"
    )
    assert env.tools.db.model_dump() == reference.tools.db.model_dump()
    assert not list(Path(tmp_path).glob("**/retail.sqlite3"))
    assert not any(c in calls for c in ("load_skill", "read_artifact"))
    a.stop(state=state)


def test_task_hidden_canary_never_inspected_or_in_request(tmp_path):
    from tau2.data_model.tasks import Task

    env = get_environment()
    # A real Task with hidden payloads, not merely a benign dictionary.
    task = Task.model_construct(
        id="HIDDEN_ID_CANARY",
        user_scenario={"instructions": "HIDDEN_GOAL_CANARY"},
        evaluation_criteria={
            "actions": ["GOLD_CANARY"],
            "nl_assertions": ["JUDGE_CANARY"],
        },
    )
    a = adapter(tmp_path, env, task=task)
    state = a.get_init_state()
    _, state, _ = drive(a, state, env, "hello")
    raw = json.dumps(a.store.events(state.run_id, state.scope))
    assert all(
        x not in raw
        for x in (
            "HIDDEN_ID_CANARY",
            "HIDDEN_GOAL_CANARY",
            "GOLD_CANARY",
            "JUDGE_CANARY",
        )
    )
    requests = [
        e["payload"]["request"]
        for e in a.store.events(state.run_id, state.scope)
        if e["kind"] == "model_request"
    ]
    assert requests and env.get_policy() in requests[0]["system"]
    a.stop(state=state)


def test_foreign_order_observation_is_rejected_before_model(tmp_path):
    env = get_environment()
    order, user = fixture(env)
    other = next(o for o in env.tools.db.orders.values() if o.user_id != user.user_id)
    a = adapter(tmp_path, env)
    state = a.get_init_state()
    _, state, _ = drive(a, state, env, user.email)
    _, state, _ = drive(a, state, env, other.order_id)
    assert a.store.load(state.run_id, state.scope).status == "rejected"
    a.stop(state=state)


def test_changed_order_after_confirmation_blocks_write(tmp_path):
    env = get_environment()
    order, user = fixture(env)
    a = adapter(tmp_path, env)
    state = a.get_init_state()
    _, state, _ = drive(a, state, env, user.email)
    _, state, _ = drive(a, state, env, f"cancel {order.order_id} no longer needed")
    order.status = "processed"
    _, state, calls = drive(a, state, env, "yes")
    assert calls == ["get_order_details"]
    assert a.store.load(state.run_id, state.scope).status == "rejected"
    a.stop(state=state)


def test_write_error_after_official_commit_is_unknown(tmp_path):
    env = get_environment()
    order, user = fixture(env)
    a = adapter(tmp_path, env)
    state = a.get_init_state()
    _, state, _ = drive(a, state, env, user.email)
    _, state, _ = drive(a, state, env, f"cancel {order.order_id} no longer needed")
    msg, state = a.generate_next_message(UserMessage(role="user", content="yes"), state)
    call = msg.tool_calls[0]
    raw = env.make_tool_call(call.name, **call.arguments).model_dump(mode="json")
    msg, state = a.generate_next_message(
        ToolMessage(role="tool", id=call.id, content=json.dumps(raw)), state
    )
    call = msg.tool_calls[0]
    assert call.name == "cancel_pending_order"
    env.make_tool_call(call.name, **call.arguments)
    msg, state = a.generate_next_message(
        ToolMessage(
            role="tool",
            id=call.id,
            error=True,
            content="post-write synchronization failed",
        ),
        state,
    )
    assert order.status == "cancelled"
    assert a.store.load(state.run_id, state.scope).status == "unknown"
    assert "未办理" not in msg.content and not msg.tool_calls
    a.stop(state=state)


def test_expired_confirmation_does_not_strand_next_turn(tmp_path):
    env = get_environment()
    order, user = fixture(env)
    a = adapter(tmp_path, env)
    state = a.get_init_state()
    _, state, _ = drive(a, state, env, user.email)
    _, state, _ = drive(a, state, env, f"cancel {order.order_id} no longer needed")
    current = a.store.load(state.run_id, state.scope)
    current.proposal["expires_at"] = 0
    a.harness.save(current)
    msg, state, calls = drive(a, state, env, "yes")
    assert not calls
    assert a.store.load(state.run_id, state.scope).active_request is None
    msg, state, calls = drive(a, state, env, order.order_id)
    assert calls == ["get_order_details"]
    a.stop(state=state)


def test_cancel_preserves_official_historical_payment_semantics(tmp_path):
    from tau2.domains.retail.data_model import OrderPayment

    env = get_environment()
    order, user = fixture(env)
    p = order.payment_history[0]
    order.payment_history.append(
        OrderPayment(
            transaction_type="refund",
            amount=1.25,
            payment_method_id=p.payment_method_id,
        )
    )
    before = deepcopy(env.tools.db)
    a = adapter(tmp_path, env)
    state = a.get_init_state()
    _, state, _ = drive(a, state, env, user.email)
    _, state, _ = drive(a, state, env, f"cancel {order.order_id} no longer needed")
    proposal = a.store.load(state.run_id, state.scope).proposal
    from decimal import Decimal

    assert Decimal(proposal["amount"]) == Decimal(str(p.amount)) + Decimal("1.25")
    _, state, _ = drive(a, state, env, "yes")
    assert a.store.load(state.run_id, state.scope).status == "completed"
    ref = get_environment(db=before)
    ref.make_tool_call(
        "cancel_pending_order", order_id=order.order_id, reason="no longer needed"
    )
    assert env.tools.db.model_dump() == ref.tools.db.model_dump()
    a.stop(state=state)


def test_query_cancelled_order_does_not_require_our_write_receipt(tmp_path):
    env = get_environment()
    order, user = fixture(env)
    # An external historical state is readable; it must not become a new write receipt.
    order.status = "cancelled"
    a = adapter(tmp_path, env)
    state = a.get_init_state()
    _, state, _ = drive(a, state, env, user.email)
    msg, state, _ = drive(a, state, env, order.order_id)
    assert "cancelled" in msg.content
    assert a.store.load(state.run_id, state.scope).status == "waiting_user"
    a.stop(state=state)
