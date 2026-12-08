"""Authoritative sandbox. Every mutation checks identity, signed approval, policy and version."""

import hashlib
import hmac
import json
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal
from pathlib import Path
from servora.contracts import canonical, digest, now

POLICY = "retail-cancel-v1"
REASONS = {"no longer needed", "ordered by mistake"}


class Rejected(ValueError):
    pass


def sign(secret, payload):
    return hmac.new(
        secret.encode(), canonical(payload).encode(), hashlib.sha256
    ).hexdigest()


from .actions import RetailActions


class RetailStore(RetailActions):
    def __init__(self, path, secret):
        self.path, self.secret = str(path), secret
        with self.db() as db:
            db.executescript(
                """PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS users(id TEXT PRIMARY KEY,data TEXT);
            CREATE TABLE IF NOT EXISTS products(id TEXT PRIMARY KEY,data TEXT);
            CREATE TABLE IF NOT EXISTS orders(id TEXT PRIMARY KEY,data TEXT);
            CREATE TABLE IF NOT EXISTS bindings(scope TEXT PRIMARY KEY,customer TEXT);
            CREATE TABLE IF NOT EXISTS operations(id TEXT PRIMARY KEY,scope TEXT,hash TEXT,receipt TEXT);
            CREATE TABLE IF NOT EXISTS withdrawals(id TEXT PRIMARY KEY,scope TEXT);
            CREATE TABLE IF NOT EXISTS settings(key TEXT PRIMARY KEY,value TEXT);
            """
            )
            db.execute("INSERT OR IGNORE INTO settings VALUES(?,?)", ("policy", POLICY))
            fixture = json.loads(
                (Path(__file__).parents[3] / "data/fixtures/retail.json").read_text()
            )
            for kind in ("users", "orders", "products"):
                for obj in fixture[kind]:
                    db.execute(
                        f"INSERT OR IGNORE INTO {kind} VALUES(?,?)",
                        (obj["id"], canonical(obj)),
                    )

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def _customer(self, db, scope):
        if scope.tenant_id != "demo":
            raise Rejected("tenant_not_in_sandbox")
        row = db.execute(
            "SELECT customer FROM bindings WHERE scope=?", (scope.identity_key(),)
        ).fetchone()
        if not row or scope.customer_id != row[0]:
            raise Rejected("identity_required")
        return row[0]

    def _order(self, db, scope, order_id):
        customer = self._customer(db, scope)
        row = db.execute("SELECT data FROM orders WHERE id=?", (order_id,)).fetchone()
        if not row:
            raise Rejected("order_not_found_or_not_owned")
        order = json.loads(row[0])
        if order["customer_id"] != customer:
            raise Rejected("order_not_found_or_not_owned")
        return order

    def get_product(self, scope, product_id):
        if scope.tenant_id != "demo":
            raise Rejected("tenant_not_in_sandbox")
        with self.db() as db:
            row = db.execute(
                "SELECT data FROM products WHERE id=?", (product_id,)
            ).fetchone()
        if not row:
            raise Rejected("product_not_found")
        product = json.loads(row[0])
        return {
            "product": product,
            "version": digest(product),
            "observed_at": now(),
            "missing_fields": [k for k in ("price", "stock") if k not in product],
        }

    def verify_identity(self, scope, email=None, name=None, zip_code=None):
        if scope.tenant_id != "demo":
            raise Rejected("tenant_not_in_sandbox")
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            users = [json.loads(r[0]) for r in db.execute("SELECT data FROM users")]
            matches = [
                u
                for u in users
                if (email and u["email"].lower() == email.lower())
                or (
                    name
                    and zip_code
                    and u["name"].lower() == name.lower()
                    and u["zip"] == zip_code
                )
            ]
            if len(matches) != 1:
                raise Rejected("identity_not_found")
            customer = matches[0]["id"]
            old = db.execute(
                "SELECT customer FROM bindings WHERE scope=?", (scope.identity_key(),)
            ).fetchone()
            if old and old[0] != customer:
                raise Rejected("identity_cannot_change")
            db.execute(
                "INSERT OR IGNORE INTO bindings VALUES(?,?)",
                (scope.identity_key(), customer),
            )
            return {"customer_id": customer}

    def get_order(self, scope, order_id):
        with self.db() as db:
            return self._order(db, scope, order_id)

    def list_orders(self, scope):
        with self.db() as db:
            customer = self._customer(db, scope)
            return {
                "orders": [
                    o
                    for r in db.execute("SELECT data FROM orders")
                    if (o := json.loads(r[0]))["customer_id"] == customer
                ]
            }

    def prepare_cancel(self, scope, order_id, reason):
        with self.db() as db:
            order = self._order(db, scope, order_id)
            if order["status"] != "pending":
                raise Rejected("order_not_pending")
            if reason not in REASONS:
                raise Rejected("invalid_cancellation_reason")
            return {
                "arguments": {"order_id": order_id, "reason": reason},
                "object_version": order["version"],
                "policy_version": db.execute(
                    "SELECT value FROM settings WHERE key='policy'"
                ).fetchone()[0],
                "amount": str(
                    sum(
                        (
                            Decimal(str(h["amount"]))
                            for h in order.get(
                                "payment_history", [{"amount": order["amount"]}]
                            )
                        ),
                        Decimal(0),
                    ).quantize(Decimal("0.01"))
                ),
                "payment_method": (
                    ",".join(h["payment_method_id"] for h in order["payment_history"])
                    if "payment_history" in order
                    else order["payment_method"]
                ),
                "before": "pending",
                "after": "cancelled",
            }

    def lookup_operation(self, scope, operation_id):
        with self.db() as db:
            self._customer(db, scope)
            row = db.execute(
                "SELECT scope,receipt FROM operations WHERE id=?", (operation_id,)
            ).fetchone()
            if row and row[0] != scope.key():
                raise Rejected("operation_scope_mismatch")
            return {"receipt": json.loads(row[1]) if row else None}

    def cancel_order(self, scope, operation_id, approval, signature, order_id, reason):
        if not hmac.compare_digest(sign(self.secret, approval), signature):
            raise Rejected("invalid_approval")
        if (
            approval.get("scope") != scope.model_dump()
            or approval.get("operation_id") != operation_id
        ):
            raise Rejected("approval_scope_mismatch")
        if approval.get("arguments") != {"order_id": order_id, "reason": reason}:
            raise Rejected("approval_parameters_changed")
        if not approval.get("display_event") or not approval.get("source_event"):
            raise Rejected("confirmation_not_displayed")
        request_hash = digest(
            {
                "arguments": approval["arguments"],
                "object_version": approval["object_version"],
                "policy_version": approval["policy_version"],
            }
        )
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            self._customer(db, scope)
            previous = db.execute(
                "SELECT scope,hash,receipt FROM operations WHERE id=?", (operation_id,)
            ).fetchone()
            if previous:
                if previous[:2] != (scope.key(), request_hash):
                    raise Rejected("operation_id_conflict")
                return json.loads(previous[2])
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
            order = self._order(db, scope, order_id)
            if order["version"] != approval["object_version"]:
                raise Rejected("object_changed")
            if order["status"] != "pending" or reason not in REASONS:
                raise Rejected("order_not_cancellable")
            history = order.get(
                "payment_history",
                [
                    {
                        "transaction_type": "payment",
                        "amount": order["amount"],
                        "payment_method_id": order["payment_method"],
                    }
                ],
            )
            refunds = [{**entry, "transaction_type": "refund"} for entry in history]
            amount = str(
                sum((Decimal(str(h["amount"])) for h in history), Decimal(0)).quantize(
                    Decimal("0.01")
                )
            )
            order["payment_history"] = [*history, *refunds]
            order["cancellation_refunds"] = refunds
            order.update(
                status="cancelled",
                version=order["version"] + 1,
                cancellation_reason=reason,
            )
            receipt = {
                "operation_id": operation_id,
                "status": "committed",
                "business_object_ref": order_id,
                "business_object_version": order["version"],
                "result": {
                    "refund_amount": amount,
                    "payment_method": order["payment_method"],
                    "refund_status": (
                        "credited"
                        if order["payment_method"] == "gift_card"
                        else "pending_5_7_business_days"
                    ),
                },
                "committed_at": now(),
            }
            customer = self._user(db, order["customer_id"])
            methods = customer.get("payment_methods", {})
            gift_refund = sum(
                (
                    Decimal(str(h["amount"]))
                    for h in history
                    if h["payment_method_id"] == "gift_card"
                    or methods.get(h["payment_method_id"], {}).get("source")
                    == "gift_card"
                ),
                Decimal(0),
            )
            if gift_refund:
                customer["gift_card_balance"] = str(
                    (
                        Decimal(customer.get("gift_card_balance", "0")) + gift_refund
                    ).quantize(Decimal("0.01"))
                )
                customer["version"] = customer.get("version", 1) + 1
                receipt["result"]["gift_card_balance"] = customer["gift_card_balance"]
                db.execute(
                    "UPDATE users SET data=? WHERE id=?",
                    (canonical(customer), order["customer_id"]),
                )
            receipt["result"]["refunds"] = refunds
            receipt["result"]["payment_method"] = ",".join(
                h["payment_method_id"] for h in history
            )
            receipt["result"]["refund_status"] = (
                "credited"
                if gift_refund == Decimal(amount)
                else "pending_5_7_business_days"
            )
            db.execute(
                "UPDATE orders SET data=? WHERE id=?", (canonical(order), order_id)
            )
            db.execute(
                "INSERT INTO operations VALUES(?,?,?,?)",
                (operation_id, scope.key(), request_hash, canonical(receipt)),
            )
            return receipt
