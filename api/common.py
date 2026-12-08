import asyncio
import json
from uuid import uuid4
from fastapi import Request
from fastapi.responses import JSONResponse
from pydantic import BaseModel, Field
from servora.contracts import Scope
from servora.knowledge.service import Operator
from servora.state.store import Forbidden

class Chat(BaseModel):
    message: str = Field(min_length=1, max_length=12000)
    client_request_id: str = Field(default_factory=lambda:str(uuid4()), min_length=1, max_length=128)
    conv_id: str | None = None
    user_id: str = 'anonymous'
    expected_version: int | None = None

class Action(BaseModel):
    client_request_id: str = Field(default_factory=lambda:str(uuid4()), min_length=1, max_length=128)
    expected_version: int | None = None
    goal_id: str | None = None

class Approval(Action):
    proposal: dict

def service(request):
    return request.app.state.service

def staff(request, operator=False):
    role = request.state.account['role']
    if role not in ({'operator'} if operator else {'support','operator'}):
        raise Forbidden('operator required' if operator else 'staff required')

def scope_for(request, run_id, write=False):
    with service(request).store.db() as db:
        row = db.execute('SELECT scope FROM runs WHERE id=?',(run_id,)).fetchone()
    if not row:
        raise Forbidden('run inaccessible')
    scope = Scope.model_validate_json(row[0])
    a = request.state.account
    if scope.tenant_id != a['tenant_id'] or (scope.actor_id != a['actor_id'] and (write or a['role'] not in {'support','operator'})):
        raise Forbidden('run inaccessible')
    if write and a['role'] != 'customer':
        raise Forbidden('staff cannot impersonate customer approval or input')
    return scope

def operator_for(request):
    staff(request, operator=True)
    a = request.state.account
    return Operator(tenant_id=a['tenant_id'], actor_id=a['actor_id'], roles=['knowledge_admin'])

def public_state(state):
    return dict(run_id=state.run_id, conv_id=state.scope.conversation_id, case_id=state.scope.case_id,
                status=state.status, state_version=state.version, last_seq=state.last_seq,
                proposal=state.proposal, result=state.result, response=state.public_reply,
                evidence_refs=state.public_evidence_refs, goals=[g.model_dump() for g in state.goals],
                operations=state.operations, handoffs=state.handoffs,
                model=state.versions.model_config_version)

async def dispatch(request, run, scope, event):
    jobs = request.app.state.jobs
    jobs.enqueue(run, scope, event)
    if 'respond-async' in request.headers.get('prefer',''):
        code, result = jobs.response(run, scope, event.event_id)
        return JSONResponse(result, status_code=code)
    # Cancelling the HTTP waiter never cancels work owned by the worker.
    deadline = asyncio.get_running_loop().time()+110
    while True:
        code, result = jobs.response(run, scope, event.event_id)
        if code != 202 or asyncio.get_running_loop().time() > deadline:
            return JSONResponse(result, status_code=code)
        await asyncio.sleep(.03)
