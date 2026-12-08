"""Durable tenant-scoped registry for actual evaluation jobs and reports.

Runners register queued/running/failed/completed records here. No scores exist until
a runner supplies its actual report. Legacy in-memory EchoMind jobs are not scores
for the upgraded harness and are deliberately kept separate.
"""
import json
from servora.contracts import canonical
from servora.state.store import Forbidden

class EvaluationCatalog:
    def __init__(self, store):
        self.store=store
        with store.db() as db:
            db.execute('CREATE TABLE IF NOT EXISTS evaluation_jobs(id TEXT PRIMARY KEY, tenant TEXT, data TEXT)')

    def record(self, tenant, data):
        if data.get('status') not in {'queued','running','failed','completed'} or not data.get('id') or not data.get('manifest'):
            raise ValueError('evaluation requires id, manifest and real lifecycle status')
        if data['status']=='completed' and not data.get('report'):
            raise ValueError('completed evaluation requires report')
        if data['status']=='failed' and not data.get('error'):
            raise ValueError('failed evaluation requires error')
        with self.store.db() as db:
            old=db.execute('SELECT tenant FROM evaluation_jobs WHERE id=?',(data['id'],)).fetchone()
            if old and old[0]!=tenant: raise Forbidden('evaluation tenant mismatch')
            db.execute('INSERT OR REPLACE INTO evaluation_jobs VALUES(?,?,?)',(data['id'],tenant,canonical(data)))

    def list(self, tenant):
        with self.store.db() as db:
            return [json.loads(r[0]) for r in db.execute('SELECT data FROM evaluation_jobs WHERE tenant=? ORDER BY rowid DESC',(tenant,))]

    def get(self, tenant,id_):
        with self.store.db() as db:
            row=db.execute('SELECT data FROM evaluation_jobs WHERE tenant=? AND id=?',(tenant,id_)).fetchone()
        if not row: raise Forbidden('evaluation inaccessible')
        return json.loads(row[0])
