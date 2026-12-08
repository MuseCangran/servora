"""Unpaid protocol smoke through the official Orchestrator, not an official score."""

import argparse
import json
import hashlib
from pathlib import Path
from copy import deepcopy
from tau2.domains.retail.environment import get_environment
from tau2.domains.retail.utils import RETAIL_TASK_SET_PATH
from tau2.data_model.tasks import Task, UserScenario
from tau2.data_model.message import UserMessage
from tau2.orchestrator.orchestrator import Orchestrator
from tau2.agent.base.participant import HalfDuplexParticipant
from evaluation.tau_adapter import ServoraTauAgent


class ScriptedCustomer(HalfDuplexParticipant):
    def __init__(self, turns):
        self.turns = turns

    def get_init_state(self, message_history=None):
        return 0

    def generate_next_message(self, message, state):
        return UserMessage(
            role="user",
            content=self.turns[state] if state < len(self.turns) else "###STOP###",
        ), state + 1


def run_smoke(output):
    output = Path(output)
    if output.exists() and any(output.iterdir()):
        raise FileExistsError(
            "Use a fresh output directory; previous attempts are immutable"
        )
    output.mkdir(parents=True, exist_ok=True)
    env = get_environment()
    order = next(
        o
        for o in env.tools.db.orders.values()
        if o.status == "pending" and len(o.payment_history) == 1
    )
    user = env.tools.db.users[order.user_id]
    initial = deepcopy(env.tools.db)
    agent = ServoraTauAgent(env.get_tools(), env.get_policy(), output / "agent")
    # Customer fixture is outside the agent; no Task, gold action or DB is passed in.
    customer = ScriptedCustomer(
        [user.email, f"cancel {order.order_id} no longer needed", "yes"]
    )
    task = Task(
        id="servora-protocol-fixture",
        user_scenario=UserScenario(
            instructions="Scripted protocol check, not a train or test score."
        ),
    )
    orchestrator = Orchestrator(
        domain="retail",
        agent=agent,
        user=customer,
        environment=env,
        task=task,
        max_steps=30,
        max_errors=1,
        validate_communication=True,
    )
    result = orchestrator.run()
    (output / "trajectory.json").write_text(result.model_dump_json(indent=2))
    state = agent.store.load(
        orchestrator.agent_state.run_id, orchestrator.agent_state.scope
    )
    reference = get_environment(db=initial)
    reference.make_tool_call(
        "cancel_pending_order", order_id=order.order_id, reason="no longer needed"
    )
    report = {
        **agent.manifest,
        "status": state.status,
        "termination_reason": result.termination_reason,
        "official_db_equal_reference": env.tools.db.model_dump()
        == reference.tools.db.model_dump(),
        "real_model_run": False,
        "official_score": None,
        "task_hash": hashlib.sha256(
            Path(RETAIL_TASK_SET_PATH).read_bytes()
        ).hexdigest(),
        "planned": 1,
        "attempted": 1,
        "valid": 1,
        "protocol_completed": int(state.status == "completed"),
        "system_budget": agent.harness.ledger.report(state.run_id),
        "simulator_cost": 0,
        "judge_cost": None,
        "judge_run": False,
        "failure_category": None if state.status == "completed" else "agent",
        "scope": "synthetic scripted fixture in original official environment; no train/test performance claim",
    }
    (output / "report.json").write_text(json.dumps(report, indent=2))
    return report


if __name__ == "__main__":
    parser = argparse.ArgumentParser()
    parser.add_argument("--output", required=True)
    args = parser.parse_args()
    report = run_smoke(args.output)
    print(
        json.dumps({k: v for k, v in report.items() if k != "system_budget"}, indent=2)
    )
    raise SystemExit(
        0
        if report["status"] == "completed" and report["official_db_equal_reference"]
        else 1
    )
