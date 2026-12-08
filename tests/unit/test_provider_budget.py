import asyncio
import pytest
from servora.runtime import budget as module
from servora.contracts import ModelRequest, ModelReply, Usage


def ledger(tmp_path, **kw):
    assert hasattr(module, "BudgetLedger"), "missing atomic shared ledger"
    return module.BudgetLedger(tmp_path / "ledger.db", **kw)


def request():
    return ModelRequest(
        model="script", system="rules", messages=[], tools=[], output_limit=10
    )


@pytest.mark.asyncio
async def test_parallel_reservations_do_not_overspend(tmp_path):
    book = ledger(tmp_path, max_calls=1, max_tokens=100)

    async def reserve():
        return await asyncio.to_thread(book.reserve, "run", "summary", 60)

    results = await asyncio.gather(reserve(), reserve(), return_exceptions=True)
    assert sum(isinstance(x, module.BudgetExceeded) for x in results) == 1
    assert book.report("run")["reserved_tokens"] == 60


def test_missing_price_is_unknown_and_all_purposes_share_limit(tmp_path):
    book = ledger(tmp_path, max_calls=2, max_tokens=100)
    for purpose in ["intent", "revision"]:
        rid = book.reserve("r", purpose, 40)
        book.settle(rid, Usage(input_tokens=10, output_tokens=5))
    report = book.report("r")
    assert report["tokens"] == 30
    assert report["cost"] is None and report["cost_reason"] == "missing_price"
    with pytest.raises(module.BudgetExceeded):
        book.reserve("r", "rewrite", 1)


@pytest.mark.asyncio
async def test_cancel_propagates_and_uncertain_usage_is_not_refunded(tmp_path):
    book = ledger(tmp_path, max_tokens=10000)
    assert hasattr(module, "ModelGateway"), "missing gateway"
    entered = asyncio.Event()

    class Slow:
        model = "script"

        async def generate(self, req):
            entered.set()
            await asyncio.Event().wait()

    gateway = module.ModelGateway(Slow(), book, module.Budget())
    task = asyncio.create_task(gateway.generate("r", request(), purpose="summary"))
    await entered.wait()
    gateway.cancel_run("r")
    with pytest.raises(asyncio.CancelledError):
        await task
    assert book.report("r")["reserved_tokens"] == 0
    assert book.report("r")["tokens"] > 0
    with pytest.raises(module.BudgetExceeded):
        book.reserve("r", "intent", 1)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "reply",
    [
        ModelReply(tool_calls=[{"name": "get_order", "arguments": '{"order_id":'}]),
        ModelReply(tool_calls=[{"arguments": {}}]),
        ModelReply(
            tool_calls=[{"name": "get_order", "arguments": {}}],
            finish_reason="max_tokens",
        ),
    ],
)
async def test_incomplete_tool_json_never_dispatches(tmp_path, reply):
    book = ledger(tmp_path)

    class Provider:
        async def generate(self, req):
            return reply

    gateway = module.ModelGateway(Provider(), book, module.Budget())
    result = await gateway.generate("r", request())
    assert not result.tool_calls and result.finish_reason in {"invalid_tool", "length"}
    assert book.report("r")["calls"] == 1


def test_price_cap_and_restart_reservations(tmp_path):
    book = ledger(
        tmp_path,
        max_cost="0.01",
        prices={"input": "0.001", "output": "0.002"},
        price_version="test",
    )
    with pytest.raises(module.BudgetExceeded):
        book.reserve("r", "primary", 10)
    missing = module.BudgetLedger(tmp_path / "other.db", max_cost="1")
    with pytest.raises(module.BudgetExceeded):
        missing.reserve("r", "primary", 10)


def test_negative_usage_cannot_refund_budget(tmp_path):
    book = ledger(tmp_path, max_tokens=100)
    rid = book.reserve("r", "primary", 30)
    with pytest.raises(ValueError):
        book.settle(rid, Usage(input_tokens=-100))
    assert book.report("r")["reserved_tokens"] == 30


def test_restart_uses_frozen_price_and_limits(tmp_path):
    book = ledger(
        tmp_path,
        max_calls=1,
        prices={"input": "0.01", "output": "0.02"},
        price_version="v1",
    )
    rid = book.reserve("r", "primary", 30)
    reopened = module.BudgetLedger(
        tmp_path / "ledger.db",
        max_calls=100,
        prices={"input": "0", "output": "0"},
        price_version="v2",
    )
    usage = Usage(input_tokens=10, output_tokens=5)
    reopened.settle(rid, usage)
    assert usage.estimated_cost == "0.20" and usage.price_version == "v1"
    with pytest.raises(module.BudgetExceeded):
        reopened.reserve("r", "revision", 1)


@pytest.mark.asyncio
async def test_summary_and_primary_share_turn_call_limit(tmp_path):
    class Provider:
        async def generate(self, req):
            return ModelReply()

    book = ledger(tmp_path)
    gateway = module.ModelGateway(Provider(), book, module.Budget(model_calls=1))
    await gateway.generate("r", request(), purpose="summary", turn_id="turn")
    with pytest.raises(module.BudgetExceeded):
        await gateway.generate("r", request(), purpose="primary", turn_id="turn")
    await gateway.generate("r", request(), purpose="primary", turn_id="next-turn")
    assert book.report("r")["calls"] == 2
