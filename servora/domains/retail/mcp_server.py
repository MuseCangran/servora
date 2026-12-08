"""Standard MCP stdio server. No model secrets are inherited by this process."""

import os
from mcp.server.fastmcp import FastMCP
from servora.contracts import Scope
from servora.domains.retail.store import RetailStore, Rejected

mcp = FastMCP("Servora retail sandbox")
store = RetailStore(
    os.environ["SERVORA_BUSINESS_DB"], os.environ["SERVORA_SIGNING_SECRET"]
)


def invoke(tool_name, scope, **kwargs):
    try:
        return {
            "status": "ok",
            "data": getattr(store, tool_name)(Scope.model_validate(scope), **kwargs),
        }
    except Rejected as error:
        return {"status": "rejected", "data": {"error": str(error)}}


@mcp.tool()
def get_product(scope: dict, product_id: str) -> dict:
    """Read current sandbox product catalog; absent price or stock remains unknown."""
    return invoke("get_product", scope, product_id=product_id)


@mcp.tool()
def verify_identity(
    scope: dict, email: str = "", name: str = "", zip_code: str = ""
) -> dict:
    """Authenticate by email or full name and zip; one customer per conversation."""
    return invoke("verify_identity", scope, email=email, name=name, zip_code=zip_code)


@mcp.tool()
def get_order(scope: dict, order_id: str) -> dict:
    """Read authenticated customer's order."""
    return invoke("get_order", scope, order_id=order_id)


@mcp.tool()
def list_orders(scope: dict) -> dict:
    """List authenticated customer's orders."""
    return invoke("list_orders", scope)


@mcp.tool()
def prepare_cancel(scope: dict, order_id: str, reason: str) -> dict:
    """Read current order and policy to quote a cancellation; no order mutation."""
    return invoke("prepare_cancel", scope, order_id=order_id, reason=reason)


@mcp.tool()
def cancel_order(
    scope: dict,
    operation_id: str,
    approval: dict,
    signature: str,
    order_id: str,
    reason: str,
) -> dict:
    """Commit a signed, explicitly approved cancellation idempotently."""
    return invoke(
        "cancel_order",
        scope,
        operation_id=operation_id,
        approval=approval,
        signature=signature,
        order_id=order_id,
        reason=reason,
    )


@mcp.tool()
def lookup_operation(scope: dict, operation_id: str) -> dict:
    """Read an operation receipt; never resubmit a write."""
    return invoke("lookup_operation", scope, operation_id=operation_id)


@mcp.tool()
def get_user(scope: dict) -> dict:
    """Read the authenticated user's versioned profile."""
    return invoke("get_user", scope)


@mcp.tool()
def prepare_operation(scope: dict, action: str, arguments: dict) -> dict:
    """Validate and quote one action without mutations; action-specific schemas enforced server-side."""
    return invoke("prepare_operation", scope, action=action, arguments=arguments)


@mcp.tool()
def execute_operation(
    scope: dict,
    operation_id: str,
    approval: dict,
    signature: str,
    action: str,
    arguments: dict,
) -> dict:
    """Commit a signed confirmed action atomically with its receipt."""
    return invoke(
        "execute_operation",
        scope,
        operation_id=operation_id,
        approval=approval,
        signature=signature,
        action=action,
        arguments=arguments,
    )


@mcp.tool()
def withdraw_operation(scope: dict, operation_id: str) -> dict:
    """Atomically withdraw before commit, or return the already committed receipt."""
    return invoke("withdraw_operation", scope, operation_id=operation_id)


if __name__ == "__main__":
    mcp.run(transport="stdio")
