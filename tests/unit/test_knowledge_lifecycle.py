import pytest
from servora.contracts import Scope
from servora.knowledge.service import KnowledgeService, DocumentSpec, Operator
from servora.knowledge.retrieval import ChromaIndex, HashEmbedding


def setup(tmp_path):
    index = ChromaIndex(tmp_path / "chroma", embedding=HashEmbedding())
    service = KnowledgeService(tmp_path / "knowledge.db", index)
    op = Operator(tenant_id="t", actor_id="admin", roles=["knowledge_admin"])
    scope = Scope(
        tenant_id="t",
        actor_id="a",
        customer_id="c",
        conversation_id="one",
        case_id="one",
    )
    return service, op, scope


def ingest(service, op, version="1", **kwargs):
    return service.ingest(
        op,
        DocumentSpec(
            id="manual",
            version=version,
            tenant_id="t",
            locale="en",
            content=kwargs.pop("content", "AX-10 supports cold wash."),
            source="manual.md",
            **kwargs,
        ),
    )


def test_unpublished_or_retired_docs_not_retrieved(tmp_path):
    k, op, s = setup(tmp_path)
    ingest(k, op)
    assert not k.search(s, "cold wash", locale="en")["items"]
    k.publish(op, "manual", "1")
    found = k.search(s, "cold wash", locale="en")["items"]
    assert found and found[0]["ref"]["version"] == "1"
    assert k.read_evidence(s, found[0]["ref"])["text"] == "AX-10 supports cold wash."
    k.retire(op, "manual", "1")
    assert not k.search(s, "cold wash", locale="en")["items"]
    with pytest.raises(ValueError):
        k.read_evidence(s, found[0]["ref"])


def test_failed_index_build_keeps_old_published_version(tmp_path):
    k, op, s = setup(tmp_path)
    ingest(k, op)
    k.publish(op, "manual", "1")
    original = k.index.upsert
    k.index.upsert = lambda *a, **kw: (_ for _ in ()).throw(RuntimeError("offline"))
    job = ingest(k, op, "2", content="AX-10 supports warm wash.")
    assert k.job(op, job)["status"] == "failed"
    assert k.search(s, "cold wash", locale="en")["items"][0]["ref"]["version"] == "1"
    with pytest.raises(ValueError):
        k.publish(op, "manual", "2", expected_current="1")
    k.index.upsert = original
    k.retry(op, job)
    k.publish(op, "manual", "2", expected_current="1")
    assert k.search(s, "warm wash", locale="en")["items"][0]["ref"]["version"] == "2"


def test_read_evidence_rechecks_scope(tmp_path):
    k, op, s = setup(tmp_path)
    ingest(k, op, allowed_customers=["c"])
    k.publish(op, "manual", "1")
    ref = k.search(s, "wash", locale="en")["items"][0]["ref"]
    for changes in (
        {"tenant_id": "evil"},
        {"customer_id": "other"},
        {"actor_id": "other"},
        {"customer_id": None},
    ):
        with pytest.raises(ValueError):
            k.read_evidence(s.model_copy(update=changes), ref)
    assert not k.search(
        s.model_copy(update={"customer_id": "other"}), "wash", locale="en"
    )["items"]
    assert not k.search(
        s.model_copy(update={"tenant_id": "other"}), "wash", locale="en"
    )["items"]
    with pytest.raises(ValueError):
        k.read_evidence(s, {**ref, "content_hash": "fake"})
    with pytest.raises(ValueError):
        k.publish(Operator(tenant_id="t", actor_id="c", roles=[]), "manual", "1")


def test_safe_replacement_expiry_product_locale_and_rebuild(tmp_path):
    k, op, s = setup(tmp_path)
    ingest(k, op, product_refs=["AX-10"])
    k.publish(op, "manual", "1")
    old = k.search(s, "wash", locale="en")["items"][0]["ref"]
    assert not k.search(s, "wash", locale="zh")["items"]
    assert not k.search(s, "wash", locale="en", product_refs=["BX-10"])["items"]
    ingest(k, op, "2", content="AX-10 warm wash only.")
    with pytest.raises(ValueError):
        k.publish(op, "manual", "2")
    k.publish(op, "manual", "2", expected_current="1")
    with pytest.raises(ValueError):
        k.read_evidence(s, old)
    with pytest.raises(ValueError):
        k.publish(op, "manual", "1", expected_current="2")
    k.retire(op, "manual", "2")
    k.rebuild(op)
    assert not k.search(s, "wash", locale="en")["items"]
    ingest(k, op, "3", expires_at="2000-01-01T00:00:00+00:00")
    with pytest.raises(ValueError):
        k.publish(op, "manual", "3")
    assert not k.search(s, "wash", locale="en")["items"]


def test_immutable_versions_and_parse_failure(tmp_path):
    k, op, s = setup(tmp_path)
    job = ingest(k, op)
    assert ingest(k, op) == job
    with pytest.raises(ValueError):
        ingest(k, op, content="different")
    bad = ingest(k, op, "2", content="")
    assert k.job(op, bad)["status"] == "failed"
