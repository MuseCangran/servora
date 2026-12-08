"""Versioned knowledge authority. Chroma is an index, SQLite controls publication/ACL.

Operator is a trusted application principal, never constructed from model/tool args.
A replacement requires an expected current version and atomically retires the old one.
"""

import json
import sqlite3
import time
from contextlib import contextmanager
from datetime import datetime
from pydantic import Field, field_validator
from servora.contracts import Contract, EvidenceRef, canonical, digest, now
from servora.state.store import Forbidden, Conflict
from servora.knowledge.retrieval import Retriever


class Operator(Contract):
    tenant_id: str
    actor_id: str
    roles: list[str]


class DocumentSpec(Contract):
    id: str = Field(min_length=1, max_length=160)
    tenant_id: str
    version: str = Field(min_length=1, max_length=80)
    locale: str = "zh"
    content: str = Field(max_length=1000000)
    source: str = Field(min_length=1)
    media_type: str = "text/plain"
    product_refs: list[str] = Field(default_factory=list)
    allowed_customers: list[str] = Field(default_factory=list)
    effective_at: str = "2000-01-01T00:00:00+00:00"
    expires_at: str | None = None
    topic: str = ""
    fact_key: str = ""
    fact_value: str = ""

    @field_validator("effective_at", "expires_at")
    @classmethod
    def timestamp(cls, value):
        if value is not None and datetime.fromisoformat(value).tzinfo is None:
            raise ValueError("timezone_required")
        return value


class KnowledgeService:
    def __init__(self, path, index, mode="dense"):
        self.path, self.index, self.mode = str(path), index, mode
        self.retriever = Retriever(index)
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS documents(job TEXT PRIMARY KEY,tenant TEXT,id TEXT,version TEXT,status TEXT,spec TEXT,error TEXT, revision INTEGER, UNIQUE(tenant,id,version));
            CREATE TABLE IF NOT EXISTS chunks(id TEXT PRIMARY KEY,job TEXT,data TEXT);
            CREATE TABLE IF NOT EXISTS knowledge_events(seq INTEGER PRIMARY KEY AUTOINCREMENT,at TEXT,actor TEXT,job TEXT,status TEXT);
            PRAGMA user_version=1;
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        db.row_factory = sqlite3.Row
        try:
            with db:
                yield db
        finally:
            db.close()

    @contextmanager
    def publication_guard(self):
        # Serializes lifecycle changes through the final persisted published event.
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            yield

    def authorize(self, op, tenant):
        if op.tenant_id != tenant or "knowledge_admin" not in op.roles:
            raise Forbidden("knowledge_admin_required")

    def transition(self, db, op, job, status, error=None):
        db.execute(
            "UPDATE documents SET status=?,error=? WHERE job=?", (status, error, job)
        )
        db.execute(
            "INSERT INTO knowledge_events(at,actor,job,status) VALUES(?,?,?,?)",
            (now(), op.actor_id, job, status),
        )

    def ingest(self, op, spec):
        self.authorize(op, spec.tenant_id)
        job = digest([spec.tenant_id, spec.id, spec.version])
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = db.execute(
                "SELECT spec FROM documents WHERE job=?", (job,)
            ).fetchone()
            if old:
                if old["spec"] != canonical(spec.model_dump()):
                    raise Conflict("immutable_document_version")
                return job
            revision = db.execute(
                "SELECT coalesce(max(revision),0)+1 FROM documents WHERE tenant=? AND id=?",
                (spec.tenant_id, spec.id),
            ).fetchone()[0]
            db.execute(
                "INSERT INTO documents VALUES(?,?,?,?,?,?,?,?)",
                (
                    job,
                    spec.tenant_id,
                    spec.id,
                    spec.version,
                    "uploaded",
                    canonical(spec.model_dump()),
                    None,
                    revision,
                ),
            )
            self.transition(db, op, job, "uploaded")
        self.retry(op, job)
        return job

    def job(self, op, job):
        with self.db() as db:
            row = db.execute("SELECT * FROM documents WHERE job=?", (job,)).fetchone()
            if not row:
                raise ValueError("unknown_job")
            self.authorize(op, row["tenant"])
            return dict(row)

    def list_documents(self, op):
        self.authorize(op, op.tenant_id)
        with self.db() as db:
            return {
                "items": [
                    dict(row)
                    for row in db.execute(
                        "SELECT job,id,version,status,error,revision FROM documents WHERE tenant=? ORDER BY id,revision",
                        (op.tenant_id,),
                    )
                ]
            }

    def retry(self, op, job):
        # Serializes with retire/publish and other retries, including other processes.
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute("SELECT * FROM documents WHERE job=?", (job,)).fetchone()
            if not row:
                raise ValueError("unknown_job")
            self.authorize(op, row["tenant"])
            if row["status"] in {"indexed", "published"}:
                return
            if row["status"] == "retired":
                raise Conflict("retired_version_immutable")
            spec = json.loads(row["spec"])
            try:
                self.transition(db, op, job, "parsing")
                if spec["media_type"] not in {"text/plain", "text/markdown"}:
                    raise ValueError("unsupported_media_type")
                if not spec["content"].strip():
                    raise ValueError("empty_document")
                chunks = []
                for offset in range(0, len(spec["content"]), 700):
                    text = spec["content"][offset : offset + 700]
                    chunks.append(
                        {
                            "id": digest([job, offset, text]),
                            "job": job,
                            "text": text,
                            "tenant_id": spec["tenant_id"],
                            "location": f"{spec['source']}#chars={offset}:{offset + len(text)}",
                            "content_hash": digest(text),
                        }
                    )
                self.transition(db, op, job, "indexing")
                self.index.upsert(chunks)
                db.execute("DELETE FROM chunks WHERE job=?", (job,))
                for chunk in chunks:
                    db.execute(
                        "INSERT INTO chunks VALUES(?,?,?)",
                        (chunk["id"], job, canonical(chunk)),
                    )
                self.transition(db, op, job, "indexed")
            except Exception as error:
                self.transition(
                    db, op, job, "failed", type(error).__name__ + ":" + str(error)[:200]
                )

    def publish(self, op, doc_id, version, expected_current=None):
        self.authorize(op, op.tenant_id)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT * FROM documents WHERE tenant=? AND id=? AND version=?",
                (op.tenant_id, doc_id, version),
            ).fetchone()
            if not row or row["status"] not in {"indexed", "published"}:
                raise Conflict("version_not_indexed")
            if row["status"] == "published":
                return
            current = db.execute(
                "SELECT * FROM documents WHERE tenant=? AND id=? AND status='published'",
                (op.tenant_id, doc_id),
            ).fetchone()
            if (current["version"] if current else None) != expected_current:
                raise Conflict("publication_version_conflict")
            # A scheduled replacement is not allowed to create a gap by retiring the live version early.
            spec = json.loads(row["spec"])
            if datetime.fromisoformat(spec["effective_at"]) > datetime.fromisoformat(
                now()
            ):
                raise Conflict("not_yet_effective")
            if spec["expires_at"] and datetime.fromisoformat(
                spec["expires_at"]
            ) <= datetime.fromisoformat(now()):
                raise Conflict("expired_publication")
            if current and row["revision"] <= current["revision"]:
                raise Conflict("stale_publication")
            if current:
                self.transition(db, op, current["job"], "retired")
            self.transition(db, op, row["job"], "published")

    def retire(self, op, doc_id, version):
        self.authorize(op, op.tenant_id)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT job FROM documents WHERE tenant=? AND id=? AND version=?",
                (op.tenant_id, doc_id, version),
            ).fetchone()
            if not row:
                raise ValueError("unknown_version")
            self.transition(db, op, row["job"], "retired")

    def visible(self, scope, spec):
        stamp = datetime.fromisoformat(now())
        return (
            scope.tenant_id == spec["tenant_id"]
            and (
                not spec["allowed_customers"]
                or scope.customer_id in spec["allowed_customers"]
            )
            and datetime.fromisoformat(spec["effective_at"]) <= stamp
            and (
                not spec["expires_at"]
                or stamp < datetime.fromisoformat(spec["expires_at"])
            )
        )

    def search(
        self, scope, text, *, locale="zh", product_refs=None, mode=None, top_k=5
    ):
        started = time.monotonic()
        with self.db() as db:
            rows = db.execute(
                "SELECT c.data,d.spec FROM chunks c JOIN documents d ON d.job=c.job WHERE d.status='published' AND d.tenant=?",
                (scope.tenant_id,),
            ).fetchall()
        chunks, specs = [], {}
        for row in rows:
            spec = json.loads(row["spec"])
            chunk = json.loads(row["data"])
            if not self.visible(scope, spec) or spec["locale"] != locale:
                continue
            if (
                product_refs
                and spec["product_refs"]
                and not set(product_refs) & set(spec["product_refs"])
            ):
                continue
            chunks.append(chunk)
            specs[chunk["id"]] = spec
        mode = mode or self.mode
        ranking = self.retriever.search(text, chunks, mode, top_k)
        by_id = {c["id"]: c for c in chunks}
        items = []
        for id_ in ranking:
            c, spec = by_id[id_], specs[id_]
            ref = EvidenceRef(
                evidence_id=id_,
                source_kind="knowledge",
                source_id=spec["id"],
                version=spec["version"],
                location=c["location"],
                content_hash=c["content_hash"],
                scope=scope,
            ).model_dump()
            try:
                items.append({"ref": ref, **self.read_evidence(scope, ref)})
            except ValueError:
                continue  # concurrent retirement: fail closed
        return {
            "items": items,
            "configuration": {
                "mode": mode,
                "embedding": self.index.version,
                "rrf_k": 60,
                "reranker": "exact-token-coverage-v1" if mode == "rerank" else None,
            },
            "elapsed_ms": round((time.monotonic() - started) * 1000, 3),
        }

    def read_evidence(self, scope, ref):
        ref = EvidenceRef.model_validate(ref)
        if ref.scope != scope or ref.source_kind != "knowledge":
            raise Forbidden("evidence_scope_mismatch")
        with self.db() as db:
            row = db.execute(
                "SELECT c.data,d.spec,d.status FROM chunks c JOIN documents d ON c.job=d.job WHERE c.id=?",
                (ref.evidence_id,),
            ).fetchone()
        if not row:
            raise Forbidden("unknown_evidence")
        c, spec = json.loads(row["data"]), json.loads(row["spec"])
        if row["status"] != "published" or not self.visible(scope, spec):
            raise Forbidden("evidence_no_longer_visible")
        if (ref.source_id, ref.version, ref.location, ref.content_hash) != (
            spec["id"],
            spec["version"],
            c["location"],
            digest(c["text"]),
        ):
            raise Forbidden("evidence_binding_mismatch")
        return {
            "text": c["text"],
            "product_refs": spec["product_refs"],
            "topic": spec["topic"],
            "fact_key": spec["fact_key"],
            "fact_value": spec["fact_value"],
            "authority": "document_only_not_live_business_state",
        }

    def rebuild(self, op):
        self.authorize(op, op.tenant_id)
        # Immutable chunks + read-time lifecycle checks mean stale index rows never revive documents.
        with self.db() as db:
            rows = db.execute(
                "SELECT c.data FROM chunks c JOIN documents d ON c.job=d.job WHERE d.tenant=? AND d.status IN ('indexed','published')",
                (op.tenant_id,),
            ).fetchall()
        self.index.upsert([json.loads(row[0]) for row in rows])
        return {"indexed_chunks": len(rows)}
