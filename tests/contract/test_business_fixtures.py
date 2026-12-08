import json
from pathlib import Path


def test_three_flagship_fixtures_have_valid_targets():
    data = json.loads(Path("data/fixtures/retail.json").read_text())
    journeys = json.loads(Path("data/fixtures/journeys.json").read_text())
    users = {u["id"] for u in data["users"]}
    orders = {o["id"]: o for o in data["orders"]}
    assert len(journeys) == 3
    for journey in journeys:
        assert journey["customer_id"] in users
        assert journey["messages"] and journey["expected"] and journey["forbidden"]
        for target in journey["expected"]:
            assert target["order_id"] in orders
            assert orders[target["order_id"]]["customer_id"] == journey["customer_id"]
            assert not any(b == target for b in journey["forbidden"])
