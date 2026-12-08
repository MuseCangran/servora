import importlib.util
import pytest

pytest.importorskip("tau2")


def test_official_orchestrator_smoke_report(tmp_path):
    assert importlib.util.find_spec("evaluation.tau_smoke"), (
        "missing official orchestrator smoke"
    )
    from evaluation.tau_smoke import run_smoke

    report = run_smoke(tmp_path)
    assert report["status"] == "completed"
    assert report["official_db_equal_reference"] is True
    assert report["termination_reason"] == "user_stop"
    assert report["real_model_run"] is False and report["official_score"] is None
    assert (tmp_path / "trajectory.json").exists()
    assert report["task_hash"] and report["policy_hash"] and report["tool_schema_hash"]


def test_smoke_does_not_overwrite_existing_attempt(tmp_path):
    from evaluation.tau_smoke import run_smoke

    (tmp_path / "report.json").write_text('{"previous_failure":true}')
    with pytest.raises(FileExistsError):
        run_smoke(tmp_path)
    assert (tmp_path / "report.json").read_text() == '{"previous_failure":true}'
