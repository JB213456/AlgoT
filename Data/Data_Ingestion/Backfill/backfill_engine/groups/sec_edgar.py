"""Backfill group: SEC_EDGAR.

SEC EDGAR only, financial-statement fundamentals (balance sheet, income
statement, cash flow, EPS actuals) for equities/ETFs -- see
providers/sec_edgar.py's docstring for what EDGAR can and can't supply.

This is split out from the `standard` group (req 1: "separate Alpaca, LSE
and SEC EDGAR backfills into independently executable workloads") so SEC
EDGAR's fundamentals can be (re)run as its own Job -- no Alpaca/LSE
credentials needed, no risk of a stalled EDGAR run blocking the bars
backfill, and it can be scheduled on its own cadence (filings trickle in
year-round, unlike a daily bars catch-up).

Symbols are the STANDARD group's equity/ETF symbols (SEC_EDGAR has no
fundamentals for crypto, which STANDARD also covers) -- read from the same
REFERENCE rows `standard` uses, via backfill_engine.registry.
"""
from __future__ import annotations

import asyncio
import sys

from ..config import Settings
from ..engine import BackfillEngine
from ..market_db_client import build_market_db_client
from ..registry import STANDARD, symbols_for_group
from .standard import EQUITY_ETF_CLASSES, SYMBOL_CONCURRENCY


async def run() -> dict:
    client = build_market_db_client()
    if client is None:
        raise RuntimeError("MARKET_DATA_DB_URL must be set")
    try:
        rows = await symbols_for_group(client, STANDARD)
    finally:
        await client.close()

    symbols = [row["symbol"] for row in rows if row.get("asset_class") in EQUITY_ETF_CLASSES]
    if not symbols:
        print("SEC_EDGAR group: no active equity/ETF symbols in the registry; nothing to do.")
        return {"group": "sec_edgar", "symbols": 0, "failures": []}

    settings = Settings.from_env()
    if not settings.sec_edgar_enabled:
        raise RuntimeError("SEC_EDGAR_ENABLED must be set to run this group")

    print("=" * 80)
    print(f"BACKFILL GROUP: sec_edgar ({len(symbols)} symbols)")
    print("=" * 80)

    engine = BackfillEngine(settings)
    sem = asyncio.Semaphore(SYMBOL_CONCURRENCY)
    failed: list[str] = []
    completed = 0

    async def _one(symbol: str) -> None:
        nonlocal completed
        async with sem:
            try:
                stats = await engine.run(symbol, ["sec_edgar"], ["fundamentals"], "2000-01-01", "2099-01-01")
                if stats and all(s.error for s in stats):
                    failed.append(symbol)
            except Exception as exc:  # noqa: BLE001 - summarized below, other symbols continue
                failed.append(f"{symbol} ({exc})")
            finally:
                completed += 1
                sys.stdout.write(f"\r[{completed:3d}/{len(symbols)}] {symbol:8s} done ")
                sys.stdout.flush()

    try:
        await asyncio.gather(*(_one(symbol) for symbol in symbols))
    finally:
        await engine.close()
    print()

    ok = len(symbols) - len(failed)
    print(f"SEC_EDGAR group complete: {ok}/{len(symbols)} symbols")
    if failed:
        print(f"  issues ({len(failed)}): {', '.join(sorted(set(failed)))}")
    return {"group": "sec_edgar", "symbols": len(symbols), "failures": sorted(set(failed))}


def main(argv: list[str] | None = None) -> int:
    result = asyncio.run(run())
    print(f"\nSEC_EDGAR_TOTAL symbols={result['symbols']} failures={len(result['failures'])}")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
