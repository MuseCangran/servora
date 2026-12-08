import json
import pytest
from servora.contracts import RunState, Scope, GoalState, DraftReply, ModelReply
from servora.verification.business import verify_draft, publish_once
from servora.runtime.budget import Budget, BudgetLedger, ModelGateway


def state():
    s = RunState(
        scope=Scope(
            tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c"
        )
    )
    s.goals = [
        GoalState(
            goal_id="g",
            subject_ref="A101",
            action="return_delivered_order_items",
            status="completed",
        )
    ]
    s.operations = {
        "op": {
            "status": "succeeded",
            "receipt": {
                "operation_id": "op",
                "business_object_ref": "A101",
                "result": {"settlement": "requested_not_settled", "amount": "10.00"},
            },
        }
    }
    s.active_request = {"id": "turn"}
    return s


def draft(**changes):
    claim = {
        "operation_id": "op",
        "object_ref": "A101",
        "policy_version": "retail-cancel-v1",
        "path": ["result", "amount"],
        "value": "10.00",
    }
    claim.update(changes)
    return DraftReply(text="untrusted text", claims=[claim], covered_goal_ids=["g"])


@pytest.mark.parametrize(
    "changes",
    [
        {"value": "99.00"},
        {"object_ref": "A102"},
        {"policy_version": "old"},
        {"path": ["result", "settlement"], "value": "refunded"},
    ],
)
def test_wrong_business_fact_rejected(changes):
    assert not verify_draft(state(), draft(**changes)).passed


def test_multi_goal_omission_and_handoff_not_success():
    s = state()
    s.goals.append(GoalState(goal_id="other", status="handed_off"))
    verdict = verify_draft(s, draft())
    assert not verdict.passed and verdict.uncovered_goal_ids == ["other"]


@pytest.mark.asyncio
async def test_revision_once_same_budget_and_safe_fallback(tmp_path):
    class Bad:
        model = "bad"

        async def generate(self, request):
            return ModelReply(text=draft(value="99.00").model_dump_json())

    ledger = BudgetLedger(tmp_path / "budget.db", max_calls=10, max_tokens=100000)
    gateway = ModelGateway(Bad(), ledger, Budget())
    s = state()
    text, result = await publish_once(s, draft(value="99.00"), gateway)
    assert (
        ledger.report(s.run_id)["calls"] == 1
        and "99.00" not in text
        and "untrusted text" not in text
    )
    assert not result.passed


@pytest.mark.asyncio
async def test_revision_provider_failure_returns_safe_fallback(tmp_path):
    class Fails:
        model = "timeout-script"

        async def generate(self, request):
            raise TimeoutError("network timeout")

    ledger = BudgetLedger(tmp_path / "budget.db", max_calls=10, max_tokens=100000)
    gateway = ModelGateway(Fails(), ledger, Budget())
    s = state()
    text, verdict = await publish_once(s, draft(value="99.00"), gateway)
    assert not verdict.passed and "99.00" not in text
    assert ledger.report(s.run_id)["calls"] == 1
