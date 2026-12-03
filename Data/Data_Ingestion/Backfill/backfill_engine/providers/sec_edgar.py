"""SEC EDGAR free data provider.

Covers `fetch_fundamentals` only -- the one dataset EDGAR is actually
authoritative for. It does not serve bars/trades/quotes/options/corporate
actions, so those methods are left as `Provider`'s default
`NotImplementedError`.

Why this exists alongside LSE's "fundamentals" (a company-profile reference
snapshot): EDGAR's XBRL `companyfacts` API gives the real financial
statement line items (balance sheet, income statement, cash flow, EPS) for
every US public company, each tagged with the ACTUAL FILING DATE ("filed"),
not just a period label -- which is exactly the point-in-time guarantee
this platform's backtests depend on (see CLAUDE.md: "filed_date < as_of").
No API key, no quota beyond a documented rate limit, free forever.

EDGAR's own `fy`/`fp` fields label which fiscal period a *filing*
principally covers, not which period a specific data *point* covers: a
10-K's balance sheet reports both its own year-end and the prior year's
comparative figure, and both points carry the SAME fy/fp/filed from that
one filing -- only each point's own `end` date actually distinguishes them.
For duration (flow) concepts (revenue, COGS, cash flow -- anything that
isn't an instant balance-sheet value), `end` alone still isn't enough: a
single quarter's figure and the full fiscal year's figure can share the
exact same `end` (the quarter that closes the year), differing only in how
far back their `start` reaches. Treating fy/fp/filed as a point's identity
(as an earlier version of this file did) silently collides different
numbers under one key; `end`/`start` are threaded through as
FundamentalRecord.period_end/period_start specifically so the
database's primary key can tell them apart (see schema.py's
financial_statements/earnings `period_end_date`).

Two SEC-documented requirements, both enforced here:
- A descriptive `User-Agent` identifying the requester (SEC blocks generic
  or missing ones). Set via the SEC_EDGAR_USER_AGENT env var; the default
  is a placeholder and should be overridden with a real contact before
  heavy use.
- No more than ~10 requests/second.

What this does NOT cover (known gaps, by design, not oversight):
- Analyst EPS/revenue ESTIMATES -- EDGAR only has actuals, so the
  "earnings" records this yields have `eps_actual`/`revenue_actual` but
  never `eps_estimate`/`revenue_estimate`. A surprise calc needs a second,
  separate source for estimates.
- ETFs and other non-operating-company tickers: they don't file 10-Ks/10-Qs,
  so they have no XBRL facts and raise DatasetUnavailable, same as any
  other provider's "not available for this symbol" case.

Caching: the ticker->CIK map (~10MB, one request for the whole universe) is
persisted to disk, not just held in-process, because the backfill image runs
as a short-lived Job per provider group -- an in-process-only cache is
rebuilt from scratch on every pod start, which is most of this provider's
request volume. Filing metadata/company-facts responses are not cached here:
they're one request per symbol (not per-universe) and already change often
enough (new filings) that a time-based cache would need per-symbol freshness
tracking the task-queue work (see repo CLAUDE.md req 2/10) is a better home
for; a flat disk cache would risk serving stale facts past a new filing.
"""
from __future__ import annotations

import json
import logging
import os
import time
from pathlib import Path
from typing import AsyncIterator, Optional, Sequence

import httpx

from ..models import FundamentalRecord
from ..rate_limit import TokenBucket
from ..retry import retry_request
from .base import DatasetUnavailable, Provider

logger = logging.getLogger(__name__)

SUBMISSIONS_BASE_URL = "https://www.sec.gov"
DATA_BASE_URL = "https://data.sec.gov"
TICKER_MAP_PATH = "/files/company_tickers.json"
COMPANY_FACTS_PATH_FMT = "/api/xbrl/companyfacts/CIK{cik:0>10}.json"

DEFAULT_USER_AGENT = "AlgoT-DataPlatform contact@example.invalid"

DEFAULT_CACHE_DIR = Path(__file__).resolve().parent.parent.parent / "backfill_data" / "sec_edgar_cache"
TICKER_CACHE_FILENAME = "ticker_cik_map.json"
DEFAULT_TICKER_CACHE_TTL_SECONDS = 24 * 60 * 60.0

# EPS concepts feed the "earnings" branch (market_db_client._fundamental_to_records
# expects eps_actual/revenue_actual keys there); everything else is classified
# into the generic financial_statements buckets. Deliberately conservative: an
# unrecognized us-gaap concept is skipped rather than mis-filed under a wrong
# statement_type.
_EPS_CONCEPTS = {"EarningsPerShareBasic", "EarningsPerShareDiluted"}

_BALANCE_SHEET_CONCEPTS = {
    "Assets", "AssetsCurrent", "AssetsNoncurrent", "Liabilities", "LiabilitiesCurrent",
    "LiabilitiesNoncurrent", "StockholdersEquity", "CashAndCashEquivalentsAtCarryingValue",
    "InventoryNet", "AccountsReceivableNetCurrent", "AccountsPayableCurrent",
    "LongTermDebtNoncurrent", "RetainedEarningsAccumulatedDeficit", "CommonStockSharesOutstanding",
}
_INCOME_STATEMENT_CONCEPTS = {
    "Revenues", "RevenueFromContractWithCustomerExcludingAssessedTax", "CostOfRevenue",
    "CostOfGoodsAndServicesSold", "GrossProfit", "OperatingExpenses", "OperatingIncomeLoss",
    "NetIncomeLoss", "IncomeTaxExpenseBenefit", "ResearchAndDevelopmentExpense",
    "SellingGeneralAndAdministrativeExpense",
}
_CASH_FLOW_CONCEPTS = {
    "NetCashProvidedByUsedInOperatingActivities", "NetCashProvidedByUsedInInvestingActivities",
    "NetCashProvidedByUsedInFinancingActivities", "PaymentsOfDividends", "PaymentsForRepurchaseOfCommonStock",
    "DepreciationDepletionAndAmortization",
}


def _classify_concept(concept: str) -> Optional[str]:
    if concept in _BALANCE_SHEET_CONCEPTS:
        return "balance_sheet"
    if concept in _INCOME_STATEMENT_CONCEPTS:
        return "income_statement"
    if concept in _CASH_FLOW_CONCEPTS:
        return "cash_flow"
    return None


class SECEdgarProvider(Provider):
    name = "sec_edgar"

    def __init__(self, user_agent: Optional[str] = None, rate_limit_per_minute: int = 600,
                 max_retries: int = 5, retry_base_delay: float = 1.0,
                 cache_dir: Optional[str] = None,
                 ticker_cache_ttl_seconds: float = DEFAULT_TICKER_CACHE_TTL_SECONDS) -> None:
        agent = user_agent or os.getenv("SEC_EDGAR_USER_AGENT") or DEFAULT_USER_AGENT
        if agent == DEFAULT_USER_AGENT:
            logger.warning(
                "SEC_EDGAR_USER_AGENT not set -- using a placeholder contact. "
                "SEC may throttle/block requests without a real one (see provider docstring)."
            )
        headers = {"User-Agent": agent, "Accept-Encoding": "gzip, deflate"}
        self._client = httpx.AsyncClient(headers=headers, timeout=30.0)
        self._bucket = TokenBucket(rate_limit_per_minute)
        self._max_retries = max_retries
        self._retry_base_delay = retry_base_delay
        self._cik_by_ticker: Optional[dict[str, str]] = None
        self._cache_dir = Path(cache_dir or os.getenv("SEC_EDGAR_CACHE_DIR") or DEFAULT_CACHE_DIR)
        self._ticker_cache_ttl = ticker_cache_ttl_seconds

    def _ticker_cache_path(self) -> Path:
        return self._cache_dir / TICKER_CACHE_FILENAME

    def _load_ticker_cache(self) -> Optional[dict[str, str]]:
        path = self._ticker_cache_path()
        try:
            raw = json.loads(path.read_text())
        except (OSError, ValueError):
            return None
        if time.time() - raw.get("fetched_at", 0) > self._ticker_cache_ttl:
            return None
        cached = raw.get("map")
        return cached if isinstance(cached, dict) else None

    def _save_ticker_cache(self, mapping: dict[str, str]) -> None:
        path = self._ticker_cache_path()
        try:
            self._cache_dir.mkdir(parents=True, exist_ok=True)
            tmp = path.with_suffix(".tmp")
            tmp.write_text(json.dumps({"fetched_at": time.time(), "map": mapping}))
            tmp.replace(path)
        except OSError:
            # The cache is a pure optimization: a failed write (read-only
            # filesystem, out of disk) must not fail the backfill.
            logger.warning("sec_edgar: could not persist ticker cache to %s", path, exc_info=True)

    async def close(self) -> None:
        await self._client.aclose()

    async def _get_json(self, url: str) -> dict:
        await self._bucket.acquire()
        response = await retry_request(
            lambda: self._client.get(url),
            max_retries=self._max_retries, base_delay=self._retry_base_delay, description=f"sec_edgar GET {url}",
        )
        if response.status_code in (400, 403, 404):
            raise DatasetUnavailable(f"sec_edgar {url}: {response.status_code}")
        response.raise_for_status()
        return response.json()

    async def _ticker_to_cik(self, symbol: str) -> str:
        if self._cik_by_ticker is None:
            self._cik_by_ticker = self._load_ticker_cache()
        if self._cik_by_ticker is None:
            # The endpoint returns an object keyed by index ({"0": {...},
            # "1": {...}, ...}), not a JSON array -- iterating it directly
            # yields the string keys, not the row dicts.
            data = await self._get_json(f"{SUBMISSIONS_BASE_URL}{TICKER_MAP_PATH}")
            self._cik_by_ticker = {row["ticker"].upper(): str(row["cik_str"]) for row in data.values()}
            self._save_ticker_cache(self._cik_by_ticker)
        cik = self._cik_by_ticker.get(symbol.upper())
        if not cik:
            raise DatasetUnavailable(f"sec_edgar: no CIK mapping for {symbol!r} (likely not an operating company)")
        return cik

    async def discover(self, symbol: str) -> dict:
        try:
            cik = await self._ticker_to_cik(symbol)
        except DatasetUnavailable as exc:
            return {"provider": self.name, "symbol": symbol, "error": str(exc)}
        return {"provider": self.name, "symbol": symbol, "cik": cik}

    async def fetch_fundamentals(self, symbol: str) -> AsyncIterator[Sequence[FundamentalRecord]]:
        cik = await self._ticker_to_cik(symbol)
        url = f"{DATA_BASE_URL}{COMPANY_FACTS_PATH_FMT.format(cik=cik)}"
        try:
            data = await self._get_json(url)
        except DatasetUnavailable:
            raise
        us_gaap = data.get("facts", {}).get("us-gaap", {})

        page: list[FundamentalRecord] = []
        for concept, concept_data in us_gaap.items():
            is_eps = concept in _EPS_CONCEPTS
            category = "earnings" if is_eps else _classify_concept(concept)
            if category is None:
                continue
            for unit_values in concept_data.get("units", {}).values():
                for point in unit_values:
                    val = point.get("val")
                    filed = point.get("filed")
                    period_end = point.get("end")
                    period_start = point.get("start")
                    fy, fp = point.get("fy"), point.get("fp")
                    if val is None or not filed or not fy or not fp:
                        continue
                    # fp isn't always one of Q1-4/FY -- EDGAR also reports
                    # "CY" (calendar-year) on some facts, which market_db_
                    # client's shared _parse_period rejects and would crash
                    # the whole symbol's write. Rather than widen that shared
                    # parser's contract for one provider's quirk, or silently
                    # drop a potentially valid observation, quarantine it into
                    # the generic fundamentals (metric/value) dataset under a
                    # clearly-flagged metric name so it stays queryable for
                    # investigation instead of vanishing.
                    if fp not in ("Q1", "Q2", "Q3", "Q4", "FY"):
                        page.append(FundamentalRecord(
                            provider=self.name, feed="xbrl/companyfacts", symbol=symbol, as_of=filed,
                            statement_type="profile",
                            period=f"{fy}-{fp}",
                            fields_json=json.dumps({f"unrecognized_fiscal_period:{concept}:{fp}": val}),
                        ))
                        if len(page) >= 2000:
                            yield page
                            page = []
                        continue
                    period = f"{fy}-{fp}"
                    if is_eps:
                        fields = {"eps_actual": val}
                    else:
                        fields = {concept: val}
                    page.append(FundamentalRecord(
                        provider=self.name, feed="xbrl/companyfacts", symbol=symbol, as_of=filed,
                        statement_type=category, period=period, fields_json=json.dumps(fields),
                        period_end=period_end, period_start=period_start,
                    ))
                    if len(page) >= 2000:
                        yield page
                        page = []
        if page:
            yield page
