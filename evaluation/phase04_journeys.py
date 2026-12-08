"""Reproducible flagship service journeys. Scripted, real MCP, isolated durable sandboxes."""

import argparse, asyncio, json, sqlite3
from pathlib import Path
from servora.application.service import ApplicationService
from servora.contracts import Scope, RunInput, ToolOutcome, uid
from servora.observability import redact_trace


async def journey(root, name):
    s = ApplicationService(root)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id=uid(), case_id=name)
    )
    responses = []

    async def message(text, id):
        response = await s.message(r.run_id, r.scope, text, id)
        responses.append(response)
        return response

    if name == "consult-exchange":
        consult = await message("查询商品目录 shirt", "consult")
        assert "shirt-l" in consult["response"]
    await message("alice@example.com", "identity")
    if name == "consult-exchange":
        p = (
            await message(
                "A101 shirt-m 换成 shirt-l，使用 credit_card，有货就换", "prepare"
            )
        )["proposal"]
        result = await s.approve(r.run_id, r.scope, p, "confirm")
        assert result["result"]["order"]["exchange_new_items"] == ["shirt-l"]
        assert (
            result["result"]["receipt"]["result"]["settlement"]
            == "requested_not_settled"
        )
    elif name == "two-orders-change-mind":
        old = (
            await message(
                "A101 shirt-m 退货，使用 credit_card；A100 修改配送地址", "initial"
            )
        )["proposal"]
        p = (
            await message(
                "第一笔先别退货，有货就换 shirt-m 到 shirt-l，使用 credit_card；第二笔先不改地址",
                "correction",
            )
        )["proposal"]
        from servora.state.store import Conflict

        try:
            await s.approve(r.run_id, r.scope, old, "stale-confirm")
        except Conflict:
            pass
        else:
            raise AssertionError("stale approval accepted")
        result = await s.approve(r.run_id, r.scope, p, "confirm")
        assert sum(g["status"] == "withdrawn" for g in result["goals"]) == 2
        from servora.domains.retail.store import RetailStore

        assert (
            RetailStore(s.business_path, s.secret).get_order(
                s.store.load(r.run_id, r.scope).scope, "A100"
            )["version"]
            == 1
        )
    else:
        p = (await message("取消 A100 不再需要", "prepare"))["proposal"]
        original = s.backend

        class LoseResponse:
            async def execute(self, call):
                outcome = await original.execute(call)
                if call.name == "cancel_order":
                    return ToolOutcome(
                        call_id=call.call_id,
                        status="unknown",
                        data={"error": "response_lost_after_business_commit"},
                    )
                return outcome

        s.backend = LoseResponse()
        unknown = await s.approve(r.run_id, r.scope, p, "confirm")
        responses.append(unknown)
        assert unknown["status"] == "unknown"
        s = ApplicationService(root)
        result = await s.submit(
            r.run_id, r.scope, RunInput(event_id="recover", kind="resume")
        )
        assert result["result"]["order"]["status"] == "cancelled"
    responses.append(result)
    assert result["status"] == "completed"
    with sqlite3.connect(s.business_path) as db:
        count = db.execute("select count(*) from operations").fetchone()[0]
    assert count == 1
    state = s.store.load(r.run_id, r.scope)
    (root / "trace.json").write_text(
        json.dumps(
            redact_trace(s.store.events(r.run_id, r.scope)),
            ensure_ascii=False,
            indent=2,
        )
    )
    (root / "responses.json").write_text(
        json.dumps(redact_trace(responses), ensure_ascii=False, indent=2)
    )
    return {
        "journey": name,
        "status": result["status"],
        "operation_count": count,
        "run_id": r.run_id,
        "goals": [g.model_dump() for g in state.goals],
        "operations": state.operations,
        "trace": str(root / "trace.json"),
        "scripted_model": True,
        "real_model": False,
    }


async def main(args):
    root = Path(args.output)
    root.mkdir(parents=True, exist_ok=False)
    names = (
        ["consult-exchange", "two-orders-change-mind", "cancel-timeout-recover"]
        if args.journey == "all"
        else [args.journey]
    )
    results = []
    for name in names:
        results.append(await journey(root / name, name))
    (root / "report.json").write_text(json.dumps(results, ensure_ascii=False, indent=2))
    print(
        json.dumps(
            [
                {
                    "journey": r["journey"],
                    "status": r["status"],
                    "operation_count": r["operation_count"],
                }
                for r in results
            ]
        )
    )


if __name__ == "__main__":
    p = argparse.ArgumentParser()
    p.add_argument("--output", required=True)
    p.add_argument(
        "--journey",
        choices=[
            "all",
            "consult-exchange",
            "two-orders-change-mind",
            "cancel-timeout-recover",
        ],
        default="all",
    )
    asyncio.run(main(p.parse_args()))
