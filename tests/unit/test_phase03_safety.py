import threading
from concurrent.futures import ThreadPoolExecutor
import pytest
from servora.contracts import RunState
from servora.verification.publish import publish_knowledge
from test_knowledge_lifecycle import setup, ingest
from test_memory_lifecycle import setup as memory_setup, put


def test_conflicting_sources_are_disclosed_even_if_claims_cherry_pick(tmp_path):
    from servora.knowledge.service import DocumentSpec

    k, op, s = setup(tmp_path)
    ingest(
        k,
        op,
        content="Returns within 7 days.",
        topic="return",
        fact_key="window",
        fact_value="7",
    )
    k.publish(op, "manual", "1")
    k.ingest(
        op,
        DocumentSpec(
            id="other",
            tenant_id="t",
            version="1",
            locale="en",
            content="Returns within 30 days.",
            source="other.md",
            topic="return",
            fact_key="window",
            fact_value="30",
        ),
    )
    k.publish(op, "other", "1")
    items = k.search(s, "Returns", locale="en")["items"]
    state = RunState(
        scope=s,
        active_request={
            "read_evidence": {i["ref"]["evidence_id"]: i["ref"] for i in items}
        },
    )
    text, refs, v = publish_knowledge(
        state,
        {
            "disposition": "answer",
            "claims": [{"ref": items[0]["ref"], "quote": items[0]["text"]}],
        },
        k,
    )
    assert v["conflict"] and "冲突" in text


def test_future_document_cannot_replace_live_version(tmp_path):
    k, op, s = setup(tmp_path)
    ingest(k, op)
    k.publish(op, "manual", "1")
    ingest(k, op, "2", effective_at="2099-01-01T00:00:00+00:00")
    with pytest.raises(ValueError):
        k.publish(op, "manual", "2", expected_current="1")
    assert k.search(s, "wash", locale="en")["items"][0]["ref"]["version"] == "1"


def test_delete_racing_rebuild_cannot_resurrect(tmp_path):
    store, s, m = memory_setup(tmp_path)
    old = put(store, s, m, "M")
    entered = threading.Event()
    release = threading.Event()

    class Index:
        rows = []

        def replace(self, rows):
            entered.set()
            release.wait(5)
            self.rows = rows

    index = Index()
    m.index = index
    with ThreadPoolExecutor(2) as pool:
        rebuilt = pool.submit(m.rebuild_index)
        assert entered.wait(2)
        deleted = pool.submit(m.forget, s, old["id"])
        release.set()
        rebuilt.result()
        deleted.result()
    assert m.search(s, "") == [] and index.rows == []


def test_failed_maintenance_index_is_retryable(tmp_path):
    store, s, m = memory_setup(tmp_path)
    put(store, s, m, "M")

    class Index:
        n = 0

        def replace(self, rows):
            self.n += 1
            if self.n == 1:
                raise RuntimeError("injected index outage")

    m.index = Index()
    with pytest.raises(RuntimeError):
        m.maintain("retry")
    m.maintain("retry")
    assert m.index.n == 2


@pytest.mark.asyncio
async def test_run_freezes_retrieval_configuration(tmp_path):
    from servora.application.service import ApplicationService
    from servora.contracts import Scope

    s = ApplicationService(tmp_path)
    scope = Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    s.knowledge.mode = "hybrid"
    r = s.create(scope)
    assert r.model_config_snapshot["knowledge"]["mode"] == "hybrid"
    s.knowledge.mode = "dense"
    r.active_request = {}
    result = s.harness.knowledge_tools.execute(
        r, "search_knowledge", {"query": "policy"}
    )
    assert result["configuration"]["mode"] == "hybrid"


@pytest.mark.asyncio
async def test_research_context_does_not_offer_memory_writes_or_publication(tmp_path):
    from servora.application.service import ApplicationService
    from servora.contracts import Scope

    s = ApplicationService(tmp_path)
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    req = await s.harness.compiler.build(r, role="research")
    assert not {"remember_preference", "forget_memory", "answer_knowledge"} & {
        t["name"] for t in req.tools
    }
