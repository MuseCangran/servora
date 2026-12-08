import json
import time
from decimal import Decimal
import pytest

pytest.importorskip("tau2")
from tau2.domains.retail.environment import get_environment
from tau2.domains.retail.data_model import OrderPayment
from servora.domains.retail.store import RetailStore, sign
from servora.contracts import Scope, canonical


@pytest.mark.parametrize("method", ["credit_card", "gift_card", "paypal"])
def test_local_single_payment_query_cancel_matches_official(tmp_path, method):
    env = get_environment()
    user = next(
        u
        for u in env.tools.db.users.values()
        if any(p.source == method for p in u.payment_methods.values())
    )
    payment = next(p for p in user.payment_methods.values() if p.source == method)
    order = next(iter(env.tools.db.orders.values()))
    order.user_id = user.user_id
    order.status = "pending"
    order.payment_history = [
        OrderPayment(
            transaction_type="payment", amount=79.9, payment_method_id=payment.id
        )
    ]
    before = Decimal(str(payment.balance)) if method == "gift_card" else None
    local = RetailStore(tmp_path / "retail.db", "test-secret")
    scope = Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    identity = local.verify_identity(scope, email="alice@example.com")
    scope.customer_id = identity["customer_id"]
    with local.db() as db:
        data = json.loads(
            db.execute("SELECT data FROM orders WHERE id='A100'").fetchone()[0]
        )
        data["payment_method"] = method
        db.execute("UPDATE orders SET data=? WHERE id='A100'", (canonical(data),))
    initial = local.get_order(scope, "A100")
    official = env.make_tool_call("get_order_details", order_id=order.order_id)
    assert initial["status"] == official.status
    assert Decimal(initial["amount"]) == sum(
        Decimal(str(p.amount)) for p in official.payment_history
    )
    proposal = local.prepare_cancel(scope, "A100", "no longer needed")
    approval = {
        **proposal,
        "scope": scope.model_dump(),
        "operation_id": "op",
        "display_event": "display",
        "source_event": "confirm",
        "expires_at": time.time() + 30,
    }
    result = local.cancel_order(
        scope, "op", approval, sign("test-secret", approval), "A100", "no longer needed"
    )
    official = env.make_tool_call(
        "cancel_pending_order", order_id=order.order_id, reason="no longer needed"
    )
    assert local.get_order(scope, "A100")["status"] == official.status == "cancelled"
    assert Decimal(result["result"]["refund_amount"]) == sum(
        Decimal(str(p.amount))
        for p in official.payment_history
        if p.transaction_type == "refund"
    )
    if method == "gift_card":
        assert (
            Decimal(result["result"]["gift_card_balance"]) - Decimal("20")
            == Decimal(str(payment.balance)) - before
        )


@pytest.mark.parametrize(
    "status,reason",
    [
        ("processed", "no longer needed"),
        ("delivered", "no longer needed"),
        ("pending", "invalid"),
    ],
)
def test_reference_illegal_cancel_rejects_without_side_effect(tmp_path, status, reason):
    env = get_environment()
    order = next(iter(env.tools.db.orders.values()))
    order.status = status
    before = env.tools.db.model_dump()
    with pytest.raises(ValueError):
        env.make_tool_call(
            "cancel_pending_order", order_id=order.order_id, reason=reason
        )
    assert env.tools.db.model_dump() == before
    local = RetailStore(tmp_path / "retail.db", "secret")
    scope = Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    scope.customer_id = local.verify_identity(scope, email="alice@example.com")[
        "customer_id"
    ]
    with local.db() as db:
        data = json.loads(
            db.execute("SELECT data FROM orders WHERE id='A100'").fetchone()[0]
        )
        data["status"] = status
        db.execute("UPDATE orders SET data=? WHERE id='A100'", (canonical(data),))
    with pytest.raises(ValueError):
        local.prepare_cancel(scope, "A100", reason)
    assert local.get_order(scope, "A100")["status"] == status
