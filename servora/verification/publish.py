"""Deterministic extractive knowledge publication, alongside existing business verifier.

A citation's existence is insufficient: each public claim must be an exact passage
read in THIS turn from a currently authorized published version. No paraphrase/Judge
is treated as a proof. Future semantic drafting must use the shared budget gateway.
"""

import re
from servora.contracts import DraftReply, VerificationResult

INSUFFICIENT = "当前有效依据不足，无法确认；请补充商品型号、资料或具体政策问题。"
LIVE_KEYS = {
    "price",
    "stock",
    "inventory",
    "order_status",
    "payment",
    "identity",
    "address",
}
# Fail closed for live commerce/authority claims even when importer omits annotations.
# This extractive release deliberately rejects whole passages mentioning these facts;
# richer policy phrasing requires structured claim typing in a future revision.
LIVE_CLAIMS = re.compile(
    r"\b(price|stock|inventory|payment authorized|identity verified|order status|refund completed)\b|价格|现价|库存|订单状态|付款授权|身份已核验|退款到账",
    re.I,
)


def verify_draft(state, draft: DraftReply, knowledge):
    facts = []
    violations = []
    reads = state.active_request.get("read_evidence", {})
    for claim in draft.claims:
        try:
            ref = claim["ref"]
            quote = claim["quote"]
            if ref["evidence_id"] not in reads or reads[ref["evidence_id"]] != ref:
                raise ValueError("evidence_not_read_this_turn")
            content = knowledge.read_evidence(state.scope, ref)
            if not quote.strip() or quote not in content["text"]:
                raise ValueError("unsupported_quote")
            if content["fact_key"] in LIVE_KEYS or LIVE_CLAIMS.search(quote):
                raise ValueError("requires_structured_business_tool")
            facts.append({"ref": ref, "quote": quote, **content})
        except (ValueError, KeyError, TypeError) as error:
            violations.append(str(error))
    return VerificationResult(
        passed=bool(facts) and not violations, violations=violations, safe_facts=facts
    )


def publish_knowledge(state, args, knowledge):
    disposition = args["disposition"]
    if disposition in {"insufficient", "clarify"}:
        return INSUFFICIENT, [], {"passed": True, "disposition": disposition}
    verdict = verify_draft(state, DraftReply(text="", claims=args["claims"]), knowledge)
    if not verdict.passed:
        return INSUFFICIENT, [], verdict.model_dump()
    grouped = {}
    for f in verdict.safe_facts:
        if f["fact_key"]:
            key = (f["topic"], f["fact_key"], tuple(sorted(f["product_refs"])))
            grouped.setdefault(key, set()).add(f["fact_value"])
    conflict = any(len(values) > 1 for values in grouped.values())
    # Compare against all currently read evidence, not just cherry-picked claim passages.
    checked = {
        **state.active_request.get("retrieved_evidence", {}),
        **state.active_request.get("read_evidence", {}),
    }
    claimed = {f["ref"]["evidence_id"] for f in verdict.safe_facts}
    for ref in checked.values():
        try:
            content = knowledge.read_evidence(state.scope, ref)
        except ValueError:
            if ref["evidence_id"] in claimed:
                return (
                    INSUFFICIENT,
                    [],
                    {
                        "passed": False,
                        "violations": ["evidence_invalidated_during_publication"],
                    },
                )
            continue
        key = (
            content["topic"],
            content["fact_key"],
            tuple(sorted(content["product_refs"])),
        )
        if content["fact_key"] and key in grouped:
            grouped[key].add(content["fact_value"])
    conflict = conflict or any(len(values) > 1 for values in grouped.values())
    prefix = (
        "现有资料存在冲突，暂不能确定适用规则；请确认商品或政策范围。\n"
        if conflict or disposition == "conflict"
        else "根据当前有效资料：\n"
    )
    text = prefix + "\n".join(
        f"“{f['quote']}” [{i + 1}: {f['ref']['source_id']} v{f['ref']['version']} {f['ref']['location']}]"
        for i, f in enumerate(verdict.safe_facts)
    )
    return (
        text,
        [f["ref"] for f in verdict.safe_facts],
        {**verdict.model_dump(), "conflict": conflict},
    )
