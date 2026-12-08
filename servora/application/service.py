"""API/CLI driver of shared core. Single worker serializes each run; SQLite CAS guards commits."""

import asyncio
import os
from pathlib import Path
from servora.contracts import RunInput, VersionSet, ToolCall, ToolOutcome, digest, uid
from servora.state.store import StateStore, Conflict
from servora.state.locking import run_lock
from servora.skills.registry import SkillRegistry
from servora.runtime.loop import Harness
from servora.runtime.provider import ScriptedProvider
from servora.tools.mcp_backend import MCPBackend
from servora.domains.retail.store import RetailStore
from servora.domains.retail.actions import WRITE_TOOLS, SCHEMAS


class ApplicationService:
    def __init__(
        self,
        root,
        provider=None,
        budget=None,
        knowledge_embedding="hash",
        retrieval_mode="dense",
        multi_agent=False,
    ):
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        secret_path = self.root / "signing-secret"
        try:
            fd = os.open(secret_path, os.O_CREAT | os.O_EXCL | os.O_WRONLY, 0o600)
            with os.fdopen(fd, "w") as f:
                f.write(uid() + uid())
        except FileExistsError:
            pass
        self.secret = secret_path.read_text()
        self.store = StateStore(self.root / "state.sqlite3")
        self.business_path = self.root / "retail.sqlite3"
        RetailStore(self.business_path, self.secret)
        self.skills = SkillRegistry(archive=self.root / "skill-snapshots")
        self.provider = provider or ScriptedProvider()
        self.harness = Harness(
            self.store, self.provider, self.skills, self.secret, budget
        )
        if knowledge_embedding not in {"hash", "minilm"}:
            raise ValueError("unknown_knowledge_embedding")
        from servora.memory.service import MemoryService
        from servora.knowledge.service import KnowledgeService
        from servora.knowledge.retrieval import (
            LazyChromaIndex,
            HashEmbedding,
            CachedMiniLMEmbedding,
        )
        from servora.tools.knowledge import KnowledgeTools, TOOLS

        self.memory = MemoryService(
            self.root / "memory.sqlite3",
            self.store,
            LazyChromaIndex(
                self.root / "memory-index", HashEmbedding(), "servora-memory"
            ),
        )
        self.knowledge = KnowledgeService(
            self.root / "knowledge.sqlite3",
            LazyChromaIndex(
                self.root / "knowledge-index",
                (
                    HashEmbedding()
                    if knowledge_embedding == "hash"
                    else CachedMiniLMEmbedding()
                ),
            ),
            mode=retrieval_mode,
        )
        self.harness.knowledge_tools = KnowledgeTools(self.knowledge, self.memory)
        self.harness.compiler.memory = self.memory
        self.harness.compiler.extra_tools.extend(TOOLS)
        self.harness.compiler.extra_tools.append(
            {
                "name": "get_product",
                "description": "Read exact current product catalog, price/stock if available; never infer missing fields from memory or documents.",
                "input_schema": {
                    "type": "object",
                    "properties": {"product_id": {"type": "string"}},
                    "required": ["product_id"],
                    "additionalProperties": False,
                },
            }
        )
        self.harness.compiler.extra_tools.extend(
            [
                {
                    "name": "get_user",
                    "description": "Read authenticated profile, payment methods and default address",
                    "input_schema": {
                        "type": "object",
                        "properties": {},
                        "additionalProperties": False,
                    },
                },
                {
                    "name": "prepare_operation",
                    "description": "Quote action after loading its matching skill. Collect every item before one-shot modify/exchange; never commits.",
                    "input_schema": {
                        "oneOf": [
                            {
                                "type": "object",
                                "properties": {
                                    "action": {"const": action},
                                    "arguments": schema,
                                },
                                "required": ["action", "arguments"],
                                "additionalProperties": False,
                            }
                            for action, schema in SCHEMAS.items()
                        ]
                    },
                },
            ]
        )
        self.backend = MCPBackend(self.business_path, self.secret)
        from servora.agents.coordinator import Coordinator, RoleTask
        from servora.contracts import DraftReply
        from servora.agents.understanding import UnderstandingResult

        self.harness.coordinator = Coordinator(
            self.harness.gateway, self.backend, enabled=True
        )
        self.multi_agent = multi_agent
        self.harness.compiler.extra_tools.extend(
            [
                {
                    "name": "propose_goals",
                    "description": "Propose source-quoted goal deltas and entity references for the current user turn. Candidates cannot authorize writes or completion; preserve every other goal.",
                    "input_schema": UnderstandingResult.model_json_schema(),
                },
                {
                    "name": "publish_answer",
                    "description": "Publish structured business claims after deterministic verification; one revision at most",
                    "input_schema": DraftReply.model_json_schema(),
                },
                {
                    "name": "handoff_to_human",
                    "description": "Create a real sandbox handoff for unsupported or unresolved service; not resolution",
                    "input_schema": {
                        "type": "object",
                        "properties": {"reason": {"type": "string", "minLength": 1}},
                        "required": ["reason"],
                        "additionalProperties": False,
                    },
                },
            ]
        )
        self.harness.compiler.extra_tools.append(
            {
                "name": "delegate_reads",
                "description": "Only independent read tasks, at most two specialists, one level, shared budget. Simple requests stay primary.",
                "input_schema": {
                    "type": "object",
                    "properties": {
                        "tasks": {
                            "type": "array",
                            "maxItems": 2,
                            "minItems": 1,
                            "items": RoleTask.model_json_schema(),
                        }
                    },
                    "required": ["tasks"],
                    "additionalProperties": False,
                },
            }
        )
        self.locks = {}

    def create(self, scope, run_id=None):
        state = self.store.create(
            scope,
            VersionSet(
                skills=self.skills.pin(),
                index=self.knowledge.index.version,
                model_config_version=self.provider.model,
            ),
            run_id,
            model_config_snapshot={
                "model": self.provider.model,
                "temperature": 0,
                "version": "phase02-v1",
                "budget": vars(self.harness.budget),
                "knowledge": {
                    "mode": self.knowledge.mode,
                    "embedding": self.knowledge.index.version,
                },
                "memory_enabled": self.harness.compiler.memory_enabled,
                "multi_agent_enabled": self.multi_agent,
            },
        )
        self.harness.ledger.freeze(state.run_id)
        return state

    async def message(self, run_id, scope, text, request_id, expected_version=None):
        return await self.submit(
            run_id,
            scope,
            RunInput(
                event_id=request_id,
                kind="user_message",
                payload={"text": text},
                expected_version=expected_version,
            ),
        )

    async def approve(self, run_id, scope, proposal, request_id, expected_version=None):
        return await self.submit(
            run_id,
            scope,
            RunInput(
                event_id=request_id,
                kind="approval",
                payload={"proposal": proposal},
                expected_version=expected_version,
            ),
        )

    async def submit(self, run_id, scope, event):
        if event.kind == "cancel":
            intent = self.store.reserve_cancel(
                run_id,
                scope,
                event,
                digest({"kind": event.kind, "payload": event.payload}),
            )
            if "receipt" in intent:
                return intent["receipt"]
            if intent["operation_id"]:
                from servora.contracts import Scope

                withdrawal = await self.backend.execute(
                    ToolCall(
                        name="withdraw_operation",
                        scope=Scope.model_validate(intent["scope"]),
                        arguments={"operation_id": intent["operation_id"]},
                    )
                )
                if withdrawal.status != "ok":
                    raise Conflict(
                        "withdrawal outcome unknown; reconcile original operation"
                    )
            current = self.store.load(run_id, scope)
            # Goal-targeted cancellation does not cancel independent goals/model work.
            if (
                not event.payload.get("goal_id")
                and current.active_request
                and not current.pending
            ):
                self.harness.gateway.cancel_run(run_id)
            event = event.model_copy(update={"expected_version": None})
        async with self.locks.setdefault(run_id, asyncio.Lock()), asyncio.timeout(
            120
        ), run_lock(self.root, run_id):
            payload_hash = digest({"kind": event.kind, "payload": event.payload})
            receipt = self.store.get_receipt(
                run_id, scope, event.event_id, payload_hash
            )
            if receipt:
                return receipt
            # Validation conflicts must not leave an active request that blocks legitimate requests.
            state = self.store.load(run_id, scope)
            if event.kind in {"resume", "cancel"} and state.active_request:
                active = state.active_request
                original = RunInput(
                    event_id=active["id"],
                    kind=active["kind"],
                    payload=active["payload"],
                )
                await self._drive(run_id, scope, original, recovering=True)
                state = self.store.load(run_id, scope)
            recovering = bool(
                state.active_request
                and state.active_request["id"] == event.event_id
                and state.active_request["hash"] == payload_hash
            )
            if event.kind == "approval" and not recovering:
                self.validate_approval(state, event)
            return await self._drive(run_id, scope, event, recovering)

    @staticmethod
    def validate_approval(state, event):
        p = state.proposal
        supplied = event.payload.get("proposal", {})
        keys = (
            "action",
            "goal_id",
            "effects",
            "before",
            "after",
            "dependencies",
            "id",
            "version",
            "arguments",
            "arguments_hash",
            "object_version",
            "policy_version",
            "display_event",
            "expires_at",
            "operation_id",
            "scope",
            "amount",
            "payment_method",
        )
        if (
            not p
            or any(p.get(k) != supplied.get(k) for k in keys)
            or p["status"] not in ("displayed", "completed")
        ):
            raise Conflict("proposal binding mismatch or stale proposal")
        import time

        if p["status"] == "displayed" and p["expires_at"] < time.time():
            raise Conflict("proposal expired")

    async def _drive(self, run_id, scope, event, recovering=False):
        state = self.store.load(run_id, scope)
        payload_hash = digest({"kind": event.kind, "payload": event.payload})
        if recovering and state.pending and state.pending.name in WRITE_TOOLS:
            original = state.pending
            lookup = ToolCall(
                name="lookup_operation",
                scope=original.scope,
                arguments={"operation_id": original.operation_id},
            )
            found = await self.backend.execute(lookup)
            self.harness.save(
                state,
                ("reconcile_call", lookup.model_dump()),
                ("reconcile_result", found.model_dump()),
            )
            receipt = found.data.get("receipt") if found.status == "ok" else None
            outcome = ToolOutcome(
                call_id=original.call_id,
                status="ok" if receipt else "unknown",
                data=receipt or {"error": "receipt_not_found_no_retry"},
            )
            step = await self.harness.advance(
                run_id,
                RunInput(
                    event_id=uid(),
                    kind="tool_results",
                    payload=outcome.model_dump(),
                ),
                scope=scope,
            )
        else:
            step = await self.harness.advance(run_id, event, scope=scope)
        async with asyncio.timeout(120):
            while step.tool_calls:
                call = step.tool_calls[0]
                # A replay of an unfinished write must reconcile, never blindly redispatch.
                outcome = await self.backend.execute(call)
                step = await self.harness.advance(
                    run_id,
                    RunInput(
                        event_id=uid(),
                        kind="tool_results",
                        payload=outcome.model_dump(),
                    ),
                    scope=scope,
                )
        return self.store.get_receipt(run_id, scope, event.event_id, payload_hash)
