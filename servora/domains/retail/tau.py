"""Observation-only translation for the pinned official environment.

No DB, environment handle, or shadow orders. Every fact is from a ToolMessage.
"""

from decimal import Decimal
from servora.contracts import digest, ToolOutcome

TAU_COMMIT = "fc0055dc4e0a316c3f83133267fbd6faaa770992"


class TauRetailDomain:
    policy_version = "tau2-" + TAU_COMMIT

    def prepare(self, state, args):
        evidence = state.active_request.get("evidence", {})
        order = evidence.get("data", {})
        if evidence.get("name") != "get_order" or order.get("id") != args["order_id"]:
            raise ValueError("fresh_order_observation_required")
        if (
            order["customer_id"] != state.scope.customer_id
            or order["status"] != "pending"
        ):
            raise ValueError("only_own_pending_order")
        return {
            "arguments": args,
            "object_version": order["version"],
            "policy_version": self.policy_version,
            "before": "pending",
            "after": "cancelled",
            "amount": order["amount"],
            "payment_method": order["payment_method"],
        }

    def tool(self, call):
        args = call.arguments
        if call.name == "verify_identity":
            if args.get("email"):
                return "find_user_id_by_email", {"email": args["email"]}
            parts = args.get("name", "").split(" ", 1)
            if len(parts) != 2:
                raise ValueError("full_name_required")
            return "find_user_id_by_name_zip", {
                "first_name": parts[0],
                "last_name": parts[1],
                "zip": args["zip_code"],
            }
        if call.name == "list_orders":
            return "get_user_details", {"user_id": call.scope.customer_id}
        if call.name == "get_order":
            return "get_order_details", {"order_id": args["order_id"]}
        if call.name == "cancel_order":
            return "cancel_pending_order", {k: args[k] for k in ("order_id", "reason")}
        raise ValueError("official_backend_has_no_receipt_lookup_or_action")

    def order(self, raw):
        # Official cancel refunds each existing payment entry; preserve that upstream
        # behavior, including modified orders, instead of substituting item totals.
        history = raw["payment_history"]
        cancellation_verified = False
        if raw["status"] == "cancelled":
            split = len(history) // 2
            original, refunds = history[:split], history[split:]
            if (
                not original
                or len(original) != len(refunds)
                or any(
                    refund != {**payment, "transaction_type": "refund"}
                    for payment, refund in zip(original, refunds)
                )
            ):
                payments = [p for p in history if p["transaction_type"] == "payment"]
            else:
                cancellation_verified = True
                payments = original
        elif raw["status"] == "pending":
            payments = history
        else:
            payments = [p for p in history if p["transaction_type"] == "payment"]
        amount = sum((Decimal(str(p["amount"])) for p in payments), Decimal(0))
        return {
            "id": raw["order_id"],
            "customer_id": raw["user_id"],
            "status": raw["status"],
            "version": digest(raw),
            "amount": format(amount, ".2f"),
            "payment_method": ",".join(p["payment_method_id"] for p in payments),
            "official_observation": raw,
            "cancellation_verified": cancellation_verified,
        }

    def outcome(self, call, raw, error=False):
        if error:
            return ToolOutcome(
                call_id=call.call_id,
                status="unknown" if call.name == "cancel_order" else "rejected",
                data={"error": str(raw)},
            )
        try:
            if call.name == "verify_identity":
                if not isinstance(raw, str) or not raw:
                    raise ValueError("invalid_identity_observation")
                data = {"customer_id": raw}
            elif call.name == "list_orders":
                if raw["user_id"] != call.scope.customer_id:
                    raise ValueError("foreign_customer")
                data = {
                    "orders": [
                        {"id": id_, "status": "not_read", "amount": "not_read"}
                        for id_ in raw["orders"]
                    ]
                }
            else:
                data = self.order(raw)
                if data["customer_id"] != call.scope.customer_id:
                    raise ValueError("foreign_order")
                if data["id"] != call.arguments["order_id"]:
                    raise ValueError("order_id_mismatch")
                if call.name == "cancel_order":
                    if (
                        data["status"] != "cancelled"
                        or not data["cancellation_verified"]
                    ):
                        raise ValueError("write_not_verified")
                    amount = Decimal(data["amount"])
                    # This is an observed write result, not an upstream idempotency receipt.
                    data = {
                        "operation_id": call.operation_id,
                        "status": "committed",
                        "business_object_ref": data["id"],
                        "business_object_version": data["version"],
                        "source": "official_tool_message",
                        "idempotency_supported": False,
                        "result": {
                            "refund_amount": format(amount, ".2f"),
                            "refund_status": "official_policy",
                        },
                    }
            return ToolOutcome(call_id=call.call_id, status="ok", data=data)
        except (KeyError, TypeError, ValueError) as error:
            return ToolOutcome(
                call_id=call.call_id,
                status="unknown" if call.name == "cancel_order" else "rejected",
                data={"error": str(error)},
            )

    def public_reply(self, state, text):
        p = state.proposal
        if state.status == "waiting_confirmation" and p:
            return f"Cancel order {p['arguments']['order_id']} because {p['arguments']['reason']}. Refund {p['amount']} to original payment methods {p['payment_method']}. Gift cards are credited immediately; other refunds take 5–7 business days. Please confirm yes or no."
        if state.status == "completed" and state.result:
            order = state.result["order"]
            return f"Order {order['id']} is cancelled, verified by an official tool response and order readback. Refund amount {order['amount']}; gift cards are credited immediately, other methods take 5–7 business days."
        if state.status == "unknown":
            return "The operation outcome is uncertain. I will not retry the write automatically."
        if state.status in {"error", "budget_exhausted", "cancelled", "rejected"}:
            return (
                "The request could not be completed safely. No new operation will be submitted. "
                + text
            )
        evidence = state.active_request.get("evidence", {})
        if evidence.get("name") == "get_order":
            d = evidence["data"]
            return f"Order {d['id']}: {d['status']}, amount {d['amount']}."
        if evidence.get("name") == "list_orders":
            return "Your order IDs: " + ", ".join(
                o["id"] for o in evidence["data"]["orders"]
            )
        if p and p["status"] == "withdrawn":
            return "The cancellation proposal has been withdrawn."
        if state.scope.customer_id:
            return "Identity verified. Please provide the order ID and cancellation reason (no longer needed or ordered by mistake)."
        return "Please provide your email, or full name and zip code, to verify your identity."
