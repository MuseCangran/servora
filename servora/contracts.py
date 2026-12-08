"""Versioned wire contracts. Money is a decimal string; facts never live in memory summaries."""

import hashlib
import json
from datetime import datetime, timezone
from typing import Literal
from uuid import uuid4
from pydantic import BaseModel, ConfigDict, Field, PrivateAttr


def uid():
    return str(uuid4())


def now():
    return datetime.now(timezone.utc).isoformat()


def canonical(value):
    return json.dumps(value, ensure_ascii=False, sort_keys=True, separators=(",", ":"))


def digest(value):
    return hashlib.sha256(canonical(value).encode()).hexdigest()


class Contract(BaseModel):
    model_config = ConfigDict(extra="forbid")


class Scope(Contract):
    tenant_id: str
    actor_id: str
    conversation_id: str
    case_id: str
    customer_id: str | None = None

    def identity_key(self):
        return canonical(self.model_dump(exclude={"customer_id", "case_id"}))

    def key(self):
        return canonical(self.model_dump(exclude={"customer_id"}))


class VersionSet(Contract):
    domain: str = "retail-v1"
    policy: str = "retail-cancel-v1"
    skills: dict[str, str] = Field(default_factory=dict)
    prompt: str = "primary-v1"
    tool_schema: str = "retail-v1"
    index: str = "none"
    model_config_version: str = "scripted-v1"
    state_schema: int = 1


class GoalState(Contract):
    goal_id: str = Field(default_factory=uid)
    action: str = ""
    subject_ref: str = ""
    request_text_ref: str = ""
    constraints: dict = Field(default_factory=dict)
    status: str = "pending"
    evidence_refs: list[str] = Field(default_factory=list)
    version: int = 1


class ToolCall(Contract):
    call_id: str = Field(default_factory=uid)
    name: str
    arguments: dict
    scope: Scope
    operation_id: str | None = None


class ToolOutcome(Contract):
    call_id: str
    status: Literal["ok", "rejected", "error", "unknown"]
    data: dict = Field(default_factory=dict)
    evidence_refs: list[str] = Field(default_factory=list)
    retry_safe: bool = False
    receipt_ref: str | None = None
    elapsed_ms: float = 0


class RunInput(Contract):
    event_id: str
    kind: Literal["user_message", "approval", "tool_results", "cancel", "resume"]
    payload: dict = Field(default_factory=dict)
    expected_version: int | None = None


class Event(Contract):
    event_id: str = Field(default_factory=uid)
    run_id: str
    seq: int
    kind: str
    timestamp: str = Field(default_factory=now)
    scope: Scope
    payload: dict
    parent_span_id: str | None = None
    span_id: str | None = None
    turn_id: str | None = None
    role: str = "primary"
    goal_ids: list[str] = Field(default_factory=list)
    versions: dict = Field(default_factory=dict)


class Usage(Contract):
    input_tokens: int = Field(default=0, ge=0)
    output_tokens: int = Field(default=0, ge=0)
    cache_read_tokens: int = Field(default=0, ge=0)
    cache_write_tokens: int = Field(default=0, ge=0)
    price_version: str | None = None
    estimated_cost: str | None = None


class ModelRequest(Contract):
    model: str
    config: dict = Field(default_factory=dict)
    system: str
    messages: list[dict]
    tools: list[dict]
    output_limit: int = 512


class ModelReply(Contract):
    _billing_span_id: str | None = PrivateAttr(default=None)
    text: str = ""
    tool_calls: list[dict] = Field(default_factory=list)
    usage: Usage = Field(default_factory=Usage)
    finish_reason: str = "stop"


class ToolSpec(Contract):
    name: str
    input_schema: dict
    output_schema: dict = Field(default_factory=dict)
    side_effect: Literal["read", "idempotent_write", "non_idempotent_write"] = "read"
    required_scope: str = "customer"
    required_skill: str | None = None
    timeout: float = 15
    retry_policy: str = "never"


class OperationReceipt(Contract):
    operation_id: str
    status: str
    business_object_ref: str
    business_object_version: int
    result: dict
    committed_at: str


class RunState(Contract):
    _uncommitted_events: list = PrivateAttr(default_factory=list)
    run_id: str = Field(default_factory=uid)
    scope: Scope
    status: str = "waiting_user"
    goals: list[GoalState] = Field(default_factory=list)
    versions: VersionSet = Field(default_factory=VersionSet)
    last_seq: int = 0
    version: int = 0
    budget_id: str = Field(default_factory=uid)
    model_config_snapshot: dict = Field(
        default_factory=lambda: {"temperature": 0, "version": "phase02-v1"}
    )
    messages: list[dict] = Field(default_factory=list)
    loaded_skills: dict[str, dict] = Field(default_factory=dict)
    operations: dict[str, dict] = Field(default_factory=dict)
    proposal_history: list[dict] = Field(default_factory=list)
    handoffs: list[dict] = Field(default_factory=list)
    proposal: dict | None = None
    pending: ToolCall | None = None
    active_request: dict | None = None
    result: dict | None = None
    public_reply: str = ""
    public_evidence_refs: list[dict] = Field(default_factory=list)
    usage: dict = Field(
        default_factory=lambda: {
            "model_calls": 0,
            "tool_calls": 0,
            "input_tokens": 0,
            "output_tokens": 0,
        }
    )
    # Summaries/preferences have separate interfaces and cannot supply customer binding or facts.
    summary_refs: list[str] = Field(default_factory=list)
    memory_refs: list[str] = Field(default_factory=list)


class StepResult(Contract):
    run_id: str
    status: str
    public_reply: str | None = None
    tool_calls: list[ToolCall] = Field(default_factory=list)
    events: list[dict] = Field(default_factory=list)
    state_version: int


class EvidenceRef(Contract):
    evidence_id: str = Field(default_factory=uid)
    source_kind: str
    source_id: str
    version: str
    location: str
    observed_at: str = Field(default_factory=now)
    content_hash: str
    scope: Scope


class ArtifactRef(Contract):
    artifact_id: str = Field(default_factory=uid)
    content_hash: str
    media_type: str
    size: int
    scope: Scope


class GoalVerdict(Contract):
    goal_id: str
    status: str
    reason: str
    evidence_refs: list[str] = Field(default_factory=list)


class DraftReply(Contract):
    text: str
    claims: list[dict] = Field(default_factory=list)
    covered_goal_ids: list[str] = Field(default_factory=list)


class VerificationResult(Contract):
    passed: bool
    violations: list[str] = Field(default_factory=list)
    safe_facts: list[dict] = Field(default_factory=list)
    uncovered_goal_ids: list[str] = Field(default_factory=list)
