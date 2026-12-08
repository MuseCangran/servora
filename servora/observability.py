"""Read-only audit projections. No provider or tool backend is reachable from replay."""
import copy
import json
import re
from collections import Counter
from core.redaction import redact


def redact_trace(events):
    def clean(value, parent=""):
        if isinstance(value, dict):
            return {k: '[REDACTED]' if re.search(r'^(signature|email|zip_code|zip|address[12]?|phone|customer_name|first_name|last_name)$', k, re.I) or (k == 'name' and 'call_id' not in value and 'input_schema' not in value) else clean(v,k) for k,v in value.items()}
        if isinstance(value, list):
            return [clean(v) for v in value]
        if isinstance(value, str):
            return re.sub(r'[\w.+-]+@[\w.-]+\.[A-Za-z]+', '[EMAIL]',value)
        return value
    return clean(redact(events))


def replay(events):
    return copy.deepcopy(sorted(events,key=lambda e:e['seq']))


def classify_failure(event):
    kind,p = event['kind'],event.get('payload',{})
    error = str(p.get('data',{}).get('error',''))
    if kind in {'model_error','worker_error'} or (kind.endswith('result') and p.get('status')=='error'):
        return 'infrastructure'
    if p.get('status') == 'unknown':
        return 'state_recovery'
    if p.get('status') == 'rejected':
        if any(x in error for x in ('scope','owner','identity','permission','forbidden')):
            return 'permission'
        if any(x in error for x in ('approval','proposal','expired','version')):
            return 'confirmation'
        return 'business_rejection'
    if kind.endswith('publication_verified') and p.get('passed') is False:
        return 'publication'
    if kind == 'knowledge_tool_failed':
        return 'retrieval'
    return None


def trace_report(service, run_id, scope):
    state = service.store.load(run_id,scope)
    events = service.store.events(run_id,scope)
    out=[]
    turn=None
    model_parent=None
    for e in events:
        p=e['payload']
        if e['kind']=='input':
            turn=p.get('event_id')
        role=p.get('role','primary')
        item={**e,'case_id':state.scope.case_id,'conversation_id':state.scope.conversation_id,
              'turn_id':e.get('turn_id') or turn,'role':role,
              'span_id':p.get('billing_span_id') or e.get('span_id') or p.get('call_id') or e['event_id'],
              'versions':state.versions.model_dump(),'goal_ids':e.get('goal_ids', []),
              'failure_category':classify_failure(e)}
        if e['kind']=='model_request':
            model_parent=item['span_id']
        if e['kind'] in {'model_reply','model_error'}:
            item['parent_span_id']=model_parent
        out.append(item)
    ledger=service.harness.ledger
    with ledger.db() as db:
        rows=db.execute('SELECT id,purpose,status,tokens,cost,usage,elapsed,turn_id,audit FROM reservations WHERE run=? ORDER BY rowid',(run_id,)).fetchall()
    billing=[]
    for row in rows:
        billing.append(dict(zip(['span_id','role','status','tokens','cost','usage','elapsed_seconds','turn_id'],row[:8])))
        billing[-1].update(run_id=run_id,case_id=state.scope.case_id,model=state.versions.model_config_version)
        billing[-1]['usage']=json.loads(row[5]) if row[5] else None
        billing[-1].update(json.loads(row[8] or '{}'))
        matching=next((e for e in out if e['span_id']==row[0]),None)
        billing[-1]['event_id']=matching['event_id'] if matching else None
        billing[-1]['parent_span_id']=matching.get('parent_span_id') if matching else row[7]
    delivery=[]
    with service.store.db() as db:
        exists=db.execute("SELECT 1 FROM sqlite_master WHERE type='table' AND name='delivery_jobs'").fetchone()
        rows=db.execute("SELECT id,request,event,error FROM delivery_jobs WHERE run=? AND status='failed' ORDER BY created",(run_id,)).fetchall() if exists else []
    for id_,request,event,error in rows:
        event=json.loads(event)
        goal=event['payload'].get('goal_id') or event['payload'].get('proposal',{}).get('goal_id')
        delivery.append({'span_id':id_,'run_id':run_id,'case_id':state.scope.case_id,
                         'turn_id':request,'role':'worker','goal_ids':[goal] if goal else [],
                         'versions':state.versions.model_dump(),'error':json.loads(error)})
    categories=Counter(e['failure_category'] for e in out if e['failure_category'])
    categories.update(s['error']['category'] for s in delivery)
    # Only infrastructure errors are breaker candidates. Business rejection remains a separate metric.
    # Free text can contain addresses, names or arbitrary secrets. Keep structured
    # audit facts and diagnostic identifiers, never export raw conversation/prompts.
    def public_payload(e):
        p=e['payload']
        if e['kind']=='model_request':
            request=p.get('request',{})
            return {'model':request.get('model'),'config':request.get('config'),
                    'tools':[t.get('name') for t in request.get('tools',[])],
                    'conservative_input_bound':p.get('conservative_input_bound')}
        if e['kind']=='model_reply':
            reply=p.get('reply',{})
            return {'finish_reason':reply.get('finish_reason'),'usage':reply.get('usage'),
                    'tool_names':[t.get('name') for t in reply.get('tool_calls',[])],
                    'elapsed_ms':p.get('elapsed_ms')}
        def scrub(value):
            if isinstance(value,dict):
                return {k:'[REDACTED]' if k in {'text','content','message','query','system','recommendations','uncertainties','value','reason'} else scrub(v) for k,v in value.items()}
            if isinstance(value,list): return [scrub(v) for v in value]
            return value
        return scrub(p)
    for e in out:
        e['payload']=public_payload(e)
    return redact_trace({'schema':'servora-trace-v1','run_id':run_id,'case_id':state.scope.case_id,
                         'events':out,'delivery_spans':delivery,'billing_spans':billing,'billing':ledger.report(run_id),
                         'metrics':{'failure_categories':dict(categories),'infrastructure_errors':categories['infrastructure'],
                                    'business_rejections':categories['business_rejection'],
                                    'goals_completed':sum(g.status=='completed' for g in state.goals),
                                    'goals_total':len(state.goals)},
                         'versions':state.versions.model_dump(), 'configuration':state.model_config_snapshot,
                         'replay_mode':'read_only_no_model_no_tools'})
