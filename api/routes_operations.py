import json
from fastapi import APIRouter, Request
from api.common import staff, service, scope_for, public_state
from servora.contracts import RunState
from servora.observability import redact_trace, trace_report, replay
router = APIRouter()

@router.get('/cases')
async def cases(request: Request):
    staff(request)
    with service(request).store.db() as db:
        states = [RunState.model_validate_json(r[0]) for r in db.execute('SELECT state FROM runs')]
    return {'items':[public_state(s) for s in states if s.scope.tenant_id==request.state.account['tenant_id']]}

@router.get('/skills')
async def skills(request: Request):
    staff(request)
    return {'skills':service(request).skills.catalog(), 'management':'immutable versioned files; publish via reviewed deployment'}

@router.get('/runs/{run_id}/trace')
async def trace(run_id: str, request: Request):
    staff(request)
    return trace_report(service(request),run_id,scope_for(request,run_id))

@router.get('/eval/jobs')
async def evaluations(request: Request):
    staff(request,operator=True)
    # Formal evaluation has not run. Do not turn component fixtures into scores.
    items = request.app.state.evaluations.list(request.state.account['tenant_id'])
    return {'status':'available' if items else 'not_run','items':items}

@router.get('/runs/{run_id}/trace/export')
async def export(run_id: str, request: Request):
    return await trace(run_id,request)

@router.get('/runs/{run_id}/replay')
async def readonly_replay(run_id: str, request: Request):
    data = await trace(run_id,request)
    return {**data, 'events':replay(data['events'])}

@router.get('/eval/jobs/{job_id}')
async def evaluation(job_id: str, request: Request):
    staff(request,operator=True)
    return request.app.state.evaluations.get(request.state.account['tenant_id'],job_id)

from pydantic import BaseModel, Field
from fastapi.responses import JSONResponse
from servora.state.store import Forbidden
class BranchRequest(BaseModel):
    client_request_id: str = Field(min_length=1,max_length=128)
    message: str = Field(min_length=1,max_length=12000)
    new_sandbox: bool

@router.post('/runs/{run_id}/branches')
async def branch(run_id: str, body: BranchRequest, request: Request):
    staff(request,operator=True)
    scope_for(request,run_id)
    if not body.new_sandbox:
        raise ValueError('explicit new_sandbox=true required; rerun creates new costs')
    if request.app.state.mode != 'demo':
        raise Forbidden('fixture branching is sandbox-only; configure an isolated production-domain factory first')
    result=request.app.state.branches.create(request.state.account,run_id,body.client_request_id,body.message)
    return JSONResponse(result,status_code=202)

@router.get('/branches/{branch_id}')
async def branch_state(branch_id: str, request: Request):
    staff(request,operator=True)
    branches=request.app.state.branches
    data=branches.lookup(branch_id,request.state.account['tenant_id'])
    child=branches.get_service(branch_id)
    with child.store.db() as db:
        state=RunState.model_validate_json(db.execute('SELECT state FROM runs WHERE id=?',(data['run_id'],)).fetchone()[0])
    from servora.application.jobs import Jobs
    code,result=Jobs(child).response(state.run_id,state.scope,data['request_id'])
    return {**data,'delivery_status':'completed' if code==200 else 'failed' if code!=202 else result['delivery_status'],
            'state':public_state(state),'billing':child.harness.ledger.report(state.run_id),'request_result':result}

@router.get('/monitor')
async def monitor(request: Request):
    staff(request)
    listing=await cases(request)
    from decimal import Decimal
    reports=[trace_report(service(request),s['run_id'],scope_for(request,s['run_id'])) for s in listing['items']]
    costs=[r['billing']['cost'] for r in reports]
    return {'runs':len(reports),
            'infrastructure_errors':sum(r['metrics']['infrastructure_errors'] for r in reports),
            'business_rejections':sum(r['metrics']['business_rejections'] for r in reports),
            'goals_completed':sum(r['metrics']['goals_completed'] for r in reports),
            'goals_total':sum(r['metrics']['goals_total'] for r in reports),
            'model_calls':sum(r['billing']['calls'] for r in reports),
            'tokens':sum(r['billing']['tokens'] for r in reports),
            'cost':None if any(c is None for c in costs) else str(sum((Decimal(c) for c in costs),Decimal(0))),
            'breaker_basis':'infrastructure_errors_only', 'branch_costs':'reported separately per sandbox'}
