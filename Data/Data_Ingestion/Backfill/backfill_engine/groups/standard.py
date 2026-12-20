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

import argparse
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
# Tick data (trades/quotes) is orders of magnitude heavier per symbol-day
# than bars -- a multi-year pull for the whole universe would be a huge,
# long-running, rate-limit-heavy job. 30 days keeps a first run small enough
# to reason about; widen via --phase-specific reruns once real volume/
# duration is observed, not by raising this default.
THIRTY_DAYS_AGO = (datetime.now() - timedelta(days=30)).strftime("%Y-%m-%d")

# Each Provider enforces its own rate limit/concurrency internally, but
# market_data_db writes/reads are not rate-limited at all -- at 20, enough
# symbol tasks finished their (now fast, unthrottled) Alpaca fetch in the
# same window to send ~20 concurrent requests to the DB's single 1-CPU pod,
# which couldn't even answer its own health check in time and crash-looped
# (observed live). Lower until that's no longer the bottleneck.
SYMBOL_CONCURRENCY = 5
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


PHASE_NAMES = {
    1: "daily-bars",
    2: "fundamentals",
    3: "corporate-actions",
    4: "hourly-bars",
    5: "intraday-bars",
    6: "trades",
    7: "quotes",
}
# Not run by "all phases" (phases=None) -- unlike 1-5, these are tick-level
# pulls (one row per trade/quote, not per bar) against a brand-new, unproven
# provider path (AlpacaProvider.fetch_trades/fetch_quotes). Must be
# requested explicitly, e.g. --phase 6,7 or --phase trades,quotes.
OPT_IN_PHASES = {6, 7}


async def run(phases: set[int] | None = None, start: str | None = None, end: str | None = None) -> dict:
    """`phases`: which phase numbers to run (see PHASE_NAMES), or None for
    all five. Lets an already-completed phase (e.g. daily bars, fundamentals)
    be skipped on a rerun instead of re-fetching data that's already in the
    database -- a prior run dying partway through (checkpoint tracking is
    per-pod, not resumable across a restart) otherwise means redoing every
    earlier phase just to reach the one that actually needs finishing.

    `start`/`end`: override phase 1's (Daily OHLCV Bars) date range, which
    otherwise always re-fetches full history. A small recent window lets
    this run as a cheap, frequent daily-bar catch-up (see
    kubernetes/ingestion/daily-bars-cronjob.yaml) alongside live ingestion,
    which can only produce 1Day bars from a websocket daily_bar event that
    this account's symbol-count limit currently blocks entirely.

    Also override phases 6/7's (Trades/Quotes) 30-day default window when
    given -- found live 2026-12-18: these flags silently did nothing for
    phases 6/7 (always ran the hardcoded 30-day window regardless), so a
    `--phase 7 --start ... --end ...` recovery run looked scoped but
    wasn't. That's dangerous specifically for these two: `write()` never
    deduplicates on insert (every observation is retained by design, see
    CLAUDE.md), so re-running the default 30-day window over a range that
    already has data just appends a second copy of it -- this is exactly
    what bloated `observations_quotes` from ~68M to ~251M rows and nearly
    exhausted the shared PVC that day. When start/end aren't given, phases
    6/7 still fall back to the 30-day default, but now print a warning
    naming that risk so it's never silent again.
    """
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
        run_all = phases is None
        requested = set() if run_all else phases

        if run_all or 1 in phases:
            failures += await run_phase(engine, "PHASE 1: Daily OHLCV Bars", symbols, "bars", resolutions=["1day"],
                                         start=start, end=end, preferred_providers=preferred_providers)
        if run_all or 2 in phases:
            failures += await run_phase(engine, "PHASE 2: Fundamentals (equity/ETF)",
                                         equity_etf_symbols, "fundamentals", providers=fundamentals_providers)
        if run_all or 3 in phases:
            failures += await run_phase(engine, "PHASE 3: Corporate Actions (equity/ETF)",
                                         equity_etf_symbols, "corporate_actions")
        if run_all or 4 in phases:
            failures += await run_phase(engine, f"PHASE 4: Hourly Bars, 5yr ({FIVE_YEARS_AGO} -> {TODAY})",
                                         symbols, "bars", resolutions=["1hour"], start=FIVE_YEARS_AGO, end=TODAY,
                                         preferred_providers=preferred_providers)
        if run_all or 5 in phases:
            failures += await run_phase(
                engine, f"PHASE 5: Intraday Bars (15/5/1-min), 2yr ({TWO_YEARS_AGO} -> {TODAY})",
                symbols, "bars", resolutions=["15min", "5min", "1min"],
                start=TWO_YEARS_AGO, end=TODAY, preferred_providers=preferred_providers)
        if 6 in requested:
            trades_start, trades_end = start or THIRTY_DAYS_AGO, end or TODAY
            if start is None and end is None:
                print("WARNING: phase 6 (trades) has no explicit --start/--end, so it "
                      f"defaults to the last 30 days ({trades_start} -> {trades_end}). "
                      "write() never deduplicates on insert, so if any of that range "
                      "already has trades data, this will duplicate it. Pass "
                      "--start/--end scoped to just the gap being recovered instead.")
            failures += await run_phase(
                engine, f"PHASE 6: Trades (equity/ETF) ({trades_start} -> {trades_end})",
                equity_etf_symbols, "trades", start=trades_start, end=trades_end)
        if 7 in requested:
            quotes_start, quotes_end = start or THIRTY_DAYS_AGO, end or TODAY
            if start is None and end is None:
                print("WARNING: phase 7 (quotes) has no explicit --start/--end, so it "
                      f"defaults to the last 30 days ({quotes_start} -> {quotes_end}). "
                      "write() never deduplicates on insert, so if any of that range "
                      "already has quotes data, this will duplicate it. Pass "
                      "--start/--end scoped to just the gap being recovered instead.")
            failures += await run_phase(
                engine, f"PHASE 7: Quotes (equity/ETF) ({quotes_start} -> {quotes_end})",
                equity_etf_symbols, "quotes", start=quotes_start, end=quotes_end)
    finally:
        await engine.close()

    return {"group": "standard", "symbols": len(symbols), "failures": sorted(set(failures))}


def _parse_phases(arg: str | None) -> set[int] | None:
    if not arg:
        return None
    by_name = {name: num for num, name in PHASE_NAMES.items()}
    phases = set()
    for token in arg.split(","):
        token = token.strip()
        if not token:
            continue
        if token.isdigit():
            num = int(token)
        elif token in by_name:
            num = by_name[token]
        else:
            raise SystemExit(f"unknown phase {token!r}, expected one of "
                             f"{sorted(PHASE_NAMES)} or {sorted(by_name)}")
        if num not in PHASE_NAMES:
            raise SystemExit(f"unknown phase {num!r}, expected one of {sorted(PHASE_NAMES)}")
        phases.add(num)
    return phases


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="market-backfill-standard", description=__doc__)
    parser.add_argument(
        "--phase", default=None,
        help="Comma list of phase numbers or names to run (default: phases 1-5; "
             "6=trades and 7=quotes are tick-level and must be requested explicitly). "
             f"Names: {', '.join(f'{n}={name}' for n, name in PHASE_NAMES.items())}. "
             "E.g. --phase 4,5 or --phase hourly-bars,intraday-bars to resume after an "
             "earlier phase already completed, instead of redoing it.")
    parser.add_argument("--start", default=None,
                         help="Override phase 1's (Daily Bars) and phases 6/7's (Trades/Quotes) "
                              "start date YYYY-MM-DD")
    parser.add_argument("--end", default=None,
                         help="Override phase 1's (Daily Bars) and phases 6/7's (Trades/Quotes) "
                              "end date YYYY-MM-DD")
    args = parser.parse_args(argv)
    phases = _parse_phases(args.phase)

    result = asyncio.run(run(phases, start=args.start, end=args.end))
    print(f"\nSTANDARD_TOTAL symbols={result['symbols']} failures={len(result['failures'])}")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
