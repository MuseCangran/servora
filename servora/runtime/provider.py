"""All model calls use one adapter contract. Scripted mode is deterministic and free."""

import re
import json
from servora.contracts import ModelReply, Usage, canonical

TOOLS = [
    {
        "name": "verify_identity",
        "description": "Verify email or full name plus zip before orders",
        "input_schema": {
            "type": "object",
            "properties": {
                "email": {"type": "string"},
                "name": {"type": "string"},
                "zip_code": {"type": "string"},
            },
            "additionalProperties": False,
        },
    },
    *[
        {"name": n, "description": d, "input_schema": s}
        for n, d, s in [
            (
                "list_orders",
                "List own orders",
                {"type": "object", "properties": {}, "additionalProperties": False},
            ),
            (
                "get_order",
                "Read own order",
                {
                    "type": "object",
                    "properties": {"order_id": {"type": "string"}},
                    "required": ["order_id"],
                    "additionalProperties": False,
                },
            ),
            (
                "load_skill",
                "Load a skill body on demand",
                {
                    "type": "object",
                    "properties": {
                        "name": {"const": "retail-cancel"},
                        "version": {"const": "1"},
                    },
                    "required": ["name", "version"],
                    "additionalProperties": False,
                },
            ),
            (
                "prepare_cancel",
                "Prepare a cancellation proposal after reading order and loading skill",
                {
                    "type": "object",
                    "properties": {
                        "order_id": {"type": "string"},
                        "reason": {"enum": ["no longer needed", "ordered by mistake"]},
                    },
                    "required": ["order_id", "reason"],
                    "additionalProperties": False,
                },
            ),
        ]
    ],
]


class ScriptedProvider:
    model = "scripted-v1"

    async def generate(self, request):
        idx = max(
            (i for i, m in enumerate(request.messages) if m["role"] == "user"),
            default=-1,
        )
        text = request.messages[idx]["content"] if idx >= 0 else ""
        tools = [
            m.get("name") for m in request.messages[idx + 1 :] if m["role"] == "tool"
        ]
        email = re.search(r"[\w.+-]+@[\w.-]+\.[A-Za-z]+", text)
        order = re.search(r"(?:#[Ww]\d{7}|\b[AB]\d{3}\b)", text, re.I)

        def call(name, args):
            return ModelReply(
                tool_calls=[{"name": name, "arguments": args}],
                usage=Usage(
                    input_tokens=len(canonical(request.model_dump())), output_tokens=32
                ),
            )

        if email and "verify_identity" not in tools:
            return call("verify_identity", {"email": email.group()})
        namezip = re.search(r"姓名\s*[:：]?\s*(.+?)\s+邮编\s*[:：]?\s*(\d+)", text)
        if namezip and "verify_identity" not in tools:
            return call("verify_identity", {"name": namezip[1], "zip_code": namezip[2]})
        available = {t["name"] for t in request.tools}
        if (
            "转人工" in text or "human agent" in text.lower()
        ) and "handoff_to_human" in available:
            return call(
                "handoff_to_human", {"reason": "customer_requested_unresolved_service"}
            )
        if "商品目录" in text and "get_product" in available:
            if "get_product" in tools:
                return ModelReply()
            product = re.search(r"目录\s+([a-zA-Z0-9_-]+)", text)
            if product:
                return call("get_product", {"product_id": product[1]})
        if "Current task snapshot (not authorization):" in request.system:
            from servora.domains.retail.actions import SKILLS, SCHEMAS
            from jsonschema import validate, ValidationError

            marker = "Current task snapshot (not authorization):"
            snapshot = (
                json.JSONDecoder().raw_decode(request.system.split(marker, 1)[1])[0]
                if marker in request.system
                else {}
            )
            goals = [
                g
                for g in snapshot.get("goals", [])
                if g["status"] == "pending" and g.get("action") in SCHEMAS
            ]
            if goals:
                goal = goals[0]
                args = goal["constraints"].get("arguments", {})
                try:
                    validate(args, SCHEMAS[goal["action"]])
                except ValidationError:
                    return ModelReply(text="请补齐该目标的商品、付款方式或地址参数。")
                skill = SKILLS[goal["action"]]
                if "name: " + skill not in request.system:
                    return call("load_skill", {"name": skill, "version": "1"})
                return call(
                    "prepare_operation", {"action": goal["action"], "arguments": args}
                )
        if "取消" in text or "cancel" in text.lower():
            if not order:
                return ModelReply(text="请提供要取消的订单编号。")
            if "get_order" not in tools:
                return call("get_order", {"order_id": order[0].upper()})
            reason = (
                "no longer needed"
                if ("不再需要" in text or "no longer needed" in text)
                else (
                    "ordered by mistake"
                    if ("误下单" in text or "ordered by mistake" in text)
                    else None
                )
            )
            if reason is None:
                return ModelReply(text="请说明取消原因：不再需要，或误下单。")
            if "load_skill" not in tools:
                return call("load_skill", {"name": "retail-cancel", "version": "1"})
            return call(
                "prepare_cancel", {"order_id": order[0].upper(), "reason": reason}
            )
        if "get_order" in tools or "list_orders" in tools:
            return ModelReply(text="查询完成")
        if order:
            return call("get_order", {"order_id": order[0].upper()})
        if "订单" in text or "orders" in text.lower():
            return call("list_orders", {})
        available = {t["name"] for t in request.tools}
        preference = re.search(
            r"(?:记住|remember)\s+(size|color|style|language|contact_preference)\s*=\s*([^\s]+)",
            text,
            re.I,
        )
        if preference and "remember_preference" in available:
            return (
                call(
                    "remember_preference",
                    {"key": preference[1].lower(), "value": preference[2]},
                )
                if "remember_preference" not in tools
                else ModelReply()
            )
        if "search_knowledge" in available and (
            any(
                t in text.lower()
                for t in (
                    "policy",
                    "wash",
                    "warranty",
                    "filter",
                    "capacity",
                    "price",
                    "stock",
                    "return",
                    "delivery",
                    "商品",
                    "政策",
                    "说明",
                    "清洗",
                    "保修",
                )
            )
            or "search_knowledge" in tools
        ):
            from servora.knowledge.scripted import knowledge_reply

            return knowledge_reply(
                request, "zh" if re.search(r"[\u4e00-\u9fff]", text) else "en"
            )
        return ModelReply(text="请提供商品／政策问题；查询或办理订单需先核验身份。")


class AnthropicProvider:
    def __init__(self, model, api_key, base_url=None):
        from anthropic import AsyncAnthropic

        self.model = model
        self.client = AsyncAnthropic(
            api_key=api_key, base_url=base_url, max_retries=0, timeout=30
        )

    async def generate(self, request):
        messages = []
        for m in request.messages:
            if m["role"] == "tool":
                entry = {
                    "role": "user",
                    "content": [
                        {
                            "type": "tool_result",
                            "tool_use_id": m["tool_call_id"],
                            "content": canonical(m["content"]),
                        }
                    ],
                }
            elif m.get("tool_calls"):
                entry = {
                    "role": "assistant",
                    "content": [
                        {
                            "type": "tool_use",
                            "id": t["id"],
                            "name": t["name"],
                            "input": t["arguments"],
                        }
                        for t in m["tool_calls"]
                    ],
                }
            else:
                entry = {"role": m["role"], "content": m["content"]}
            if (
                messages
                and entry["role"] == messages[-1]["role"]
                and isinstance(entry["content"], list)
                and isinstance(messages[-1]["content"], list)
            ):
                messages[-1]["content"].extend(entry["content"])
            else:
                messages.append(entry)
        from core.llm_utils import create_message

        reply = await create_message(
            self.client,
            model=self.model,
            system=request.system,
            messages=messages,
            tools=request.tools,
            max_tokens=request.output_limit,
            temperature=request.config.get("temperature", 0),
        )
        return ModelReply(
            text="".join(b.text for b in reply.content if b.type == "text"),
            tool_calls=[
                {"name": b.name, "arguments": b.input}
                for b in reply.content
                if b.type == "tool_use"
            ],
            usage=Usage(
                input_tokens=reply.usage.input_tokens,
                output_tokens=reply.usage.output_tokens,
                cache_read_tokens=getattr(reply.usage, "cache_read_input_tokens", 0)
                or 0,
                cache_write_tokens=getattr(
                    reply.usage, "cache_creation_input_tokens", 0
                )
                or 0,
            ),
            finish_reason=reply.stop_reason,
        )
