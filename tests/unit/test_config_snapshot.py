import pytest
from servora.runtime.budget import Budget
from servora.application.service import ApplicationService
from servora.contracts import Scope


def test_invalid_budget_and_negative_price_rejected():
    with pytest.raises(ValueError):
        Budget(run_tokens=-1)
    with pytest.raises(ValueError):
        Budget(prices={"input": "-1", "output": "0"}, price_version="bad")


def test_run_config_snapshot_is_fixed(tmp_path):
    s = ApplicationService(tmp_path, budget=Budget(run_model_calls=3, run_tokens=10000))
    r = s.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    assert r.model_config_snapshot["model"] == "scripted-v1"
    assert r.model_config_snapshot["budget"]["run_model_calls"] == 3
    restarted = ApplicationService(tmp_path, budget=Budget(run_model_calls=50))
    old = restarted.store.load(r.run_id, r.scope)
    assert old.model_config_snapshot == r.model_config_snapshot


@pytest.mark.asyncio
async def test_restart_cannot_enlarge_request_budget(tmp_path):
    from servora.contracts import ModelReply

    class LoadThenAnswer:
        model = "scripted-v1"
        requests = []

        async def generate(self, req):
            self.requests.append(req)
            return ModelReply(
                tool_calls=[
                    {
                        "name": "load_skill",
                        "arguments": {"name": "retail-cancel", "version": "1"},
                    }
                ]
            )

    first = ApplicationService(tmp_path, budget=Budget(model_calls=1, output_limit=16))
    r = first.create(
        Scope(tenant_id="demo", actor_id="a", conversation_id="c", case_id="c")
    )
    model = LoadThenAnswer()
    restarted = ApplicationService(
        tmp_path, provider=model, budget=Budget(model_calls=10, output_limit=512)
    )
    result = await restarted.message(r.run_id, r.scope, "hello", "1")
    assert result["status"] == "budget_exhausted"
    assert len(model.requests) == 1 and model.requests[0].output_limit == 16
