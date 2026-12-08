"""Pinned tau retail semantics with explicit local hardening (see phase04 parity report)."""

from collections import Counter
from copy import deepcopy
from decimal import Decimal
import hmac
import json
import time
from jsonschema import validate, ValidationError
from servora.contracts import canonical, digest, now

ADDRESS_KEYS = ("address1", "address2", "city", "state", "country", "zip")
STRING = {"type": "string", "minLength": 1}
ITEMS = {"type": "array", "items": STRING, "minItems": 1}


def schema(properties):
    return {
        "type": "object",
        "properties": properties,
        "required": list(properties),
        "additionalProperties": False,
    }


ADDRESS = {k: {"type": "string"} if k == "address2" else STRING for k in ADDRESS_KEYS}
SCHEMAS = {
    "modify_pending_order_address": schema({"order_id": STRING, **ADDRESS}),
    "modify_user_address": schema({"user_id": STRING, **ADDRESS}),
    "modify_pending_order_payment": schema(
        {"order_id": STRING, "payment_method_id": STRING}
    ),
    "modify_pending_order_items": schema(
        {
            "order_id": STRING,
            "item_ids": ITEMS,
            "new_item_ids": ITEMS,
            "payment_method_id": STRING,
        }
    ),
    "return_delivered_order_items": schema(
        {"order_id": STRING, "item_ids": ITEMS, "payment_method_id": STRING}
    ),
    "exchange_delivered_order_items": schema(
        {
            "order_id": STRING,
            "item_ids": ITEMS,
            "new_item_ids": ITEMS,
            "payment_method_id": STRING,
        }
    ),
}
WRITE_TOOLS = {"cancel_order", "execute_operation"}
SKILLS = {a: "retail-" + a for a in SCHEMAS}


def money(value):
    return format(Decimal(str(value)).quantize(Decimal(".01")), ".2f")


class RetailActions:
    def get_user(self, scope):
        with self.db() as db:
            customer = self._customer(db, scope)
            return self._user(db, customer)

    def _user(self, db, customer):
        return json.loads(
            db.execute("SELECT data FROM users WHERE id=?", (customer,)).fetchone()[0]
        )

    def _plan(self, db, scope, action, arguments):
        from .store import Rejected

        if action not in SCHEMAS:
            raise Rejected("unsupported_action")
        try:
            validate(arguments, SCHEMAS[action])
        except ValidationError as e:
            raise Rejected("invalid_action_arguments") from e
        a = arguments
        customer = self._customer(db, scope)
        user = self._user(db, customer)
        if action == "modify_user_address":
            if a["user_id"] != customer:
                raise Rejected("user_not_owned")
            obj = deepcopy(user)
        else:
            obj = self._order(db, scope, a["order_id"])
        if "version" not in obj or "payment_methods" not in user:
            raise Rejected("legacy_sandbox_requires_explicit_migration")
        before = deepcopy(obj)
        if action.startswith("modify_pending") and obj["status"] != "pending":
            raise Rejected("order_not_pending")
        if (
            action in {"return_delivered_order_items", "exchange_delivered_order_items"}
            and obj["status"] != "delivered"
        ):
            raise Rejected("order_not_delivered")
        result = {}
        if action.endswith("_address"):
            obj["address"] = {k: a[k] for k in ADDRESS_KEYS}
        else:
            method = a["payment_method_id"]
            methods = user.get("payment_methods", {})
            if method not in methods:
                raise Rejected("payment_not_owned")
            gift = methods[method]["source"] == "gift_card"
            history = obj.get(
                "payment_history",
                [
                    {
                        "transaction_type": "payment",
                        "amount": obj["amount"],
                        "payment_method_id": obj["payment_method"],
                    }
                ],
            )
            if action == "modify_pending_order_payment":
                if len(history) != 1 or history[0]["transaction_type"] != "payment":
                    raise Rejected("payment_already_modified")
                old = history[0]["payment_method_id"]
                if method == old:
                    raise Rejected("payment_unchanged")
                amount = Decimal(str(history[0]["amount"]))
                if gift and Decimal(user.get("gift_card_balance", "0")) < amount:
                    raise Rejected("insufficient_gift_card")
                if gift:
                    user["gift_card_balance"] = money(
                        Decimal(user["gift_card_balance"]) - amount
                    )
                if methods.get(old, {}).get("source") == "gift_card":
                    user["gift_card_balance"] = money(
                        Decimal(user["gift_card_balance"]) + amount
                    )
                obj["payment_history"] = [
                    *history,
                    dict(
                        transaction_type="payment",
                        amount=money(amount),
                        payment_method_id=method,
                    ),
                    dict(
                        transaction_type="refund",
                        amount=money(amount),
                        payment_method_id=old,
                    ),
                ]
                obj["payment_method"] = method
                result["refund_amount"] = money(amount)
                result["refund_status"] = (
                    "credited"
                    if methods.get(old, {}).get("source") == "gift_card"
                    else "pending_5_7_business_days"
                )
            else:
                ids = a["item_ids"]
                if Counter(ids) - Counter(obj["items"]):
                    raise Rejected("items_not_in_order")
                if action == "return_delivered_order_items":
                    if not gift and method != history[0]["payment_method_id"]:
                        raise Rejected("refund_method_not_allowed")
                    obj.update(
                        status="return requested",
                        return_items=sorted(ids),
                        return_payment_method_id=method,
                    )
                    result["settlement"] = "requested_not_settled"
                else:
                    new = a["new_item_ids"]
                    if len(new) != len(ids):
                        raise Rejected("item_count_mismatch")
                    catalog = {}
                    for row in db.execute("SELECT data FROM products"):
                        product = json.loads(row[0])
                        for item, detail in product.get("variant_details", {}).items():
                            catalog[item] = {**detail, "product_id": product["id"]}
                    diff = Decimal("0")
                    prices = obj.get("item_prices", {})
                    for old, n in zip(ids, new):
                        if old == n:
                            raise Rejected("item_unchanged")
                        if (
                            old not in catalog
                            or n not in catalog
                            or catalog[old]["product_id"] != catalog[n]["product_id"]
                            or not catalog[n]["available"]
                        ):
                            raise Rejected("variant_not_available_same_product")
                        if old not in prices:
                            raise Rejected("historical_item_price_missing")
                        diff += Decimal(str(catalog[n]["price"])) - Decimal(
                            str(prices[old])
                        )
                    diff = Decimal(money(diff))
                    if gift and Decimal(user.get("gift_card_balance", "0")) < diff:
                        raise Rejected("insufficient_gift_card")
                    result["price_difference"] = money(diff)
                    if action == "exchange_delivered_order_items":
                        obj.update(
                            status="exchange requested",
                            exchange_items=sorted(ids),
                            exchange_new_items=sorted(new),
                            exchange_payment_method_id=method,
                            exchange_price_difference=money(diff),
                        )
                        result["settlement"] = "requested_not_settled"
                    else:
                        # Replace original positions once, including duplicates; no cascading replacements.
                        positions = {
                            item: [i for i, x in enumerate(obj["items"]) if x == item]
                            for item in ids
                        }
                        for old, n in zip(ids, new):
                            obj["items"][positions[old].pop(0)] = n
                            prices[n] = money(catalog[n]["price"])
                        obj["item_prices"] = prices
                        obj["amount"] = money(Decimal(obj["amount"]) + diff)
                        obj["status"] = "pending (item modified)"
                        obj["payment_history"] = [
                            *history,
                            dict(
                                transaction_type="payment" if diff > 0 else "refund",
                                amount=money(abs(diff)),
                                payment_method_id=method,
                            ),
                        ]
                        if gift:
                            user["gift_card_balance"] = money(
                                Decimal(user["gift_card_balance"]) - diff
                            )
        obj["version"] = before["version"] + 1
        if action == "modify_user_address":
            user = obj
        elif user != self._user(db, customer):
            user["version"] += 1
        return before, obj, user, result

    def _dependencies(self, db, scope, action):
        result = {"customer": digest(self._user(db, self._customer(db, scope)))}
        if action in {"modify_pending_order_items", "exchange_delivered_order_items"}:
            result["catalog"] = digest(
                [
                    json.loads(row[0])
                    for row in db.execute("SELECT data FROM products ORDER BY id")
                ]
            )
        return result

    def prepare_operation(self, scope, action, arguments):
        with self.db() as db:
            db.execute("BEGIN")
            before, obj, user, result = self._plan(db, scope, action, arguments)
            return {
                "action": action,
                "arguments": arguments,
                "object_version": before["version"],
                "dependencies": self._dependencies(db, scope, action),
                "policy_version": db.execute(
                    "SELECT value FROM settings WHERE key='policy'"
                ).fetchone()[0],
                "amount": obj.get("amount", "0.00"),
                "payment_method": arguments.get(
                    "payment_method_id", obj.get("payment_method", "none")
                ),
                "before": before,
                "after": obj,
                "effects": result,
            }

    def execute_operation(
        self, scope, operation_id, approval, signature, action, arguments
    ):
        from .store import Rejected, sign

        if not hmac.compare_digest(sign(self.secret, approval), signature):
            raise Rejected("invalid_approval")
        if (
            approval.get("scope") != scope.model_dump()
            or approval.get("operation_id") != operation_id
        ):
            raise Rejected("approval_scope_mismatch")
        if approval.get("action") != action or approval.get("arguments") != arguments:
            raise Rejected("approval_parameters_changed")
        if not approval.get("display_event") or not approval.get("source_event"):
            raise Rejected("confirmation_not_displayed")
        request_hash = digest(
            {
                "action": action,
                "arguments": arguments,
                "object_version": approval["object_version"],
                "policy_version": approval["policy_version"],
            }
        )
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._customer(db, scope)
            old = db.execute(
                "SELECT scope,hash,receipt FROM operations WHERE id=?", (operation_id,)
            ).fetchone()
            if old:
                if old[:2] != (scope.key(), request_hash):
                    raise Rejected("operation_id_conflict")
                return json.loads(old[2])
            if db.execute(
                "SELECT 1 FROM withdrawals WHERE id=? AND scope=?",
                (operation_id, scope.key()),
            ).fetchone():
                raise Rejected("operation_withdrawn")
            if approval["expires_at"] < time.time():
                raise Rejected("approval_expired")
            if (
                approval["policy_version"]
                != db.execute(
                    "SELECT value FROM settings WHERE key='policy'"
                ).fetchone()[0]
            ):
                raise Rejected("policy_changed")
            if approval.get("dependencies") != self._dependencies(db, scope, action):
                raise Rejected("dependency_version_changed")
            before, obj, user, result = self._plan(db, scope, action, arguments)
            if before["version"] != approval["object_version"]:
                raise Rejected("object_changed")
            if obj != approval["after"] or result != approval["effects"]:
                raise Rejected("quoted_effects_changed")
            result["object"] = obj
            receipt = dict(
                operation_id=operation_id,
                status="committed",
                action=action,
                business_object_ref=obj["id"],
                business_object_version=obj["version"],
                result=result,
                committed_at=now(),
            )
            db.execute(
                "UPDATE users SET data=? WHERE id=?", (canonical(user), user["id"])
            )
            if action != "modify_user_address":
                db.execute(
                    "UPDATE orders SET data=? WHERE id=?", (canonical(obj), obj["id"])
                )
            db.execute(
                "INSERT INTO operations VALUES(?,?,?,?)",
                (operation_id, scope.key(), request_hash, canonical(receipt)),
            )
            return receipt

    def withdraw_operation(self, scope, operation_id):
        """Linearizes with mutation in the business DB, not with a message queue check."""
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._customer(db, scope)
            row = db.execute(
                "SELECT scope,receipt FROM operations WHERE id=?", (operation_id,)
            ).fetchone()
            if row:
                from .store import Rejected

                if row[0] != scope.key():
                    raise Rejected("operation_scope_mismatch")
                return {"withdrawn": False, "receipt": json.loads(row[1])}
            db.execute(
                "INSERT OR IGNORE INTO withdrawals VALUES(?,?)",
                (operation_id, scope.key()),
            )
            return {"withdrawn": True, "receipt": None}
