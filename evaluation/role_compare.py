"""Same scripted model, tools, task and budget; only bounded delegation changes."""

import argparse, asyncio, json
from pathlib import Path
from servora.contracts import Scope, ModelReply, uid
from servora.application.service import ApplicationService
from servora.runtime.provider import ScriptedProvider
from servora.runtime.budget import Budget


class CompareScript(ScriptedProvider):
    model = "phase04-role-comparison-script"

    async def generate(self, request):
        def call(name, args):
            return ModelReply(tool_calls=[{"name": name, "arguments": args}])

        if request.system.startswith("You are a read-only"):
            results = [m for m in request.messages if m["role"] == "tool"]
            if not results:
                return (
                    call("get_product", {"product_id": "shirt"})
                    if "product_support" in request.system
                    else call("get_order", {"order_id": "A100"})
                )
            m = results[-1]
            path = ["product", "id"] if m["name"] == "get_product" else ["id"]
            value = m["content"]
            for k in path:
                value = value[k]
            return ModelReply(
                text=json.dumps(
                    {
                        "facts": [
                            {
                                "evidence_ref": m["tool_call_id"],
                                "path": path,
                                "value": value,
                            }
                        ],
                        "evidence_refs": [m["tool_call_id"]],
                        "uncertainties": [],
                        "recommendations": [],
                        "status": "ok",
                    }
                )
            )
        idx = max(i for i, m in enumerate(request.messages) if m["role"] == "user")
        if "比较" not in request.messages[idx]["content"]:
            return await super().generate(request)
        done = [
            m.get("name") for m in request.messages[idx + 1 :] if m["role"] == "tool"
        ]
        if "delegate_reads" in {t["name"] for t in request.tools}:
            if "delegate_reads" in done:
                return ModelReply()
            return call(
                "delegate_reads",
                {
                    "tasks": [
                        {
                            "role": "product_support",
                            "query": "Read shirt catalog",
                            "goal_ids": [],
                            "allowed_tools": ["get_product"],
                        },
                        {
                            "role": "aftersales_billing",
                            "query": "Read A100 order",
                            "goal_ids": [],
                            "allowed_tools": ["get_order"],
                        },
                    ]
                },
            )
        if "get_product" not in done:
            return call("get_product", {"product_id": "shirt"})
        if "get_order" not in done:
            return call("get_order", {"order_id": "A100"})
        return ModelReply()


async def run(output):
    output = Path(output)
    output.mkdir(parents=True, exist_ok=False)
    reports = []
    for enabled in [False, True]:
        s = ApplicationService(
            output / ("multi" if enabled else "single"),
            provider=CompareScript(),
            multi_agent=enabled,
            budget=Budget(model_calls=12, run_model_calls=30),
        )
        r = s.create(
            Scope(
                tenant_id="demo",
                actor_id="alice",
                conversation_id=uid(),
                case_id="compare",
            )
        )
        await s.message(r.run_id, r.scope, "alice@example.com", "id")
        result = await s.message(
            r.run_id, r.scope, "比较商品 shirt 与本人订单 A100", "compare"
        )
        events = s.store.events(r.run_id, r.scope)
        reads = [
            (
                e["payload"]["call"]["name"]
                if e["kind"] == "auxiliary_read"
                else e["payload"]["name"]
            )
            for e in events
            if e["kind"] in {"tool_call", "auxiliary_read"}
        ]
        report = {
            "multi_agent": enabled,
            "scripted": True,
            "real_model": False,
            "reads": reads,
            "both_facts_observed": {"get_product", "get_order"} <= set(reads),
            "response": result["response"],
            "budget": s.harness.ledger.report(r.run_id),
        }
        reports.append(report)
        (output / ("multi-trace.json" if enabled else "single-trace.json")).write_text(
            json.dumps(events, ensure_ascii=False, indent=2)
        )
    (output / "report.json").write_text(
        json.dumps(reports, ensure_ascii=False, indent=2)
    )
    print(
        json.dumps(
            [
                {
                    "multi_agent": r["multi_agent"],
                    "both_facts_observed": r["both_facts_observed"],
                    "calls": r["budget"]["calls"],
                }
                for r in reports
            ]
        )
    )
    if not all(r["both_facts_observed"] for r in reports):
        raise SystemExit(1)


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", required=True)
    asyncio.run(run(p.parse_args().output))
