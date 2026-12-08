"""Compatibility entry: original request receipt is returned after durable delivery."""
from uuid import uuid5, NAMESPACE_URL
from fastapi import APIRouter, Request
from api.common import Chat, service, dispatch
from servora.contracts import Scope, RunInput
from servora.state.store import Conflict, Forbidden
router = APIRouter()

@router.post('/chat')
async def chat(body: Chat, request: Request):
    a = request.state.account
    if a['role'] != 'customer':
        raise Forbidden('customer input required')
    conv = body.conv_id or str(uuid5(NAMESPACE_URL, a['tenant_id']+a['actor_id']+body.client_request_id))
    scope = Scope(tenant_id=a['tenant_id'],actor_id=a['actor_id'],conversation_id=conv,case_id=conv)
    run = str(uuid5(NAMESPACE_URL,scope.key()))
    state = service(request).create(scope,run)
    from servora.application.chat import bind_chat
    event=bind_chat(service(request),state,body)
    return await dispatch(request,run,scope,event)


@router.get('/trace/tool/{request_id}')
async def compatibility_trace(request_id: str):
    return {'request_id':request_id,'found':False,'trace':{}}
