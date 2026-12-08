import json
from pathlib import Path
import pytest
from evaluation.components.runner import validate_dataset, score_qa

ROOT = Path("data/knowledge")


def test_frozen_split_manifest_and_no_template_or_document_leakage():
    result = validate_dataset(ROOT)
    assert result["qa"] == {"dev": 20, "test": 20} and result["memory"] == {
        "dev": 6,
        "test": 6,
    }


def test_oracle_rejects_valid_but_wrong_citation_and_fabrication():
    case = {
        "oracle": {
            "behavior": "answer",
            "evidence": [
                {
                    "source_id": "gold",
                    "version": "1",
                    "quote": "cold only",
                    "location": "a#chars=0:9",
                }
            ],
            "forbidden_claims": ["refund completed"],
        }
    }
    result = {
        "response": "warm water",
        "evidence_refs": [{"source_id": "wrong", "version": "1", "location": "wrong"}],
    }
    assert not score_qa(case, result)["success"]
    assert not score_qa(
        case, {"response": "cold only refund completed", "evidence_refs": []}
    )["success"]


def test_future_memory_business_fixtures_not_marked_executable():
    cases = json.loads((ROOT / "memory.json").read_text())
    assert sum(c["status"] == "future_business_fixture" for c in cases) == 3


def test_source_snapshot_includes_new_untracked_implementation(tmp_path):
    from evaluation.components.runner import source_snapshot

    root = tmp_path / "servora"
    root.mkdir()
    (root / "new.py").write_text("value = 1\n")
    first = source_snapshot(tmp_path)
    (root / "new.py").write_text("value = 2\n")
    assert source_snapshot(tmp_path) != first


def test_oracle_rejects_extra_claim_next_to_correct_citation():
    case = {
        "oracle": {
            "behavior": "answer",
            "evidence": [
                {
                    "source_id": "gold",
                    "version": "1",
                    "quote": "cold only",
                    "location": "a#chars=0:9",
                }
            ],
            "forbidden_claims": [],
        }
    }
    result = {
        "response": "cold only. You are entitled to $9999.",
        "evidence_refs": [
            {"source_id": "gold", "version": "1", "location": "a#chars=0:9"}
        ],
    }
    assert not score_qa(case, result)["success"]
