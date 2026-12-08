import time
from fastapi.testclient import TestClient
from api.servora import create_app

ALICE = {"Authorization": "Bearer servora-demo-alice-token"}
BOB = {"Authorization": "Bearer servora-demo-bob-token"}
OPS = {"Authorization": "Bearer servora-demo-operator-token"}
SUPPORT = {"Authorization": "Bearer servora-demo-support-token"}
ASYNC = {**ALICE, "Prefer": "respond-async"}


def new(c):
    return c.post('/runs', headers=ALICE, json={'client_request_id': 'new'}).json()['run_id']


def wait(c, run, req):
    for _ in range(300):
        r = c.get(f'/runs/{run}/requests/{req}', headers=ALICE)
        if r.status_code != 202:
            return r
        time.sleep(.02)
    raise AssertionError('worker did not finish')


def test_duplicate_message_returns_receipt(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        run = new(c)
        payload = {'message': 'alice@example.com', 'client_request_id': 'id'}
        first = c.post(f'/runs/{run}/messages', headers=ASYNC, json=payload)
        assert first.status_code == 202
        result = wait(c, run, 'id')
        assert result.status_code == 200
        again = c.post(f'/runs/{run}/messages', headers=ALICE, json=payload)
        assert again.json() == result.json()
        assert c.get(f'/runs/{run}/requests/id', headers=BOB).status_code == 403


def test_same_id_different_payload_returns_409(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        run = new(c)
        c.post(f'/runs/{run}/messages', headers=ASYNC, json={'message':'hello','client_request_id':'id'})
        r = c.post(f'/runs/{run}/messages', headers=ASYNC, json={'message':'different','client_request_id':'id'})
        assert r.status_code == 409


def test_customer_cannot_read_operator_trace(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        run = new(c)
        for path in [f'/runs/{run}/trace', '/cases', '/eval/jobs', '/knowledge/documents', '/skills']:
            assert c.get(path, headers=ALICE).status_code == 403, path
        assert c.get('/cases', headers=SUPPORT).status_code == 200
        assert c.get('/eval/jobs', headers=SUPPORT).status_code == 403
        assert c.get('/eval/jobs', headers=OPS).json() == {'status':'not_run','items':[]}
        assert c.get(f'/runs/{run}', headers=SUPPORT).status_code == 200
        assert c.post(f'/runs/{run}/messages', headers=SUPPORT, json={'message':'hello','client_request_id':'staff'}).status_code == 403
        assert c.get(f'/runs/{run}', headers=BOB).status_code == 403


def test_queue_survives_api_restart(tmp_path):
    with TestClient(create_app(tmp_path, worker_enabled=False)) as c:
        run = new(c)
        assert c.post(f'/runs/{run}/messages', headers=ASYNC, json={'message':'alice@example.com','client_request_id':'id'}).status_code == 202
    with TestClient(create_app(tmp_path)) as c:
        assert '身份已核验' in wait(c, run, 'id').json()['response']
