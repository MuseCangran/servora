"""Explicit sandbox reruns. Never copy approvals, operations or authenticated binding."""
import json
from servora.contracts import Scope, RunInput, digest, uid, canonical
from servora.state.store import Conflict, Forbidden
from servora.application.jobs import Jobs

class Branches:
    def __init__(self, service):
        self.service=service
        self.cache={}
        with service.store.db() as db:
            db.execute('''CREATE TABLE IF NOT EXISTS sandbox_branches(id TEXT PRIMARY KEY, tenant TEXT, actor TEXT,
                          request TEXT, hash TEXT, source TEXT, data TEXT, UNIQUE(tenant,actor,request))''')

    def create(self, principal, source, request, message):
        hash_=digest([source,message])
        with self.service.store.db() as db:
            db.execute('BEGIN IMMEDIATE')
            old=db.execute('SELECT hash,data FROM sandbox_branches WHERE tenant=? AND actor=? AND request=?',
                           (principal['tenant_id'],principal['actor_id'],request)).fetchone()
            if old:
                if old[0]!=hash_: raise Conflict('request id reused with different payload')
                return json.loads(old[1])
            id_=uid()
            # New fixture sandbox supports the source customer's identity, without inheriting verification.
            with self.service.store.db() as read:
                scope=Scope.model_validate_json(read.execute('SELECT scope FROM runs WHERE id=?',(source,)).fetchone()[0])
            child=self.get_service(id_)
            state=child.create(Scope(tenant_id=scope.tenant_id,actor_id=scope.actor_id,conversation_id=uid(),case_id=uid()))
            Jobs(child).enqueue(state.run_id,state.scope,RunInput(event_id=request,kind='user_message',payload={'text':message}))
            data={'sandbox_id':id_,'run_id':state.run_id,'source_run_id':source,'request_id':request,'cost_accounting':'new sandbox budget; never charged to source run'}
            db.execute('INSERT INTO sandbox_branches VALUES(?,?,?,?,?,?,?)',(id_,principal['tenant_id'],principal['actor_id'],request,hash_,source,canonical(data)))
            return data

    def get_service(self,id_):
        if id_ not in self.cache:
            from servora.application.service import ApplicationService
            self.cache[id_]=ApplicationService(self.service.root/'branches'/id_,provider=self.service.provider,budget=self.service.harness.budget,
                                              multi_agent=self.service.multi_agent)
        return self.cache[id_]

    def lookup(self,id_,tenant):
        with self.service.store.db() as db:
            row=db.execute('SELECT data FROM sandbox_branches WHERE id=? AND tenant=?',(id_,tenant)).fetchone()
        if not row: raise Forbidden('sandbox inaccessible')
        return json.loads(row[0])

    async def tick(self):
        with self.service.store.db() as db:
            rows=db.execute('SELECT id FROM sandbox_branches').fetchall()
        for (id_,) in rows:
            jobs=Jobs(self.get_service(id_))
            with jobs.store.db() as db:
                pending=[r[0] for r in db.execute("SELECT id FROM delivery_jobs WHERE status IN ('queued','running') ORDER BY created")]
            for job in pending:
                await jobs.execute(job)
