"""Durable, source-validated preferences. Events own history; StateStore owns task facts.

No automatic migration from legacy profiles. Only verified customer scopes and
verbatim user preference values may be persisted. Summaries are preference hints.
"""

import json
import sqlite3
from contextlib import contextmanager
from datetime import datetime
from servora.contracts import canonical, digest, now
from servora.state.store import Forbidden

PREFERENCE_KEYS = {"size", "color", "style", "language", "contact_preference"}


class MemoryService:
    def __init__(self, path, events, index=None):
        self.path, self.events, self.index = str(path), events, index
        with self.db() as db:
            db.executescript("""
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS memory_records(id TEXT PRIMARY KEY, owner TEXT, key TEXT, data TEXT);
            CREATE TABLE IF NOT EXISTS memory_heads(owner TEXT, key TEXT, id TEXT, watermark TEXT, PRIMARY KEY(owner,key));
            CREATE TABLE IF NOT EXISTS memory_jobs(id TEXT PRIMARY KEY, result TEXT);
            PRAGMA user_version=1;
            """)

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=10)
        try:
            with db:
                yield db
        finally:
            db.close()

    def owner(self, scope):
        if not scope.customer_id:
            raise Forbidden("verified_customer_required")
        return canonical([scope.tenant_id, scope.customer_id])

    def upsert(
        self,
        scope,
        *,
        key,
        value,
        source,
        kind="preference",
        expires_at=None,
        check_cancelled=lambda: None,
    ):
        check_cancelled()
        owner = self.owner(scope)
        if key not in PREFERENCE_KEYS or kind not in {"preference", "summary"}:
            raise ValueError("non_preference_memory_forbidden")
        if not isinstance(value, str) or not value.strip() or len(value) > 160:
            raise ValueError("invalid_preference_value")
        if expires_at:
            expiry = datetime.fromisoformat(expires_at)
            if expiry.tzinfo is None:
                raise ValueError("timezone_required")
            expires_at = expiry.isoformat()
        state = self.events.load(source["run_id"], scope)
        if state.scope.customer_id != scope.customer_id:
            raise Forbidden("unverified_source")
        event = next(
            (
                e
                for e in self.events.events(source["run_id"], scope)
                if e["event_id"] == source["event_id"]
            ),
            None,
        )
        if (
            not event
            or event["scope"].get("customer_id") != scope.customer_id
            or event["kind"] != "context_message"
            or event["payload"]["message"]["role"] != "user"
            or value not in event["payload"]["message"]["content"]
        ):
            raise ValueError("preference_requires_verbatim_user_source")
        stamp = event["timestamp"]
        id_ = digest([owner, key, value, source, kind])
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            head = db.execute(
                "SELECT id,watermark FROM memory_heads WHERE owner=? AND key=?",
                (owner, key),
            ).fetchone()
            old = None
            if head:
                old = json.loads(
                    db.execute(
                        "SELECT data FROM memory_records WHERE id=?", (head[0],)
                    ).fetchone()[0]
                )
                if id_ == head[0] and not old["deleted_at"]:
                    return old
                if stamp <= head[1]:
                    raise ValueError("stale_memory_candidate")
                if kind == "summary" and old["kind"] == "preference":
                    raise ValueError("summary_cannot_replace_preference")
            record = dict(
                id=id_,
                scope=scope.model_dump(),
                kind=kind,
                key=key,
                value=value,
                source_event=source,
                created_at=now(),
                observed_at=stamp,
                expires_at=expires_at,
                supersedes=head[0] if head else None,
                deleted_at=None,
                authority="interpretation_only",
            )
            check_cancelled()
            db.execute(
                "INSERT INTO memory_records VALUES(?,?,?,?)",
                (id_, owner, key, canonical(record)),
            )
            db.execute(
                "INSERT OR REPLACE INTO memory_heads VALUES(?,?,?,?)",
                (owner, key, id_, stamp),
            )
            check_cancelled()
        return record

    def search(self, scope, query, limit=5):
        if not 1 <= limit <= 20:
            raise ValueError("invalid_limit")
        if not scope.customer_id:
            return []
        with self.db() as db:
            rows = db.execute(
                "SELECT r.data FROM memory_heads h JOIN memory_records r ON r.id=h.id WHERE h.owner=? ORDER BY h.key",
                (self.owner(scope),),
            ).fetchall()
        records = [json.loads(r[0]) for r in rows]
        records = [
            r
            for r in records
            if not r["deleted_at"]
            and (
                not r["expires_at"]
                or datetime.fromisoformat(r["expires_at"])
                > datetime.fromisoformat(now())
            )
        ]
        # Index ranking never overrides authoritative heads/tombstones.
        records.sort(
            key=lambda r: (str(r["value"]).casefold() not in query.casefold(), r["key"])
        )
        return records[:limit]

    def forget(self, scope, memory_id, check_cancelled=lambda: None):
        check_cancelled()
        owner = self.owner(scope)
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT data FROM memory_records WHERE id=? AND owner=?",
                (memory_id, owner),
            ).fetchone()
            if not row:
                raise Forbidden("memory_scope_mismatch")
            record = json.loads(row[0])
            if record["deleted_at"]:
                return  # replay keeps the original deletion boundary
            check_cancelled()
            # Forgetting a historical preference also forgets its correction chain.
            stamp = now()
            rows = db.execute(
                "SELECT id,data FROM memory_records WHERE owner=? AND key=?",
                (owner, record["key"]),
            ).fetchall()
            for id_, data in rows:
                item = json.loads(data)
                item["deleted_at"] = item["deleted_at"] or stamp
                item["value"] = ""  # erase payload; retain provenance/tombstone
                db.execute(
                    "UPDATE memory_records SET data=? WHERE id=?",
                    (canonical(item), id_),
                )
            db.execute(
                "UPDATE memory_heads SET watermark=? WHERE owner=? AND key=?",
                (stamp, owner, record["key"]),
            )
            check_cancelled()
        if self.index:
            self.rebuild_index()

    def rebuild_index(self):
        # Hold writer lock through indexing: forget linearizes before or after rebuild.
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            records = [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT r.data FROM memory_heads h JOIN memory_records r ON h.id=r.id"
                )
            ]
            live = [
                r
                for r in records
                if not r["deleted_at"]
                and (
                    not r["expires_at"]
                    or datetime.fromisoformat(r["expires_at"])
                    > datetime.fromisoformat(now())
                )
            ]
            if self.index:
                self.index.replace(live)
            return len(live)

    def maintain(self, job_id):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            previous = db.execute(
                "SELECT result FROM memory_jobs WHERE id=?", (job_id,)
            ).fetchone()
            if previous:
                return json.loads(previous[0])
            result = {
                "job_id": job_id,
                "status": "completed",
                "mode": "deterministic",
                "model_calls": 0,
            }
            # Expired data is tombstoned, never simply removed from an index.
            for id_, data in db.execute(
                "SELECT id,data FROM memory_records"
            ).fetchall():
                item = json.loads(data)
                if (
                    item["expires_at"]
                    and datetime.fromisoformat(item["expires_at"])
                    <= datetime.fromisoformat(now())
                    and not item["deleted_at"]
                ):
                    item.update(deleted_at=now(), value="")
                    db.execute(
                        "UPDATE memory_records SET data=? WHERE id=?",
                        (canonical(item), id_),
                    )
        self.rebuild_index()
        with self.db() as db:
            db.execute(
                "INSERT OR IGNORE INTO memory_jobs VALUES(?,?)",
                (job_id, canonical(result)),
            )
        return result
