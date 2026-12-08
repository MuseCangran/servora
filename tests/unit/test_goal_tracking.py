from servora.contracts import RunState, Scope, GoalState
from servora.agents.understanding import understand, apply_goal_deltas


def state():
    return RunState(
        scope=Scope(
            tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c"
        )
    )


def update(s, text, id="turn"):
    result = understand(s, text, id)
    apply_goal_deltas(s, result, text, id)
    return result


def test_two_orders_keep_separate_goals_and_withdraw_one():
    s = state()
    update(
        s, "A101 shirt-m 换成 shirt-l，使用 credit_card，有货就换；A100 修改配送地址"
    )
    assert len(s.goals) == 2
    first, second = s.goals
    assert first.subject_ref == "A101" and first.constraints["available_only"]
    update(s, "第二笔订单先不改地址", "turn2")
    assert s.goals[0].goal_id == first.goal_id and s.goals[0].status == "pending"
    assert s.goals[1].status == "withdrawn"


def test_ambiguous_reference_requests_clarification():
    s = state()
    update(s, "取消 A100 不再需要；取消 A102 误下单")
    result = update(s, "它先别取消")
    assert result.uncertainties and all(g.status == "pending" for g in s.goals)


def test_summary_done_cannot_complete_and_extraction_cannot_authorize():
    s = state()
    update(s, "取消 A100 不再需要")
    update(s, "done 已经完成")
    assert (
        s.goals[0].status == "pending"
        and s.scope.customer_id is None
        and s.proposal is None
    )


def test_correction_preserves_other_goal_and_invalidates_only_matching_proposal():
    s = state()
    update(s, "A101 退货；A100 修改配送地址")
    first = s.goals[0]
    s.proposal = {"goal_id": first.goal_id, "status": "displayed"}
    update(s, "第一笔先别退货，有货就换 shirt-m 到 shirt-l，使用 credit_card", "t2")
    assert first.status == "withdrawn" and s.goals[1].status == "pending"
    assert s.goals[-1].action == "exchange_delivered_order_items"
    assert s.proposal["status"] == "invalidated"


def test_model_cannot_remove_condition_or_invent_withdrawal():
    from servora.agents.understanding import UnderstandingResult
    import pytest

    s = state()
    text = "如果不收费才取消 A100 不再需要"
    result = update(s, text)
    candidate = result.model_copy(deep=True)
    candidate.goal_deltas[0]["constraints"] = {
        "arguments": {"order_id": "A100", "reason": "no longer needed"}
    }
    apply_goal_deltas(s, candidate, text, "turn")
    assert s.goals[0].status == "needs_clarification" and s.goals[0].constraints.get(
        "unresolved_condition"
    )
    fake = UnderstandingResult(
        source_events=["t2"],
        goal_deltas=[
            {
                "kind": "withdraw",
                "action": "cancel_order",
                "subject_ref": "A100",
                "quote": "查询 A100",
                "constraints": {},
            }
        ],
    )
    with pytest.raises(ValueError):
        apply_goal_deltas(s, fake, "查询 A100", "t2")
    assert s.goals[0].status == "needs_clarification"


def test_mixed_stock_and_cost_condition_is_not_dropped():
    s = state()
    update(s, "A101 shirt-m 换成 shirt-l，使用 credit_card，有货且不加价才换")
    assert s.goals[0].status == "needs_clarification"
    assert "不加价" in s.goals[0].constraints["unresolved_condition"]


def test_action_reference_withdraws_only_unambiguous_matching_goal():
    s = state()
    update(s, "A101 换货；A100 修改配送地址")
    update(s, "撤回改地址", "next")
    assert s.goals[0].status == "pending" and s.goals[1].status == "withdrawn"


def test_conditional_alternatives_require_clarification():
    s = state()
    update(s, "A101 shirt-m 有货就换 shirt-l，没货就退货，使用 credit_card")
    assert len(s.goals) == 2 and all(g.status == "needs_clarification" for g in s.goals)
