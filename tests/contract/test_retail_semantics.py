import copy
import time
import pytest
from servora.contracts import Scope, digest
from servora.domains.retail.store import RetailStore, sign, Rejected

ADDRESS = dict(
    address1="2 Main St",
    address2="",
    city="Boston",
    state="MA",
    country="USA",
    zip="02101",
)
CASES = [
    ("modify_pending_order_address", dict(order_id="A100", **ADDRESS), "pending"),
    ("modify_user_address", dict(user_id="alice", **ADDRESS), None),
    (
        "modify_pending_order_payment",
        dict(order_id="A100", payment_method_id="paypal"),
        "pending",
    ),
    (
        "modify_pending_order_items",
        dict(
            order_id="A100",
            item_ids=["shirt-m"],
            new_item_ids=["shirt-l"],
            payment_method_id="credit_card",
        ),
        "pending (item modified)",
    ),
    (
        "return_delivered_order_items",
        dict(order_id="A101", item_ids=["shirt-m"], payment_method_id="credit_card"),
        "return requested",
    ),
    (
        "exchange_delivered_order_items",
        dict(
            order_id="A101",
            item_ids=["shirt-m"],
            new_item_ids=["shirt-l"],
            payment_method_id="credit_card",
        ),
        "exchange requested",
    ),
]


def setup(tmp_path):
    store = RetailStore(tmp_path / "retail.db", "secret")
    scope = Scope(tenant_id="demo", actor_id="alice", conversation_id="c", case_id="c")
    scope.customer_id = store.verify_identity(scope, email="alice@example.com")[
        "customer_id"
    ]
    return store, scope


def approve(store, scope, action, args, op="op"):
    p = store.prepare_operation(scope, action, args)
    approval = {
        **p,
        "scope": scope.model_dump(),
        "operation_id": op,
        "display_event": "display",
        "source_event": "yes",
        "expires_at": time.time() + 60,
        "arguments_hash": digest(args),
        "actor_id": scope.actor_id,
    }
    return store.execute_operation(
        scope, op, approval, sign("secret", approval), action, args
    )


@pytest.mark.parametrize("action,args,status", CASES)
def test_six_actions_commit_once_and_readback(tmp_path, action, args, status):
    store, scope = setup(tmp_path)
    p = store.prepare_operation(scope, action, args)
    before = (
        store.get_order(scope, args["order_id"]) if status else store.get_user(scope)
    )
    assert p["object_version"] == before["version"]
    receipt = approve(store, scope, action, args)
    obj = store.get_order(scope, args["order_id"]) if status else store.get_user(scope)
    assert obj["version"] == before["version"] + 1
    if status:
        assert obj["status"] == status
    assert receipt["result"]["object"] == obj
    assert store.lookup_operation(scope, "op")["receipt"] == receipt
    if "return" in action or "exchange" in action:
        assert receipt["result"]["settlement"] == "requested_not_settled"


@pytest.mark.parametrize("action,args,status", CASES)
def test_wrong_scope_version_policy_and_unsigned_never_write(
    tmp_path, action, args, status
):
    store, scope = setup(tmp_path)
    p = store.prepare_operation(scope, action, args)
    approval = {
        **p,
        "scope": scope.model_dump(),
        "operation_id": "op",
        "display_event": "d",
        "source_event": "y",
        "expires_at": time.time() + 60,
    }
    for key, value in [
        ("object_version", 999),
        ("policy_version", "stale"),
        ("expires_at", 0),
        ("scope", {}),
        ("action", "wrong"),
    ]:
        bad = {**approval, key: value}
        with pytest.raises(Rejected):
            store.execute_operation(scope, "op", bad, sign("secret", bad), action, args)
    with pytest.raises(Rejected):
        store.execute_operation(scope, "op", approval, "forged", action, args)
    assert store.lookup_operation(scope, "op")["receipt"] is None


@pytest.mark.parametrize(
    "action,args",
    [
        ("modify_pending_order_address", dict(order_id="A101", **ADDRESS)),
        ("modify_user_address", dict(user_id="bob", **ADDRESS)),
        (
            "modify_pending_order_payment",
            dict(order_id="A100", payment_method_id="gift_card"),
        ),
        (
            "modify_pending_order_payment",
            dict(order_id="A100", payment_method_id="credit_card"),
        ),
        (
            "return_delivered_order_items",
            dict(
                order_id="A101",
                item_ids=["shirt-m", "shirt-m"],
                payment_method_id="credit_card",
            ),
        ),
        (
            "return_delivered_order_items",
            dict(order_id="A101", item_ids=[], payment_method_id="credit_card"),
        ),
        (
            "return_delivered_order_items",
            dict(order_id="A101", item_ids=["shirt-m"], payment_method_id="paypal"),
        ),
        (
            "exchange_delivered_order_items",
            dict(
                order_id="A101",
                item_ids=["shirt-m"],
                new_item_ids=["unknown"],
                payment_method_id="credit_card",
            ),
        ),
        (
            "modify_pending_order_items",
            dict(
                order_id="A100",
                item_ids=["shirt-m"],
                new_item_ids=[],
                payment_method_id="credit_card",
            ),
        ),
    ],
)
def test_illegal_inputs_have_no_effect(tmp_path, action, args):
    store, scope = setup(tmp_path)
    with pytest.raises(Rejected):
        approve(store, scope, action, args)
    assert store.lookup_operation(scope, "op")["receipt"] is None


def test_catalog_version_change_invalidates_quote_even_at_same_price(tmp_path):
    from servora.contracts import canonical
    import json

    store, scope = setup(tmp_path)
    action, args, _ = CASES[-1]
    p = store.prepare_operation(scope, action, args)
    a = {
        **p,
        "scope": scope.model_dump(),
        "operation_id": "op",
        "display_event": "d",
        "source_event": "y",
        "expires_at": time.time() + 60,
    }
    with store.db() as db:
        product = json.loads(
            db.execute("select data from products where id='shirt'").fetchone()[0]
        )
        product["variant_details"]["shirt-l"]["options"]["color"] = "red"
        db.execute("update products set data=? where id='shirt'", (canonical(product),))
    with pytest.raises(Rejected):
        store.execute_operation(scope, "op", a, sign("secret", a), action, args)


@pytest.mark.parametrize("problem", ["unavailable", "other_product"])
def test_replacement_requires_available_same_product(tmp_path, problem):
    import json
    from servora.contracts import canonical

    store, scope = setup(tmp_path)
    with store.db() as db:
        product = json.loads(
            db.execute("select data from products where id='shirt'").fetchone()[0]
        )
        if problem == "unavailable":
            product["variant_details"]["shirt-l"]["available"] = False
        else:
            variant = product["variant_details"].pop("shirt-l")
            db.execute(
                "insert into products values(?,?)",
                (
                    "shoe",
                    canonical({"id": "shoe", "variant_details": {"shirt-l": variant}}),
                ),
            )
        db.execute("update products set data=? where id='shirt'", (canonical(product),))
    action, args, _ = CASES[-1]
    with pytest.raises(Rejected):
        approve(store, scope, action, args)
    assert store.get_order(scope, "A101")["status"] == "delivered"
