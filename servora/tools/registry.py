"""Trusted local capability registry. Remote MCP annotations never change authority/retries."""

from servora.contracts import ToolSpec
from servora.domains.retail.actions import WRITE_TOOLS
from pathlib import Path
import json


def specs():
    schemas = json.loads(Path(__file__).with_name("retail-schema.json").read_text())
    return {
        name: ToolSpec(
            name=name,
            input_schema=schema,
            side_effect=(
                "idempotent_write"
                if name in WRITE_TOOLS | {"withdraw_operation", "verify_identity"}
                else "read"
            ),
            required_scope=(
                "identity_proof" if name == "verify_identity" else "customer"
            ),
            retry_policy="never",
        )
        for name, schema in schemas.items()
    }


def classify_error(name, error, dispatched):
    if not dispatched:
        return "rejected", "pre_dispatch_validation"
    if name in WRITE_TOOLS | {"withdraw_operation"}:
        return "unknown", "write_outcome_unknown"
    return "error", "read_transport_failure"
