"""Shared proposal/verification helpers; state and events remain in StateStore."""

from copy import deepcopy
import time
from servora.contracts import GoalState, digest, uid, canonical
from servora.domains.retail.actions import SKILLS


def attach_goal(state, data, action):
    args = data["arguments"]
    subject = args.get("order_id", args.get("user_id", ""))
    goal = next(
        (
            g
            for g in state.goals
            if g.subject_ref == subject
            and g.action == action
            and g.status not in {"completed", "withdrawn", "handed_off"}
        ),
        None,
    )
    if goal is None:
        goal = GoalState(
            action=action,
            subject_ref=subject,
            request_text_ref=state.active_request["id"],
        )
        state.goals.append(goal)
    goal.constraints["arguments"] = deepcopy(args)
    goal.status = "awaiting_confirmation"
    goal.version += 1
    return goal


def archive_proposal(state):
    if not state.proposal:
        return
    if state.proposal["status"] in {"displayed", "invalidated"}:
        state.proposal["status"] = "invalidated"
        for goal in state.goals:
            if (
                goal.goal_id == state.proposal.get("goal_id")
                and goal.status == "awaiting_confirmation"
            ):
                goal.status = "pending"
                goal.version += 1
    state.proposal_history.append(deepcopy(state.proposal))


def prepare(harness, state, data):
    action = data["action"]
    archive_proposal(state)
    goal = attach_goal(state, data, action)
    p = {
        **data,
        "id": uid(),
        "version": goal.version,
        "goal_id": goal.goal_id,
        "scope": state.scope.model_dump(),
        "arguments_hash": digest(data["arguments"]),
        "operation_id": uid(),
        "display_event": uid(),
        "expires_at": time.time() + 900,
        "status": "displayed",
    }
    state.proposal = p
    harness.save(state, ("proposal_displayed", p))
    return harness.finish(
        state,
        "请确认操作 "
        + action
        + "："
        + canonical(data["arguments"])
        + "；变更前 "
        + canonical(data["before"])
        + "；变更后 "
        + canonical(data["after"])
        + "；金额影响 "
        + canonical(data["effects"])
        + "。退换货仅提交申请；商品修改/换货请确认已列齐所有商品。",
        "waiting_confirmation",
    )


def readback(harness, state):
    p = state.proposal
    if p.get("action") == "modify_user_address":
        return harness.queue(state, "get_user", {})
    return harness.queue(state, "get_order", {"order_id": p["arguments"]["order_id"]})


def verify(harness, state, call, data):
    receipt = state.result["receipt"]
    p = state.proposal
    valid = (
        receipt.get("operation_id") == p["operation_id"]
        and receipt.get("action") == p["action"]
        and receipt.get("status") == "committed"
        and data == receipt.get("result", {}).get("object")
        and data == p["after"]
        and data.get("version") == receipt.get("business_object_version")
        and data.get("id") == receipt.get("business_object_ref")
    )
    if not valid:
        p["status"] = "unknown"
        state.operations.setdefault(p["operation_id"], {})["status"] = "unknown"
        return harness.finish(
            state, "回执与对象读回不一致，结果待核实；不会重新提交。", "unknown"
        )
    state.result["order"] = (
        data  # compatibility projection; profile uses same verified object slot
    )
    p["status"] = "completed"
    op = state.operations.setdefault(p["operation_id"], {})
    op.update(status="succeeded", receipt=receipt)
    for g in state.goals:
        if g.goal_id == p["goal_id"]:
            g.status = "completed"
            g.version += 1
            g.evidence_refs = [receipt["operation_id"], call.call_id]
    harness.save(
        state,
        (
            "goal_verified",
            {"goal_id": p["goal_id"], "receipt": receipt, "object": data},
        ),
    )
    return harness.finish(state, result_text(state), completion_status(state))


def completion_status(state):
    return (
        "completed"
        if all(g.status in {"completed", "withdrawn"} for g in state.goals)
        else "waiting_user"
    )


def result_text(state):
    p = state.proposal
    r = state.result["receipt"]
    text = f"已核验 {p.get('action','cancel_order')}，对象 {r['business_object_ref']}；回执 {r['operation_id']}。"
    if r["result"].get("settlement") == "requested_not_settled":
        text += "申请已提交，尚未退款到账或完成换货。"
    active = [g for g in state.goals if g.status not in {"completed", "withdrawn"}]
    if active:
        text += (
            "其余诉求："
            + "；".join(g.subject_ref + " " + g.action + " " + g.status for g in active)
            + "。"
        )
    return text
