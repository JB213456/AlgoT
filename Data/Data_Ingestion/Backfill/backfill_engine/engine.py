"""Backfill orchestrator: discovery, gap detection, chunked concurrent
download, normalization/validation/dedup, and coverage tracking.
"""
from __future__ import annotations

import asyncio
import logging
from dataclasses import dataclass
from datetime import datetime, timedelta, timezone
from typing import Optional

from . import db
from .config import Settings
from .market_db_client import build_market_db_client
from .models import Bar, Dataset
from .providers.alpaca import AlpacaProvider
from .providers.base import DatasetUnavailable, Provider
from .providers.lse import LSEHistoryLimitError, LSEProvider
from .providers.sec_edgar import SECEdgarProvider
from .rate_limit import QuotaExceeded
from .retry import RetryAfterTooLong
from .symbol_mapping import classify, lse_market, to_alpaca_symbol, to_lse_symbol
from .validation import filter_valid_bars

logger = logging.getLogger(__name__)

EARLIEST_DEFAULT_START = "2000-01-01"

ALPACA_STOCK_RESOLUTIONS = ["1Min", "5Min", "15Min", "1Hour", "1Day"]
ALPACA_CRYPTO_RESOLUTIONS = ["1Min", "15Min", "1Hour", "1Day"]
LSE_RESOLUTIONS = ["1m", "5m", "15m", "1h", "1d"]

# A user-supplied --resolution is one canonical token; providers use different
# syntax for the same period (Alpaca "1Day" vs LSE "1d"), so normalize it per
# provider rather than passing it through unchanged to both.
_RESOLUTION_ALIASES: dict[str, dict[str, str]] = {
    "1min": {"alpaca": "1Min", "lse": "1m"},
    "5min": {"alpaca": "5Min", "lse": "5m"},
    "15min": {"alpaca": "15Min", "lse": "15m"},
    "1hour": {"alpaca": "1Hour", "lse": "1h"},
    "1day": {"alpaca": "1Day", "lse": "1d"},
}


def _normalize_resolution(resolution: str, provider_name: str) -> str:
    key = resolution.strip().lower()
    aliases = _RESOLUTION_ALIASES.get(key)
    if aliases and provider_name in aliases:
        return aliases[provider_name]
    return resolution  # assume the caller already gave provider-native syntax

ALL_DATASETS = [d.value for d in Dataset]


@dataclass
class RunStats:
    provider: str
    dataset: str
    symbol: str
    resolution: str
    rows: int = 0
    error: Optional[str] = None


def _now_iso() -> str:
    return datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ")


def _parse_date(s: str) -> datetime:
    s = s.split(".")[0] if "." in s else s  # strip fractional seconds (e.g. LSE greeks_at)
    for fmt in ("%Y-%m-%d", "%Y-%m-%dT%H:%M:%SZ", "%Y-%m-%dT%H:%M:%S", "%Y-%m-%d %H:%M:%S"):
        try:
            return datetime.strptime(s, fmt).replace(tzinfo=timezone.utc)
        except ValueError:
            continue
    raise ValueError(f"unrecognized date format: {s}")


def _missing_ranges(covered: list[tuple[str, str]], start: str, end: str) -> list[tuple[str, str]]:
    """Given the disjoint [start, end] windows already covered and a requested
    [start, end], return the sub-range(s) not yet covered. Historical data is
    treated as immutable, so a covered window never needs re-fetching -- but
    unlike a single min/max envelope, this can represent a hole left in the
    middle by a chunk that failed on an earlier run."""
    req_start, req_end = _parse_date(start), _parse_date(end)
    if req_start >= req_end:
        return []
    gaps: list[tuple[str, str]] = []
    cursor = req_start
    for cov_start, cov_end in sorted(covered):
        c_start, c_end = _parse_date(cov_start), _parse_date(cov_end)
        if c_end < cursor or c_start > req_end:
            continue
        if c_start > cursor:
            gap_end = min(c_start - timedelta(seconds=1), req_end)
            gaps.append((cursor.strftime("%Y-%m-%d"), gap_end.strftime("%Y-%m-%d")))
        cursor = max(cursor, c_end + timedelta(seconds=1))
        if cursor >= req_end:
            break
    if cursor < req_end:
        gaps.append((cursor.strftime("%Y-%m-%d"), end))
    return gaps


def _uncovered_days(covered: list[tuple[str, str]], start: str, end: str,
                    today: Optional[datetime] = None) -> tuple[list[tuple[str, str]], str]:
    """Trades/quotes coverage is whole UTC days, both ends inclusive (unlike
    _missing_ranges, which treats start == end as empty). Returns the
    contiguous runs of [start, end] not inside any covered range, plus the
    last day that may be recorded as covered -- yesterday, since today is
    still trading and recording it would hide the rest of the day forever."""
    day, last = _parse_date(start).date(), _parse_date(end).date()
    recordable = ((today or datetime.now(timezone.utc)).date() - timedelta(days=1)).isoformat()
    runs: list[tuple[str, str]] = []
    while day <= last:
        d = day.isoformat()
        if not any(cs[:10] <= d <= ce[:10] for cs, ce in covered):
            if runs and runs[-1][1] == (day - timedelta(days=1)).isoformat():
                runs[-1] = (runs[-1][0], d)
            else:
                runs.append((d, d))
        day += timedelta(days=1)
    return runs, recordable


def _chunk_range(start: str, end: str, chunk_days: int) -> list[tuple[str, str]]:
    s, e = _parse_date(start), _parse_date(end)
    if s >= e:
        return []
    chunks = []
    cur = s
    while cur < e:
        nxt = min(cur + timedelta(days=chunk_days), e)
        chunks.append((cur.strftime("%Y-%m-%d"), nxt.strftime("%Y-%m-%d")))
        cur = nxt
    return chunks


class BackfillEngine:
    def __init__(self, settings: Settings) -> None:
        self.settings = settings
        self.conn = db.connect(settings.db_path)
        self.providers: dict[str, Provider] = {}
        if settings.alpaca_configured:
            self.providers["alpaca"] = AlpacaProvider(
                settings.alpaca_api_key, settings.alpaca_secret_key,
                rate_limit_per_minute=settings.alpaca_rate_limit_per_minute,
                max_concurrent=settings.alpaca_max_concurrent_requests,
                max_retries=settings.max_retries, retry_base_delay=settings.retry_base_delay_seconds,
            )
        if settings.lse_configured:
            self.providers["lse"] = LSEProvider(
                settings.lse_api_key,
                rate_limit_per_minute=settings.lse_rate_limit_per_minute,
                max_rows_per_day=settings.lse_max_rows_per_day,
                max_bytes_per_week=settings.lse_max_bytes_per_week,
                max_rows_per_export=settings.lse_max_rows_per_export,
                max_concurrent_downloads=settings.lse_max_concurrent_downloads,
                max_retries=settings.max_retries, retry_base_delay=settings.retry_base_delay_seconds,
            )
        if settings.sec_edgar_enabled:
            self.providers["sec_edgar"] = SECEdgarProvider(
                user_agent=settings.sec_edgar_user_agent or None,
                max_retries=settings.max_retries, retry_base_delay=settings.retry_base_delay_seconds,
                cache_dir=settings.sec_edgar_cache_dir or None,
                ticker_cache_ttl_seconds=settings.sec_edgar_ticker_cache_ttl_seconds,
            )
        self.market_db_client = build_market_db_client()
        # Local cache of provider cooldowns discovered this run, so repeated
        # calls for the same provider (many symbols/resolutions) don't each
        # round-trip to market_data_db just to re-confirm it's still cooling.
        self._cooldowns: dict[str, datetime] = {}

    async def _apply_cooldown(self, stat: RunStats, provider_name: str,
                              exc: QuotaExceeded | RetryAfterTooLong) -> None:
        """Shared handling for QuotaExceeded/RetryAfterTooLong: both carry a
        `retry_after_seconds`, and both mean "stop hitting this provider for
        a while, persist that, don't block waiting it out in-process."
        """
        stat.error = str(exc)
        await self._enter_cooldown(provider_name, exc.retry_after_seconds, str(exc))

    async def _enter_cooldown(self, provider_name: str, retry_after_seconds: float, reason: str) -> None:
        """Persist a provider-level cooldown (see rate_limit.QuotaExceeded) so
        every worker -- this run's remaining symbols, a concurrently-running
        Job for the same provider, live ingestion sharing the provider -- sees
        it immediately, instead of each discovering the same exhausted quota
        independently and sleeping/retrying against it.
        """
        until = datetime.now(timezone.utc) + timedelta(seconds=retry_after_seconds)
        self._cooldowns[provider_name] = until
        if self.market_db_client:
            await self.market_db_client.set_provider_cooldown(provider_name, until, reason=reason)
        logger.warning("provider %s entering cooldown until %s: %s", provider_name, until.isoformat(), reason)

    async def _is_cooling_down(self, provider_name: str) -> bool:
        now = datetime.now(timezone.utc)
        cached = self._cooldowns.get(provider_name)
        if cached is not None:
            if cached > now:
                return True
            del self._cooldowns[provider_name]
        if not self.market_db_client:
            return False
        remote = await self.market_db_client.get_provider_cooldown(provider_name)
        if not remote:
            return False
        until = datetime.fromisoformat(remote["cooldown_until"])
        if until <= now:
            return False
        self._cooldowns[provider_name] = until
        return True

    async def close(self) -> None:
        for p in self.providers.values():
            await p.close()
        if self.market_db_client:
            await self.market_db_client.close()
        self.conn.close()

    def _provider_symbol(self, provider_name: str, symbol: str) -> str:
        if provider_name == "alpaca":
            return to_alpaca_symbol(symbol)
        if provider_name == "lse":
            return to_lse_symbol(symbol)
        return symbol

    def _resolutions_for(self, provider_name: str, symbol: str) -> list[str]:
        if provider_name == "alpaca":
            return ALPACA_CRYPTO_RESOLUTIONS if classify(symbol).is_crypto else ALPACA_STOCK_RESOLUTIONS
        return LSE_RESOLUTIONS

    async def backfill_bars(self, provider_name: str, symbol: str, start: str, end: str,
                              resolutions: Optional[list[str]] = None, chunk_days: int = 90) -> list[RunStats]:
        provider = self.providers[provider_name]
        provider_symbol = self._provider_symbol(provider_name, symbol)
        valid_native = self._resolutions_for(provider_name, symbol)
        requested = resolutions or valid_native
        resolutions = []
        for r in requested:
            native = _normalize_resolution(r, provider_name)
            if native not in valid_native:
                logger.warning("%s/%s: resolution %r (normalized %r) is not valid for provider %s -- skipping",
                                provider_name, symbol, r, native, provider_name)
                continue
            if native not in resolutions:
                resolutions.append(native)
        results = []
        for resolution in resolutions:
            stat = RunStats(provider=provider_name, dataset="bars", symbol=symbol, resolution=resolution)
            try:
                covered = db.get_covered_ranges(self.conn, provider_name, provider_name, "bars", symbol, resolution)
                gaps = _missing_ranges(covered, start, end)
                if not gaps:
                    logger.info("%s/%s %s %s: already fully covered", provider_name, symbol, resolution, "bars")
                    results.append(stat)
                    continue
                chunks: list[tuple[str, str]] = []
                for g_start, g_end in gaps:
                    chunks.extend(_chunk_range(g_start, g_end, chunk_days))

                concurrency = self.settings.alpaca_max_concurrent_requests if provider_name == "alpaca" else 1
                sem = asyncio.Semaphore(concurrency)

                # Derive the LSE market from the canonical symbol before its
                # provider spelling changes (e.g. EUR/USD -> EUR_USD).
                lse_feed = lse_market(symbol)
                feed_override = lse_feed if provider_name == "lse" else None

                async def run_chunk(c_start: str, c_end: str) -> int:
                    rows = 0
                    async with sem:
                        async for page in provider.fetch_bars(provider_symbol, resolution, c_start, c_end,
                                                                feed=feed_override):
                            valid = filter_valid_bars([
                                Bar(**{**b.__dict__, "symbol": symbol}) for b in page
                            ])
                            if not valid:
                                continue
                            if self.market_db_client:
                                await self.market_db_client.ingest_many(valid)
                            rows += len(valid)
                    # Recorded per chunk, as soon as it finishes, so a sibling
                    # chunk failing later (see the gather below) can't erase
                    # this chunk's already-fetched-and-written progress.
                    self.conn.commit()
                    db.record_covered_range(self.conn, provider_name, provider_name, "bars", symbol, resolution,
                                             c_start, c_end, rows, _now_iso())
                    return rows

                total_rows = 0
                if provider_name == "lse":
                    # Chunks run oldest-first and the free plan's history
                    # window has one fixed start, so the first chunk older
                    # than it already tells us every other chunk before that
                    # boundary will fail the same way -- skip them instead of
                    # spending a request (and a slot in the rate limit) on
                    # each one to rediscover it.
                    history_limit: Optional[str] = None
                    skipped = 0
                    for c_start, c_end in chunks:
                        if history_limit and c_end <= history_limit:
                            skipped += 1
                            continue
                        try:
                            total_rows += await run_chunk(c_start, c_end)
                        except LSEHistoryLimitError as exc:
                            history_limit = exc.earliest
                            logger.warning("%s %s %s bars: %s -- skipping earlier chunks", provider_name, symbol,
                                            resolution, exc)
                        except DatasetUnavailable as exc:
                            logger.warning("%s %s %s bars: %s", provider_name, symbol, resolution, exc)
                    if skipped:
                        logger.info("%s/%s %s bars: skipped %d chunk(s) before LSE history limit %s",
                                    provider_name, symbol, resolution, skipped, history_limit)
                else:
                    chunk_results = await asyncio.gather(*(run_chunk(s, e) for s, e in chunks),
                                                           return_exceptions=True)
                    for res in chunk_results:
                        if isinstance(res, DatasetUnavailable):
                            logger.warning("%s %s %s bars: %s", provider_name, symbol, resolution, res)
                            continue
                        if isinstance(res, Exception):
                            raise res
                        assert isinstance(res, int)  # non-Exception gather results are run_chunk's return value
                        total_rows += res
                stat.rows = total_rows
                logger.info("%s/%s %s bars: +%d rows", provider_name, symbol, resolution, total_rows)
            except DatasetUnavailable as exc:
                stat.error = str(exc)
                logger.warning("%s/%s %s bars unavailable: %s", provider_name, symbol, resolution, exc)
            except (QuotaExceeded, RetryAfterTooLong) as exc:
                await self._apply_cooldown(stat, provider_name, exc)
                results.append(stat)
                # Every other resolution for this provider would hit the same
                # exhausted quota/long Retry-After -- stop here instead of
                # re-discovering it (and re-setting the same cooldown) once
                # per resolution.
                break
            except Exception as exc:  # noqa: BLE001 - surfaced to CLI summary, run continues for other datasets
                stat.error = str(exc)
                logger.error("%s/%s %s bars failed: %s", provider_name, symbol, resolution, exc)
            results.append(stat)
        return results

    async def backfill_option_bars(self, provider_name: str, symbol: str, start: str, end: str,
                                     resolutions: Optional[list[str]] = None,
                                     max_contracts: int = 20) -> list[RunStats]:
        """Backfill historical option price bars.

        Option chains run into the thousands of contracts per underlying, and
        the free tiers' per-export row caps and daily quotas make backfilling
        full history for all of them impractical (and mostly pointless, since
        far OTM/expired contracts rarely traded). Discovery uses whichever
        configured provider exposes a chain (currently LSE); bars are then
        pulled for the `max_contracts` nearest-to-the-money, nearest-expiry
        contracts -- call again with a larger `max_contracts` if you need
        deeper coverage, it's quota-bounded either way.
        """
        chain_provider_name = next((p for p in ("lse", "alpaca") if p in self.providers
                                     and p in self.providers and hasattr(self.providers[p], "fetch_option_chain")), None)
        provider = self.providers[provider_name]
        resolutions = resolutions or (["1d"] if provider_name == "lse" else ["1Day"])
        resolutions = [_normalize_resolution(r, provider_name) for r in resolutions]
        results: list[RunStats] = []
        try:
            contracts = []
            async for page in self.providers.get(chain_provider_name or provider_name).fetch_option_chain(symbol):
                contracts.extend(page)
        except (DatasetUnavailable, NotImplementedError) as exc:
            stat = RunStats(provider=provider_name, dataset="option_bars", symbol=symbol, resolution="n/a",
                             error=f"could not discover contracts: {exc}")
            return [stat]
        except (QuotaExceeded, RetryAfterTooLong) as exc:
            stat = RunStats(provider=provider_name, dataset="option_bars", symbol=symbol, resolution="n/a")
            await self._apply_cooldown(stat, provider_name, exc)
            return [stat]

        # No reliable underlying spot price is modeled on OptionContract, so
        # this is a near-term/low-strike proxy for "most likely to matter",
        # not a true ATM selection -- good enough to bound the download.
        contracts = [c for c in contracts if c.implied_volatility is not None or c.last is not None]
        contracts.sort(key=lambda c: (c.expiry or "9999", c.strike or 0))
        chosen = contracts[:max_contracts]

        for contract in chosen:
            for resolution in resolutions:
                stat = RunStats(provider=provider_name, dataset="option_bars", symbol=contract.contract_symbol,
                                 resolution=resolution)
                covered = db.get_covered_ranges(self.conn, provider_name, provider_name, "option_bars",
                                                 contract.contract_symbol, resolution)
                gaps = _missing_ranges(covered, start, end)
                if not gaps:
                    results.append(stat)
                    continue
                try:
                    total = 0
                    for g_start, g_end in gaps:
                        gap_rows = 0
                        async for page in provider.fetch_option_bars(contract.contract_symbol, resolution,
                                                                       g_start, g_end):
                            if self.market_db_client:
                                await self.market_db_client.ingest_many(page)
                            gap_rows += len(page)
                        # Recorded per gap so a later gap's failure can't erase
                        # an earlier gap's already-written progress.
                        self.conn.commit()
                        db.record_covered_range(self.conn, provider_name, provider_name, "option_bars",
                                                 contract.contract_symbol, resolution, g_start, g_end,
                                                 gap_rows, _now_iso())
                        total += gap_rows
                    stat.rows = total
                except DatasetUnavailable as exc:
                    stat.error = str(exc)
                except (QuotaExceeded, RetryAfterTooLong) as exc:
                    await self._apply_cooldown(stat, provider_name, exc)
                results.append(stat)
        return results

    async def backfill_option_chain(self, provider_name: str, symbol: str) -> RunStats:
        provider = self.providers[provider_name]
        provider_symbol = self._provider_symbol(provider_name, symbol)
        stat = RunStats(provider=provider_name, dataset="option_chain", symbol=symbol, resolution="n/a")
        try:
            total = 0
            async for page in provider.fetch_option_chain(provider_symbol):
                if self.market_db_client:
                    await self.market_db_client.ingest_many(page)
                total += len(page)
            stat.rows = total
        except DatasetUnavailable as exc:
            stat.error = str(exc)
            logger.warning("%s/%s option_chain unavailable: %s", provider_name, symbol, exc)
        except NotImplementedError:
            stat.error = "not supported by this provider"
        except (QuotaExceeded, RetryAfterTooLong) as exc:
            await self._apply_cooldown(stat, provider_name, exc)
        return stat

    async def backfill_fundamentals(self, provider_name: str, symbol: str) -> RunStats:
        provider = self.providers[provider_name]
        provider_symbol = self._provider_symbol(provider_name, symbol)
        stat = RunStats(provider=provider_name, dataset="fundamentals", symbol=symbol, resolution="n/a")
        try:
            total = 0
            async for page in provider.fetch_fundamentals(provider_symbol):
                if self.market_db_client:
                    await self.market_db_client.ingest_many(page)
                total += len(page)
            stat.rows = total
        except DatasetUnavailable as exc:
            stat.error = str(exc)
            logger.warning("%s/%s fundamentals unavailable: %s", provider_name, symbol, exc)
        except (QuotaExceeded, RetryAfterTooLong) as exc:
            await self._apply_cooldown(stat, provider_name, exc)
        return stat

    async def backfill_corporate_actions(self, provider_name: str, symbol: str, start: str, end: str) -> RunStats:
        provider = self.providers[provider_name]
        provider_symbol = self._provider_symbol(provider_name, symbol)
        stat = RunStats(provider=provider_name, dataset="corporate_actions", symbol=symbol, resolution="n/a")
        try:
            total = 0
            async for page in provider.fetch_corporate_actions(provider_symbol, start, end):
                if self.market_db_client:
                    await self.market_db_client.ingest_many(page)
                total += len(page)
            stat.rows = total
        except DatasetUnavailable as exc:
            stat.error = str(exc)
            logger.warning("%s/%s corporate_actions unavailable: %s", provider_name, symbol, exc)
        except (QuotaExceeded, RetryAfterTooLong) as exc:
            await self._apply_cooldown(stat, provider_name, exc)
        return stat

    async def backfill_trades(self, provider_name: str, symbol: str, start: str, end: str) -> RunStats:
        return await self._backfill_ticks(provider_name, symbol, start, end, "trades")

    async def backfill_quotes(self, provider_name: str, symbol: str, start: str, end: str) -> RunStats:
        return await self._backfill_ticks(provider_name, symbol, start, end, "quotes")

    async def _backfill_ticks(self, provider_name: str, symbol: str, start: str, end: str,
                              dataset: str) -> RunStats:
        # write() never deduplicates, so without coverage tracking every rerun
        # or Job retry of a tick window appended a second full copy of it.
        provider = self.providers[provider_name]
        provider_symbol = self._provider_symbol(provider_name, symbol)
        fetch = provider.fetch_trades if dataset == "trades" else provider.fetch_quotes
        stat = RunStats(provider=provider_name, dataset=dataset, symbol=symbol, resolution="n/a")
        try:
            covered = db.get_covered_ranges(self.conn, provider_name, provider_name, dataset, symbol, "tick")
            runs, recordable = _uncovered_days(covered, start, end)
            if not runs:
                logger.info("%s/%s %s: already fully covered", provider_name, symbol, dataset)
            total = 0
            for r_start, r_end in runs:
                rows = 0
                async for page in fetch(provider_symbol, r_start, r_end):
                    if self.market_db_client:
                        await self.market_db_client.ingest_many(page)
                    rows += len(page)
                total += rows
                if r_start <= recordable:
                    db.record_covered_range(self.conn, provider_name, provider_name, dataset, symbol, "tick",
                                             r_start, min(r_end, recordable), rows, _now_iso())
                    self.conn.commit()
            stat.rows = total
        except DatasetUnavailable as exc:
            stat.error = str(exc)
            logger.warning("%s/%s %s unavailable: %s", provider_name, symbol, dataset, exc)
        except (QuotaExceeded, RetryAfterTooLong) as exc:
            await self._apply_cooldown(stat, provider_name, exc)
        return stat

    async def run(self, symbol: str, providers: list[str], datasets: list[str], start: str, end: str,
                   resolutions: Optional[list[str]] = None) -> list[RunStats]:
        all_stats: list[RunStats] = []
        for provider_name in providers:
            if provider_name not in self.providers:
                logger.warning("provider %s not configured (missing credentials) -- skipping", provider_name)
                continue
            if await self._is_cooling_down(provider_name):
                logger.info("provider %s is in cooldown -- skipping %s this run", provider_name, symbol)
                continue
            if "bars" in datasets:
                all_stats.extend(await self.backfill_bars(provider_name, symbol, start, end, resolutions))
            if "option_chain" in datasets:
                all_stats.append(await self.backfill_option_chain(provider_name, symbol))
            if "option_bars" in datasets:
                all_stats.extend(await self.backfill_option_bars(provider_name, symbol, start, end, resolutions))
            if "fundamentals" in datasets:
                all_stats.append(await self.backfill_fundamentals(provider_name, symbol))
            if "corporate_actions" in datasets:
                all_stats.append(await self.backfill_corporate_actions(provider_name, symbol, start, end))
            if "trades" in datasets:
                all_stats.append(await self.backfill_trades(provider_name, symbol, start, end))
            if "quotes" in datasets:
                all_stats.append(await self.backfill_quotes(provider_name, symbol, start, end))
        return all_stats
