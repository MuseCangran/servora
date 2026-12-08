"""Fresh sandbox every demo. Real MCP; no paid model. Save audit and raw DB together."""

import argparse
import asyncio
import json
import tempfile
from pathlib import Path
from servora.application.service import ApplicationService
from servora.contracts import Scope, uid
from servora.observability import redact_trace


async def main(output):
    root = (
        Path(tempfile.mkdtemp(prefix="servora-demo-"))
        if output is None
        else Path(output)
    )
    if (root / "state.sqlite3").exists():
        raise SystemExit(
            "Use a new output directory; demos never reset an existing sandbox."
        )
    s = ApplicationService(root)
    run = s.create(
        Scope(tenant_id="demo", actor_id="alice", conversation_id=uid(), case_id="demo")
    )
    replies = []
    for i, text in enumerate(
        ["alice@example.com", "查询订单 A100", "取消订单 A100，不再需要"]
    ):
        replies.append(await s.message(run.run_id, run.scope, text, str(i)))
    proposal = replies[-1]["proposal"]
    replies.append(await s.approve(run.run_id, run.scope, proposal, "approve"))
    assert replies[-1]["status"] == "completed"
    replies.append(await s.message(run.run_id, run.scope, "查询订单 B200", "denied"))
    assert replies[-1]["status"] == "rejected"
    trace = redact_trace(s.store.events(run.run_id, run.scope))
    (root / "trace.json").write_text(json.dumps(trace, ensure_ascii=False, indent=2))
    (root / "replies.json").write_text(
        json.dumps(replies, ensure_ascii=False, indent=2)
    )
    print(
        json.dumps(
            {
                "output": str(root),
                "run_id": run.run_id,
                "verified_status": replies[-2]["status"],
                "denied_status": replies[-1]["status"],
                "events": len(trace),
            },
            ensure_ascii=False,
        )
    )


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output")
    args = parser.parse_args()
    asyncio.run(main(args.output))
