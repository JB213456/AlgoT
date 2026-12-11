import asyncio
from datetime import datetime, timezone
import httpx
from risk_management.api import create_app


def test_role_auth_and_exact_consume(tmp_path, limits, snapshot, proposal):
    keys = {role: role * 40 for role in ("portfolio", "reconciler", "execution", "operator")}
    app = create_app(limits, str(tmp_path / "api.db"), keys, "s" * 40)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            assert (await client.post("/v1/proposals", json=proposal.model_dump(mode="json"))).status_code == 401
            assert (await client.put("/v1/state", json=snapshot.model_dump(mode="json"), headers={"X-API-Key": keys["portfolio"]})).status_code == 401
            assert (await client.put("/v1/state", json=snapshot.model_dump(mode="json"), headers={"X-API-Key": keys["reconciler"]})).status_code == 200
            assert (await client.post("/v1/heartbeat", json={"service": "broker-reconciler"}, headers={"X-API-Key": keys["reconciler"]})).status_code == 200
            assert (await client.post("/v1/heartbeat", json={"service": "market-data-db"}, headers={"X-API-Key": keys["reconciler"]})).status_code == 200
            assert (await client.post("/v1/controls", json={"scope": "global", "suspended": False, "reason": "manual", "authorizer": "operator"}, headers={"X-API-Key": keys["operator"]})).status_code == 200
            headers = {"X-API-Key": keys["portfolio"], "Idempotency-Key": proposal.proposal_id}
            decision = (await client.post("/v1/proposals", json=proposal.model_dump(mode="json"), headers=headers)).json()
            assert decision["status"] == "approved"
            assert (await client.get(f"/v1/approvals/{proposal.proposal_id}", headers={"X-API-Key": keys["portfolio"]})).status_code == 401
            fetched = (await client.get(f"/v1/approvals/{proposal.proposal_id}", headers={"X-API-Key": keys["execution"]})).json()
            assert fetched["approval"]["token"] == decision["approval"]["token"]
            order = decision["approval"]["orders"][0]
            body = {"approval_id": decision["decision_id"], "token": decision["approval"]["token"], "order_id": order[0], "exact_order": order}
            assert (await client.post("/v1/approvals/consume", json=body, headers={"X-API-Key": keys["portfolio"]})).status_code == 401
            assert (await client.post("/v1/approvals/consume", json={**body, "exact_order": [order[0], "ABC", "buy", 100, 10, "alpha", {}]}, headers={"X-API-Key": keys["execution"]})).status_code == 409
            assert (await client.post("/v1/approvals/consume", json=body, headers={"X-API-Key": keys["execution"]})).status_code == 200
            assert (await client.post("/v1/approvals/consume", json=body, headers={"X-API-Key": keys["execution"]})).status_code == 409
            fill = {"fill_id": "risk-api-fill", "approval_id": decision["decision_id"], "order_id": order[0], "symbol": "ABC", "side": "buy", "quantity": 1, "price": 10, "executed_at": datetime.now(timezone.utc).isoformat()}
            assert (await client.post("/v1/executions", json=fill, headers={"X-API-Key": keys["execution"]})).status_code == 200
            assert (await client.get("/v1/executions/risk-api-fill", headers={"X-API-Key": keys["portfolio"]})).status_code == 401
            assert (await client.get("/v1/executions/missing", headers={"X-API-Key": keys["execution"]})).status_code == 404
            assert (await client.get("/v1/executions/risk-api-fill", headers={"X-API-Key": keys["execution"]})).json()["fill"]["order_id"] == order[0]

    asyncio.run(exercise())
    app.state.risk.close()


def test_authenticated_invalid_state_update_trips_switch(tmp_path, limits, snapshot, proposal):
    keys = {role: role * 40 for role in ("portfolio", "reconciler", "execution", "operator")}
    app = create_app(limits, str(tmp_path / "invalid.db"), keys, "s" * 40)

    async def exercise():
        async with httpx.AsyncClient(transport=httpx.ASGITransport(app=app), base_url="http://test") as client:
            state_headers = {"X-API-Key": keys["reconciler"]}
            assert (await client.put("/v1/state", json=snapshot.model_dump(mode="json"), headers=state_headers)).status_code == 200
            await client.post("/v1/heartbeat", json={"service": "broker-reconciler"}, headers=state_headers)
            await client.post("/v1/heartbeat", json={"service": "market-data-db"}, headers=state_headers)
            await client.post("/v1/controls", json={"scope": "global", "suspended": False, "reason": "manual", "authorizer": "operator"}, headers={"X-API-Key": keys["operator"]})
            bad = snapshot.model_dump(mode="json")
            bad["cash"] = "bad"
            assert (await client.put("/v1/state", json=bad, headers=state_headers)).status_code == 422
            headers = {"X-API-Key": keys["portfolio"], "Idempotency-Key": proposal.proposal_id}
            result = (await client.post("/v1/proposals", json=proposal.model_dump(mode="json"), headers=headers)).json()
            assert "TRADING_SUSPENDED" in result["reasons"]

    asyncio.run(exercise())
    app.state.risk.close()
