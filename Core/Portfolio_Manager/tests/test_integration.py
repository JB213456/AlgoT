import asyncio
from datetime import datetime, timedelta, timezone
from tempfile import TemporaryDirectory
import httpx
from portfolio_manager.api import create_app
from portfolio_manager.config import Settings
from portfolio_manager.optimizer import InsufficientData
from portfolio_manager.risk import RiskGateway
from portfolio_manager.source import Sources
from test_optimizer import fixture

NOW = datetime.now(timezone.utc)


class FakeSources:
    def __init__(self, batch, market):
        self.batch = batch
        self.snapshot = market

    def opportunities(self):
        return self.batch.model_dump(mode="json")

    def market(self, symbols, as_of):
        return self.snapshot

    def close(self):
        pass


def test_api_proposal_goes_to_risk_before_fill():
    async def run():
        with TemporaryDirectory() as directory:
            account, batch, market, metadata, request, settings = fixture()
            settings = Settings(
                api_key="key",
                db_path=f"{directory}/ledger.db",
                max_symbol_weight=0.1,
                max_strategy_weight=0.2,
                fixed_fraction=0.08,
                max_sector_weight=0.3,
                max_beta=0.7,
                risk_url="http://risk.test",
                risk_api_key="risk-key",
            )
            submissions = []

            def risk_handler(http_request):
                assert http_request.headers["X-API-Key"] == "risk-key"
                payload = __import__("json").loads(http_request.content)
                assert http_request.headers["Idempotency-Key"] == payload["proposal_id"]
                assert payload["execution_authorized"] is False
                submissions.append(payload)
                return httpx.Response(
                    200,
                    json={
                        "contract_version": "1",
                        "proposal_id": payload["proposal_id"],
                        "decision_id": "decision-1",
                        "status": "approved",
                    },
                )

            client = httpx.Client(transport=httpx.MockTransport(risk_handler))
            gateway = RiskGateway("http://risk.test", "risk-key", client)
            app = create_app(settings, FakeSources(batch, market), gateway)
            headers = {"X-API-Key": "key"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as api:
                assert (
                    await api.post(
                        "/v1/rebalances",
                        json=request.model_dump(mode="json"),
                        headers=headers,
                    )
                ).status_code == 409
                assert (
                    await api.post(
                        "/v1/account/reconcile",
                        json=account.model_dump(mode="json"),
                        headers=headers,
                    )
                ).status_code == 200
                for meta in metadata.values():
                    assert (
                        await api.post(
                            "/v1/assets/metadata",
                            json=meta.model_dump(mode="json"),
                            headers=headers,
                        )
                    ).status_code == 200
                response = await api.post(
                    "/v1/rebalances",
                    json=request.model_dump(mode="json"),
                    headers=headers,
                )
                assert response.status_code == 200, response.text
                proposal = response.json()
                assert proposal["status"] == "approved"
                assert len(submissions) == 1
                assert proposal["reserved_cash"] > 0
                assert len(proposal["payload"]["orders"]) > 0
                duplicate = await api.post(
                    "/v1/rebalances",
                    json=request.model_dump(mode="json"),
                    headers=headers,
                )
                assert duplicate.json()["proposal_id"] == proposal["proposal_id"]
                assert len(submissions) == 1
                order = proposal["payload"]["orders"][0]
                fill = {
                    "contract_version": "1",
                    "fill_id": "fill-1",
                    "proposal_id": proposal["proposal_id"],
                    "symbol": order["symbol"],
                    "side": order["side"],
                    "quantity": order["quantity"],
                    "price": order["reference_price"],
                    "fee": 1,
                    "executed_at": NOW.isoformat(),
                    "strategy": order["strategy"],
                }
                reported = await api.post("/v1/executions", json=fill, headers=headers)
                assert reported.status_code == 200, reported.text
                assert (
                    await api.post("/v1/executions", json=fill, headers=headers)
                ).json()["status"] == "duplicate"
                state = (await api.get("/v1/portfolio", headers=headers)).json()[
                    "state"
                ]
                assert state["version"] == 2
                assert (
                    await api.get("/v1/allocations/history", headers=headers)
                ).json()["allocations"]
            app.state.store.close()
            client.close()

    asyncio.run(run())


def test_rebalance_excludes_split_affected_symbol_and_retries():
    # Regression: source.market() raising InsufficientData for one symbol's
    # unadjusted split used to 422 the whole rebalance even when other
    # symbols' opportunities were perfectly fine (observed live, 2026-12-15:
    # NOW's split blocked AAPL/MSFT too). The handler should drop just the
    # affected symbol's opportunities and retry once.
    class SplitThenOkSources(FakeSources):
        def __init__(self, batch, market):
            super().__init__(batch, market)
            self.calls = []

        def market(self, symbols, as_of):
            self.calls.append(sorted(symbols))
            if len(self.calls) == 1:
                raise InsufficientData(
                    "unadjusted split in return window: ['MSFT']", symbols={"MSFT"}
                )
            return {
                **self.snapshot,
                "symbols": [s for s in self.snapshot["symbols"] if s != "MSFT"],
                "prices": {
                    k: v for k, v in self.snapshot["prices"].items() if k != "MSFT"
                },
                "beta": {
                    k: v for k, v in self.snapshot["beta"].items() if k != "MSFT"
                },
                "vol": {k: v for k, v in self.snapshot["vol"].items() if k != "MSFT"},
                "adv": {k: v for k, v in self.snapshot["adv"].items() if k != "MSFT"},
                "returns": self.snapshot["returns"][:, :1],
            }

    async def run():
        with TemporaryDirectory() as directory:
            account, batch, market, metadata, request, settings = fixture()
            settings = Settings(
                api_key="key",
                db_path=f"{directory}/ledger.db",
                max_symbol_weight=0.1,
                max_strategy_weight=0.2,
                fixed_fraction=0.08,
                max_sector_weight=0.3,
                max_beta=0.7,
                risk_url="http://risk.test",
                risk_api_key="risk-key",
            )

            def risk_handler(http_request):
                payload = __import__("json").loads(http_request.content)
                return httpx.Response(
                    200,
                    json={
                        "contract_version": "1",
                        "proposal_id": payload["proposal_id"],
                        "decision_id": "decision-1",
                        "status": "approved",
                    },
                )

            client = httpx.Client(transport=httpx.MockTransport(risk_handler))
            gateway = RiskGateway("http://risk.test", "risk-key", client)
            sources = SplitThenOkSources(batch, market)
            app = create_app(settings, sources, gateway)
            headers = {"X-API-Key": "key"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as api:
                await api.post(
                    "/v1/account/reconcile",
                    json=account.model_dump(mode="json"),
                    headers=headers,
                )
                for meta in metadata.values():
                    await api.post(
                        "/v1/assets/metadata",
                        json=meta.model_dump(mode="json"),
                        headers=headers,
                    )
                response = await api.post(
                    "/v1/rebalances",
                    json=request.model_dump(mode="json"),
                    headers=headers,
                )
                assert response.status_code == 200, response.text
                assert sources.calls == [["AAPL", "MSFT"], ["AAPL"]]
                orders = response.json()["payload"]["orders"]
                assert all(o["symbol"] != "MSFT" for o in orders)
            app.state.store.close()
            client.close()

    asyncio.run(run())


def test_risk_unavailable_stays_pending_and_cash_reserved():
    async def run():
        with TemporaryDirectory() as directory:
            account, batch, market, metadata, request, settings = fixture()
            settings = Settings(
                api_key="key",
                db_path=f"{directory}/ledger.db",
                max_symbol_weight=0.1,
                max_strategy_weight=0.2,
                fixed_fraction=0.08,
                max_sector_weight=0.3,
                max_beta=0.7,
                risk_url="http://risk.test",
                risk_api_key="risk-key",
            )

            def unavailable(_):
                raise httpx.ConnectError("down")

            client = httpx.Client(transport=httpx.MockTransport(unavailable))
            app = create_app(
                settings,
                FakeSources(batch, market),
                RiskGateway("http://risk.test", "risk-key", client),
            )
            h = {"X-API-Key": "key"}
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://test"
            ) as api:
                await api.post(
                    "/v1/account/reconcile",
                    json=account.model_dump(mode="json"),
                    headers=h,
                )
                for meta in metadata.values():
                    await api.post(
                        "/v1/assets/metadata",
                        json=meta.model_dump(mode="json"),
                        headers=h,
                    )
                response = await api.post(
                    "/v1/rebalances", json=request.model_dump(mode="json"), headers=h
                )
                assert response.status_code == 200
                proposal = response.json()
                assert proposal["status"] == "pending_risk"
                assert proposal["reserved_cash"] > 0
                assert (
                    await api.post(
                        "/v1/executions",
                        json={
                            "fill_id": "x",
                            "proposal_id": proposal["proposal_id"],
                            "symbol": "AAPL",
                            "side": "buy",
                            "quantity": 1,
                            "price": 100,
                            "fee": 0,
                            "executed_at": NOW.isoformat(),
                        },
                        headers=h,
                    )
                ).status_code == 409
            app.state.store.close()
            client.close()

    asyncio.run(run())


def test_market_reader_point_in_time_and_feature_join():
    import pytest
    from portfolio_manager.optimizer import InsufficientData

    account, batch, market, metadata, request, settings = fixture()
    as_of = NOW
    feature_date = [as_of]
    cutoff = as_of.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [cutoff - timedelta(days=i) for i in range(130, 0, -1)]
    bars = [
        {
            "symbol": symbol,
            "timeframe": "1Day",
            "timestamp": day.isoformat(),
            "close": 100 + i * 0.1 + (j * 20),
            "volume": 100000,
            "asset_class": "equity",
        }
        for j, symbol in enumerate(("AAPL", "MSFT"))
        for i, day in enumerate(days)
    ]
    bars.append(
        {
            "symbol": "AAPL",
            "timeframe": "1Day",
            "timestamp": (cutoff + timedelta(days=1)).isoformat(),
            "close": 100000,
            "volume": 1,
            "asset_class": "equity",
        }
    )

    def handler(req):
        assert req.headers["X-API-Key"] in ("market-key", "feature-key")
        if req.url.path.endswith("/bars/point-in-time"):
            # Regression: the request itself must narrow the server-side
            # query to 1Day rows, not fetch every timeframe and filter
            # client-side -- a wide lookback window doing that OOMKilled a
            # pod running the equivalent query elsewhere (observed live,
            # 2026-12-11).
            import json
            assert json.loads(req.content)["timeframes"] == ["1Day"]
            return httpx.Response(200, json={"rows": bars})
        if req.url.path.endswith("/corporate_actions/point-in-time"):
            return httpx.Response(200, json={"rows": []})
        if req.url.path.endswith("/features/compute"):
            return httpx.Response(
                200,
                json={
                    "as_of": feature_date[0].isoformat(),
                    "ingestion_snapshot": as_of.isoformat(),
                    "rows": [
                        {
                            "symbol": s,
                            "stale": False,
                            "values": {
                                "beta_126": 1.0,
                                "historical_vol_60": 0.2,
                                "adv_20": 10_000_000,
                            },
                        }
                        for s in ("AAPL", "MSFT")
                    ],
                },
            )
        raise AssertionError(req.url.path)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    settings = Settings(
        market_data_url="http://market.test",
        market_data_api_key="market-key",
        feature_url="http://feature.test",
        feature_api_key="feature-key",
    )
    source = Sources(settings, client)
    result = source.market(["AAPL", "MSFT"], as_of)
    assert result["returns"].shape[0] >= 60
    assert result["prices"]["AAPL"] < 100000
    assert result["beta"]["AAPL"] == 1.0
    feature_date[0] = as_of + timedelta(days=1)
    with pytest.raises(InsufficientData, match="future-dated"):
        source.market(["AAPL", "MSFT"], as_of)
    source.close()
    client.close()


def test_dividend_total_return_and_split_guard():
    from portfolio_manager.optimizer import InsufficientData
    import pytest

    as_of = NOW
    cutoff = as_of.replace(hour=0, minute=0, second=0, microsecond=0)
    days = [cutoff - timedelta(days=i) for i in range(80, 0, -1)]
    bars = [
        {
            "symbol": "AAPL",
            "timeframe": "1Day",
            "timestamp": day.isoformat(),
            "close": 100.0,
        }
        for day in days
    ]
    actions = [
        {
            "symbol": "AAPL",
            "action_type": "dividend",
            "timestamp": days[40].isoformat(),
            "amount": 1.0,
        }
    ]

    def handler(req):
        if req.url.path.endswith("/bars/point-in-time"):
            return httpx.Response(200, json={"rows": bars})
        if req.url.path.endswith("/corporate_actions/point-in-time"):
            return httpx.Response(200, json={"rows": actions})
        if req.url.path.endswith("/features/compute"):
            return httpx.Response(
                200,
                json={
                    "as_of": as_of.isoformat(),
                    "ingestion_snapshot": as_of.isoformat(),
                    "rows": [
                        {
                            "symbol": "AAPL",
                            "stale": False,
                            "values": {
                                "beta_126": 1.0,
                                "historical_vol_60": 0.2,
                                "adv_20": 1000000,
                            },
                        }
                    ],
                },
            )
        raise AssertionError(req.url.path)

    client = httpx.Client(transport=httpx.MockTransport(handler))
    settings = Settings(
        market_data_url="http://market.test",
        market_data_api_key="market-key",
        feature_url="http://feature.test",
        feature_api_key="feature-key",
    )
    source = Sources(settings, client)
    result = source.market(["AAPL"], as_of)
    assert result["returns"][40 - 1, 0] == pytest.approx(0.01)
    actions[0] = {
        "symbol": "AAPL",
        "action_type": "split",
        "timestamp": days[40].isoformat(),
        "ratio": 2.0,
    }
    with pytest.raises(InsufficientData, match="split"):
        source.market(["AAPL"], as_of)
    client.close()


def test_risk_outbox_recovers_after_restart():
    from portfolio_manager.store import Store

    with TemporaryDirectory() as directory:
        account, batch, market, metadata, request, _ = fixture()
        path = f"{directory}/ledger.db"
        store = Store(path)
        store.reconcile(account)
        payload = {
            "contract_version": "1",
            "proposal_id": "restart-proposal",
            "account_version": 1,
            "account_report_id": account.report_id,
            "expires_at": (NOW + timedelta(days=1)).isoformat(),
            "orders": [],
            "risk_required": True,
            "execution_authorized": False,
        }
        store.save_proposal("restart-proposal", "restart-request", NOW, payload, 100)
        store.close()
        submissions = []

        def handler(req):
            submissions.append(req.headers["Idempotency-Key"])
            return httpx.Response(
                200,
                json={
                    "contract_version": "1",
                    "proposal_id": "restart-proposal",
                    "decision_id": "decision-after-restart",
                    "status": "approved",
                },
            )

        client = httpx.Client(transport=httpx.MockTransport(handler))
        gateway = RiskGateway("http://risk.test", "risk-key", client)
        recovered = Store(path)
        assert gateway.dispatch_pending(recovered)["approved"] == 1
        assert submissions == ["restart-proposal"]
        assert recovered.get_request("restart-request")["status"] == "approved"
        recovered.close()
        client.close()
