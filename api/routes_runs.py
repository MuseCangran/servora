import asyncio
import json
from uuid import uuid5, NAMESPACE_URL
from fastapi import APIRouter, Request
from fastapi.responses import StreamingResponse, JSONResponse
from api.common import Action, Chat, Approval, service, scope_for, public_state, dispatch, staff
from servora.contracts import Scope, RunInput
from servora.state.store import Forbidden
from servora.observability import redact_trace, trace_report
router = APIRouter()

@router.get('/me')
async def me(request: Request):
    return {**request.state.account, 'model':service(request).provider.model}

@router.post('/runs')
async def create(body: Action, request: Request):
    a = request.state.account
    if a['role'] != 'customer':
        raise Forbidden('customer input required')
    conv = str(uuid5(NAMESPACE_URL,a['tenant_id']+a['actor_id']+body.client_request_id))
    scope = Scope(tenant_id=a['tenant_id'],actor_id=a['actor_id'],conversation_id=conv,case_id=conv)
    return public_state(service(request).create(scope,str(uuid5(NAMESPACE_URL,scope.key()))))

@router.get('/runs/{run_id}')
async def state(run_id: str, request: Request):
    return public_state(service(request).store.load(run_id,scope_for(request,run_id)))

@router.post('/runs/{run_id}/messages')
async def message(run_id: str, body: Chat, request: Request):
    return await dispatch(request,run_id,scope_for(request,run_id,write=True),RunInput(event_id=body.client_request_id,kind='user_message',payload={'text':body.message},expected_version=body.expected_version))

@router.post('/runs/{run_id}/approvals')
async def approval(run_id: str, body: Approval, request: Request):
    return await dispatch(request,run_id,scope_for(request,run_id,write=True),RunInput(event_id=body.client_request_id,kind='approval',payload={'proposal':body.proposal},expected_version=body.expected_version))

@router.post('/runs/{run_id}/resume')
async def resume(run_id: str, body: Action, request: Request):
    return await dispatch(request,run_id,scope_for(request,run_id,write=True),RunInput(event_id=body.client_request_id,kind='resume',expected_version=body.expected_version))

@router.post('/runs/{run_id}/cancel')
async def cancel(run_id: str, body: Action, request: Request):
    return await dispatch(request,run_id,scope_for(request,run_id,write=True),RunInput(event_id=body.client_request_id,kind='cancel',payload={'goal_id':body.goal_id} if body.goal_id else {},expected_version=body.expected_version))

@router.get('/runs/{run_id}/requests/{request_id}')
async def receipt(run_id: str, request_id: str, request: Request):
    code,data = request.app.state.jobs.response(run_id,scope_for(request,run_id),request_id)
    return JSONResponse(data,status_code=code)

# Strict allowlist: no model drafts, raw tool payloads, prompts or hidden reasoning.
def public_event(e):
    kind,p = e['kind'],e['payload']
    data = None
    if kind == 'published':
        data = p
    elif kind == 'input' and p.get('kind') == 'user_message':
        data = {'text':p['payload']['text']}
    elif kind == 'proposal_displayed':
        data = {'proposal':p}
    elif kind in {'goal_verified','operation_verified','handoff_created'}:
        data = {'state_changed':True}
    if data is None:
        return None
    return {'run_id':e['run_id'],'seq':e['seq'],'event_id':e['event_id'],'timestamp':e['timestamp'],'kind':kind,'payload':data}

@router.get('/runs/{run_id}/events')
async def events(run_id: str, request: Request, follow: bool = True, after: int = 0):
    scope = scope_for(request,run_id)
    store = service(request).store
    if 'text/event-stream' not in request.headers.get('accept',''):
        staff(request)
        return trace_report(service(request),run_id,scope)['events']
    try:
        cursor = int(request.headers.get('last-event-id',str(after)))
        if cursor < 0:
            raise ValueError()
    except ValueError:
        raise ValueError('invalid Last-Event-ID')
    async def stream():
        nonlocal cursor
        while True:
            for e in store.events(run_id,scope):
                if e['seq'] <= cursor:
                    continue
                cursor = e['seq']
                projected = public_event(e)
                if projected:
                    yield f"id: {e['seq']}\nevent: update\ndata: {json.dumps(projected,ensure_ascii=False)}\n\n"
            if not follow or await request.is_disconnected():
                return
            yield ': heartbeat\n\n'
            await asyncio.sleep(.5)
    return StreamingResponse(stream(),media_type='text/event-stream',headers={'Cache-Control':'no-cache','X-Accel-Buffering':'no'})

@router.post('/runs/{run_id}/artifacts/read')
async def artifact(run_id: str, body: dict, request: Request):
    # Context artifacts include raw model/tool material and are staff-only.
    staff(request)
    state = service(request).store.load(run_id,scope_for(request,run_id))
    return redact_trace(service(request).harness.compiler.artifacts.read(state.scope,body))
