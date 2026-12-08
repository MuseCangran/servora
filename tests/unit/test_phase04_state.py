import pytest
from servora.contracts import Scope, VersionSet
from servora.state.store import StateStore, Conflict


def test_terminal_operation_cannot_be_reopened_and_cas(tmp_path):
    store = StateStore(tmp_path / "s.db")
    s = store.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c"),
        VersionSet(),
    )
    s.operations = {"o": {"status": "dispatching", "version": 1}}
    store.commit(s, s.version)
    s.operations["o"]["status"] = "succeeded"
    store.commit(s, s.version)
    stale = store.load(s.run_id, s.scope)
    s.operations["o"]["status"] = "dispatching"
    with pytest.raises(Conflict):
        store.commit(s, s.version)
    stale.operations["o"]["status"] = "unknown"
    with pytest.raises(Conflict):
        store.commit(stale, stale.version)


def test_handoff_is_persisted_and_not_business_resolution(tmp_path):
    from servora.runtime.handoff import create_handoff
    from servora.contracts import RunState, GoalState

    store = StateStore(tmp_path / "s.db")
    s = store.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c"),
        VersionSet(),
    )
    s.goals = [GoalState(subject_ref="A101", action="return_delivered_order_items")]
    s.active_request = {"id": "request"}
    record = create_handoff(s, "unsupported_request")
    store.commit(s, s.version)
    assert (
        store.handoff(record["id"], s.scope)["unresolved_goals"][0]["subject_ref"]
        == "A101"
    )
    assert s.goals[0].status == "handed_off" and not record["resolved"]


def test_goal_done_without_business_evidence_is_rejected(tmp_path):
    from servora.contracts import GoalState

    store = StateStore(tmp_path / "s.db")
    s = store.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c"),
        VersionSet(),
    )
    s.goals = [GoalState(subject_ref="A100", status="pending")]
    store.commit(s, s.version)
    s.goals[0].status = "completed"
    with pytest.raises(Conflict, match="evidence"):
        store.commit(s, s.version)
