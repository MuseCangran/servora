"""Shared half-duplex harness. It never calls the domain backend; tools are explicit boundaries."""

import time
import asyncio
import threading
from jsonschema import validate, ValidationError
from servora.contracts import (
    ToolCall,
    ToolOutcome,
    StepResult,
    GoalState,
    digest,
    uid,
    RunInput,
    canonical,
)
from servora.state.store import Conflict
from servora.runtime.budget import Budget, BudgetExceeded, BudgetLedger, ModelGateway
from servora.context.compiler import ContextCompiler
from servora.context.artifacts import ArtifactStore
from servora.domains.retail.store import sign
from servora.domains.retail.actions import WRITE_TOOLS, SKILLS
from servora.runtime import operations as ops


class Harness:
    def __init__(self, store, provider, skills, secret, budget=None, domain=None):
        self.store, self.provider, self.skills, self.secret = (
            store,
            provider,
            skills,
            secret,
        )
        self.domain = domain
        self.knowledge_tools = None
        self.budget = budget or Budget()
        self.ledger = BudgetLedger(
            store.path + ".budget",
            max_calls=self.budget.run_model_calls,
            max_tokens=self.budget.run_tokens,
            max_cost=self.budget.max_cost,
            prices=self.budget.prices,
            price_version=self.budget.price_version,
        )
        self.gateway = ModelGateway(provider, self.ledger, self.budget, context=self.model_context)
        self.compiler = ContextCompiler(
            store,
            skills,
            ArtifactStore(store.path + ".artifacts"),
            self.budget,
            provider.model,
            self.gateway,
        )

    def model_context(self, run_id):
        # Internal correlation only. This does not supply authorization to a model.
        import json
        with self.store.db() as db:
            state=json.loads(db.execute('SELECT state FROM runs WHERE id=?',(run_id,)).fetchone()[0])
        return {'case_id':state['scope']['case_id'],
                'conversation_id':state['scope']['conversation_id'],
                'goal_ids':[g['goal_id'] for g in state['goals']],
                'versions':state['versions']}

    async def internal_tool(self, state, name, args):
        """Drain local workers on cancellation; cancellation gates durable memory writes.

        A committed update is not rolled back by a later cancellation. No worker
        may persist new changes after the cancelled request has been finalized.
        """
        cancelled = threading.Event()

        def check():
            if cancelled.is_set() or self.ledger.is_cancelled(state.run_id):
                raise asyncio.CancelledError()

        def execute():
            if name == "answer_knowledge":
                with self.knowledge_tools.knowledge.publication_guard():
                    content = self.knowledge_tools.execute(
                        state, name, args, check_cancelled=check
                    )
                    check()
                    state.active_request["published_evidence"] = content["refs"]
                    self.save(state, ("publication_verified", content["verification"]))
                    return self.finish(state, content["publish"])
            return self.knowledge_tools.execute(
                state, name, args, check_cancelled=check
            )

        task = asyncio.current_task()
        self.gateway.tasks.setdefault(state.run_id, set()).add(task)
        worker = asyncio.create_task(asyncio.to_thread(execute))
        try:
            return await asyncio.shield(worker)
        except asyncio.CancelledError:
            cancelled.set()
            try:
                await worker
            except (Exception, asyncio.CancelledError):
                pass
            raise
        finally:
            self.gateway.tasks[state.run_id].discard(task)

    def save(self, state, *events):
        self.store.commit(state, state.version, [*state._uncommitted_events, *events])
        state._uncommitted_events.clear()

    def step(self, state):
        return StepResult(
            run_id=state.run_id,
            status=state.status,
            public_reply=state.public_reply,
            tool_calls=[state.pending] if state.pending else [],
            state_version=state.version,
        )

    def finish(self, state, text, status="waiting_user"):
        if status == "completed":
            status = ops.completion_status(state)
        state.status = status
        if self.domain:
            text = self.domain.public_reply(state, text)
        if state.goals and not self.domain:
            from servora.verification.business import safe_status

            text += "\n诉求状态：" + safe_status(state)
        state.public_reply = text
        state.public_evidence_refs = state.active_request.get("published_evidence", [])
        state.messages.append({"role": "assistant", "content": text})
        request = state.active_request
        response = {
            "run_id": state.run_id,
            "conv_id": state.scope.conversation_id,
            "request_id": request["id"],
            "response": text,
            "status": status,
            "proposal": state.proposal,
            "result": state.result,
            "state_version": state.version + 1,
            "agent_type": "primary",
            "agent_types": ["primary"],
            "intent": "retail",
            "escalated": status == "handed_off",
            "latency_ms": 0,
            "tools_used": request.get("tools", []),
            "evidence_refs": request.get("published_evidence", []),
            "goals": [g.model_dump() for g in state.goals],
            "handoffs": state.handoffs,
            "operations": state.operations,
        }
        state.active_request = None
        self.store.commit(
            state,
            state.version,
            [
                *state._uncommitted_events,
                ("published", {"text": text, "status": status}),
            ],
            (request["id"], request["hash"], response),
        )
        return self.step(state)

    def queue(self, state, name, arguments, operation_id=None, events=()):
        try:
            self.budget.for_state(state).reserve(state, "tool_calls")
        except BudgetExceeded as error:
            state._uncommitted_events.append(
                ("budget_exhausted", {"reason": str(error)})
            )
            if (
                state.result
                and state.result.get("receipt", {}).get("status") == "committed"
            ):
                state.proposal["status"] = "unknown"
                return self.finish(
                    state, "已有业务提交回执，但核实预算不足；请核实结果。", "unknown"
                )
            return self.finish(
                state, "工具预算不足，未提交新的业务操作。", "budget_exhausted"
            )
        call = ToolCall(
            name=name,
            arguments=arguments,
            scope=state.scope.model_copy(),
            operation_id=operation_id,
        )
        state.pending = call
        state.status = "waiting_tool"
        state.active_request.setdefault("tools", []).append(name)
        state.messages.append(
            {
                "role": "assistant",
                "content": "",
                "tool_calls": [
                    {
                        "id": call.call_id,
                        "name": name,
                        "arguments": (
                            arguments
                            if name not in WRITE_TOOLS
                            else {
                                k: v
                                for k, v in arguments.items()
                                if k not in {"signature", "approval"}
                            }
                        ),
                    }
                ],
            }
        )
        self.save(state, *events, ("tool_call", call.model_dump()))
        return self.step(state)

    def validate_approval(self, state, input_event):
        p = state.proposal
        supplied = input_event.payload.get("proposal", {})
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
        if p["status"] == "displayed" and p["expires_at"] < time.time():
            raise Conflict("proposal expired")

    async def advance(self, run_id, input_event, *, scope):
        state = self.store.load(run_id, scope)
        if input_event.kind == "tool_results":
            if not state.pending:
                raise Conflict("no pending tool")
            outcome = ToolOutcome.model_validate(input_event.payload)
            if outcome.call_id != state.pending.call_id:
                raise Conflict("tool result does not match pending call")
            call = state.pending
            state.pending = None
            state.messages.append(
                {
                    "role": "tool",
                    "name": call.name,
                    "tool_call_id": call.call_id,
                    "content": outcome.model_dump(),
                }
            )
            # Commit consumption together with the next pending call or final receipt.
            # A crash before that commit retains the original pending tool for reconciliation.
            state._uncommitted_events.append(("tool_result", outcome.model_dump()))
            if call.name in WRITE_TOOLS and state.proposal:
                state.operations.setdefault(call.operation_id, {}).update(
                    status=(
                        "verifying"
                        if outcome.status == "ok"
                        else "rejected" if outcome.status == "rejected" else "unknown"
                    )
                )
            if call.name in WRITE_TOOLS and state.proposal:
                for goal in state.goals:
                    if goal.goal_id == state.proposal.get("goal_id"):
                        goal.status = (
                            "verifying"
                            if outcome.status == "ok"
                            else (
                                "rejected"
                                if outcome.status == "rejected"
                                else "unknown"
                            )
                        )
                        goal.version += 1
            if outcome.status == "unknown":
                if state.proposal:
                    state.proposal["status"] = "unknown"
                return self.finish(
                    state, "提交结果未知，需查询原操作回执；不会重新提交。", "unknown"
                )
            if outcome.status != "ok":
                if call.name == "lookup_operation" and state.proposal:
                    from servora.runtime.handoff import create_handoff

                    state.proposal["status"] = "unknown"
                    state.operations.setdefault(state.proposal["operation_id"], {})[
                        "status"
                    ] = "unknown"
                    create_handoff(state, "receipt_lookup_unavailable_no_retry")
                    return self.finish(
                        state,
                        "后端暂不能查询原操作回执；结果保持未知，已建立人工交接，不会重新写入。",
                        "unknown",
                    )
                if (
                    outcome.status == "rejected"
                    and state.proposal
                    and state.proposal["status"] == "displayed"
                ):
                    state.proposal["status"] = "invalidated"
                if (
                    state.result
                    and state.result.get("receipt", {}).get("status") == "committed"
                    and state.proposal
                    and state.proposal["status"] == "verifying"
                ):
                    state.proposal["status"] = "unknown"
                    return self.finish(
                        state,
                        "业务回执显示已提交，但订单读回暂未完成；请核实结果，不会重新提交。",
                        "unknown",
                    )
                if state.proposal and call.name in WRITE_TOOLS:
                    state.proposal["status"] = "rejected"
                return self.finish(
                    state,
                    "未办理：" + outcome.data.get("error", "工具不可用") + "。",
                    "rejected" if outcome.status == "rejected" else "error",
                )
            data = outcome.data
            if call.name == "verify_identity":
                if (
                    state.scope.customer_id
                    and state.scope.customer_id != data["customer_id"]
                ):
                    return self.finish(state, "同一会话不能切换客户。", "rejected")
                state.scope.customer_id = data["customer_id"]
                return self.finish(
                    state, "身份已核验。可查询本人订单，或提供订单编号和取消原因。"
                )
            if call.name == "prepare_operation":
                return ops.prepare(self, state, data)
            if call.name == "prepare_cancel":
                ops.archive_proposal(state)
                proposal_id = uid()
                state.proposal = {
                    **data,
                    "id": proposal_id,
                    "version": 1,
                    "scope": state.scope.model_dump(),
                    "arguments_hash": digest(data["arguments"]),
                    "operation_id": uid(),
                    "display_event": uid(),
                    "expires_at": time.time() + 900,
                    "status": "displayed",
                }
                goal = ops.attach_goal(state, data, "cancel_order")
                state.proposal["goal_id"] = goal.goal_id
                p = state.proposal
                self.save(state, ("proposal_displayed", p))
                return self.finish(
                    state,
                    f"取消方案：订单 {p['arguments']['order_id']}；原因 {p['arguments']['reason']}；状态 {p['before']} → {p['after']}；退款金额 {p['amount']}，原支付方式 {p['payment_method']}。政策 {p['policy_version']}，订单版本 {p['object_version']}。确认后执行；信用卡/PayPal 预计 5–7 个工作日到账。",
                    "waiting_confirmation",
                )
            if call.name in WRITE_TOOLS:
                state.result = {"receipt": data}
                state.proposal["status"] = "verifying"
                return ops.readback(self, state)
            if call.name == "lookup_operation":
                if not data.get("receipt"):
                    from servora.runtime.handoff import create_handoff

                    state.operations.setdefault(state.proposal["operation_id"], {})[
                        "status"
                    ] = "unknown"
                    create_handoff(state, "operation_receipt_missing_no_retry")
                    return self.finish(
                        state,
                        "尚未找到操作回执，结果保持未知；不会自动重试。",
                        "unknown",
                    )
                state.result = {"receipt": data["receipt"]}
                state.proposal["status"] = "verifying"
                return ops.readback(self, state)
            if (
                call.name in {"get_order", "get_user"}
                and state.proposal
                and state.proposal["status"] == "verifying"
            ):
                if state.proposal.get("action"):
                    return ops.verify(self, state, call, data)
                receipt = state.result["receipt"]
                from decimal import Decimal

                observed_refund = str(
                    sum(
                        (
                            Decimal(str(x["amount"]))
                            for x in data.get(
                                "cancellation_refunds", [{"amount": data["amount"]}]
                            )
                        ),
                        Decimal(0),
                    ).quantize(Decimal("0.01"))
                )
                if (
                    data["id"] != receipt["business_object_ref"]
                    or data["status"] != "cancelled"
                    or data["version"] != receipt["business_object_version"]
                    or observed_refund != receipt["result"]["refund_amount"]
                ):
                    return self.finish(
                        state, "回执和订单读回不一致，需要核实。", "unknown"
                    )
                state.result["order"] = data
                state.proposal["status"] = "completed"
                state.operations.setdefault(receipt["operation_id"], {}).update(
                    status="succeeded", receipt=receipt
                )
                for goal in state.goals:
                    if goal.goal_id == state.proposal.get("goal_id", goal.goal_id):
                        goal.status = "completed"
                        goal.version += 1
                        goal.evidence_refs = [receipt["operation_id"], call.call_id]
                self.save(state, ("goal_verified", {"receipt": receipt, "order": data}))
                timing = (
                    "已退至礼品卡余额"
                    if receipt["result"]["refund_status"] == "credited"
                    else "退款预计 5–7 个工作日到账"
                )
                return self.finish(
                    state,
                    f"已核验订单 {data['id']} 取消成功，退款金额 {receipt['result']['refund_amount']}；{timing}。操作回执 {receipt['operation_id']}。",
                    ops.completion_status(state),
                )
            if (
                self.domain
                and call.name == "get_order"
                and state.active_request["kind"] == "approval"
                and state.proposal
                and state.proposal["status"] == "displayed"
            ):
                if (
                    data["version"] != state.proposal["object_version"]
                    or data["status"] != "pending"
                    or state.proposal["policy_version"] != self.domain.policy_version
                ):
                    state.proposal["status"] = "invalidated"
                    return self.finish(
                        state, "订单或政策已变化，需要重新确认。", "rejected"
                    )
                state.active_request["official_preflight"] = True
                event = RunInput(
                    event_id=state.active_request["id"],
                    kind="approval",
                    payload=state.active_request["payload"],
                )
                self.save(state)
                return await self.advance(run_id, event, scope=scope)
            state.active_request["evidence"] = {"name": call.name, "data": data}
            self.save(state)
        else:
            payload_hash = digest(
                {"kind": input_event.kind, "payload": input_event.payload}
            )
            receipt = self.store.get_receipt(
                run_id, scope, input_event.event_id, payload_hash
            )
            if receipt:
                return StepResult(
                    run_id=run_id,
                    status=receipt["status"],
                    public_reply=receipt["response"],
                    state_version=receipt["state_version"],
                )
            if input_event.kind == "approval" and not state.active_request:
                self.validate_approval(state, input_event)
            if state.active_request:
                if (
                    state.active_request["id"] != input_event.event_id
                    or state.active_request["hash"] != payload_hash
                ):
                    raise Conflict("run has an unfinished request; resume it first")
                if state.pending:
                    return self.step(state)
            else:
                if (
                    input_event.expected_version is not None
                    and state.version != input_event.expected_version
                ):
                    raise Conflict("stale state version")
                state.active_request = {
                    "id": input_event.event_id,
                    "hash": payload_hash,
                    "kind": input_event.kind,
                    "payload": input_event.payload,
                    "model_calls": 0,
                    "tool_calls": 0,
                }
                if input_event.kind == "user_message":
                    if state.proposal and state.proposal["status"] in (
                        "dispatching",
                        "unknown",
                        "verifying",
                    ):
                        raise Conflict("resolve uncertain operation first")
                    from servora.agents.understanding import (
                        understand,
                        apply_goal_deltas,
                    )

                    candidate = understand(
                        state, input_event.payload["text"], input_event.event_id
                    )
                    apply_goal_deltas(
                        state,
                        candidate,
                        input_event.payload["text"],
                        input_event.event_id,
                    )
                    state.active_request["understanding"] = candidate.model_dump()
                    state._uncommitted_events.append(
                        ("understanding_candidates", candidate.model_dump())
                    )
                    state.messages.append(
                        {"role": "user", "content": input_event.payload["text"]}
                    )
                self.save(state, ("input", input_event.model_dump()))
            if input_event.kind == "approval":
                p = state.proposal
                supplied = input_event.payload["proposal"]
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
                if not p or any(supplied.get(k) != p.get(k) for k in keys):
                    raise Conflict("proposal binding mismatch")
                if p["status"] == "completed" and p.get("action"):
                    return self.finish(
                        state, ops.result_text(state), ops.completion_status(state)
                    )
                if p["status"] == "completed":
                    receipt = state.result["receipt"]
                    order = state.result["order"]
                    return self.finish(
                        state,
                        f"已核验订单 {order['id']} 取消成功，退款金额 {receipt['result']['refund_amount']}。操作回执 {receipt['operation_id']}。",
                        "completed",
                    )
                if p["status"] != "displayed" or p["expires_at"] < time.time():
                    raise Conflict("proposal unavailable or expired")
                if not self.skills.permits(
                    state, SKILLS.get(p.get("action"), "retail-cancel")
                ):
                    raise Conflict("skill not loaded")
                if (
                    not state.scope.customer_id
                    or p["scope"] != state.scope.model_dump()
                ):
                    raise Conflict("approval identity mismatch")
                if p["arguments_hash"] != digest(p["arguments"]):
                    raise Conflict("proposal arguments changed")
                # Reserve capacity for BOTH mutation and mandatory readback before any side effect.
                if (
                    state.active_request["tool_calls"] + 2
                    > self.budget.for_state(state).tool_calls
                ):
                    state._uncommitted_events.append(
                        ("budget_exhausted", {"reason": "write_and_readback_capacity"})
                    )
                    return self.finish(
                        state,
                        "本轮预算不足以提交并核实订单，未执行取消。",
                        "budget_exhausted",
                    )
                if self.domain and not state.active_request.get("official_preflight"):
                    if (
                        state.active_request["tool_calls"] + 3
                        > self.budget.for_state(state).tool_calls
                    ):
                        return self.finish(
                            state, "预算不足以核验、提交和读回。", "budget_exhausted"
                        )
                    return self.queue(
                        state, "get_order", {"order_id": p["arguments"]["order_id"]}
                    )
                approval = {**p, "source_event": input_event.event_id}
                p["status"] = "dispatching"
                for goal in state.goals:
                    if goal.goal_id == p.get("goal_id"):
                        goal.status = "executing"
                        goal.version += 1
                state.operations[p["operation_id"]] = {
                    "status": "dispatching",
                    "goal_id": p.get("goal_id"),
                    "version": 1,
                    "action": p.get("action", "cancel_order"),
                }
                return self.queue(
                    state,
                    "execute_operation" if p.get("action") else "cancel_order",
                    {
                        **(
                            {"action": p["action"], "arguments": p["arguments"]}
                            if p.get("action")
                            else p["arguments"]
                        ),
                        "operation_id": p["operation_id"],
                        "approval": approval,
                        "signature": sign(self.secret, approval),
                    },
                    p["operation_id"],
                    events=[
                        (
                            "approval",
                            {
                                "proposal_id": p["id"],
                                "source_event": input_event.event_id,
                            },
                        ),
                        ("operation_dispatching", {"operation_id": p["operation_id"]}),
                    ],
                )
            if input_event.kind == "resume":
                if (
                    self.domain
                    and state.proposal
                    and state.proposal["status"]
                    in ("unknown", "dispatching", "verifying")
                ):
                    return self.finish(
                        state, "官方工具没有操作回执查询接口；停止自动重试。", "unknown"
                    )
                if state.proposal and state.proposal["status"] in (
                    "unknown",
                    "dispatching",
                    "verifying",
                ):
                    return self.queue(
                        state,
                        "lookup_operation",
                        {"operation_id": state.proposal["operation_id"]},
                    )
                if state.proposal and state.proposal["status"] == "completed":
                    return self.finish(
                        state, ops.result_text(state), ops.completion_status(state)
                    )
                return self.finish(state, "没有需要核实的未知操作。")
            if input_event.kind == "cancel":
                target = input_event.payload.get("goal_id")
                if target and not any(g.goal_id == target for g in state.goals):
                    return self.finish(
                        state, "目标不存在，未撤回其他诉求。", "rejected"
                    )
                intent = self.store.cancel_intent(run_id, scope, input_event.event_id)
                target_ids = (
                    set(intent["goal_ids"])
                    if intent
                    else {
                        g.goal_id
                        for g in state.goals
                        if not target or g.goal_id == target
                    }
                )
                matches = bool(
                    state.proposal
                    and (
                        state.proposal.get("id") == intent["proposal_id"]
                        if intent
                        else not target or state.proposal.get("goal_id") == target
                    )
                )
                if matches and state.proposal["status"] in {
                    "dispatching",
                    "unknown",
                    "verifying",
                }:
                    return self.finish(
                        state, "操作已派发，结果待核实；不能保证撤回。", "unknown"
                    )
                committed = matches and state.proposal["status"] == "completed"
                if matches and not committed:
                    state.proposal["status"] = "withdrawn"
                for goal in state.goals:
                    if goal.goal_id in target_ids and goal.status not in {
                        "completed",
                        "handed_off",
                    }:
                        goal.status = "withdrawn"
                        goal.version += 1
                if committed:
                    return self.finish(
                        state,
                        "已提交的业务效果不能撤回；其余指定待办已撤回。"
                        + ops.result_text(state),
                        ops.completion_status(state),
                    )
                return self.finish(state, "已撤回指定待办；其他诉求已保留。")
        if state.active_request.get("understanding", {}).get("uncertainties"):
            return self.finish(state, "请明确具体订单、参数或条件；其他诉求已保留。")
        try:
            while True:
                effective_budget = self.budget.for_state(state)
                self.gateway.provider = self.provider
                request = await self.compiler.build(
                    state, "primary", budget=effective_budget
                )
                size = effective_budget.check_request(request)
                if self.provider.model != state.versions.model_config_version:
                    return self.finish(
                        state, "运行固定模型已变化；请在新 run 使用新配置。", "rejected"
                    )
                self.budget.for_state(state).reserve(state, "model_calls")
                self.save(
                    state,
                    (
                        "model_request",
                        {
                            "request": request.model_dump(),
                            "conservative_input_bound": size,
                        },
                    ),
                )
                started = time.monotonic()
                try:
                    reply = await self.gateway.generate(
                        state.run_id,
                        request,
                        turn_id=state.active_request["id"],
                        budget=effective_budget,
                    )
                except BudgetExceeded:
                    raise
                except Exception as error:
                    self.save(
                        state,
                        (
                            "model_error",
                            {
                                "type": type(error).__name__,
                                "category": getattr(error,"category",type(error).__name__),
                                "billing_span_id": getattr(error,"billing_span_id",None),
                                "elapsed_ms": round(
                                    (time.monotonic() - started) * 1000
                                ),
                            },
                        ),
                    )
                    return self.finish(
                        state, "模型调用失败，未执行新的业务操作。", "error"
                    )
                state.usage["input_tokens"] += reply.usage.input_tokens
                state.usage["output_tokens"] += reply.usage.output_tokens
                self.save(
                    state,
                    (
                        "model_reply",
                        {
                            "reply": reply.model_dump(),
                            "billing_span_id": reply._billing_span_id,
                            "elapsed_ms": round((time.monotonic() - started) * 1000),
                        },
                    ),
                )
                if (
                    reply.finish_reason in ("max_tokens", "length", "invalid_tool")
                    or len(reply.tool_calls) > 1
                ):
                    return self.finish(
                        state, "模型输出不完整或违反单工具约束，未执行。", "rejected"
                    )
                if not reply.tool_calls:
                    evidence = state.active_request.get("evidence")
                    # Free-form model text is not trusted for business claims in this slice.
                    if state.active_request.get("role_results"):
                        facts = state.active_request["role_results"]["facts"]
                        text = (
                            "辅助核实事实：" + canonical(facts)
                            if facts
                            else "辅助角色未取得可核实的事实；请补充资料或交由人工核实。"
                        )
                    elif evidence and evidence["name"] == "get_order":
                        d = evidence["data"]
                        text = f"订单 {d['id']}，状态 {d['status']}，金额 {d['amount']}。如需取消，请提供原因：不再需要或误下单。"
                    elif evidence and evidence["name"] == "get_product":
                        text = (
                            "当前商品目录："
                            + canonical(evidence["data"]["product"])
                            + "。未提供的价格或库存无法确认。"
                        )
                    elif evidence and evidence["name"] == "list_orders":
                        text = "本人订单：" + "；".join(
                            f"{o['id']} {o['status']} {o['amount']}"
                            for o in evidence["data"]["orders"]
                        )
                    elif state.active_request.get("knowledge_searches"):
                        text = "当前有效依据不足，请补充商品型号或具体政策问题。"
                    elif "remember_preference" in state.active_request.get("tools", []):
                        text = "已保存本次偏好，可随时更正或要求遗忘；办理业务仍需核验和确认。"
                    elif "forget_memory" in state.active_request.get("tools", []):
                        text = "已遗忘该偏好。"
                    else:
                        allowed = {
                            "请提供要取消的订单编号。",
                            "请说明取消原因：不再需要，或误下单。",
                        }
                        text = (
                            reply.text
                            if reply.text in allowed
                            else "请提供邮箱或姓名和邮编核验身份；之后可查询本人订单，或提供订单编号及取消原因。"
                        )
                    if state.proposal and state.proposal["status"] == "displayed":
                        return self.finish(
                            state,
                            "已保留待确认方案；请确认展示内容或继续补充其他诉求。",
                            "waiting_confirmation",
                        )
                    if (
                        state.goals
                        and not evidence
                        and any(
                            g.status in {"pending", "needs_clarification"}
                            for g in state.goals
                        )
                    ):
                        text = "请补齐待办目标的商品、付款方式、地址或条件；已有诉求已保留。"
                    return self.finish(state, text)
                tool = reply.tool_calls[0]
                specs = {t["name"]: t for t in request.tools}
                if tool["name"] not in specs:
                    return self.finish(
                        state, "模型请求了不允许的工具，未执行。", "rejected"
                    )
                try:
                    validate(tool["arguments"], specs[tool["name"]]["input_schema"])
                except ValidationError:
                    return self.finish(
                        state, "工具参数不完整或不合法，未执行。", "rejected"
                    )
                name, args = tool["name"], tool["arguments"]
                fingerprint = digest({"name": name, "arguments": args})
                repeated = state.active_request.setdefault("tool_request_counts", {})
                repeated[fingerprint] = repeated.get(fingerprint, 0) + 1
                # Knowledge search already owns its two-attempt evidence-insufficiency gate.
                if repeated[fingerprint] > 2 and name != "search_knowledge":
                    self.save(
                        state,
                        (
                            "repeated_tool_request_stopped",
                            {"name": name, "arguments_hash": digest(args)},
                        ),
                    )
                    return self.finish(
                        state,
                        "重复请求同一工具且未推进目标，已停止本轮；请补充信息或转人工核实。",
                    )
                if name == "propose_goals":
                    from servora.agents.understanding import (
                        UnderstandingResult,
                        apply_goal_deltas,
                    )

                    candidate = UnderstandingResult.model_validate(args)
                    text = state.active_request["payload"].get("text", "")
                    apply_goal_deltas(
                        state, candidate, text, state.active_request["id"]
                    )
                    call_id = uid()
                    state.messages.extend(
                        [
                            {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"id": call_id, "name": name, "arguments": args}
                                ],
                            },
                            {
                                "role": "tool",
                                "name": name,
                                "tool_call_id": call_id,
                                "content": {
                                    "goals": [g.model_dump() for g in state.goals],
                                    "candidate_only": True,
                                },
                            },
                        ]
                    )
                    self.save(
                        state, ("understanding_candidates", candidate.model_dump())
                    )
                    continue
                if name == "publish_answer":
                    from servora.contracts import DraftReply
                    from servora.verification.business import publish_once

                    text, verdict = await publish_once(
                        state,
                        DraftReply.model_validate(args),
                        self.gateway,
                        before_revision=lambda: self.save(
                            state,
                            (
                                "draft_revision_reserved",
                                {"request_id": state.active_request["id"]},
                            ),
                        ),
                    )
                    self.save(
                        state, ("business_publication_verified", verdict.model_dump())
                    )
                    return self.finish(state, text, ops.completion_status(state))
                if name == "handoff_to_human":
                    from servora.runtime.handoff import create_handoff

                    record = create_handoff(state, args["reason"])
                    return self.finish(
                        state,
                        "已建立人工交接记录 "
                        + record["id"]
                        + "；未解决诉求仍待人工处理。",
                        "handed_off",
                    )
                if name == "delegate_reads":
                    if not state.model_config_snapshot.get(
                        "multi_agent_enabled", False
                    ):
                        return self.finish(
                            state, "当前运行未启用辅助角色。", "rejected"
                        )
                    from servora.agents.coordinator import RoleTask, compose

                    results = await self.coordinator.dispatch(
                        state, [RoleTask.model_validate(t) for t in args["tasks"]]
                    )
                    content = compose(state, results)
                    state.active_request["role_results"] = content
                    call_id = uid()
                    state.messages.extend(
                        [
                            {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"id": call_id, "name": name, "arguments": args}
                                ],
                            },
                            {
                                "role": "tool",
                                "name": name,
                                "tool_call_id": call_id,
                                "content": content,
                            },
                        ]
                    )
                    self.save(state, ("roles_composed", content))
                    continue
                from servora.tools.knowledge import NAMES as KNOWLEDGE_NAMES

                if self.knowledge_tools and name in KNOWLEDGE_NAMES:
                    self.budget.for_state(state).reserve(state, "tool_calls")
                    try:
                        content = await self.internal_tool(state, name, args)
                    except Exception as error:
                        self.save(
                            state,
                            (
                                "knowledge_tool_failed",
                                {"name": name, "error": type(error).__name__},
                            ),
                        )
                        return self.finish(
                            state, "当前有效依据不足或权限校验未通过，请补充资料。"
                        )
                    if isinstance(content, StepResult):
                        return content
                    state.active_request.setdefault("tools", []).append(name)
                    if "publish" in content:
                        state.active_request["published_evidence"] = content["refs"]
                        self.save(
                            state, ("publication_verified", content["verification"])
                        )
                        return self.finish(state, content["publish"])
                    call_id = uid()
                    state.messages.extend(
                        [
                            {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"id": call_id, "name": name, "arguments": args}
                                ],
                            },
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "name": name,
                                "content": content,
                            },
                        ]
                    )
                    self.save(
                        state,
                        (
                            "internal_tool",
                            {
                                "name": name,
                                "call_id": call_id,
                                "side_effect": (
                                    "idempotent_write"
                                    if name in {"remember_preference", "forget_memory"}
                                    else "read"
                                ),
                            },
                        ),
                    )
                    continue
                if name in {"load_skill", "read_skill_resource", "read_artifact"}:
                    self.budget.for_state(state).reserve(state, "tool_calls")
                    try:
                        if name == "load_skill":
                            already = args["name"] in state.loaded_skills
                            doc = self.skills.activate(
                                state,
                                args["name"],
                                args["version"],
                                state.active_request["id"],
                            )
                            content = {k: v for k, v in doc.items() if k != "body"}
                            if not already:
                                state._uncommitted_events.append(
                                    ("skill_loaded", content)
                                )
                        elif name == "read_skill_resource":
                            if not self.skills.permits(state, args["name"]):
                                raise ValueError("skill_not_active")
                            content = self.skills.read_resource(
                                args["name"],
                                state.versions.skills[args["name"]],
                                args["path"],
                                state.scope,
                            )
                        else:
                            content = self.compiler.artifacts.read(
                                state.scope, args["ref"]
                            )
                        if name != "load_skill":
                            raw = (
                                content
                                if isinstance(content, str)
                                else canonical(content)
                            )
                            offset, limit = (
                                args.get("offset", 0),
                                args.get("limit", 300),
                            )
                            content = {
                                "text": raw[offset : offset + limit],
                                "offset": offset,
                                "next_offset": (
                                    offset + limit
                                    if offset + limit < len(raw)
                                    else None
                                ),
                            }
                    except ValueError as error:
                        return self.finish(
                            state, "内部资源请求被拒绝：" + str(error), "rejected"
                        )
                    call_id = uid()
                    state.messages.extend(
                        [
                            {
                                "role": "assistant",
                                "content": "",
                                "tool_calls": [
                                    {"id": call_id, "name": name, "arguments": args}
                                ],
                            },
                            {
                                "role": "tool",
                                "tool_call_id": call_id,
                                "name": name,
                                "content": content,
                            },
                        ]
                    )
                    self.save(
                        state, ("internal_tool", {"name": name, "call_id": call_id})
                    )
                    continue
                if name == "verify_identity":
                    user_text = "\n".join(
                        str(m["content"]).casefold()
                        for m in state.messages
                        if m["role"] == "user"
                    )
                    supplied = bool(
                        args.get("email") and args["email"].casefold() in user_text
                    ) or bool(
                        args.get("name")
                        and args.get("zip_code")
                        and args["name"].casefold() in user_text
                        and args["zip_code"] in user_text
                    )
                    if not supplied:
                        return self.finish(
                            state,
                            "身份核验信息必须由用户提供，模型不能自行补造。",
                            "rejected",
                        )
                if (
                    name not in {"verify_identity", "get_product"}
                    and not state.scope.customer_id
                ):
                    return self.finish(state, "请先核验身份。", "rejected")
                if name in {"prepare_cancel", "prepare_operation"}:
                    action = args.get("action", "cancel_order")
                    arguments = args.get("arguments", args)
                    subject = arguments.get("order_id", arguments.get("user_id"))
                    related = [
                        g
                        for g in state.goals
                        if g.subject_ref == subject and g.action == action
                    ]
                    if related and related[-1].status in {
                        "withdrawn",
                        "needs_clarification",
                        "completed",
                    }:
                        return self.finish(
                            state,
                            "该目标已撤回、完成或条件尚不明确；其他目标已保留。",
                            "waiting_user",
                        )
                if name == "prepare_operation" and not self.skills.permits(
                    state, SKILLS.get(args["action"], "")
                ):
                    return self.finish(state, "操作技能尚未加载，未提交。", "rejected")
                if name == "prepare_cancel" and not self.skills.permits(
                    state, "retail-cancel"
                ):
                    return self.finish(
                        state, "取消技能尚未加载，方案请求已阻止。", "rejected"
                    )
                if self.domain and name == "prepare_cancel":
                    try:
                        proposal_data = self.domain.prepare(state, args)
                    except ValueError as error:
                        return self.finish(state, str(error), "rejected")
                    boundary = self.queue(state, name, args)
                    if not boundary.tool_calls:
                        return boundary
                    call = boundary.tool_calls[0]
                    return await self.advance(
                        run_id,
                        RunInput(
                            event_id=uid(),
                            kind="tool_results",
                            payload=ToolOutcome(
                                call_id=call.call_id, status="ok", data=proposal_data
                            ).model_dump(),
                        ),
                        scope=scope,
                    )
                return self.queue(state, name, args)
        except asyncio.CancelledError:
            if not self.ledger.is_cancelled(state.run_id):
                # Worker shutdown/observer task cancellation is not a user cancel.
                # Keep the original active request for durable recovery; budget
                # reservations already retain uncertain model usage.
                self.save(state, ("worker_interrupted", {"reason":"driver_stopped_recover_original_request"}))
                raise
            self.save(
                state,
                ("model_cancelled", {"reason": "cancel_propagated_including_summary"}),
            )
            self.finish(
                state,
                "调用已取消；已提交的记忆更新不会自动撤销，未派发新的业务操作。",
                "cancelled",
            )
            raise
        except BudgetExceeded as error:
            self.save(state, ("budget_exhausted", {"reason": str(error)}))
            return self.finish(
                state,
                "达到本轮预算上限，请缩短会话或开启新的服务会话。",
                "budget_exhausted",
            )
        except ValueError as error:
            self.save(state, ("context_or_contract_error", {"reason": str(error)}))
            return self.finish(
                state, "上下文或输入协议异常，未派发新的业务操作。", "error"
            )
