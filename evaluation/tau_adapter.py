"""Native HalfDuplexAgent. No Task fields are read, including its ID."""

import asyncio
import json
import subprocess
from pathlib import Path
from pydantic import BaseModel
import tau2
from tau2.agent.base_agent import HalfDuplexAgent
from tau2.data_model.message import (
    AssistantMessage,
    UserMessage,
    ToolMessage,
    MultiToolMessage,
    ToolCall as TauToolCall,
)
from servora.contracts import Scope, VersionSet, RunInput, uid, digest
from servora.state.store import StateStore, Conflict
from servora.skills.registry import SkillRegistry
from servora.runtime.loop import Harness
from servora.runtime.provider import ScriptedProvider
from servora.runtime.budget import Budget
from servora.domains.retail.tau import TauRetailDomain, TAU_COMMIT


def verify_checkout():
    root = Path(tau2.__file__).resolve().parents[2]
    head = subprocess.check_output(
        ["git", "-C", str(root), "rev-parse", "HEAD"], text=True
    ).strip()
    if head != TAU_COMMIT:
        raise ValueError("tau_commit_mismatch")
    if subprocess.check_output(
        ["git", "-C", str(root), "status", "--porcelain", "--untracked-files=no"],
        text=True,
    ).strip():
        raise ValueError("tau_tracked_source_modified")
    return root


class TauAgentState(BaseModel):
    run_id: str
    scope: Scope


class ServoraTauAgent(HalfDuplexAgent[TauAgentState]):
    def __init__(
        self, tools, domain_policy, root, provider=None, budget=None, task=None
    ):
        verify_checkout()
        super().__init__(tools=tools, domain_policy=domain_policy)
        # Deliberately do not retain task. Only public tool schemas and policy cross boundary.
        self.root = Path(root)
        self.root.mkdir(parents=True, exist_ok=True)
        self.store = StateStore(self.root / "state.sqlite3")
        self.skills = SkillRegistry(archive=self.root / "skill-snapshots")
        self.domain = TauRetailDomain()
        self.harness = Harness(
            self.store,
            provider or ScriptedProvider(),
            self.skills,
            uid(),
            budget or Budget(context_limit=64000),
            domain=self.domain,
        )
        self.harness.compiler.policy = domain_policy
        self.runner = asyncio.Runner()
        self.manifest = {
            "tau_commit": TAU_COMMIT,
            "policy_hash": digest(domain_policy),
            "tool_schema_hash": digest([t.openai_schema for t in tools]),
            "scope": "query/cancel only; scripted interface checks are not benchmark scores",
        }
        (self.root / "manifest.json").write_text(json.dumps(self.manifest, indent=2))

    def get_init_state(self, message_history=None):
        scope = Scope(
            tenant_id="tau-retail", actor_id=uid(), conversation_id=uid(), case_id=uid()
        )
        state = self.store.create(
            scope,
            VersionSet(
                domain="tau-retail",
                policy=self.domain.policy_version,
                skills=self.skills.pin(),
                model_config_version=self.harness.provider.model,
                tool_schema=self.manifest["tool_schema_hash"],
            ),
            model_config_snapshot={
                "model": self.harness.provider.model,
                "temperature": 0,
                "version": "phase02-v1",
                "budget": vars(self.harness.budget),
            },
        )
        self.harness.ledger.freeze(state.run_id)
        if message_history:
            # History is evidence only: never restore identity or approval from imported text.
            for msg in message_history:
                if isinstance(msg, UserMessage) and not msg.tool_calls:
                    state.messages.append(
                        {"role": "user", "content": msg.content or ""}
                    )
                elif isinstance(msg, AssistantMessage) and not msg.tool_calls:
                    state.messages.append(
                        {"role": "assistant", "content": msg.content or ""}
                    )
                else:
                    raise ValueError(
                        "initial_tool_history_requires_explicit_recovery_not_replay"
                    )
            self.harness.save(state, ("history_imported", {"read_only": True}))
        return TauAgentState(run_id=state.run_id, scope=scope)

    def generate_next_message(self, message, state):
        current = self.store.load(state.run_id, state.scope)
        if isinstance(message, MultiToolMessage):
            if len(message.tool_messages) != 1:
                raise ValueError("single_tool_protocol")
            message = message.tool_messages[0]
        if isinstance(message, ToolMessage):
            if (
                not current.pending
                or current.pending.call_id != message.id
                or message.requestor != "assistant"
            ):
                raise ValueError("tool_message_mismatch")
            try:
                raw = json.loads(message.content or "null")
            except json.JSONDecodeError:
                raw = message.content
            outcome = self.domain.outcome(current.pending, raw, message.error)
            event = RunInput(
                event_id=uid(), kind="tool_results", payload=outcome.model_dump()
            )
        elif (
            isinstance(message, UserMessage)
            and not message.tool_calls
            and not message.is_audio
        ):
            text = message.content or ""
            if (
                current.proposal
                and current.proposal["status"] == "displayed"
                and text.strip().lower().rstrip(".!")
                in {"yes", "confirm", "yes, please", "确认"}
            ):
                event = RunInput(
                    event_id=uid(),
                    kind="approval",
                    payload={"proposal": current.proposal},
                    expected_version=current.version,
                )
            elif (
                current.proposal
                and current.proposal["status"] == "displayed"
                and text.strip().lower() in {"no", "stop", "撤回", "不要"}
            ):
                event = RunInput(event_id=uid(), kind="cancel")
            else:
                event = RunInput(
                    event_id=uid(), kind="user_message", payload={"text": text}
                )
        else:
            raise ValueError("unsupported_agent_input")
        try:
            step = self.runner.run(
                self.harness.advance(state.run_id, event, scope=state.scope)
            )
        except Conflict as error:
            return AssistantMessage(
                role="assistant",
                content="The request is stale or unavailable. Please refresh the proposal. "
                + str(error),
            ), state
        if step.tool_calls:
            call = step.tool_calls[0]
            name, args = self.domain.tool(call)
            return AssistantMessage(
                role="assistant",
                tool_calls=[TauToolCall(id=call.call_id, name=name, arguments=args)],
            ), state
        return AssistantMessage(
            role="assistant", content=step.public_reply or "No response."
        ), state

    def stop(self, message=None, state=None):
        self.runner.close()


def create_agent(tools, domain_policy, llm=None, llm_args=None, task=None, **kwargs):
    # Factory signature matches pinned tau runner; task never passed into prompts or IDs.
    import tempfile

    if llm not in (None, "scripted-v1"):
        raise ValueError("real_provider_requires_explicit_configured_factory")
    return ServoraTauAgent(
        tools, domain_policy, root=tempfile.mkdtemp(prefix="servora-tau-"), task=None
    )
