import asyncio, json, sqlite3, sys, os
from pathlib import Path
import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, RunInput


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "point",
    [
        "before_dispatch",
        "after_business_commit",
        "before_local_commit",
        "after_local_commit",
    ],
)
async def test_restart_at_real_process_crash_points(tmp_path, point):
    worker = Path(__file__).with_name("phase04_crash_worker.py")
    with (tmp_path / "child.log").open("wb") as log:
        child = await asyncio.create_subprocess_exec(
            sys.executable,
            str(worker),
            str(tmp_path),
            point,
            stdout=log,
            stderr=log,
            env={**os.environ, "PYTHONPATH": str(Path(__file__).resolve().parents[2])},
        )
        assert await asyncio.wait_for(child.wait(), 45) in {71, 72, 73, 74}
    info = json.loads((tmp_path / "worker.json").read_text())
    scope = Scope.model_validate(info["scope"])
    restarted = ApplicationService(tmp_path)
    original = restarted.backend.execute

    async def read_only(call):
        assert call.name != "cancel_order", "uncertain write was blindly retried"
        return await original(call)

    restarted.backend.execute = read_only
    result = await restarted.submit(
        info["run"], scope, RunInput(event_id="recover", kind="resume")
    )
    with sqlite3.connect(restarted.business_path) as db:
        count = db.execute("select count(*) from operations").fetchone()[0]
        status = json.loads(
            db.execute("select data from orders where id='A100'").fetchone()[0]
        )["status"]
    if point == "before_dispatch":
        assert result["status"] == "unknown" and count == 0 and status == "pending"
    else:
        assert result["status"] == "completed" and count == 1 and status == "cancelled"
    original_receipt = restarted.store.get_receipt(
        info["run"],
        scope,
        "yes",
        __import__("servora.contracts", fromlist=["digest"]).digest(
            {"kind": "approval", "payload": {"proposal": info["proposal"]}}
        ),
    )
    assert original_receipt is not None
