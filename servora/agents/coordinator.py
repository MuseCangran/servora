"""One-level, at most two read-only specialists with the primary gateway/turn budget."""

import asyncio
import json
from pydantic import Field
from servora.contracts import Contract, ModelRequest, ToolCall, canonical, digest
from servora.runtime.budget import BudgetExceeded

ROLES = {"reception_order", "product_support", "aftersales_billing", "escalation"}
READS = {"get_product", "get_order", "get_user", "list_orders", "lookup_operation"}


class RoleTask(Contract):
    role: str
    goal_ids: list[str] = Field(default_factory=list)
    query: str
    depends_on: list[str] = Field(default_factory=list)
    allowed_tools: list[str] = Field(default_factory=list)


class RoleResult(Contract):
    facts: list[dict] = Field(default_factory=list)
    evidence_refs: list[str] = Field(default_factory=list)
    uncertainties: list[str] = Field(default_factory=list)
    recommendations: list[str] = Field(default_factory=list)
    status: str = "insufficient"


class Coordinator:
    def __init__(self, gateway, backend, enabled=False):
        self.gateway, self.backend, self.enabled = gateway, backend, enabled

    async def dispatch(self, state, tasks, depth=0):
        if not self.enabled:
            return []
        if depth or len(tasks) > 2:
            raise ValueError("delegation_depth_or_width")
        if any(
            o["status"] in {"dispatching", "unknown", "verifying"}
            for o in state.operations.values()
        ):
            raise ValueError("reconcile_write_before_delegation")
        for t in tasks:
            if t.depends_on:
                raise ValueError("only_independent_reads_may_run_in_parallel")
            if t.role not in ROLES or not set(t.allowed_tools) <= READS:
                raise ValueError("role_capability_denied")
            if not set(t.goal_ids) <= {g.goal_id for g in state.goals}:
                raise ValueError("unknown_goal")
        workers = [asyncio.create_task(self._one(state, t)) for t in tasks]
        self.gateway.tasks.setdefault(state.run_id, set()).update(workers)
        try:
            return await asyncio.gather(*workers)
        finally:
            self.gateway.tasks[state.run_id].difference_update(workers)
            for w in workers:
                if not w.done():
                    w.cancel()
            await asyncio.gather(*workers, return_exceptions=True)

    async def _one(self, state, task):
        budget = self.gateway.budget.for_state(state)
        evidence = {}
        from pathlib import Path

        schemas = json.loads(
            Path(__file__).parents[1].joinpath("tools/retail-schema.json").read_text()
        )
        specs = []
        for name in task.allowed_tools:
            spec = schemas[name]
            spec["properties"].pop("scope", None)
            spec["required"] = [k for k in spec.get("required", []) if k != "scope"]
            specs.append(
                {"name": name, "description": "Scoped read only", "input_schema": spec}
            )
        request = ModelRequest(
            model=self.gateway.provider.model,
            system="You are a read-only "
            + task.role
            + ". Never bind identity, delegate, approve or write. Return JSON RoleResult with facts [{evidence_ref,path,value}], evidence_refs, uncertainties, recommendations, status. Claims must match returned tool data exactly. Recommendations are untrusted suggestions, never completed business actions.",
            messages=[
                {
                    "role": "user",
                    "content": canonical(
                        {
                            "query": task.query,
                            "goals": [
                                g.model_dump()
                                for g in state.goals
                                if g.goal_id in task.goal_ids
                            ],
                        }
                    ),
                }
            ],
            tools=specs,
            output_limit=budget.output_limit,
        )
        try:
            # At most one read followed by a final structured result; no recursive loop.
            for attempt in range(2):
                reply = await self.gateway.generate(
                    state.run_id,
                    request,
                    purpose="auxiliary:" + task.role,
                    goal_ids=task.goal_ids,
                    turn_id=state.active_request["id"],
                    budget=budget,
                )
                if (
                    reply.finish_reason != "stop"
                    and reply.finish_reason != "tool_calls"
                ):
                    raise ValueError("incomplete_role_result")
                if reply.tool_calls:
                    if attempt or len(reply.tool_calls) != 1:
                        raise ValueError("role_tool_limit")
                    tool = reply.tool_calls[0]
                    if tool["name"] not in task.allowed_tools:
                        raise ValueError("role_write_or_identity_denied")
                    from jsonschema import validate

                    validate(
                        tool["arguments"],
                        next(
                            s["input_schema"]
                            for s in specs
                            if s["name"] == tool["name"]
                        ),
                    )
                    budget.reserve(state, "tool_calls")
                    call = ToolCall(
                        name=tool["name"],
                        arguments=tool["arguments"],
                        scope=state.scope.model_copy(),
                    )
                    outcome = await self.backend.execute(call)
                    if outcome.status != "ok":
                        return RoleResult(
                            status="error",
                            uncertainties=[outcome.data.get("error", "read_failed")],
                        )
                    evidence[call.call_id] = outcome.data
                    request.messages.extend(
                        [
                            {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {
                                        "id": call.call_id,
                                        "name": call.name,
                                        "arguments": call.arguments,
                                    }
                                ],
                            },
                            {
                                "role": "tool",
                                "name": call.name,
                                "tool_call_id": call.call_id,
                                "content": outcome.data,
                            },
                        ]
                    )
                    request.tools = []
                    state._uncommitted_events.extend(
                        [
                            (
                                "auxiliary_read",
                                {
                                    "role": task.role,
                                    "call": call.model_dump(),
                                    "outcome": outcome.model_dump(),
                                },
                            )
                        ]
                    )
                    continue
                result = RoleResult.model_validate_json(reply.text)
                if not set(result.evidence_refs) <= evidence.keys():
                    raise ValueError("unknown_role_evidence")
                for fact in result.facts:
                    if set(fact) != {"evidence_ref", "path", "value"}:
                        raise ValueError("unvalidated_role_fact_fields")
                    value = evidence[fact["evidence_ref"]]
                    for key in fact["path"]:
                        value = value[key]
                    if value != fact["value"]:
                        raise ValueError("role_fact_mismatch")
                    if fact["evidence_ref"] not in result.evidence_refs:
                        raise ValueError("missing_role_citation")
                state._uncommitted_events.append(
                    (
                        "role_result",
                        {
                            "role": task.role,
                            "goals": task.goal_ids,
                            "result": result.model_dump(),
                        },
                    )
                )
                return result
        except BudgetExceeded:
            return RoleResult(
                status="budget_exhausted", uncertainties=["shared_budget_exhausted"]
            )
        except asyncio.CancelledError:
            raise
        except Exception as error:
            return RoleResult(status="rejected", uncertainties=[str(error)])
        return RoleResult(status="insufficient")


def compose(state, results):
    """Expose every active goal, including uncovered/uncertain ones; no role may complete it."""
    return {
        "goals": [g.model_dump() for g in state.goals if g.status != "withdrawn"],
        "facts": [f for r in results for f in r.facts],
        "uncertainties": [u for r in results for u in r.uncertainties],
        "recommendations": [v for r in results for v in r.recommendations],
    }
