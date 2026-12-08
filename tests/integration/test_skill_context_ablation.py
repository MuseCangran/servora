"""Offline scripted comparison; records estimated request bounds, not real-model quality."""

import json
import os
from pathlib import Path
import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope


@pytest.mark.asyncio
async def test_lazy_vs_full_skill_input_and_cancel_outcome(tmp_path):
    report = {}
    for mode in ("lazy", "full_injection"):
        service = ApplicationService(tmp_path / mode)
        compile_ = service.harness.compiler.build
        if mode == "full_injection":

            async def full(state, *args, **kwargs):
                request = await compile_(state, *args, **kwargs)
                if "retail-cancel" not in state.loaded_skills:
                    request.system += (
                        "\n" + service.skills.load("retail-cancel", "1")["body"]
                    )
                return request

            service.harness.compiler.build = full
        run = service.create(
            Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
        )
        await service.message(run.run_id, run.scope, "alice@example.com", "1")
        proposal = await service.message(
            run.run_id, run.scope, "取消订单 A100，不再需要", "2"
        )
        result = await service.approve(run.run_id, run.scope, proposal["proposal"], "3")
        requests = [
            e["payload"]
            for e in service.store.events(run.run_id, run.scope)
            if e["kind"] == "model_request"
        ]
        assert result["status"] == "completed"
        first_body = service.skills.load("retail-cancel", "1")["body"]
        assert (first_body in requests[0]["request"]["system"]) == (
            mode == "full_injection"
        )
        report[mode] = {
            "status": result["status"],
            "model_calls": len(requests),
            "full_request_byte_upper_bound_sum": sum(
                r["conservative_input_bound"] for r in requests
            ),
            "initial_request_bound": requests[0]["conservative_input_bound"],
            "skill_loaded": bool(
                service.store.load(run.run_id, run.scope).loaded_skills
            ),
        }
    assert (
        report["lazy"]["full_request_byte_upper_bound_sum"]
        < report["full_injection"]["full_request_byte_upper_bound_sum"]
    )
    assert report["lazy"]["skill_loaded"] and report["full_injection"]["skill_loaded"]
    if os.getenv("SERVORA_ABLATION_REPORT"):
        Path(os.environ["SERVORA_ABLATION_REPORT"]).write_text(
            json.dumps(
                {
                    "kind": "scripted fixture, estimates only; no real model inference",
                    "results": report,
                },
                indent=2,
            )
        )
