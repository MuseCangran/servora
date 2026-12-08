import time
from fastapi.testclient import TestClient
from api.servora import create_app
from tests.integration.test_run_api import ALICE, OPS


def test_branch_explicitly_creates_new_sandbox_and_new_budget(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        run=c.post('/runs',headers=ALICE,json={'client_request_id':'source'}).json()['run_id']
        body={'client_request_id':'branch','new_sandbox':True,'message':'alice@example.com'}
        assert c.post(f'/runs/{run}/branches',headers=ALICE,json=body).status_code==403
        assert c.post(f'/runs/{run}/branches',headers=OPS,json={**body,'new_sandbox':False}).status_code==422
        branch=c.post(f'/runs/{run}/branches',headers=OPS,json=body)
        assert branch.status_code==202,branch.text
        data=branch.json()
        assert data['run_id'] != run and data['sandbox_id']
        for _ in range(300):
            result=c.get('/branches/'+data['sandbox_id'],headers=OPS).json()
            if result['delivery_status']=='completed': break
            time.sleep(.02)
        assert result['state']['response'].startswith('身份已核验')
        assert result['billing']['calls']==1
        assert c.get(f'/runs/{run}',headers=ALICE).json()['state_version']==0
        assert c.post(f'/runs/{run}/branches',headers=OPS,json=body).json()==data
        assert c.post(f'/runs/{run}/branches',headers=OPS,json={**body,'message':'different'}).status_code==409
