"""Invoked by process-boundary tests; os._exit deliberately bypasses Python cleanup."""

import asyncio, json, os, sys
from pathlib import Path
from servora.application.service import ApplicationService
from servora.contracts import Scope


async def main():
    root, point = sys.argv[1:]
    s = ApplicationService(root)
    r = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id="crash", case_id="c")
    )
    await s.message(r.run_id, r.scope, "alice@example.com", "id")
    p = (await s.message(r.run_id, r.scope, "取消 A100 不再需要", "prepare"))[
        "proposal"
    ]
    Path(root, "worker.json").write_text(
        json.dumps({"run": r.run_id, "scope": r.scope.model_dump(), "proposal": p})
    )
    original = s.backend.execute

    async def execute(call):
        if call.name == "cancel_order" and point == "before_dispatch":
            os._exit(71)
        outcome = await original(call)
        if call.name == "cancel_order" and point == "after_business_commit":
            os._exit(72)
        return outcome

    s.backend.execute = execute
    commit = s.store.commit

    def crash(state, expected, events=(), receipt=None, **kwargs):
        if point == "before_local_commit" and any(
            k == "tool_result" and v.get("receipt_ref") == p["operation_id"]
            for k, v in events
        ):
            os._exit(73)
        value = commit(state, expected, events, receipt, **kwargs)
        if point == "after_local_commit" and receipt and receipt[0] == "yes":
            os._exit(74)
        return value

    s.store.commit = crash
    await s.approve(r.run_id, r.scope, p, "yes")
    raise AssertionError("crash point not reached")


asyncio.run(main())
