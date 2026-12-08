import asyncio
import json
import sqlite3
import time
from contextlib import contextmanager
from decimal import Decimal
from uuid import uuid4
from servora.contracts import canonical, ModelReply


class BudgetExceeded(ValueError):
    pass


class Budget:
    def __init__(
        self,
        model_calls=12,
        tool_calls=20,
        context_limit=32000,
        output_limit=512,
        run_model_calls=120,
        run_tokens=400000,
        max_cost=None,
        prices=None,
        price_version=None,
    ):
        if any(
            not isinstance(n, int) or n <= 0
            for n in (
                model_calls,
                tool_calls,
                context_limit,
                output_limit,
                run_model_calls,
                run_tokens,
            )
        ):
            raise ValueError("budget_limits_must_be_positive")
        if prices and (
            not price_version
            or not {"input", "output"} <= prices.keys()
            or any(
                not Decimal(str(v)).is_finite() or Decimal(str(v)) < 0
                for v in prices.values()
            )
        ):
            raise ValueError("invalid_price_table")
        if max_cost is not None and (
            not Decimal(str(max_cost)).is_finite() or Decimal(str(max_cost)) <= 0
        ):
            raise ValueError("invalid_cost_limit")
        self.run_model_calls, self.run_tokens = run_model_calls, run_tokens
        self.max_cost, self.prices, self.price_version = max_cost, prices, price_version
        self.model_calls, self.tool_calls, self.context_limit, self.output_limit = (
            model_calls,
            tool_calls,
            context_limit,
            output_limit,
        )

    def for_state(self, state):
        frozen = state.model_config_snapshot.get("budget")
        if not frozen:
            return self
        values = dict(frozen)
        for key in (
            "model_calls",
            "tool_calls",
            "context_limit",
            "output_limit",
            "run_model_calls",
            "run_tokens",
        ):
            values[key] = min(values[key], getattr(self, key))
        return Budget(**values)

    def measure(self, request):
        return (
            len(canonical(request.model_dump()).encode()) + request.output_limit + 256
        )

    def check_request(self, request):
        # Conservative UTF-8 byte bound (>= tokenizer tokens); includes system/tools/messages/output/margin.
        size = (
            len(canonical(request.model_dump()).encode()) + request.output_limit + 256
        )
        if size > self.context_limit:
            raise BudgetExceeded("full_request_budget_exceeded")
        return size

    def reserve(self, state, category):
        limit = self.model_calls if category == "model_calls" else self.tool_calls
        if state.active_request[category] >= limit:
            raise BudgetExceeded(category + "_exhausted")
        state.active_request[category] += 1
        state.usage[category] += 1


# A separate transactional journal allows concurrent roles to reserve without
# mutating independently loaded RunState copies. Unknown attempts consume their
# upper bound; they are never silently refunded after cancellation or a crash.


class BudgetLedger:
    def __init__(
        self,
        path,
        max_calls=120,
        max_tokens=400000,
        max_cost=None,
        prices=None,
        price_version=None,
    ):
        self.path = str(path)
        self.limits = {"calls": max_calls, "tokens": max_tokens, "cost": max_cost}
        self.prices = prices
        self.price_version = price_version
        with self.db() as db:
            db.executescript("""
            CREATE TABLE IF NOT EXISTS budgets(run TEXT PRIMARY KEY, config TEXT, cancelled INTEGER DEFAULT 0);
            CREATE TABLE IF NOT EXISTS reservations(id TEXT PRIMARY KEY, run TEXT, purpose TEXT,
              bound INTEGER, status TEXT, tokens INTEGER, cost TEXT, usage TEXT, elapsed REAL);
            """)
            db.execute("BEGIN IMMEDIATE")
            columns = {r[1] for r in db.execute("PRAGMA table_info(reservations)")}
            if "turn_id" not in columns:
                db.execute("ALTER TABLE reservations ADD COLUMN turn_id TEXT")
            if "audit" not in columns:
                db.execute("ALTER TABLE reservations ADD COLUMN audit TEXT")

    def db(self):
        return _transaction(self.path)

    def freeze(self, run_id):
        config = {
            **self.limits,
            "prices": self.prices,
            "price_version": self.price_version,
        }
        with self.db() as db:
            db.execute(
                "INSERT OR IGNORE INTO budgets(run,config) VALUES (?,?)",
                (run_id, canonical(config)),
            )

    def reserve(self, run_id, category, upper_bound, turn_id=None, max_turn_calls=None, audit=None):
        if upper_bound < 0:
            raise ValueError("negative reservation")
        config = {
            **self.limits,
            "prices": self.prices,
            "price_version": self.price_version,
        }
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            db.execute(
                "INSERT OR IGNORE INTO budgets(run,config) VALUES (?,?)",
                (run_id, canonical(config)),
            )
            raw, cancelled = db.execute(
                "SELECT config,cancelled FROM budgets WHERE run=?", (run_id,)
            ).fetchone()
            cfg = json.loads(raw)
            if cancelled:
                raise BudgetExceeded("run_cancelled")
            rows = db.execute(
                "SELECT bound,status,tokens,cost FROM reservations WHERE run=?",
                (run_id,),
            ).fetchall()
            if (
                len(rows) >= cfg["calls"]
                or sum(r[0] if r[1] == "reserved" else r[2] for r in rows) + upper_bound
                > cfg["tokens"]
            ):
                raise BudgetExceeded("shared_budget_exhausted")
            if turn_id is not None and max_turn_calls is not None:
                count = db.execute(
                    "SELECT count(*) FROM reservations WHERE run=? AND turn_id=?",
                    (run_id, turn_id),
                ).fetchone()[0]
                if count >= max_turn_calls:
                    raise BudgetExceeded("shared_turn_calls_exhausted")
            prices = cfg["prices"]
            cost_bound = (
                Decimal(upper_bound) * max(Decimal(str(v)) for v in prices.values())
                if prices
                else None
            )
            if cfg["cost"] is not None:
                if cost_bound is None or any(r[3] is None for r in rows):
                    raise BudgetExceeded("cost_limit_requires_known_prices")
                if sum(
                    (Decimal(r[3]) for r in rows), Decimal(0)
                ) + cost_bound > Decimal(cfg["cost"]):
                    raise BudgetExceeded("cost_budget_exhausted")
            rid = str(uuid4())
            db.execute(
                "INSERT INTO reservations(id,run,purpose,bound,status,tokens,cost,usage,elapsed,turn_id,audit) VALUES(?,?,?,?,?,?,?,?,?,?,?)",
                (
                    rid,
                    run_id,
                    category,
                    upper_bound,
                    "reserved",
                    0,
                    str(cost_bound) if cost_bound is not None else None,
                    None,
                    0,
                    turn_id,
                    canonical(audit or {}),
                ),
            )
            return rid

    def settle(self, reservation_id, usage, elapsed=0):
        with self.db() as db:
            db.execute("BEGIN IMMEDIATE")
            row = db.execute(
                "SELECT run,bound,status FROM reservations WHERE id=?",
                (reservation_id,),
            ).fetchone()
            if not row or row[2] != "reserved":
                raise ValueError("reservation_already_settled")
            cfg = json.loads(
                db.execute(
                    "SELECT config FROM budgets WHERE run=?", (row[0],)
                ).fetchone()[0]
            )
            tokens = (
                usage.input_tokens
                + usage.output_tokens
                + usage.cache_read_tokens
                + usage.cache_write_tokens
            )
            prices = cfg["prices"]
            cost = None
            if prices:
                cost = sum(
                    Decimal(n) * Decimal(str(prices.get(k, prices["input"])))
                    for n, k in [
                        (usage.input_tokens, "input"),
                        (usage.output_tokens, "output"),
                        (usage.cache_read_tokens, "cache_read"),
                        (usage.cache_write_tokens, "cache_write"),
                    ]
                )
            usage.estimated_cost = str(cost) if cost is not None else None
            usage.price_version = cfg["price_version"]
            db.execute(
                "UPDATE reservations SET status=?,tokens=?,cost=?,usage=?,elapsed=? WHERE id=?",
                (
                    "settled",
                    tokens,
                    usage.estimated_cost,
                    usage.model_dump_json(),
                    elapsed,
                    reservation_id,
                ),
            )
            if tokens > row[1]:
                db.execute("UPDATE budgets SET cancelled=1 WHERE run=?", (row[0],))
        if tokens > row[1]:
            raise BudgetExceeded("provider_usage_exceeded_reservation")

    def record_failure(self, reservation_id, category):
        with self.db() as db:
            row=db.execute('SELECT audit FROM reservations WHERE id=?',(reservation_id,)).fetchone()
            audit=json.loads(row[0] or '{}')
            audit['error_category']=category
            db.execute('UPDATE reservations SET audit=? WHERE id=?',(canonical(audit),reservation_id))

    def cancel(self, reservation_id):
        with self.db() as db:
            db.execute(
                "UPDATE reservations SET status='uncertain',tokens=bound,usage=NULL WHERE id=? AND status='reserved'",
                (reservation_id,),
            )

    def cancel_run(self, run_id):
        with self.db() as db:
            db.execute("UPDATE budgets SET cancelled=1 WHERE run=?", (run_id,))

    def is_cancelled(self, run_id):
        with self.db() as db:
            row = db.execute(
                "SELECT cancelled FROM budgets WHERE run=?", (run_id,)
            ).fetchone()
            return bool(row and row[0])

    def report(self, run_id):
        with self.db() as db:
            rows = db.execute(
                "SELECT purpose,bound,status,tokens,cost,usage,elapsed FROM reservations WHERE run=?",
                (run_id,),
            ).fetchall()
        unknown = any(r[4] is None or r[2] == "uncertain" for r in rows)
        return {
            "calls": len(rows),
            "tokens": sum(r[3] for r in rows),
            "reserved_tokens": sum(r[1] for r in rows if r[2] == "reserved"),
            "cost": None
            if unknown
            else str(sum((Decimal(r[4]) for r in rows), Decimal(0))),
            "cost_reason": "missing_price"
            if any(r[4] is None for r in rows)
            else "unknown_usage"
            if unknown
            else None,
            "entries": [
                dict(
                    zip(
                        [
                            "purpose",
                            "bound",
                            "status",
                            "tokens",
                            "cost",
                            "usage",
                            "elapsed",
                        ],
                        r,
                    )
                )
                for r in rows
            ],
        }


@contextmanager
def _transaction(path):
    db = sqlite3.connect(path, timeout=10)
    try:
        with db:
            yield db
    finally:
        db.close()


class ProviderError(RuntimeError):
    def __init__(self, category, billing_span_id=None):
        super().__init__(category)
        self.category = category
        self.billing_span_id = billing_span_id


def normalize_reply(reply):
    reply = ModelReply.model_validate(reply).model_copy(deep=True)
    reasons = {
        "end_turn": "stop",
        "tool_use": "tool_calls",
        "max_tokens": "length",
        "stop_sequence": "stop",
    }
    reply.finish_reason = reasons.get(reply.finish_reason, reply.finish_reason)
    if reply.finish_reason == "length":
        reply.tool_calls = []
    elif any(
        not isinstance(t, dict)
        or not isinstance(t.get("name"), str)
        or not isinstance(t.get("arguments"), dict)
        for t in reply.tool_calls
    ):
        reply.tool_calls = []
        reply.finish_reason = "invalid_tool"
    return reply


class ModelGateway:
    def __init__(self, provider, ledger, budget, timeout=30, context=None):
        self.provider, self.ledger, self.budget, self.timeout = (
            provider,
            ledger,
            budget,
            timeout,
        )
        self.tasks = {}
        self.context = context

    async def generate(
        self, run_id, request, purpose="primary", turn_id="default", budget=None, goal_ids=None
    ):
        budget = budget or self.budget
        bound = budget.check_request(request)
        rid = self.ledger.reserve(
            run_id,
            purpose,
            bound,
            turn_id=turn_id,
            max_turn_calls=budget.model_calls,
            audit={**(self.context(run_id) if self.context else {}),
                   **({'goal_ids':goal_ids} if goal_ids is not None else {}),
                   'model':request.model,'config':request.config,
                   'tools':[t.get('name') for t in request.tools]},
        )
        task = asyncio.current_task()
        self.tasks.setdefault(run_id, set()).add(task)
        started = time.monotonic()
        try:
            async with asyncio.timeout(self.timeout):
                reply = normalize_reply(await self.provider.generate(request))
            self.ledger.settle(rid, reply.usage, time.monotonic() - started)
            reply._billing_span_id = rid
            return reply
        except BaseException as error:
            self.ledger.cancel(rid)
            if isinstance(error, (asyncio.CancelledError, BudgetExceeded)):
                self.ledger.record_failure(rid, type(error).__name__)
                raise
            category = (
                "timeout"
                if isinstance(error, TimeoutError)
                else "rate_limit"
                if getattr(error, "status_code", None) == 429
                else "authentication"
                if getattr(error, "status_code", None) in (401, 403)
                else "provider_error"
            )
            self.ledger.record_failure(rid, category)
            raise ProviderError(category, rid) from error
        finally:
            self.tasks[run_id].discard(task)

    def cancel_run(self, run_id):
        self.ledger.cancel_run(run_id)
        for task in tuple(self.tasks.get(run_id, ())):
            task.cancel()
