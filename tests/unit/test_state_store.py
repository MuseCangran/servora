import pytest
from servora.contracts import Scope, VersionSet
from servora.state.store import StateStore, Conflict, Forbidden


def test_cas_scope_and_atomic_receipt(tmp_path):
    store = StateStore(tmp_path / "state.db")
    scope = Scope(tenant_id="t", actor_id="a", conversation_id="c", case_id="c")
    run = store.create(scope, VersionSet())
    stale = run.model_copy(deep=True)
    store.commit(
        run, 0, [("user_message", {"text": "hello"})], ("req", "hash", {"ok": True})
    )
    assert store.get_receipt(run.run_id, scope, "req", "hash") == {"ok": True}
    with pytest.raises(Conflict):
        store.commit(stale, 0, [("bad", {})])
    with pytest.raises(Forbidden):
        store.load(run.run_id, scope.model_copy(update={"actor_id": "b"}))
    assert len(store.events(run.run_id, scope)) == 1
    run = store.load(run.run_id, scope)
    with pytest.raises(RuntimeError):
        store.commit(run, 1, [("bad", {})], ("req2", "h", {}), fail=True)
    assert store.load(run.run_id, scope).version == 1
    assert store.get_receipt(run.run_id, scope, "req2", "h") is None
    assert len(store.events(run.run_id, scope)) == 1


def test_event_sequence_is_assigned_from_database(tmp_path):
    store = StateStore(tmp_path / "state.db")
    scope = Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    r = store.create(scope, VersionSet())
    r.last_seq = 10000
    store.commit(r, 0, [("message", {})])
    assert store.events(r.run_id, scope)[0]["seq"] == 1
