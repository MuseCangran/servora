from pathlib import Path
import pytest
from servora.skills.registry import SkillRegistry
from servora.contracts import RunState, Scope, VersionSet


def setup(tmp_path):
    root = tmp_path / "skills"
    skill = root / "retail-cancel"
    skill.mkdir(parents=True)
    (skill / "SKILL.md").write_text(
        '---\nname: retail-cancel\nversion: "1"\ndescription: Cancel\n---\nOLD RULE'
    )
    (skill / "rules.txt").write_text("old resource")
    return root, skill


def registry(root, tmp_path):
    return SkillRegistry(root=root, archive=tmp_path / "archive")


def test_catalog_omits_body_and_load_is_version_pinned(tmp_path):
    root, skill = setup(tmp_path)
    r = registry(root, tmp_path)
    pins = r.pin()
    assert "OLD RULE" not in str(r.catalog(versions=pins))
    (skill / "SKILL.md").write_text(
        '---\nname: retail-cancel\nversion: "2"\ndescription: New\n---\nNEW RULE'
    )
    (skill / "rules.txt").write_text("new resource")
    r.reload()
    assert (
        "OLD RULE"
        in r.load("retail-cancel", "1", content_hash=pins["retail-cancel"])["body"]
    )
    assert r.pin() != pins
    restarted = registry(root, tmp_path)
    assert (
        restarted.read_resource("retail-cancel", pins["retail-cancel"], "rules.txt")
        == "old resource"
    )
    with pytest.raises(ValueError):
        r.load("retail-cancel", "2", content_hash=pins["retail-cancel"])


def test_activation_deduplicates_and_write_gate_is_not_authority(tmp_path):
    root, _ = setup(tmp_path)
    r = registry(root, tmp_path)
    s = RunState(
        scope=Scope(tenant_id="t", actor_id="a", conversation_id="c", case_id="c"),
        versions=VersionSet(skills=r.pin()),
    )
    assert not r.permits(s, "retail-cancel")
    r.activate(s, "retail-cancel", "1", "e1", "primary")
    r.activate(s, "retail-cancel", "1", "e2", "primary")
    assert len(s.loaded_skills) == 1
    assert s.loaded_skills["retail-cancel"]["source_event"] == "e1"
    assert r.permits(s, "retail-cancel")
    assert not r.permits(s, "retail-cancel", role="research")
    s.loaded_skills["retail-cancel"]["body"] = "tampered"
    assert not r.permits(s, "retail-cancel")


@pytest.mark.parametrize(
    "path", ["../SKILL.md", "/etc/passwd", "a/../../x", "link", "a\\..\\secret"]
)
def test_resource_traversal_rejected(tmp_path, path):
    root, skill = setup(tmp_path)
    (skill / "link").symlink_to("/etc/passwd")
    r = registry(root, tmp_path)
    with pytest.raises(ValueError):
        r.read_resource("retail-cancel", r.pin()["retail-cancel"], path)


def test_legacy_pin_migrates_exact_body_without_new_resources(tmp_path):
    from servora.contracts import digest

    root, _ = setup(tmp_path)
    r = registry(root, tmp_path)
    old_body = (root / "retail-cancel/SKILL.md").read_text()
    state = RunState(
        scope=Scope(tenant_id="t", actor_id="a", conversation_id="c", case_id="c"),
        versions=VersionSet(skills={"retail-cancel": digest(old_body)}),
    )
    assert hasattr(r, "ensure_pins")
    r.ensure_pins(state)
    assert (
        r.load("retail-cancel", "1", content_hash=digest(old_body))["body"] == old_body
    )
    with pytest.raises(ValueError):
        r.read_resource("retail-cancel", digest(old_body), "rules.txt")
