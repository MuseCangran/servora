"""Content-addressed, immutable skill snapshots. Activation never grants approval."""

import json
from copy import deepcopy
from pathlib import Path, PurePosixPath
import yaml
from servora.contracts import digest, canonical


class SkillRegistry:
    def __init__(self, root=None, archive=None):
        self.root = Path(root or Path(__file__).parents[2] / "skills")
        self.archive = Path(archive) if archive else None
        if self.archive:
            self.archive.mkdir(parents=True, exist_ok=True)
        self.documents, self.current = {}, {}
        self.reload()

    def reload(self):
        current = {}
        for file in sorted(self.root.glob("*/SKILL.md")):
            if file.is_symlink() or file.parent.is_symlink():
                raise ValueError("symlink_skill")
            body = file.read_text()
            header = yaml.safe_load(body.split("---", 2)[1])
            if not isinstance(header, dict) or "version" not in header:
                continue  # legacy EchoMind skills are not published to this harness
            name, version = header["name"], str(header["version"])
            if name != file.parent.name:
                raise ValueError("skill_name_mismatch")
            resources = {}
            for path in file.parent.rglob("*"):
                if not path.is_file() or path == file or path.is_symlink():
                    continue
                if any(p.is_symlink() for p in path.parents if p != file.parent):
                    continue
                if not path.resolve().is_relative_to(file.parent.resolve()):
                    continue
                if path.stat().st_size > 256000:
                    raise ValueError("skill_resource_too_large")
                resources[path.relative_to(file.parent).as_posix()] = path.read_text()
            doc = {
                "name": name,
                "version": version,
                "description": header["description"],
                "body": body,
                "source": str(file.resolve()),
                "resources": resources,
                "roles": header.get("roles", ["primary"]),
            }
            doc["content_hash"] = digest(doc)
            self.documents[doc["content_hash"]] = doc
            if self.archive:
                dest = self.archive / (doc["content_hash"] + ".json")
                # Exclusive immutable creation; no overwriting an existing snapshot.
                try:
                    with dest.open("x") as out:
                        out.write(canonical(doc))
                except FileExistsError:
                    pass
            current[name] = doc["content_hash"]
        self.current = current

    @property
    def content_hash(self):
        return self.current["retail-cancel"]

    def pin(self):
        return dict(self.current)

    def _document(self, content_hash):
        if (
            not isinstance(content_hash, str)
            or len(content_hash) != 64
            or any(c not in "0123456789abcdef" for c in content_hash)
        ):
            raise ValueError("invalid_skill_hash")
        doc = self.documents.get(content_hash)
        if doc is None and self.archive:
            try:
                doc = json.loads((self.archive / (content_hash + ".json")).read_text())
            except FileNotFoundError:
                pass
        valid = doc is not None and (
            digest({k: v for k, v in doc.items() if k != "content_hash"})
            == content_hash
            or (
                doc.get("legacy_body_hash") is True
                and digest(doc["body"]) == content_hash
            )
        )
        if not valid:
            raise ValueError("skill_snapshot_unavailable_or_corrupt")
        return deepcopy(doc)

    def ensure_pins(self, state):
        for name, hash_ in state.versions.skills.items():
            try:
                self._document(hash_)
                continue
            except ValueError:
                pass
            old = state.loaded_skills.get(name)
            candidate = old or self.load(
                name, self._document(self.current[name])["version"]
            )
            if digest(candidate["body"]) != hash_:
                raise ValueError("pinned_skill_unavailable")
            doc = {k: candidate[k] for k in ("name", "version", "description", "body")}
            doc.update(
                source="phase01-pinned-body",
                roles=["primary"],
                resources={},
                legacy_body_hash=True,
                content_hash=hash_,
            )
            self.documents[hash_] = doc
            if self.archive:
                try:
                    with (self.archive / (hash_ + ".json")).open("x") as f:
                        f.write(canonical(doc))
                except FileExistsError:
                    pass
            if old:
                old.setdefault("role", "primary")
                old.setdefault("source_event", "phase01-activation")

    def catalog(self, role="primary", versions=None):
        result = []
        for hash_ in (versions if versions is not None else self.current).values():
            doc = self._document(hash_)
            if role in doc["roles"]:
                result.append(
                    {
                        k: doc[k]
                        for k in (
                            "name",
                            "version",
                            "description",
                            "content_hash",
                            "source",
                        )
                    }
                )
        return result

    def load(self, name, version, scope=None, content_hash=None):
        doc = self._document(content_hash or self.current.get(name, ""))
        if doc["name"] != name or doc["version"] != version:
            raise ValueError("unknown_skill_version")
        return {k: v for k, v in doc.items() if k != "resources"}

    def activate(self, state, name, version, source_event, role="primary"):
        hash_ = state.versions.skills.get(name)
        if not hash_:
            raise ValueError("skill_not_pinned")
        doc = self.load(name, version, state.scope, hash_)
        if role not in doc["roles"]:
            raise ValueError("skill_role_forbidden")
        existing = state.loaded_skills.get(name)
        if existing:
            if existing["content_hash"] != hash_ or existing["role"] != role:
                raise ValueError("skill_activation_conflict")
            return existing
        doc.update(source_event=source_event, role=role)
        state.loaded_skills[name] = doc
        return doc

    def permits(self, state, name, role="primary"):
        active = state.loaded_skills.get(name)
        if not active or active.get("role") != role:
            return False
        try:
            doc = self.load(
                name,
                active["version"],
                content_hash=state.versions.skills.get(name, ""),
            )
            return (
                active["content_hash"] == doc["content_hash"]
                and active["body"] == doc["body"]
                and role in doc["roles"]
            )
        except (ValueError, KeyError):
            return False

    def read_resource(self, name, content_hash, relative_path, scope=None):
        path = PurePosixPath(relative_path)
        if (
            path.is_absolute()
            or ".." in path.parts
            or "\\" in relative_path
            or not relative_path
        ):
            raise ValueError("resource_path_forbidden")
        doc = self._document(content_hash)
        if doc["name"] != name or relative_path not in doc["resources"]:
            raise ValueError("resource_not_in_snapshot")
        return doc["resources"][relative_path]
