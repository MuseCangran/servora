"""Same official MCP SDK as inherited tooling/mcp_client.py; uncached writes and scoped calls."""

import asyncio
import json
import os
import sys
import time
from pathlib import Path
from mcp import ClientSession, StdioServerParameters
from mcp.client.stdio import stdio_client
from jsonschema import validate
from servora.contracts import ToolOutcome, digest

from servora.domains.retail.actions import WRITE_TOOLS
from servora.tools.registry import specs, classify_error

NAMES = {
    "get_user",
    "prepare_operation",
    "execute_operation",
    "withdraw_operation",
    "get_product",
    "verify_identity",
    "get_order",
    "list_orders",
    "prepare_cancel",
    "cancel_order",
    "lookup_operation",
}


class MCPBackend:
    def __init__(self, path, secret, timeout=15):
        self.path, self.secret, self.timeout = str(path), secret, timeout
        self.schema_path = Path(__file__).with_name("retail-schema.json")

    async def execute(self, call):
        start = time.monotonic()
        outcome = await self._execute(call)
        outcome.elapsed_ms = round((time.monotonic() - start) * 1000, 2)
        return outcome

    async def _execute(self, call):
        if call.name not in NAMES:
            return ToolOutcome(
                call_id=call.call_id, status="rejected", data={"error": "unknown_tool"}
            )
        started = time.monotonic()
        dispatched = False
        registry = specs()
        try:
            async with asyncio.timeout(self.timeout):
                params = StdioServerParameters(
                    command=sys.executable,
                    args=["-m", "servora.domains.retail.mcp_server"],
                    cwd=str(Path(__file__).parents[2]),
                    env={
                        "PATH": os.environ.get("PATH", ""),
                        "SERVORA_BUSINESS_DB": self.path,
                        "SERVORA_SIGNING_SECRET": self.secret,
                    },
                )
                async with stdio_client(params) as (read, write):
                    async with ClientSession(read, write) as session:
                        await session.initialize()
                        catalog = await session.list_tools()
                        schemas = {t.name: t.inputSchema for t in catalog.tools}
                        if not self.schema_path.exists() or digest(schemas) != digest(
                            json.loads(self.schema_path.read_text())
                        ):
                            return ToolOutcome(
                                call_id=call.call_id,
                                status="rejected",
                                data={"error": "schema_drift"},
                            )
                        args = {**call.arguments, "scope": call.scope.model_dump()}
                        validate(args, schemas[call.name])
                        # Trust the pinned local registry, never readOnlyHint/idempotentHint.
                        validate(args, registry[call.name].input_schema)
                        dispatched = True
                        result = await session.call_tool(call.name, args)
                        if result.isError:
                            return ToolOutcome(
                                call_id=call.call_id,
                                status=(
                                    "unknown"
                                    if call.name in WRITE_TOOLS
                                    or call.name == "withdraw_operation"
                                    else "error"
                                ),
                                data={"error": "mcp_tool_error"},
                            )
                        payload = result.structuredContent
                        if payload is None:
                            payload = json.loads(result.content[0].text)
                        return ToolOutcome(
                            call_id=call.call_id,
                            status=payload["status"],
                            data=payload["data"],
                            receipt_ref=call.operation_id,
                        )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            status, category = classify_error(call.name, error, dispatched)
            return ToolOutcome(
                call_id=call.call_id,
                status=status,
                data={
                    "category": category,
                    "error": type(error).__name__,
                    "elapsed_ms": round((time.monotonic() - started) * 1000),
                },
            )
