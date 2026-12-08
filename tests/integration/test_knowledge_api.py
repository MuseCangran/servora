from fastapi.testclient import TestClient
from api.servora import create_app

CUSTOMER = {"Authorization": "Bearer servora-demo-alice-token"}
OPERATOR = {"Authorization": "Bearer servora-demo-operator-token"}


def test_knowledge_management_role_and_cited_chat(tmp_path):
    with TestClient(create_app(tmp_path)) as c:
        doc = {
            "id": "manual",
            "tenant_id": "demo",
            "version": "1",
            "locale": "en",
            "content": "AX-10 supports cold wash.",
            "source": "manual.md",
        }
        assert (
            c.post("/knowledge/documents", headers=CUSTOMER, json=doc).status_code
            == 403
        )
        r = c.post("/knowledge/documents", headers=OPERATOR, json=doc)
        assert r.status_code == 200, r.text
        job = r.json()["job_id"]
        assert (
            c.get("/knowledge/jobs/" + job, headers=OPERATOR).json()["status"]
            == "indexed"
        )
        assert (
            c.post(
                "/knowledge/documents/manual/1/publish", headers=OPERATOR, json={}
            ).status_code
            == 200
        )
        answer = c.post(
            "/chat",
            headers=CUSTOMER,
            json={"message": "How should I wash AX-10?", "client_request_id": "q"},
        ).json()
        assert "cold wash" in answer["response"]
        ref = answer["evidence_refs"][0]
        run = answer["run_id"]
        assert c.get("/runs/" + run, headers=CUSTOMER).json()["evidence_refs"] == [ref]
        assert (
            c.post(
                "/runs/" + run + "/evidence/read", headers=CUSTOMER, json=ref
            ).status_code
            == 200
        )
        assert (
            c.post("/knowledge/documents/manual/1/retire", headers=OPERATOR).status_code
            == 200
        )
        assert (
            c.post(
                "/runs/" + run + "/evidence/read", headers=CUSTOMER, json=ref
            ).status_code
            == 403
        )


def test_memory_chat_correction_forgetting_and_new_session_identity(tmp_path):
    with TestClient(create_app(tmp_path)) as c:

        def chat(text, conv, req):
            return c.post(
                "/chat",
                headers=CUSTOMER,
                json={"message": text, "conv_id": conv, "client_request_id": req},
            ).json()

        chat("alice@example.com", "one", "id1")
        r = chat("记住 size=M", "one", "m1")
        assert "已保存" in r["response"]
        r = chat("记住 size=L", "one", "m2")
        memories = c.get("/runs/" + r["run_id"] + "/memories", headers=CUSTOMER).json()[
            "items"
        ]
        assert [m["value"] for m in memories] == ["L"]
        new = chat("hello", "two", "unauth")
        assert (
            c.get("/runs/" + new["run_id"] + "/memories", headers=CUSTOMER).status_code
            == 403
        )
        new = chat("alice@example.com", "two", "id2")
        assert (
            c.get("/runs/" + new["run_id"] + "/memories", headers=CUSTOMER).json()[
                "items"
            ][0]["value"]
            == "L"
        )
        assert (
            c.delete(
                "/runs/" + new["run_id"] + "/memories/" + memories[0]["id"],
                headers=CUSTOMER,
            ).status_code
            == 200
        )
        assert (
            c.get("/runs/" + r["run_id"] + "/memories", headers=CUSTOMER).json()[
                "items"
            ]
            == []
        )


def test_management_unknown_job_and_invalid_evidence_are_client_errors(tmp_path):
    with TestClient(create_app(tmp_path), raise_server_exceptions=False) as c:
        assert c.get("/knowledge/jobs/missing", headers=OPERATOR).status_code == 422
        r = c.post(
            "/chat",
            headers=CUSTOMER,
            json={"message": "hello", "client_request_id": "q"},
        ).json()
        assert (
            c.post(
                "/runs/" + r["run_id"] + "/evidence/read", headers=CUSTOMER, json={}
            ).status_code
            == 422
        )
