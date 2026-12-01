"""Backfill group: STANDARD.

Alpaca + LSE, OHLCV bars (multi-resolution) + fundamentals + corporate
actions. Covers equities, ETFs, and crypto -- anything both providers serve
as ordinary OHLCV bars.

Symbols are not hardcoded here: they're read from market_data_db's
REFERENCE dataset (backfill_group='standard'), via backfill_engine.registry.
See groups.seed_registry to populate that registry.

Runs symbols within a phase concurrently against one long-lived
BackfillEngine instead of shelling out to the `market-backfill` CLI once per
symbol: a subprocess-per-symbol driver pays a fresh interpreter start,
SQLite init, and HTTP client per invocation; actual request concurrency is
still bounded by each Provider's own rate limiter regardless of
SYMBOL_CONCURRENCY.

Bars phases honor each symbol's REFERENCE.preferred_provider (req 4/5): when
set and configured, only that provider is queried for bars instead of both
Alpaca and LSE unconditionally fetching the same history every run -- the
seed data defaults this to "alpaca" for the whole standard group (all
equity/ETF/crypto), which is a quota-reduction default, not a verified
entitlement/feed check against the live Alpaca account (see req 4's own
text: "Verify available feeds and corporate-action entitlements"), so treat
it as provisional until that live check has actually run. Fundamentals and
corporate actions are unaffected -- LSE's company-profile fundamentals and
corporate-action data differ in kind from Alpaca/SEC EDGAR's, not just in
provider, so both still run there.
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timedelta

from ..config import Settings
from ..engine import EARLIEST_DEFAULT_START, BackfillEngine
from ..market_db_client import build_market_db_client
from ..registry import STANDARD, symbols_for_group

TODAY = datetime.now().strftime("%Y-%m-%d")
FIVE_YEARS_AGO = (datetime.now() - timedelta(days=5 * 365)).strftime("%Y-%m-%d")
TWO_YEARS_AGO = (datetime.now() - timedelta(days=2 * 365)).strftime("%Y-%m-%d")

# Each Provider enforces its own rate limit/concurrency internally, so this
# only bounds local memory/log concurrency, not request rate.
SYMBOL_CONCURRENCY = 20
ALL_PROVIDERS = ["alpaca", "lse"]
EQUITY_ETF_CLASSES = {"equity", "etf"}


async def run_phase(engine: BackfillEngine, title: str, symbols: list[str], dataset: str,
                     resolutions: list[str] | None = None, start: str | None = None,
                     end: str | None = None, providers: list[str] | None = None,
                     preferred_providers: dict[str, str] | None = None) -> list[str]:
    print("\n" + "=" * 80)
    print(title)
    print("=" * 80)

    sem = asyncio.Semaphore(SYMBOL_CONCURRENCY)
    failed: list[str] = []
    completed = 0

    def _providers_for(symbol: str) -> list[str]:
        candidates = providers or ALL_PROVIDERS
        # Only narrowed for bars: a symbol's preference is about which
        # provider supplies its price history, not its fundamentals/corp
        # actions, which come from provider-specific data, not a choice.
        if dataset != "bars" or not preferred_providers:
            return candidates
        preferred = preferred_providers.get(symbol)
        if preferred and preferred in candidates and preferred in engine.providers:
            return [preferred]
        return candidates

    async def _one(symbol: str) -> None:
        nonlocal completed
        async with sem:
            try:
                stats = await engine.run(symbol, _providers_for(symbol), [dataset],
                                          start or EARLIEST_DEFAULT_START, end or TODAY, resolutions)
                if stats and all(s.error for s in stats):
                    failed.append(symbol)
            except Exception as exc:  # noqa: BLE001 - summarized below, other symbols continue
                failed.append(f"{symbol} ({exc})")
            finally:
                completed += 1
                sys.stdout.write(f"\r[{completed:3d}/{len(symbols)}] {symbol:8s} done ")
                sys.stdout.flush()

    await asyncio.gather(*(_one(symbol) for symbol in symbols))
    print()
    ok = len(symbols) - len(failed)
    print(f"{title} complete: {ok}/{len(symbols)} symbols")
    if failed:
        print(f"  issues ({len(failed)}): {', '.join(failed)}")
    return failed


async def run() -> dict:
    client = build_market_db_client()
    if client is None:
        raise RuntimeError("MARKET_DATA_DB_URL must be set")
    try:
        rows = await symbols_for_group(client, STANDARD)
    finally:
        await client.close()

    symbols = [row["symbol"] for row in rows]
    equity_etf_symbols = [row["symbol"] for row in rows if row.get("asset_class") in EQUITY_ETF_CLASSES]
    preferred_providers = {row["symbol"]: row["preferred_provider"] for row in rows if row.get("preferred_provider")}
    if not symbols:
        print("STANDARD group: no active symbols in the registry; nothing to do.")
        return {"group": "standard", "symbols": 0, "failures": []}

    print("=" * 80)
    print(f"BACKFILL GROUP: standard ({len(symbols)} symbols)")
    print("=" * 80)

    settings = Settings.from_env()
    engine = BackfillEngine(settings)
    failures: list[str] = []
    try:
        # sec_edgar gives the real financial statements/EPS actuals LSE's
        # company-profile "fundamentals" can't; only it implements
        # fetch_fundamentals, so it's added here specifically rather than
        # to ALL_PROVIDERS (which also drives bars/corporate_actions, which
        # it doesn't support).
        fundamentals_providers = ALL_PROVIDERS + (["sec_edgar"] if settings.sec_edgar_enabled else [])

        failures += await run_phase(engine, "PHASE 1: Daily OHLCV Bars", symbols, "bars", resolutions=["1day"],
                                     preferred_providers=preferred_providers)
        failures += await run_phase(engine, "PHASE 2: Fundamentals (equity/ETF)",
                                     equity_etf_symbols, "fundamentals", providers=fundamentals_providers)
        failures += await run_phase(engine, "PHASE 3: Corporate Actions (equity/ETF)",
                                     equity_etf_symbols, "corporate_actions")
        failures += await run_phase(engine, f"PHASE 4: Hourly Bars, 5yr ({FIVE_YEARS_AGO} -> {TODAY})",
                                     symbols, "bars", resolutions=["1hour"], start=FIVE_YEARS_AGO, end=TODAY,
                                     preferred_providers=preferred_providers)
        failures += await run_phase(engine, f"PHASE 5: Intraday Bars (15/5/1-min), 2yr ({TWO_YEARS_AGO} -> {TODAY})",
                                     symbols, "bars", resolutions=["15min", "5min", "1min"],
                                     start=TWO_YEARS_AGO, end=TODAY, preferred_providers=preferred_providers)
    finally:
        await engine.close()

    return {"group": "standard", "symbols": len(symbols), "failures": sorted(set(failures))}


def main(argv: list[str] | None = None) -> int:
    result = asyncio.run(run())
    print(f"\nSTANDARD_TOTAL symbols={result['symbols']} failures={len(result['failures'])}")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
