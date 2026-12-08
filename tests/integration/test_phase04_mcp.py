import json
import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, ToolCall
from servora.tools.registry import specs


@pytest.mark.asyncio
async def test_reconnect_scope_no_read_cache_and_schema_drift(tmp_path):
    s = ApplicationService(tmp_path)
    base = Scope(tenant_id="demo", actor_id="alice", conversation_id="one", case_id="c")
    assert (
        await s.backend.execute(
            ToolCall(
                name="verify_identity",
                scope=base,
                arguments={"email": "alice@example.com"},
            )
        )
    ).status == "ok"
    scope = base.model_copy(update={"customer_id": "alice"})
    assert (
        await s.backend.execute(
            ToolCall(name="get_order", scope=scope, arguments={"order_id": "A100"})
        )
    ).status == "ok"
    other = scope.model_copy(update={"conversation_id": "two"})
    assert (
        await s.backend.execute(
            ToolCall(name="get_order", scope=other, arguments={"order_id": "A100"})
        )
    ).status == "rejected"
    import sqlite3

    with sqlite3.connect(s.business_path) as db:
        obj = json.loads(
            db.execute("select data from orders where id='A100'").fetchone()[0]
        )
        obj["status"] = "processed"
        obj["version"] += 1
        db.execute("update orders set data=? where id='A100'", (json.dumps(obj),))
    assert (
        await s.backend.execute(
            ToolCall(name="get_order", scope=scope, arguments={"order_id": "A100"})
        )
    ).data["status"] == "processed"
    fake = tmp_path / "schema.json"
    fake.write_text("{}")
    s.backend.schema_path = fake
    result = await s.backend.execute(
        ToolCall(name="get_order", scope=scope, arguments={"order_id": "A100"})
    )
    assert result.status == "rejected" and result.data["error"] == "schema_drift"


def test_remote_hint_cannot_make_writes_retryable():
    registry = specs()
    assert registry["verify_identity"].side_effect == "idempotent_write"
    for name in ["cancel_order", "execute_operation"]:
        assert (
            registry[name].side_effect == "idempotent_write"
            and registry[name].retry_policy == "never"
        )
