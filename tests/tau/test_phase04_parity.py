"""No models: replay six new actions against pinned tau from identical synthetic state."""

import json
import time
from decimal import Decimal
import pytest

pytest.importorskip("tau2")
from tau2.domains.retail.environment import get_environment
from tau2.domains.retail.data_model import User, Product, Order
from servora.contracts import Scope
from servora.domains.retail.store import RetailStore, sign
from servora.domains.retail.actions import SCHEMAS

ADDRESS = dict(
    address1="2 Main St",
    address2="",
    city="Boston",
    state="MA",
    country="USA",
    zip="02101",
)


def pair(tmp_path):
    local = RetailStore(tmp_path / "retail.db", "secret")
    scope = Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    scope.customer_id = local.verify_identity(scope, email="alice@example.com")[
        "customer_id"
    ]
    env = get_environment()
    u = local.get_user(scope)
    methods = {
        m: dict(
            id=m,
            source=m,
            **(
                {"balance": 20}
                if m == "gift_card"
                else (
                    {"brand": "visa", "last_four": "1234"} if m == "credit_card" else {}
                )
            )
        )
        for m in u["payment_methods"]
    }
    env.tools.db.users = {
        "alice": User(
            user_id="alice",
            name={"first_name": "Alice", "last_name": "Chen"},
            email=u["email"],
            address=u["address"],
            payment_methods=methods,
            orders=["A100", "A101", "A102"],
        )
    }
    p = local.get_product(scope, "shirt")["product"]
    env.tools.db.products = {
        "shirt": Product(
            name="shirt",
            product_id="shirt",
            variants={i: dict(item_id=i, **v) for i, v in p["variant_details"].items()},
        )
    }
    env.tools.db.orders = {}
    for o in local.list_orders(scope)["orders"]:
        env.tools.db.orders[o["id"]] = Order(
            order_id=o["id"],
            user_id="alice",
            address=o["address"],
            status=o["status"],
            fulfillments=[],
            items=[
                dict(
                    name="shirt",
                    product_id="shirt",
                    item_id=i,
                    price=float(o["item_prices"][i]),
                    options=p["variant_details"][i]["options"],
                )
                for i in o["items"]
            ],
            payment_history=[
                dict(
                    transaction_type="payment",
                    amount=float(o["amount"]),
                    payment_method_id=o["payment_method"],
                )
            ],
        )
    return local, scope, env


def arguments(action):
    if action.endswith("_address"):
        return {
            ("user_id" if action == "modify_user_address" else "order_id"): (
                "alice" if action == "modify_user_address" else "A100"
            ),
            **ADDRESS,
        }
    args = dict(
        order_id="A101" if action.startswith(("return", "exchange")) else "A100",
        payment_method_id="paypal" if action.endswith("_payment") else "credit_card",
    )
    if not action.endswith("_payment"):
        args["item_ids"] = ["shirt-m"]
    if action.startswith(("exchange", "modify_pending_order_items")):
        args["new_item_ids"] = ["shirt-l"]
    return args


@pytest.mark.parametrize("action", list(SCHEMAS))
def test_reference_replay_matches_pinned_environment(tmp_path, action):
    local, scope, env = pair(tmp_path)
    args = arguments(action)
    p = local.prepare_operation(scope, action, args)
    a = {
        **p,
        "scope": scope.model_dump(),
        "operation_id": "op",
        "display_event": "d",
        "source_event": "y",
        "expires_at": time.time() + 60,
    }
    receipt = local.execute_operation(scope, "op", a, sign("secret", a), action, args)
    official = env.make_tool_call(action, **args).model_dump()
    obj = receipt["result"]["object"]
    if action.endswith("_address"):
        assert obj["address"] == official["address"]
    if "order_id" in args:
        assert obj["status"] == official["status"]
        assert obj["items"] == [i["item_id"] for i in official["items"]]
        for key in (
            "return_items",
            "return_payment_method_id",
            "exchange_items",
            "exchange_new_items",
            "exchange_payment_method_id",
        ):
            assert obj.get(key) == official.get(key)
        if official.get("exchange_price_difference") is not None:
            assert Decimal(obj["exchange_price_difference"]) == Decimal(
                str(official["exchange_price_difference"])
            )
        if "payment_history" in obj:
            history = [
                {**h, "amount": Decimal(str(h["amount"])).quantize(Decimal(".01"))}
                for h in official["payment_history"]
            ]
            assert [
                {**h, "amount": Decimal(h["amount"])} for h in obj["payment_history"]
            ] == history
        if action == "modify_pending_order_items":
            assert Decimal(obj["amount"]) == sum(
                Decimal(str(i["price"])) for i in official["items"]
            )
    assert Decimal(local.get_user(scope)["gift_card_balance"]) == Decimal(
        str(env.tools.db.users["alice"].payment_methods["gift_card"].balance)
    )


@pytest.mark.parametrize("action", [a for a in SCHEMAS if a != "modify_user_address"])
def test_illegal_order_state_both_reject_without_effect(tmp_path, action):
    local, scope, env = pair(tmp_path)
    args = arguments(action)
    env.tools.db.orders[args["order_id"]].status = "processed"
    with local.db() as db:
        obj = local.get_order(scope, args["order_id"])
        obj["status"] = "processed"
        db.execute("UPDATE orders SET data=? WHERE id=?", (json.dumps(obj), obj["id"]))
    before = env.tools.db.model_dump()
    with pytest.raises(ValueError):
        env.make_tool_call(action, **args)
    with pytest.raises(ValueError):
        local.prepare_operation(scope, action, args)
    assert env.tools.db.model_dump() == before
    assert local.lookup_operation(scope, "op")["receipt"] is None


def test_local_payment_change_then_cancel_preserves_pinned_history_semantics(tmp_path):
    local, scope, env = pair(tmp_path)
    action = "modify_pending_order_payment"
    args = {"order_id": "A102", "payment_method_id": "paypal"}
    p = local.prepare_operation(scope, action, args)
    a = {
        **p,
        "scope": scope.model_dump(),
        "operation_id": "change",
        "display_event": "d",
        "source_event": "y",
        "expires_at": time.time() + 60,
    }
    local.execute_operation(scope, "change", a, sign("secret", a), action, args)
    env.make_tool_call(action, **args)
    p = local.prepare_cancel(scope, "A102", "no longer needed")
    a = {
        **p,
        "scope": scope.model_dump(),
        "operation_id": "cancel",
        "display_event": "d",
        "source_event": "yes",
        "expires_at": time.time() + 60,
    }
    receipt = local.cancel_order(
        scope, "cancel", a, sign("secret", a), "A102", "no longer needed"
    )
    official = env.make_tool_call(
        "cancel_pending_order", order_id="A102", reason="no longer needed"
    )
    assert Decimal(receipt["result"]["refund_amount"]) == sum(
        Decimal(str(p.amount)) for p in official.payment_history[3:]
    )
    assert Decimal(local.get_user(scope)["gift_card_balance"]) == Decimal(
        str(env.tools.db.users["alice"].payment_methods["gift_card"].balance)
    )


@pytest.mark.parametrize(
    "action",
    [
        "modify_pending_order_items",
        "return_delivered_order_items",
        "exchange_delivered_order_items",
    ],
)
def test_documented_empty_item_list_hardening(tmp_path, action):
    local, scope, env = pair(tmp_path)
    args = arguments(action)
    args["item_ids"] = []
    if "new_item_ids" in args:
        args["new_item_ids"] = []
    # Pinned implementation accepts an empty request; local sandbox requires a real item.
    assert env.make_tool_call(action, **args).status != (
        "delivered" if action.startswith(("return", "exchange")) else "pending"
    )
    with pytest.raises(ValueError):
        local.prepare_operation(scope, action, args)


def test_documented_same_variant_exchange_hardening(tmp_path):
    local, scope, env = pair(tmp_path)
    args = arguments("exchange_delivered_order_items")
    args["new_item_ids"] = args["item_ids"]
    assert (
        env.make_tool_call("exchange_delivered_order_items", **args).status
        == "exchange requested"
    )
    with pytest.raises(ValueError):
        local.prepare_operation(scope, "exchange_delivered_order_items", args)


def test_documented_pinned_sequential_replacement_divergence(tmp_path):
    from servora.contracts import canonical
    from tau2.domains.retail.data_model import OrderItem

    local, scope, env = pair(tmp_path)
    with local.db() as db:
        order = local.get_order(scope, "A100")
        order["items"] = ["shirt-m", "shirt-l"]
        order["item_prices"] = {"shirt-m": "79.90", "shirt-l": "89.00"}
        order["amount"] = "168.90"
        db.execute("update orders set data=? where id='A100'", (canonical(order),))
    env.tools.db.orders["A100"].items.append(
        OrderItem(
            name="shirt",
            product_id="shirt",
            item_id="shirt-l",
            price=89,
            options={"size": "L"},
        )
    )
    env.tools.db.orders["A100"].payment_history[0].amount = 168.9
    args = dict(
        order_id="A100",
        item_ids=["shirt-m", "shirt-l"],
        new_item_ids=["shirt-l", "shirt-m"],
        payment_method_id="credit_card",
    )
    action = "modify_pending_order_items"
    p = local.prepare_operation(scope, action, args)
    a = {
        **p,
        "scope": scope.model_dump(),
        "operation_id": "op",
        "display_event": "d",
        "source_event": "y",
        "expires_at": time.time() + 60,
    }
    receipt = local.execute_operation(scope, "op", a, sign("secret", a), action, args)
    official = env.make_tool_call(action, **args)
    assert receipt["result"]["object"]["items"] == ["shirt-l", "shirt-m"]
    # Upstream re-matches the item it has just changed; this is deliberately not copied.
    assert [i.item_id for i in official.items] == ["shirt-m", "shirt-l"]


@pytest.mark.parametrize(
    "action", ["modify_pending_order_address", "modify_pending_order_payment"]
)
def test_documented_policy_stricter_than_upstream_pending_substring(tmp_path, action):
    local, scope, env = pair(tmp_path)
    args = arguments(action)
    env.tools.db.orders["A100"].status = "pending (item modified)"
    with local.db() as db:
        obj = local.get_order(scope, "A100")
        obj["status"] = "pending (item modified)"
        db.execute("update orders set data=? where id='A100'", (json.dumps(obj),))
    # Upstream helper uses substring 'pending', contrary to the policy's one-shot rule.
    assert env.make_tool_call(action, **args).status == "pending (item modified)"
    with pytest.raises(ValueError):
        local.prepare_operation(scope, action, args)
