import json

import pytest
import respx
from httpx import Response

from backfill_engine.providers.base import DatasetUnavailable
from backfill_engine.providers.lse import LSEHistoryLimitError, LSEProvider

CSV_BODY = "time,open,high,low,close,volume,trades\n2024-01-01,1,2,0.5,1.5,100,5\n"


@pytest.mark.asyncio
async def test_fetch_bars_parses_csv_export():
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            mock.get("/v3/export").mock(return_value=Response(
                200, text=CSV_BODY, headers={"x-export-rows": "1"},
            ))
            pages = []
            async for page in provider.fetch_bars("AAPL", "1d", "2024-01-01", "2024-01-02"):
                pages.append(page)
            assert len(pages) == 1
            bar = pages[0][0]
            assert bar.close == 1.5
            assert bar.provider == "lse"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_data_unavailable_raises_dataset_unavailable():
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            mock.get("/v3/export").mock(return_value=Response(400, json={"code": "data-unavailable"}))
            with pytest.raises(DatasetUnavailable):
                await provider.fetch_trades("AAPL", "2024-01-01", "2024-01-02").__anext__()
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_history_limit_403_raises_with_earliest_date():
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            mock.get("/v3/export").mock(return_value=Response(403, json={
                "code": "history-limit", "earliest": "2016-12-01", "level": "L1",
                "message": "Your Global Markets Free plan includes 10 years of L1 history, from 1 Dec 2016.",
            }))
            with pytest.raises(LSEHistoryLimitError) as exc_info:
                await provider.fetch_bars("DUK", "1d", "2012-01-01", "2012-04-01").__anext__()
            assert exc_info.value.earliest == "2016-12-01"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_fetch_fundamentals_defaults_as_of_when_export_has_no_date_column():
    """company_profiles is current-state reference data with no as_of column
    at all, not just a blank value -- every real symbol hit this and crashed
    downstream in market_db_client._parse_ts on the empty string."""
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            mock.get("/v3/reference/export").mock(return_value=Response(
                200, text="name,sector\nApple Inc,Technology\n", headers={"x-export-rows": "1"},
            ))
            pages = []
            async for page in provider.fetch_fundamentals("AAPL"):
                pages.append(page)
            assert len(pages) == 1
            record = pages[0][0]
            assert record.as_of
            assert record.statement_type == "profile"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_fetch_fundamentals_coerces_numeric_csv_strings():
    """csv.DictReader yields every column as str; market_db_client only keeps
    a profile's numeric fields (price, market_cap, ...) as metrics and drops
    anything that isn't already int/float -- so "150.23" stored as a string
    was silently discarded downstream, every symbol, every run."""
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            mock.get("/v3/reference/export").mock(return_value=Response(
                200, text="symbol,company_name,price,market_cap\nAAPL,Apple Inc,150.23,3000000000\n",
                headers={"x-export-rows": "1"},
            ))
            pages = []
            async for page in provider.fetch_fundamentals("AAPL"):
                pages.append(page)
            fields = json.loads(pages[0][0].fields_json)
            assert fields["price"] == 150.23
            assert fields["market_cap"] == 3000000000.0
            assert fields["company_name"] == "Apple Inc"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_fetch_fundamentals_keeps_non_finite_ratio_as_string():
    """A loss-making quarter's P/E-style ratio can come back as the literal
    string "Infinity" -- float("Infinity") parses fine but isn't valid JSON,
    and broke every write for the symbol (observed live for ISRG)."""
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            mock.get("/v3/reference/export").mock(return_value=Response(
                200, text="symbol,pe_ratio\nISRG,Infinity\n", headers={"x-export-rows": "1"},
            ))
            pages = []
            async for page in provider.fetch_fundamentals("ISRG"):
                pages.append(page)
            fields_json = pages[0][0].fields_json
            json.loads(fields_json)  # must not raise, and must round-trip
            assert json.loads(fields_json)["pe_ratio"] == "Infinity"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_fetch_corporate_actions_parses_dividends_and_splits():
    """/v3/factors nests dividends under dividends.rows and splits as a bare
    list, not a flat "data" list -- the old parser's data.get("data", [])
    silently returned nothing for every real response."""
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            mock.get("/v3/factors").mock(return_value=Response(200, json={
                "symbol": "AAPL",
                "dividends": {"rows": [{
                    "amount": 0.27, "declaration_date": "2026-11-02", "ex_date": "2026-11-12",
                    "payment_date": "2026-11-16", "record_date": "2026-11-12",
                }]},
                "splits": [{"date": "2020-08-31", "type": "split", "price_factor": 0.25, "volume_factor": 4.0}],
            }))
            pages = []
            async for page in provider.fetch_corporate_actions("AAPL", "2000-01-01", "2026-12-11"):
                pages.append(page)
            actions = pages[0]
            assert len(actions) == 2
            dividend = next(a for a in actions if a.action_type == "dividend")
            assert dividend.cash_amount == 0.27
            assert dividend.ex_date == "2026-11-12"
            split = next(a for a in actions if a.action_type == "split")
            assert split.ratio == 4.0
            assert split.ex_date == "2020-08-31"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_single_connection_semaphore_serializes_exports():
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12, max_concurrent_downloads=1)
    try:
        assert provider._download_semaphore._value == 1
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_fetch_option_chain_parses_rows_shape():
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            mock.get("/v3/options/chain").mock(return_value=Response(200, json={
                "contracts": 1, "greeks_as_of": "2024-01-01 00:00:00", "limit": 1000, "offset": 0, "returned": 1,
                "rows": [{
                    "contract_type": "call", "delta": 0.5, "expiry": "2024-02-01", "gamma": 0.01,
                    "greeks_at": "2024-01-01 00:00:00", "iv": 0.3, "last_price": 5.0, "strike": 150.0,
                    "ticker": "AAPL  240201C00150000", "theta": -0.1, "underlying": "AAPL", "vega": 0.05,
                    "volume_today": 10,
                }],
            }))
            pages = []
            async for page in provider.fetch_option_chain("AAPL"):
                pages.append(page)
            assert len(pages) == 1
            contract = pages[0][0]
            assert contract.contract_symbol == "AAPL  240201C00150000"
            assert contract.option_type == "call"
            assert contract.implied_volatility == 0.3
            assert contract.last == 5.0
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_crypto_symbol_mapped_to_market_param():
    provider = LSEProvider("key", rate_limit_per_minute=1000, max_rows_per_day=10**9,
                            max_bytes_per_week=10**12)
    try:
        with respx.mock(base_url="https://download.londonstrategicedge.com") as mock:
            route = mock.get("/v3/export").mock(return_value=Response(
                200, text=CSV_BODY, headers={"x-export-rows": "1"},
            ))
            # The engine resolves the market from the canonical symbol and
            # passes it explicitly, since the provider-mapped symbol
            # ("BTCUSDT") no longer carries the crypto marker.
            async for _ in provider.fetch_bars("BTCUSDT", "1d", "2024-01-01", "2024-01-02", feed="crypto"):
                pass
            assert route.calls.last.request.url.params["market"] == "crypto"
    finally:
        await provider.close()
