"""Bind compatibility wire requests once; later proposals cannot change old receipts."""
from servora.contracts import RunInput, digest
from servora.state.store import Conflict


def bind_chat(service, state, body):
    fingerprint = digest({'message':body.message,'expected_version':body.expected_version})
    with service.store.db() as db:
        db.execute('CREATE TABLE IF NOT EXISTS chat_inputs(run TEXT, request TEXT, hash TEXT, event TEXT, PRIMARY KEY(run,request))')
        db.execute('BEGIN IMMEDIATE')
        row=db.execute('SELECT hash,event FROM chat_inputs WHERE run=? AND request=?',(state.run_id,body.client_request_id)).fetchone()
        if row:
            if row[0]!=fingerprint:
                raise Conflict('request id reused with different payload')
            return RunInput.model_validate_json(row[1])
        # Snapshot after acquiring the ingress transaction, not before another request changed it.
        state=service.store._load(db,state.run_id,state.scope)
        kind,payload='user_message',{'text':body.message}
        if body.message.strip() in ('确认','确认取消','yes') and state.proposal:
            if body.expected_version is None:
                raise Conflict('文字确认必须携带上次展示的 expected_version；请使用方案确认按钮。')
            kind,payload='approval',{'proposal':{k:v for k,v in state.proposal.items() if k!='status'}}
        elif body.message.strip()=='核实结果':
            kind,payload='resume',{}
        elif body.message.strip() in ('撤回','先别取消'):
            kind,payload='cancel',{}
        event=RunInput(event_id=body.client_request_id,kind=kind,payload=payload,expected_version=body.expected_version)
        db.execute('INSERT INTO chat_inputs VALUES(?,?,?,?)',(state.run_id,body.client_request_id,fingerprint,event.model_dump_json()))
        return event
