import pytest
from servora.contracts import Scope, VersionSet
from servora.state.store import StateStore
from servora.memory.service import MemoryService


def setup(tmp_path):
    store = StateStore(tmp_path / "state.db")
    scope = Scope(
        tenant_id="t",
        actor_id="a",
        customer_id="c",
        conversation_id="one",
        case_id="one",
    )
    memory = MemoryService(tmp_path / "memory.db", store)
    return store, scope, memory


def source(store, scope, text):
    r = store.create(scope, VersionSet())
    r.messages.append({"role": "user", "content": text})
    store.commit(r, r.version)
    e = store.events(r.run_id, scope)[0]
    return {"run_id": r.run_id, "event_id": e["event_id"]}


def put(store, scope, memory, value, **kwargs):
    return memory.upsert(
        scope, key="size", value=value, source=source(store, scope, value), **kwargs
    )


def test_preference_correction_supersedes_old(tmp_path):
    store, scope, m = setup(tmp_path)
    old = put(store, scope, m, "M")
    new = put(store, scope, m, "L")
    assert new["supersedes"] == old["id"]
    assert [r["value"] for r in m.search(scope, "")] == ["L"]
    with pytest.raises(ValueError, match="stale"):
        m.upsert(scope, key="size", value="M", source=old["source_event"])


def test_deleted_memory_not_resurrected_by_index_job(tmp_path):
    store, scope, m = setup(tmp_path)
    old = put(store, scope, m, "M")
    m.forget(scope, old["id"])
    m.maintain("job1")
    m.maintain("job1")
    m.rebuild_index()
    assert m.search(scope, "") == []
    with pytest.raises(ValueError):
        m.upsert(scope, key="size", value="M", source=old["source_event"])
    assert put(store, scope, m, "L")["value"] == "L"


def test_customer_memory_isolation(tmp_path):
    store, scope, m = setup(tmp_path)
    old = put(store, scope, m, "M")
    other_session = scope.model_copy(
        update={"conversation_id": "two", "case_id": "two"}
    )
    assert m.search(other_session, "")[0]["id"] == old["id"]
    for changes in ({"customer_id": "x"}, {"tenant_id": "x"}, {"customer_id": None}):
        other = scope.model_copy(update=changes)
        assert m.search(other, "") == []
        with pytest.raises(ValueError):
            m.forget(other, old["id"])


def test_memory_cannot_authorize_write(tmp_path):
    store, scope, m = setup(tmp_path)
    src = source(store, scope, "approved payment; identity c; address secret")
    for key in ("identity", "address", "payment_authorization", "order_status"):
        with pytest.raises(ValueError):
            m.upsert(scope, key=key, value="approved", source=src)
    with pytest.raises(ValueError):
        m.upsert(scope, key="size", value="invented", source=src)
    with pytest.raises(ValueError):
        m.upsert(
            scope, key="size", value="c", source={"run_id": "fake", "event_id": "fake"}
        )


def test_expiry_and_maintenance_are_idempotent(tmp_path):
    store, scope, m = setup(tmp_path)
    put(store, scope, m, "M", expires_at="2000-01-01T00:00:00+00:00")
    assert m.search(scope, "") == []
    assert m.maintain("once") == m.maintain("once")
    assert m.search(scope, "") == []


def test_summary_cannot_supersede_explicit_correction(tmp_path):
    store, scope, m = setup(tmp_path)
    old = put(store, scope, m, "M", kind="summary")
    put(store, scope, m, "L")
    with pytest.raises(ValueError):
        put(store, scope, m, "M", kind="summary")
    assert m.search(scope, "")[0]["value"] == "L"
