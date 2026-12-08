import asyncio
import threading
import json
import pytest
from servora.contracts import RunState, ModelReply, RunInput
from servora.verification.publish import publish_knowledge
from evaluation.components.runner import score_qa
from test_knowledge_lifecycle import setup, ingest
from test_memory_lifecycle import setup as memory_setup, put


def test_expired_replacement_keeps_current_publication(tmp_path):
    k, op, s = setup(tmp_path)
    ingest(k, op)
    k.publish(op, "manual", "1")
    ingest(k, op, "2", expires_at="2000-01-01T00:00:00+00:00")
    with pytest.raises(ValueError):
        k.publish(op, "manual", "2", expected_current="1")
    assert k.search(s, "wash", locale="en")["items"][0]["ref"]["version"] == "1"


def test_publication_invalidated_claim_is_not_ignored(tmp_path):
    k, op, s = setup(tmp_path)
    ingest(k, op)
    k.publish(op, "manual", "1")
    item = k.search(s, "wash", locale="en")["items"][0]
    ref = item["ref"]
    state = RunState(
        scope=s, active_request={"read_evidence": {ref["evidence_id"]: ref}}
    )
    original = k.read_evidence
    n = 0

    def retire_after_first(scope, ref):
        nonlocal n
        n += 1
        result = original(scope, ref)
        if n == 1:
            k.retire(op, "manual", "1")
        return result

    k.read_evidence = retire_after_first
    text, refs, _ = publish_knowledge(
        state,
        {"disposition": "answer", "claims": [{"ref": ref, "quote": item["text"]}]},
        k,
    )
    assert not refs and "不足" in text


@pytest.mark.parametrize(
    "content", ["Current stock is 50; the price is $900.", "当前库存50件，现价900元。"]
)
def test_live_facts_blocked_even_without_optional_metadata(tmp_path, content):
    k, op, s = setup(tmp_path)
    ingest(k, op, content=content)
    k.publish(op, "manual", "1")
    item = k.search(s, "stock", locale="en")["items"][0]
    ref = item["ref"]
    state = RunState(
        scope=s, active_request={"read_evidence": {ref["evidence_id"]: ref}}
    )
    text, refs, _ = publish_knowledge(
        state, {"disposition": "answer", "claims": [{"ref": ref, "quote": content}]}, k
    )
    assert not refs and "不足" in text


def test_forget_replay_does_not_delete_new_preference(tmp_path):
    store, s, m = memory_setup(tmp_path)
    old = put(store, s, m, "M")
    m.forget(s, old["id"])
    put(store, s, m, "L")
    m.forget(s, old["id"])
    assert [r["value"] for r in m.search(s, "")] == ["L"]


def test_conflict_oracle_requires_distinct_opposing_sources():
    case = next(
        c
        for c in json.load(open("data/knowledge/qa.json"))
        if c["oracle"]["behavior"] == "conflict"
    )
    one = case["oracle"]["evidence"][0]
    assert not score_qa(
        case, {"response": "冲突 " + one["quote"], "evidence_refs": [one, one]}
    )["success"]


@pytest.mark.asyncio
async def test_cancel_waits_for_internal_worker_and_prevents_late_memory_write(
    tmp_path,
):
    from servora.application.service import ApplicationService
    from servora.contracts import Scope

    entered = threading.Event()
    release = threading.Event()

    class Remember:
        model = "remember-cancel"

        async def generate(self, req):
            return ModelReply(
                tool_calls=[
                    {
                        "name": "remember_preference",
                        "arguments": {"key": "size", "value": "M"},
                    }
                ]
            )

    s = ApplicationService(tmp_path, provider=Remember())
    scope = Scope(
        tenant_id="demo",
        actor_id="a",
        customer_id="alice",
        conversation_id="c",
        case_id="c",
    )
    r = s.create(scope)
    original = s.memory.upsert

    def blocked(*args, **kwargs):
        entered.set()
        assert release.wait(5)
        return original(*args, **kwargs)

    s.memory.upsert = blocked
    task = asyncio.create_task(s.message(r.run_id, scope, "记住 size=M", "memory"))
    assert await asyncio.to_thread(entered.wait, 2)
    cancel = asyncio.create_task(
        s.submit(r.run_id, scope, RunInput(event_id="cancel", kind="cancel"))
    )
    await asyncio.sleep(0.05)
    release.set()
    await cancel
    outcome = (await asyncio.gather(task, return_exceptions=True))[0]
    assert isinstance(outcome, asyncio.CancelledError)
    assert s.memory.search(scope, "") == []
    assert s.store.load(r.run_id, scope).active_request is None
