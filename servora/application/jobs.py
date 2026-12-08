"""Durable delivery envelopes in the state database; run/goal truth stays in StateStore.

File locks are crash-released ownership, not expiring leases: a slow live worker
cannot overlap a replacement. Supported deployment: one shared local filesystem.
"""
import asyncio
import fcntl
import json
import time
from pathlib import Path
from servora.contracts import RunInput, Scope, canonical, digest, uid
from servora.state.store import Conflict, Forbidden


class Jobs:
    def __init__(self, service):
        self.service = service
        self.store = service.store
        with self.store.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS delivery_jobs(
                id TEXT PRIMARY KEY, run TEXT, request TEXT, hash TEXT, scope TEXT,
                event TEXT, status TEXT, result TEXT, error TEXT, created REAL,
                UNIQUE(run,request))''')

    def enqueue(self, run, scope, event):
        hash_ = digest({'kind':event.kind, 'payload':event.payload})
        with self.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            state = self.store._load(db, run, scope)
            row = db.execute('SELECT id,hash FROM delivery_jobs WHERE run=? AND request=?', (run,event.event_id)).fetchone()
            if row:
                if row[1] != hash_:
                    raise Conflict('request id reused with different payload')
                return row[0]
            receipt = db.execute('SELECT hash FROM receipts WHERE run=? AND request=?', (run,event.event_id)).fetchone()
            if receipt and receipt[0] != hash_:
                raise Conflict('request id reused with different payload')
            if not receipt and event.expected_version is not None and event.expected_version != state.version:
                raise Conflict('stale state version')
            if not receipt and event.kind == 'approval':
                self.service.validate_approval(state, event)
            job = uid()
            db.execute('INSERT INTO delivery_jobs VALUES(?,?,?,?,?,?,?,?,?,?)',
                       (job,run,event.event_id,hash_,scope.model_dump_json(),event.model_dump_json(),'queued',None,None,time.time()))
            return job

    def response(self, run, scope, request):
        with self.store.db() as db:
            self.store._load(db, run, scope)
            row = db.execute('SELECT id,status,result,error FROM delivery_jobs WHERE run=? AND request=?', (run,request)).fetchone()
        if not row:
            raise Forbidden('request inaccessible')
        if row[1] == 'completed':
            return 200, json.loads(row[2])
        if row[1] == 'failed':
            err = json.loads(row[3])
            return err['http_status'], {'detail':err['detail'], 'category':err['category'], 'job_id':row[0], 'run_id':run, 'delivery_status':'failed', 'terminal':True}
        return 202, {'job_id':row[0], 'run_id':run, 'request_id':request, 'delivery_status':row[1]}

    async def execute(self, job):
        directory = self.service.root / 'job-locks'
        directory.mkdir(exist_ok=True)
        with (directory / job).open('a') as handle:
            try:
                fcntl.flock(handle, fcntl.LOCK_EX | fcntl.LOCK_NB)
            except BlockingIOError:
                return
            try:
                with self.store.db() as db:
                    db.execute('BEGIN IMMEDIATE')
                    row = db.execute('SELECT run,scope,event,status,created FROM delivery_jobs WHERE id=?', (job,)).fetchone()
                    if not row or row[3] not in ('queued','running'):
                        return
                    event = RunInput.model_validate_json(row[2])
                    # Cancels may overtake blocked reads; submit reserves the exact target
                    # before trying to acquire the run driver lock.
                    if event.kind != 'cancel' and db.execute("SELECT 1 FROM delivery_jobs WHERE run=? AND status IN ('queued','running') AND created<?", (row[0],row[4])).fetchone():
                        return
                    db.execute("UPDATE delivery_jobs SET status='running' WHERE id=?", (job,))
                try:
                    result = await self.service.submit(row[0], Scope.model_validate_json(row[1]), event)
                    if result is None:
                        raise RuntimeError('request_receipt_missing')
                except asyncio.CancelledError:
                    raise  # leave durable envelope for the next process
                except Exception as error:
                    status = 409 if isinstance(error, Conflict) else 403 if isinstance(error, Forbidden) else 422 if isinstance(error, ValueError) else 503
                    detail = str(error) if status < 500 else type(error).__name__ + ': execution interrupted; inspect run and reconcile unknown operations'
                    data = {'http_status':status, 'detail':detail, 'category':'confirmation' if status==409 else 'permission' if status==403 else 'input' if status==422 else 'infrastructure'}
                    with self.store.db() as db:
                        db.execute("UPDATE delivery_jobs SET status='failed',error=? WHERE id=?", (canonical(data),job))
                else:
                    with self.store.db() as db:
                        db.execute("UPDATE delivery_jobs SET status='completed',result=? WHERE id=?", (canonical(result),job))
            finally:
                fcntl.flock(handle, fcntl.LOCK_UN)

    async def serve(self):
        active = {}
        try:
            while True:
                for key in list(active):
                    if active[key][0].done():
                        done = active.pop(key)[0]
                        if not done.cancelled():
                            done.result()
                with self.store.db() as db:
                    ids = list(db.execute("SELECT id,json_extract(event,'$.kind') FROM delivery_jobs WHERE status IN ('queued','running') ORDER BY json_extract(event,'$.kind')='cancel' DESC, created"))
                for job, kind in ids:
                    # Reserved cancellation capacity: a saturated work pool must not
                    # delay cancellation until the work it should stop finishes.
                    cancel = kind == 'cancel'
                    occupied = sum((k == 'cancel') == cancel for _, k in active.values())
                    if job not in active and occupied < 8:
                        active[job] = (asyncio.create_task(self.execute(job)), kind)
                await asyncio.sleep(.05)
        finally:
            for task, _ in active.values():
                task.cancel()
            await asyncio.gather(*(t for t, _ in active.values()), return_exceptions=True)
