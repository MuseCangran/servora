"""Incremental understanding candidates. Never grants identity, approval or goal completion.

The deterministic recognizer is a Chinese/English demo fallback. Models may propose
source-anchored deltas through the same validator; uncertain references stay unresolved.
"""

import re
import json
from pydantic import Field
from servora.contracts import Contract, GoalState


class UnderstandingResult(Contract):
    goal_deltas: list[dict] = Field(default_factory=list)
    entity_refs: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    source_events: list[str] = Field(default_factory=list)


ORDER = re.compile(r"#[Ww]\d{7}|\b[AB]\d{3}\b")
ACTIONS = {
    "cancel_order": r"取消|cancel",
    "modify_pending_order_address": r"(?:改|修改|change).{0,6}(?:地址|address)",
    "modify_pending_order_payment": r"(?:改|修改|change).{0,6}(?:付款|支付|payment)",
    "modify_pending_order_items": r"修改商品|modify items",
    "return_delivered_order_items": r"退货|return",
    "exchange_delivered_order_items": r"换|exchange",
    "modify_user_address": r"默认地址|default address",
}
NEG = r"先别|不要|先不|撤回|不再|别|不要再|do not|withdraw"


def understand(state, message, source_event):
    result = UnderstandingResult(source_events=[source_event])
    known = list(dict.fromkeys(g.subject_ref for g in state.goals if g.subject_ref))
    for clause in re.split(r"[；;。]|，(?=[AB]\d{3})", message):
        if not clause.strip():
            continue
        refs = ORDER.findall(clause)
        if not refs:
            ordinal = re.search(r"第([一二两123])笔", clause)
            if ordinal:
                idx = {"一": 0, "1": 0, "二": 1, "两": 1, "2": 1, "3": 2}[ordinal[1]]
                refs = known[idx : idx + 1]
            elif re.search(r"它|这笔|该订单|that order", clause):
                refs = known if len(known) == 1 else []
                if not refs:
                    result.uncertainties.append("ambiguous_order_reference")
        if "默认地址" in clause or "default address" in clause:
            refs = [state.scope.customer_id] if state.scope.customer_id else []
        actions = [
            a for a, pattern in ACTIONS.items() if re.search(pattern, clause, re.I)
        ]
        if "modify_user_address" in actions:
            actions = ["modify_user_address"]
        if "modify_pending_order_items" in actions:
            actions = [a for a in actions if a != "exchange_delivered_order_items"]
        if not refs and not re.search(r"它|这笔|该订单|that order", clause):
            matching = list(
                dict.fromkeys(
                    g.subject_ref
                    for g in state.goals
                    if g.action in actions
                    and g.status not in {"completed", "withdrawn", "handed_off"}
                )
            )
            if len(matching) == 1:
                refs = matching
        if len(refs) != 1:
            if actions:
                result.uncertainties.append("one_subject_per_clause_required")
            continue
        subject = refs[0]
        if subject not in known:
            known.append(subject)
        result.entity_refs.append(subject)
        for action in actions:
            pattern = ACTIONS[action]
            match = re.search(pattern, clause, re.I)
            # Negation local to this intent, not another action after a comma.
            prefix = re.split(r"[，,]", clause[: match.start()])[-1][-8:]
            withdraw = bool(re.search(NEG, prefix, re.I)) and not (
                action == "cancel_order" and "不再需要" in clause[match.end() :]
            )
            args = {
                "user_id" if action == "modify_user_address" else "order_id": subject
            }
            items = re.findall(r"\b(?:shirt-[a-z]+|\d{10})\b", clause)
            payment = re.search(
                r"\b(?:credit_card|gift_card|paypal)(?:_\d+)?\b", clause
            )
            if payment:
                args["payment_method_id"] = payment[0]
            if action == "cancel_order":
                if "不再需要" in clause or "no longer needed" in clause:
                    args["reason"] = "no longer needed"
                elif "误下单" in clause or "ordered by mistake" in clause:
                    args["reason"] = "ordered by mistake"
            if (
                action
                in {
                    "return_delivered_order_items",
                    "exchange_delivered_order_items",
                    "modify_pending_order_items",
                }
                and items
            ):
                args["item_ids"] = [items[0]]
                if len(items) > 1 and action != "return_delivered_order_items":
                    args["new_item_ids"] = [items[1]]
            if "{" in clause:
                try:
                    extra = json.loads(clause[clause.index("{") :])
                    args.update(
                        {
                            k: v
                            for k, v in extra.items()
                            if k not in {"order_id", "user_id"}
                        }
                    )
                except (ValueError, TypeError):
                    result.uncertainties.append("invalid_parameter_json")
            constraints = {
                "arguments": args,
                "available_only": bool(re.search(r"有货|available|in stock", clause)),
            }
            residual = re.sub(
                r"(?:如果)?有货(?:才|就)|if (?:available|in stock)",
                "",
                clause,
                flags=re.I,
            )
            if re.search(
                r"如果|只要|除非|只有|if |才|不加价|不收费|免费|不超过|最多|没货|无货|否则|或者|或是|或换|no extra|only|otherwise|else|unless",
                residual,
                re.I,
            ):
                constraints["unresolved_condition"] = clause
            result.goal_deltas.append(
                {
                    "kind": "withdraw" if withdraw else "upsert",
                    "action": action,
                    "subject_ref": subject,
                    "quote": clause,
                    "constraints": constraints,
                }
            )
    return result


def apply_goal_deltas(state, result, message, source_event):
    if result.source_events != [source_event]:
        raise ValueError("goal_source_mismatch")
    resolved = understand(state, message, source_event)
    for delta in result.goal_deltas:
        if (
            delta.get("kind") not in {"upsert", "withdraw"}
            or delta.get("action") not in ACTIONS
        ):
            raise ValueError("invalid_goal_candidate")
        quote = delta.get("quote", "")
        if not quote or quote not in message:
            raise ValueError("goal_quote_not_in_source")
        subject = delta.get("subject_ref")
        if (
            subject not in ORDER.findall(message)
            and subject not in resolved.entity_refs
        ):
            raise ValueError("unresolved_goal_subject")
        supported = next(
            (
                d
                for d in resolved.goal_deltas
                if d["action"] == delta["action"]
                and d["subject_ref"] == subject
                and d["kind"] == delta["kind"]
            ),
            None,
        )
        if supported is None:
            raise ValueError("goal_change_not_supported_by_source")
        # A model cannot reverse a withdrawal recognized in the original message.
        if (
            any(
                d["kind"] == "withdraw"
                and d["action"] == delta["action"]
                and d["subject_ref"] == subject
                for d in resolved.goal_deltas
            )
            and delta["kind"] != "withdraw"
        ):
            raise ValueError("withdrawal_cannot_be_overridden")
        goal = next(
            (
                g
                for g in state.goals
                if g.subject_ref == subject
                and g.action == delta["action"]
                and g.status not in {"completed", "withdrawn", "handed_off"}
            ),
            None,
        )
        if delta["kind"] == "withdraw":
            if goal:
                if (
                    state.proposal
                    and state.proposal.get("goal_id") == goal.goal_id
                    and state.proposal["status"]
                    in {"dispatching", "unknown", "verifying"}
                ):
                    raise ValueError("reconcile_before_withdraw")
                goal.status = "withdrawn"
                goal.version += 1
        else:
            if goal is None:
                goal = GoalState(
                    subject_ref=subject,
                    action=delta["action"],
                    request_text_ref=source_event,
                )
                state.goals.append(goal)
            goal.constraints = {
                **delta.get("constraints", {}),
                **{
                    k: v
                    for k, v in supported["constraints"].items()
                    if k != "arguments"
                },
            }
            goal.status = (
                "needs_clarification"
                if goal.constraints.get("unresolved_condition")
                else "pending"
            )
            goal.request_text_ref = source_event
            goal.version += 1
        if (
            goal
            and state.proposal
            and state.proposal.get("goal_id") == goal.goal_id
            and state.proposal["status"] == "displayed"
        ):
            state.proposal["status"] = "invalidated"
    return state
