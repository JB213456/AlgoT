import asyncio
import json

import pytest
import respx
from httpx import Response

from backfill_engine.providers.base import DatasetUnavailable
from backfill_engine.providers.sec_edgar import SECEdgarProvider

# Real shape: an object keyed by index, not a JSON array -- the provider
# must iterate .values(), which this fixture exists specifically to catch.
TICKER_MAP = {
    "0": {"cik_str": 320193, "ticker": "AAPL", "title": "Apple Inc."},
}

COMPANY_FACTS = {
    "cik": 320193,
    "entityName": "Apple Inc.",
    "facts": {
        "us-gaap": {
            "Assets": {
                "label": "Assets",
                "units": {
                    "USD": [
                        # Real EDGAR shape (observed on AMGN/AccountsPayableCurrent):
                        # the same filing reports its own year-end AND the prior
                        # year's comparative figure, both under this identical
                        # fy/fp/filed label -- only "end" tells them apart.
                        {"end": "2022-09-30", "val": 300000000000, "accn": "0000320193-23-000106",
                         "fy": 2023, "fp": "FY", "form": "10-K", "filed": "2023-11-03"},
                        {"end": "2023-09-30", "val": 352755000000, "accn": "0000320193-23-000106",
                         "fy": 2023, "fp": "FY", "form": "10-K", "filed": "2023-11-03"},
                    ],
                },
            },
            "Revenues": {
                "label": "Revenues",
                "units": {
                    "USD": [
                        # Real EDGAR shape (observed on COST/CostOfGoodsAndServicesSold):
                        # a quarterly figure and the full fiscal year figure share the
                        # SAME end date (the quarter that closes the year) -- only
                        # "start" tells a 3-month duration apart from a 12-month one.
                        {"start": "2023-07-01", "end": "2023-09-30", "val": 25000000000,
                         "accn": "0000320193-23-000106", "fy": 2023, "fp": "FY",
                         "form": "10-K", "filed": "2023-11-03"},
                        {"start": "2022-10-01", "end": "2023-09-30", "val": 383285000000,
                         "accn": "0000320193-23-000106", "fy": 2023, "fp": "FY",
                         "form": "10-K", "filed": "2023-11-03"},
                    ],
                },
            },
            "EarningsPerShareBasic": {
                "label": "EPS",
                "units": {
                    "USD/shares": [
                        {"end": "2023-09-30", "val": 6.13, "accn": "0000320193-23-000106",
                         "fy": 2023, "fp": "FY", "form": "10-K", "filed": "2023-11-03"},
                    ],
                },
            },
            "SomeUnmappedConcept": {
                "label": "Unmapped",
                "units": {"USD": [{"end": "2023-09-30", "val": 1, "accn": "x", "fy": 2023, "fp": "FY",
                                    "form": "10-K", "filed": "2023-11-03"}]},
            },
            "AssetsCurrent": {
                "label": "Current assets",
                # "CY" turns up on some real EDGAR facts (observed on F/Ford)
                # and market_db_client._parse_period's shared Q1-4|FY regex
                # rejects it, crashing the whole symbol's write -- must be
                # skipped here, not passed downstream.
                "units": {"USD": [{"end": "2009-12-31", "val": 1, "accn": "y", "fy": 2009, "fp": "CY",
                                    "form": "10-K", "filed": "2010-02-04"}]},
            },
        },
    },
}


@pytest.mark.asyncio
async def test_fetch_fundamentals_classifies_and_parses_facts(tmp_path):
    provider = SECEdgarProvider(user_agent="test-suite test@example.com", rate_limit_per_minute=10000, cache_dir=str(tmp_path))
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://www.sec.gov/files/company_tickers.json").mock(
                return_value=Response(200, json=TICKER_MAP))
            mock.get("https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json").mock(
                return_value=Response(200, json=COMPANY_FACTS))

            pages = []
            async for page in provider.fetch_fundamentals("AAPL"):
                pages.extend(page)

            balance_sheet = [r for r in pages if r.statement_type == "balance_sheet"]
            # Two Assets points share fy=2023/fp=FY/filed=2023-11-03 (the
            # filing's own year-end plus its prior-year comparative) -- both
            # must survive as distinct records, disambiguated only by
            # period_end, not collapsed into one.
            assert len(balance_sheet) == 2
            by_period_end = {r.period_end: r for r in balance_sheet}
            assert json.loads(by_period_end["2023-09-30"].fields_json) == {"Assets": 352755000000}
            assert json.loads(by_period_end["2022-09-30"].fields_json) == {"Assets": 300000000000}
            for r in balance_sheet:
                assert r.as_of == "2023-11-03"
                assert r.period == "2023-FY"

            income_statement = [r for r in pages if r.statement_type == "income_statement"]
            # Both Revenues points share end=2023-09-30 -- only period_start
            # (the quarter's 2023-07-01 vs. the full year's 2022-10-01)
            # distinguishes the quarterly figure from the annual one.
            assert len(income_statement) == 2
            by_period_start = {r.period_start: r for r in income_statement}
            assert json.loads(by_period_start["2023-07-01"].fields_json) == {"Revenues": 25000000000}
            assert json.loads(by_period_start["2022-10-01"].fields_json) == {"Revenues": 383285000000}
            for r in income_statement:
                assert r.period_end == "2023-09-30"

            earnings = [r for r in pages if r.statement_type == "earnings"]
            assert len(earnings) == 1
            assert json.loads(earnings[0].fields_json) == {"eps_actual": 6.13}
            assert earnings[0].period_end == "2023-09-30"

            # SomeUnmappedConcept has no classification and is skipped. AssetsCurrent's
            # one data point has fp="CY" (not Q1-4/FY) -- it must be quarantined into
            # the generic "profile" bucket, not dropped or passed downstream to crash on.
            assert len(pages) == 6
            quarantined = [r for r in pages if r.statement_type == "profile"]
            assert len(quarantined) == 1
            assert json.loads(quarantined[0].fields_json) == {"unrecognized_fiscal_period:AssetsCurrent:CY": 1}
            assert quarantined[0].as_of == "2010-02-04"
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_unknown_ticker_raises_dataset_unavailable(tmp_path):
    provider = SECEdgarProvider(user_agent="test-suite test@example.com", rate_limit_per_minute=10000, cache_dir=str(tmp_path))
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://www.sec.gov/files/company_tickers.json").mock(
                return_value=Response(200, json=TICKER_MAP))
            with pytest.raises(DatasetUnavailable):
                await provider.fetch_fundamentals("SPY").__anext__()
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_company_facts_404_raises_dataset_unavailable(tmp_path):
    provider = SECEdgarProvider(user_agent="test-suite test@example.com", rate_limit_per_minute=10000, cache_dir=str(tmp_path))
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://www.sec.gov/files/company_tickers.json").mock(
                return_value=Response(200, json=TICKER_MAP))
            mock.get("https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json").mock(
                return_value=Response(404))
            with pytest.raises(DatasetUnavailable):
                await provider.fetch_fundamentals("AAPL").__anext__()
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_ticker_map_is_fetched_once_and_cached(tmp_path):
    provider = SECEdgarProvider(user_agent="test-suite test@example.com", rate_limit_per_minute=10000, cache_dir=str(tmp_path))
    try:
        with respx.mock(assert_all_called=False) as mock:
            ticker_route = mock.get("https://www.sec.gov/files/company_tickers.json").mock(
                return_value=Response(200, json=TICKER_MAP))
            mock.get("https://data.sec.gov/api/xbrl/companyfacts/CIK0000320193.json").mock(
                return_value=Response(200, json=COMPANY_FACTS))

            async for _ in provider.fetch_fundamentals("AAPL"):
                pass
            async for _ in provider.fetch_fundamentals("AAPL"):
                pass

            assert ticker_route.call_count == 1
    finally:
        await provider.close()


@pytest.mark.asyncio
async def test_ticker_cache_persists_across_provider_instances(tmp_path):
    """A fresh pod-lifetime provider instance must read the disk cache
    instead of refetching the whole ticker universe, since that's the
    scenario (one short-lived Job per provider group) this cache exists for.
    """
    first = SECEdgarProvider(user_agent="test-suite test@example.com", rate_limit_per_minute=10000,
                              cache_dir=str(tmp_path))
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://www.sec.gov/files/company_tickers.json").mock(
                return_value=Response(200, json=TICKER_MAP))
            await first.discover("AAPL")
    finally:
        await first.close()

    assert (tmp_path / "ticker_cik_map.json").exists()

    second = SECEdgarProvider(user_agent="test-suite test@example.com", rate_limit_per_minute=10000,
                               cache_dir=str(tmp_path))
    try:
        with respx.mock(assert_all_called=True) as mock:
            # No route registered for company_tickers.json: a call to it
            # would fail the test, proving the cache was used instead.
            result = await second.discover("AAPL")
            assert result["cik"] == "320193"
    finally:
        await second.close()


@pytest.mark.asyncio
async def test_expired_ticker_cache_is_refetched(tmp_path):
    """TTL expiry only matters across process restarts: a cache that has aged
    past the TTL by the time a new pod starts must trigger a refetch, not
    serve a potentially-renamed/relisted ticker forever.
    """
    first = SECEdgarProvider(user_agent="test-suite test@example.com", rate_limit_per_minute=10000,
                              cache_dir=str(tmp_path), ticker_cache_ttl_seconds=0.01)
    try:
        with respx.mock(assert_all_called=False) as mock:
            mock.get("https://www.sec.gov/files/company_tickers.json").mock(
                return_value=Response(200, json=TICKER_MAP))
            await first.discover("AAPL")
    finally:
        await first.close()

    await asyncio.sleep(0.05)

    second = SECEdgarProvider(user_agent="test-suite test@example.com", rate_limit_per_minute=10000,
                               cache_dir=str(tmp_path), ticker_cache_ttl_seconds=0.01)
    try:
        with respx.mock(assert_all_called=False) as mock:
            ticker_route = mock.get("https://www.sec.gov/files/company_tickers.json").mock(
                return_value=Response(200, json=TICKER_MAP))
            await second.discover("AAPL")
            assert ticker_route.call_count == 1
    finally:
        await second.close()
