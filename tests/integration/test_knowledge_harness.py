import pytest
from servora.application.service import ApplicationService
from servora.contracts import Scope, ModelReply
from servora.knowledge.service import DocumentSpec, Operator


class Consult:
    model = "consult-script"

    def __init__(self, text="AX-10 supports cold wash.", repeat=False):
        self.n = 0
        self.ref = None
        self.text = text
        self.repeat = repeat

    async def generate(self, req):
        self.n += 1

        def call(name, args):
            return ModelReply(tool_calls=[{"name": name, "arguments": args}])

        if self.n == 1 or self.repeat:
            return call(
                "search_knowledge", {"query": "AX-10 cold wash", "locale": "en"}
            )
        if self.n == 2:
            self.ref = req.messages[-1]["content"]["items"][0]["ref"]
            return call("read_evidence", {"ref": self.ref})
        return call(
            "answer_knowledge",
            {
                "disposition": "answer",
                "claims": [{"ref": self.ref, "quote": self.text}],
            },
        )


def setup(tmp_path, provider):
    s = ApplicationService(tmp_path, provider=provider)
    op = Operator(tenant_id="demo", actor_id="admin", roles=["knowledge_admin"])
    s.knowledge.ingest(
        op,
        DocumentSpec(
            id="manual",
            tenant_id="demo",
            version="1",
            locale="en",
            content="AX-10 supports cold wash.",
            source="manual.md",
        ),
    )
    s.knowledge.publish(op, "manual", "1")
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    return s, r, op


@pytest.mark.asyncio
async def test_shared_harness_publishes_only_valid_read_citations(tmp_path):
    s, r, _ = setup(tmp_path, Consult())
    result = await s.message(r.run_id, r.scope, "AX-10 cold wash?", "q")
    assert (
        "AX-10 supports cold wash." in result["response"]
        and "manual.md#chars=" in result["response"]
    )
    assert result["evidence_refs"][0]["source_kind"] == "knowledge"
    events = s.store.events(r.run_id, r.scope)
    assert not any(e["kind"] == "tool_call" for e in events)
    assert s.harness.ledger.report(r.run_id)["calls"] == 3


@pytest.mark.asyncio
async def test_fabrication_is_not_published(tmp_path):
    s, r, _ = setup(tmp_path, Consult("AX-10 supports boiling water."))
    result = await s.message(r.run_id, r.scope, "wash?", "q")
    assert "boiling water" not in result["response"] and "不足" in result["response"]


@pytest.mark.asyncio
async def test_only_one_supplementary_search(tmp_path):
    p = Consult(repeat=True)
    s, r, _ = setup(tmp_path, p)
    result = await s.message(r.run_id, r.scope, "wash?", "q")
    assert p.n == 3 and "不足" in result["response"]
    events = s.store.events(r.run_id, r.scope)
    assert (
        sum(
            e["kind"] == "internal_tool" and e["payload"]["name"] == "search_knowledge"
            for e in events
        )
        == 2
    )


@pytest.mark.asyncio
async def test_retirement_between_read_and_publish(tmp_path):
    p = Consult()
    s, r, op = setup(tmp_path, p)
    generate = p.generate

    async def retired(req):
        if p.n == 2:
            s.knowledge.retire(op, "manual", "1")
        return await generate(req)

    p.generate = retired
    result = await s.message(r.run_id, r.scope, "wash?", "q")
    assert "AX-10 supports cold wash." not in result["response"]


@pytest.mark.asyncio
async def test_structured_product_tool_reads_current_catalog(tmp_path):
    class Product:
        model = "product-script"
        n = 0

        async def generate(self, req):
            self.n += 1
            return (
                ModelReply(
                    tool_calls=[
                        {"name": "get_product", "arguments": {"product_id": "shirt"}}
                    ]
                )
                if self.n == 1
                else ModelReply(text="price is 999")
            )

    s = ApplicationService(tmp_path, provider=Product())
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    result = await s.message(r.run_id, r.scope, "shirt current catalog", "q")
    assert "shirt-l" in result["response"] and "999" not in result["response"]
    assert "未提供" in result["response"]


@pytest.mark.asyncio
async def test_search_artifact_retains_navigable_evidence_preview(tmp_path):
    from servora.knowledge.scripted import knowledge_reply

    class Script:
        model = "demo-knowledge"

        async def generate(self, req):
            return knowledge_reply(req, "en", ["AX-10"])

    s, r, op = setup(tmp_path, Script())
    for n in range(5):
        s.knowledge.ingest(
            op,
            DocumentSpec(
                id=f"noise{n}",
                tenant_id="demo",
                version="1",
                locale="en",
                content="Other policy " + str(n),
                source="noise.md",
            ),
        )
        s.knowledge.publish(op, f"noise{n}", "1")
    result = await s.message(r.run_id, r.scope, "How should I wash AX-10?", "q")
    assert "AX-10 supports cold wash." in result["response"]
