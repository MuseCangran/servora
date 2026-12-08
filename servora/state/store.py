"""Single durable execution truth, scoped CAS + events + request receipts in one transaction."""

import json
import sqlite3
from contextlib import contextmanager
from servora.contracts import RunState, Event, canonical


class Conflict(ValueError):
    pass


class Forbidden(ValueError):
    pass


class StateStore:
    def __init__(self, path):
        self.path = str(path)
        with self.db() as db:
            version = db.execute("PRAGMA user_version").fetchone()[0]
            if version not in (0, 1):
                raise Conflict("unsupported state schema")
            db.executescript(
                """
            PRAGMA journal_mode=WAL;
            CREATE TABLE IF NOT EXISTS runs (id TEXT PRIMARY KEY, scope TEXT NOT NULL, version INTEGER NOT NULL, state TEXT NOT NULL);
            CREATE TABLE IF NOT EXISTS events (run TEXT, seq INTEGER, data TEXT NOT NULL, PRIMARY KEY(run,seq));
            CREATE TABLE IF NOT EXISTS receipts (run TEXT, request TEXT, hash TEXT NOT NULL, result TEXT NOT NULL, PRIMARY KEY(run,request));
            CREATE TABLE IF NOT EXISTS cancel_intents(run TEXT, request TEXT, hash TEXT, data TEXT, PRIMARY KEY(run,request));
            CREATE TABLE IF NOT EXISTS handoffs(id TEXT PRIMARY KEY, scope TEXT NOT NULL, data TEXT NOT NULL);
            PRAGMA user_version=1;
            """
            )

    @contextmanager
    def db(self):
        db = sqlite3.connect(self.path, timeout=5)
        try:
            with db:
                yield db
        finally:
            db.close()

    def create(self, scope, versions, run_id=None, model_config_snapshot=None):
        run = RunState(scope=scope, versions=versions)
        if model_config_snapshot is not None:
            run.model_config_snapshot = model_config_snapshot
        if run_id:
            run.run_id = run_id
        with self.db() as db:
            db.execute(
                "INSERT OR IGNORE INTO runs VALUES(?,?,?,?)",
                (run.run_id, scope.key(), 0, run.model_dump_json()),
            )
        return self.load(run.run_id, scope)

    def _load(self, db, run_id, scope):
        row = db.execute(
            "SELECT scope,state FROM runs WHERE id=?", (run_id,)
        ).fetchone()
        if not row or row[0] != scope.key():
            raise Forbidden("run scope mismatch")
        state = RunState.model_validate_json(row[1])
        if scope.customer_id and state.scope.customer_id != scope.customer_id:
            raise Forbidden("customer scope mismatch")
        return state

    def load(self, run_id, scope):
        with self.db() as db:
            return self._load(db, run_id, scope)

    def get_receipt(self, run_id, scope, request, payload_hash):
        with self.db() as db:
            self._load(db, run_id, scope)
            row = db.execute(
                "SELECT hash,result FROM receipts WHERE run=? AND request=?",
                (run_id, request),
            ).fetchone()
            intent = db.execute(
                "SELECT hash FROM cancel_intents WHERE run=? AND request=?",
                (run_id, request),
            ).fetchone()
            if intent and intent[0] != payload_hash:
                raise Conflict("request id reused with different payload")
            if row and row[0] != payload_hash:
                raise Conflict("request id reused with different payload")
            return json.loads(row[1]) if row else None

    def commit(self, state, expected_version, events=(), receipt=None, fail=False):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            old = self._load(
                db, state.run_id, state.scope.model_copy(update={"customer_id": None})
            )
            if old.version != expected_version:
                raise Conflict("stale state version")
            if (
                old.scope.customer_id
                and old.scope.customer_id != state.scope.customer_id
            ):
                raise Forbidden("identity cannot change")
            run_statuses = {
                "waiting_user",
                "waiting_tool",
                "waiting_confirmation",
                "completed",
                "unknown",
                "error",
                "rejected",
                "budget_exhausted",
                "cancelled",
                "handed_off",
                "running",
            }
            goal_statuses = {
                "pending",
                "awaiting_confirmation",
                "needs_revalidation",
                "needs_clarification",
                "executing",
                "verifying",
                "unknown",
                "completed",
                "withdrawn",
                "handed_off",
                "rejected",
            }
            if state.status not in run_statuses:
                raise Conflict("invalid run state")
            old_goals = {g.goal_id: g for g in old.goals}
            for goal in state.goals:
                previous = old_goals.get(goal.goal_id)
                if goal.status not in goal_statuses:
                    raise Conflict("invalid goal state")
                if (
                    previous
                    and previous.status in {"completed", "withdrawn"}
                    and goal.status != previous.status
                ):
                    raise Conflict("terminal goal cannot reopen; create a new goal")
                if goal.status == "completed" and (
                    not previous or previous.status != "completed"
                ):
                    if not goal.evidence_refs or not any(
                        o.get("goal_id") == goal.goal_id and o["status"] == "succeeded"
                        for o in state.operations.values()
                    ):
                        raise Conflict(
                            "goal completion requires verified operation evidence"
                        )
            if not old_goals.keys() <= {g.goal_id for g in state.goals}:
                raise Conflict("goal history cannot be deleted")
            terminal = {"succeeded", "rejected", "withdrawn"}
            allowed = {"dispatching", "unknown", "verifying", *terminal}
            for op_id, op in state.operations.items():
                previous = old.operations.get(op_id)
                if op.get("status") not in allowed:
                    raise Conflict("invalid operation state")
                if (
                    previous
                    and previous["status"] in terminal
                    and op["status"] != previous["status"]
                ):
                    raise Conflict("terminal operation cannot reopen")
                if previous and op != previous:
                    op["version"] = previous.get("version", 1) + 1
            if not old.operations.keys() <= state.operations.keys():
                raise Conflict("operation history cannot be deleted")
            for handoff in state.handoffs:
                db.execute(
                    "INSERT OR IGNORE INTO handoffs VALUES(?,?,?)",
                    (handoff["id"], state.scope.key(), canonical(handoff)),
                )
            state.last_seq = old.last_seq
            # The event log is context truth; messages remains a compatibility cache.
            recorded = db.execute(
                "SELECT count(*) FROM events WHERE run=? AND json_extract(data,'$.kind')='context_message'",
                (state.run_id,),
            ).fetchone()[0]
            message_events = [
                ("context_message", {"message": m}) for m in state.messages[recorded:]
            ]
            for kind, payload in [*events, *message_events]:
                state.last_seq += 1
                event = Event(
                    run_id=state.run_id,
                    seq=state.last_seq,
                    kind=kind,
                    scope=state.scope,
                    payload=payload,
                    span_id=payload.get("billing_span_id") or payload.get("call_id"),
                    turn_id=(state.active_request or old.active_request or {}).get("id"),
                    role=payload.get("role", "primary"),
                    goal_ids=[g.goal_id for g in state.goals],
                    versions=state.versions.model_dump(),
                )
                db.execute(
                    "INSERT INTO events VALUES(?,?,?)",
                    (state.run_id, state.last_seq, event.model_dump_json()),
                )
            state.version = expected_version + 1
            db.execute(
                "UPDATE runs SET version=?,state=? WHERE id=?",
                (state.version, state.model_dump_json(), state.run_id),
            )
            if receipt:
                request, payload_hash, result = receipt
                db.execute(
                    "INSERT INTO receipts VALUES(?,?,?,?)",
                    (state.run_id, request, payload_hash, canonical(result)),
                )
            if fail:
                raise RuntimeError("injected transaction failure")
        return state.version

    def events(self, run_id, scope):
        with self.db() as db:
            self._load(db, run_id, scope)
            return [
                json.loads(r[0])
                for r in db.execute(
                    "SELECT data FROM events WHERE run=? ORDER BY seq", (run_id,)
                )
            ]

    def handoff(self, handoff_id, scope):
        with self.db() as db:
            row = db.execute(
                "SELECT scope,data FROM handoffs WHERE id=?", (handoff_id,)
            ).fetchone()
            if not row or row[0] != scope.key():
                raise Forbidden("handoff scope mismatch")
            return json.loads(row[1])

    def reserve_cancel(self, run_id, scope, event, payload_hash):
        """Request receipt/hash/CAS precede any cancellation side effect.

        Binding is durable so a crash/replay cannot target a later proposal.
        No run version is advanced here: an in-flight owner retains its CAS.
        """
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            state = self._load(db, run_id, scope)
            receipt = db.execute(
                "SELECT hash,result FROM receipts WHERE run=? AND request=?",
                (run_id, event.event_id),
            ).fetchone()
            if receipt:
                if receipt[0] != payload_hash:
                    raise Conflict("request id reused with different payload")
                return {"receipt": json.loads(receipt[1])}
            previous = db.execute(
                "SELECT hash,data FROM cancel_intents WHERE run=? AND request=?",
                (run_id, event.event_id),
            ).fetchone()
            if previous:
                if previous[0] != payload_hash:
                    raise Conflict("request id reused with different payload")
                return json.loads(previous[1])
            if (
                event.expected_version is not None
                and event.expected_version != state.version
            ):
                raise Conflict("stale state version")
            target = event.payload.get("goal_id")
            goals = [
                g.goal_id for g in state.goals if not target or g.goal_id == target
            ]
            if target and not goals:
                raise Conflict("unknown cancellation goal")
            proposal = state.proposal or {}
            operation = (
                proposal.get("operation_id")
                if (not target or proposal.get("goal_id") == target)
                and proposal.get("status")
                in {"displayed", "dispatching", "unknown", "verifying"}
                else None
            )
            data = {
                "goal_ids": goals,
                "operation_id": operation,
                "proposal_id": proposal.get("id"),
                "scope": state.scope.model_dump(),
            }
            db.execute(
                "INSERT INTO cancel_intents VALUES(?,?,?,?)",
                (run_id, event.event_id, payload_hash, canonical(data)),
            )
            return data

    def cancel_intent(self, run_id, scope, request):
        with self.db() as db:
            self._load(db, run_id, scope)
            row = db.execute(
                "SELECT data FROM cancel_intents WHERE run=? AND request=?",
                (run_id, request),
            ).fetchone()
            return json.loads(row[0]) if row else None
