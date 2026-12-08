"""Scoped immutable evidence. Reading never invokes a tool."""

import json
from servora.contracts import ArtifactRef, canonical, digest
from servora.runtime.budget import _transaction
from servora.state.store import Forbidden


class ArtifactStore:
    def __init__(self, path):
        self.path = str(path)
        with _transaction(self.path) as db:
            db.execute(
                "CREATE TABLE IF NOT EXISTS artifacts(id TEXT PRIMARY KEY, scope TEXT, hash TEXT, content TEXT)"
            )

    def put(self, scope, content):
        raw = canonical(content)
        hash_ = digest(content)
        id_ = digest([scope.model_dump(), hash_])
        ref = ArtifactRef(
            artifact_id=id_,
            content_hash=hash_,
            media_type="application/json",
            size=len(raw.encode()),
            scope=scope,
        )
        with _transaction(self.path) as db:
            db.execute(
                "INSERT OR IGNORE INTO artifacts VALUES(?,?,?,?)",
                (id_, canonical(scope.model_dump()), hash_, raw),
            )
        return ref.model_dump()

    def read(self, scope, ref):
        ref = ArtifactRef.model_validate(ref)
        with _transaction(self.path) as db:
            row = db.execute(
                "SELECT scope,hash,content FROM artifacts WHERE id=?",
                (ref.artifact_id,),
            ).fetchone()
        if not row:
            raise Forbidden("artifact_unavailable")
        owner = json.loads(row[0])
        expected = scope.model_dump()
        if any(
            owner[k] != expected[k]
            for k in ("tenant_id", "actor_id", "conversation_id", "case_id")
        ) or (owner["customer_id"] and owner["customer_id"] != expected["customer_id"]):
            raise Forbidden("artifact_scope_mismatch")
        if (
            ref.scope.model_dump() != owner
            or ref.content_hash != row[1]
            or digest(json.loads(row[2])) != row[1]
        ):
            raise Forbidden("artifact_ref_tampered")
        return json.loads(row[2])
