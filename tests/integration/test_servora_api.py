from fastapi.testclient import TestClient
from api.servora import create_app

TOKEN = {"Authorization": "Bearer servora-demo-alice-token"}


def test_chat_auth_and_confirm(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        assert client.post("/chat", json={"message": "hello"}).status_code == 401
        conv = None
        for i, text in enumerate(
            ["我的邮箱 alice@example.com", "取消订单 A100，不再需要"]
        ):
            r = client.post(
                "/chat",
                headers=TOKEN,
                json={
                    "message": text,
                    "client_request_id": str(i),
                    "conv_id": conv,
                    "user_id": "bob",
                },
            )
            assert r.status_code == 200, r.text
            conv = r.json()["conv_id"]
        p = r.json()["proposal"]
        run_id = r.json()["run_id"]
        assert p["scope"]["actor_id"] == "alice"
        r = client.post(
            f"/runs/{run_id}/approvals",
            headers=TOKEN,
            json={"proposal": p, "client_request_id": "yes"},
        )
        assert r.status_code == 200, r.text
        assert r.json()["status"] == "completed"
        assert (
            client.get(
                f"/runs/{run_id}",
                headers={"Authorization": "Bearer servora-demo-bob-token"},
            ).status_code
            == 403
        )
        assert client.get(f"/runs/{run_id}/events", headers=TOKEN).status_code == 403


def test_text_confirmation_without_display_version_cannot_cancel_newer_proposal(
    tmp_path,
):
    with TestClient(create_app(tmp_path)) as client:
        first = client.post(
            "/chat",
            headers=TOKEN,
            json={"message": "alice@example.com", "client_request_id": "id"},
        ).json()
        conv = first["conv_id"]
        old = client.post(
            "/chat",
            headers=TOKEN,
            json={
                "message": "取消订单 A100，不再需要",
                "client_request_id": "a",
                "conv_id": conv,
            },
        ).json()
        latest = client.post(
            "/chat",
            headers=TOKEN,
            json={
                "message": "取消订单 A102，不再需要",
                "client_request_id": "b",
                "conv_id": conv,
            },
        ).json()
        r = client.post(
            "/chat",
            headers=TOKEN,
            json={"message": "确认", "client_request_id": "yes", "conv_id": conv},
        )
        assert r.status_code == 409
        r = client.post(
            "/chat",
            headers=TOKEN,
            json={
                "message": "确认",
                "client_request_id": "old",
                "conv_id": conv,
                "expected_version": old["state_version"],
            },
        )
        assert r.status_code == 409
        r = client.post(
            "/chat",
            headers=TOKEN,
            json={
                "message": "确认",
                "client_request_id": "new",
                "conv_id": conv,
                "expected_version": latest["state_version"],
            },
        )
        assert r.status_code == 200 and r.json()["result"]["order"]["id"] == "A102"


def test_create_run_returns_public_projection(tmp_path):
    with TestClient(create_app(tmp_path)) as client:
        r = client.post("/runs", headers=TOKEN, json={"client_request_id": "run"})
        assert r.status_code == 200
        assert (
            not {"messages", "pending", "loaded_skills", "active_request", "scope"}
            & r.json().keys()
        )
