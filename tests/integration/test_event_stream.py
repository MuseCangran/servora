from fastapi.testclient import TestClient
from api.servora import create_app
from tests.integration.test_run_api import ALICE, OPS


def test_sse_resume_is_ordered(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        r = c.post('/chat', headers=ALICE, json={'message':'alice@example.com','client_request_id':'id'}).json()
        url = f"/runs/{r['run_id']}/events?follow=false"
        headers = {**ALICE, 'Accept':'text/event-stream'}
        response = c.get(url, headers=headers)
        assert response.status_code == 200
        ids = [int(x[4:]) for x in response.text.splitlines() if x.startswith('id: ')]
        assert ids == sorted(set(ids)) and ids
        cursor = ids[len(ids)//2]
        second = c.get(url, headers={**headers, 'Last-Event-ID':str(cursor)})
        assert [int(x[4:]) for x in second.text.splitlines() if x.startswith('id: ')] == [i for i in ids if i > cursor]
        assert 'model_reply' not in response.text and 'context_message' not in response.text
        assert '身份已核验' in response.text
        assert c.get(url, headers={**headers,'Last-Event-ID':'bad'}).status_code == 422
