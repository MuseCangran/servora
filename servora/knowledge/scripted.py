"""Deterministic offline demo strategy; no learned model quality claims."""

import re
from servora.contracts import ModelReply
from servora.knowledge.retrieval import tokens

STOP = set(
    "what which how is the a an of for to does do i in after can be much many where explain specify use state report current now".split()
)


def knowledge_reply(request, locale="en", product_refs=None):
    latest = max(i for i, m in enumerate(request.messages) if m["role"] == "user")
    query = request.messages[latest]["content"]
    history = request.messages[latest + 1 :]
    results = [m for m in history if m["role"] == "tool"]

    def call(name, args):
        return ModelReply(tool_calls=[{"name": name, "arguments": args}])

    if (
        re.search(r"\b(price|stock|selling price|available units)\b", query, re.I)
        and "shirt" in query
    ):
        return (
            call("get_product", {"product_id": "shirt"})
            if not any(m.get("name") == "get_product" for m in results)
            else ModelReply()
        )
    searches = [m for m in results if m.get("name") == "search_knowledge"]
    if not searches:
        return call(
            "search_knowledge",
            {"query": query, "locale": locale, "product_refs": product_refs or []},
        )
    content = searches[-1]["content"]
    items = content.get("evidence_preview", content)["items"]
    wanted = set(tokens(query)) - STOP
    selected = []
    for item in items:
        words = set(tokens(item["text"])) - STOP
        identifiers = {t for t in wanted if "-" in t}
        if identifiers and not identifiers <= words:
            continue
        if len(wanted & words) / max(1, len(wanted)) >= 0.3:
            selected.append(item)
    selected = selected[:2]
    if not selected:
        if len(searches) < 2:
            return call(
                "search_knowledge",
                {
                    "query": query + " manual policy",
                    "locale": locale,
                    "product_refs": product_refs or [],
                },
            )
        return call("answer_knowledge", {"disposition": "insufficient", "claims": []})
    read_ids = {
        m["tool_calls"][0]["arguments"]["ref"]["evidence_id"]
        for m in history
        if m.get("tool_calls") and m["tool_calls"][0]["name"] == "read_evidence"
    }
    for item in selected:
        if item["ref"]["evidence_id"] not in read_ids:
            return call("read_evidence", {"ref": item["ref"]})
    read_text = {
        m["tool_call_id"]: m["content"]["text"]
        for m in results
        if m.get("name") == "read_evidence" and "text" in m["content"]
    }
    texts = {
        m["tool_calls"][0]["arguments"]["ref"]["evidence_id"]: read_text[
            m["tool_calls"][0]["id"]
        ]
        for m in history
        if m.get("tool_calls")
        and m["tool_calls"][0]["name"] == "read_evidence"
        and m["tool_calls"][0]["id"] in read_text
    }
    return call(
        "answer_knowledge",
        {
            "disposition": "answer",
            "claims": [
                {"ref": i["ref"], "quote": texts[i["ref"]["evidence_id"]]}
                for i in selected
            ],
        },
    )
