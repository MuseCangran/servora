"""Durable sandbox handoff snapshot; recording a handoff never resolves a goal."""

from servora.contracts import uid, now


def create_handoff(state, reason):
    record = {
        "id": uid(),
        "run_id": state.run_id,
        "scope": state.scope.model_dump(),
        "created_at": now(),
        "reason": reason,
        "resolved": False,
        "status": "open",
        "unresolved_goals": [
            g.model_dump()
            for g in state.goals
            if g.status not in {"completed", "withdrawn"}
        ],
        "operations": state.operations.copy(),
        "evidence_refs": state.public_evidence_refs.copy(),
        "source_event": state.active_request["id"],
    }
    state.handoffs.append(record)
    for g in state.goals:
        if g.status not in {"completed", "withdrawn"}:
            g.status = "handed_off"
            g.version += 1
    state._uncommitted_events.append(("handoff_created", record))
    return record
