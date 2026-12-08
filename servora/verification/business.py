"""Structured business claims, deterministic publication and at most one budgeted revision."""

from servora.contracts import DraftReply, VerificationResult, ModelRequest, canonical
from servora.runtime.budget import BudgetExceeded


def verify_draft(state, draft):
    violations = []
    facts = []
    for claim in draft.claims:
        try:
            operation = state.operations[claim["operation_id"]]
            if operation["status"] != "succeeded":
                raise ValueError("operation_not_verified")
            receipt = operation["receipt"]
            if receipt["business_object_ref"] != claim["object_ref"]:
                raise ValueError("wrong_object")
            # Historical operation claims must use the policy bound to that proposal.
            proposals = [
                *state.proposal_history,
                *([state.proposal] if state.proposal else []),
            ]
            proposal = next(
                (p for p in proposals if p["operation_id"] == claim["operation_id"]),
                None,
            )
            policy = proposal["policy_version"] if proposal else state.versions.policy
            if (
                claim["policy_version"] != policy
                or claim["policy_version"] != state.versions.policy
            ):
                raise ValueError("policy_version_mismatch")
            value = receipt
            if not claim["path"]:
                raise ValueError("empty_fact_path")
            for part in claim["path"]:
                value = value[part]
            if value != claim["value"]:
                raise ValueError("business_fact_mismatch")
            facts.append(claim)
        except (KeyError, ValueError, TypeError, IndexError) as e:
            violations.append(str(e))
    active = [g.goal_id for g in state.goals if g.status != "withdrawn"]
    missing = [g for g in active if g not in draft.covered_goal_ids]
    if missing:
        violations.append("uncovered_goals")
    return VerificationResult(
        passed=not violations,
        violations=violations,
        safe_facts=facts,
        uncovered_goal_ids=missing,
    )


def safe_status(state):
    labels = {
        "completed": "已按业务回执核验目标",
        "handed_off": "已交接，业务仍未解决",
        "withdrawn": "已撤回",
        "pending": "待办理",
        "needs_clarification": "待澄清",
        "awaiting_confirmation": "待确认",
    }
    return (
        "；".join(
            g.subject_ref + " " + g.action + "：" + labels.get(g.status, g.status)
            for g in state.goals
        )
        or "尚无经核实的业务结果。"
    )


async def publish_once(state, draft, gateway, before_revision=None):
    verdict = verify_draft(state, draft)
    if not verdict.passed and not state.active_request.get("draft_revision_used"):
        state.active_request["draft_revision_used"] = True
        if before_revision:
            before_revision()
        try:
            request = ModelRequest(
                model=gateway.provider.model,
                system="Revise once. Return DraftReply JSON with structured claims only. Tool receipts are facts, goal status is authoritative. Do not invent settlement, completion or citations.",
                messages=[
                    {
                        "role": "user",
                        "content": canonical(
                            {
                                "draft": draft.model_dump(),
                                "violations": verdict.violations,
                                "goals": [g.model_dump() for g in state.goals],
                                "verified_operations": state.operations,
                            }
                        ),
                    }
                ],
                tools=[],
                output_limit=gateway.budget.output_limit,
            )
            response = await gateway.generate(
                state.run_id,
                request,
                purpose="revision",
                turn_id=state.active_request["id"],
                budget=gateway.budget.for_state(state),
            )
            if response.finish_reason != "stop" or response.tool_calls:
                raise ValueError("revision_incomplete")
            draft = DraftReply.model_validate_json(response.text)
            verdict = verify_draft(state, draft)
        except Exception as error:
            state._uncommitted_events.append(
                ("revision_failed", {"category": type(error).__name__})
            )
    # Free prose is not evidence. Render only checked structured facts plus all goal statuses.
    text = safe_status(state)
    if verdict.passed and verdict.safe_facts:
        text += "。已核实事实：" + canonical(verdict.safe_facts)
    if not verdict.passed:
        text += "。草稿校验未通过，请补充资料或联系人工核实。"
    return text, verdict
