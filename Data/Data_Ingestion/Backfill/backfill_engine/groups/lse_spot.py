"""Backfill group: LSE_SPOT.

LSE only, OHLCV bars. Spot FX, spot commodities, and the VIX index --
these don't trade on Alpaca and aren't addressable through LSE's ordinary
equity/crypto market buckets, so they need their own provider call per
symbol (market + provider-side code) instead of the generic symbol_mapping
routing the standard group uses.

Symbols (and their LSE market/code) are read from market_data_db's
REFERENCE dataset (backfill_group='lse_spot'), via backfill_engine.registry.
The LSE market bucket and provider-side code for each symbol still live in
LSE_CODES below -- that's provider wire-format, not symbol selection, and
doesn't change when the symbol universe changes.
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone

from .. import db
from ..engine import _chunk_range
from ..market_db_client import build_market_db_client
from ..models import Bar
from ..providers.base import DatasetUnavailable
from ..providers.lse import LSEProvider
from ..registry import LSE_SPOT, symbols_for_group
from ..validation import filter_valid_bars

# symbol -> (lse_code, lse_market)
LSE_CODES: dict[str, tuple[str, str]] = {
    "EUR/USD": ("EUR_USD", "forex"),
    "USD/JPY": ("USD_JPY", "forex"),
    "XAU/USD": ("XAU/USD", "commodities"),
    "VIX": ("VIX", "indices"),
}

START = "2016-11-30"


async def backfill_one(provider, client, coverage, symbol, asset_class, end) -> int:
    lse_code, market = LSE_CODES[symbol]
    total = 0
    first = last = None
    for start, stop in _chunk_range(START, end, 90):
        try:
            pages = provider.fetch_bars(lse_code, "1d", start, stop, feed=market)
            async for page in pages:
                valid = filter_valid_bars([Bar(**{**bar.__dict__, "symbol": symbol}) for bar in page])
                if not valid:
                    continue
                await client.assert_backfill_capacity()
                records = [
                    {
                        "symbol": symbol, "asset_class": asset_class, "timeframe": "1d",
                        "timestamp": bar.timestamp, "open": bar.open, "high": bar.high,
                        "low": bar.low, "close": bar.close, "volume": bar.volume,
                        "trade_count": bar.trade_count, "vwap": bar.vwap,
                    }
                    for bar in valid
                ]
                await client._write("bars", records, f"lse_{market}")
                timestamps = [bar.timestamp for bar in valid]
                first = min(timestamps + [first]) if first else min(timestamps)
                last = max(timestamps + [last]) if last else max(timestamps)
                total += len(valid)
        except DatasetUnavailable:
            # No candles stored for this chunk's date range (e.g. a series
            # that LSE only started carrying partway through our default
            # START -- confirmed for VIX, whose data begins ~2023-02-14, not
            # the 2016-11-30 every other spot symbol here has). Skip this
            # chunk and keep going instead of abandoning the whole symbol.
            continue
    if total:
        db.update_coverage(
            coverage, "lse", "lse", "bars", symbol, "1d", first, last, total,
            datetime.now(timezone.utc).strftime("%Y-%m-%dT%H:%M:%SZ"),
        )
    return total


async def run() -> dict:
    client = build_market_db_client()
    if client is None:
        raise RuntimeError("MARKET_DATA_DB_URL must be set")
    try:
        rows = await symbols_for_group(client, LSE_SPOT)
    finally:
        await client.close()

    if not rows:
        print("LSE_SPOT group: no active symbols in the registry; nothing to do.")
        return {"group": "lse_spot", "symbols": 0, "failures": []}

    print("=" * 80)
    print(f"BACKFILL GROUP: lse_spot ({len(rows)} symbols)")
    print("=" * 80)

    provider = LSEProvider(os.environ["LSE_API_KEY"], rate_limit_per_minute=30)
    client = build_market_db_client()
    coverage = db.connect(os.environ["BACKFILL_DB_PATH"])
    end = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    failures: list[str] = []
    try:
        for row in rows:
            symbol = row["symbol"]
            try:
                count = await backfill_one(provider, client, coverage, symbol, row.get("asset_class", ""), end)
                print(f"LSE_SPOT {symbol}: {count} bars", flush=True)
                if count == 0:
                    failures.append(symbol)
            except Exception as exc:
                failures.append(symbol)
                print(f"LSE_SPOT_FAILED {symbol}: {exc}", flush=True)
    finally:
        coverage.close()
        await client.close()
        await provider.close()

    return {"group": "lse_spot", "symbols": len(rows), "failures": failures}


def main(argv: list[str] | None = None) -> int:
    result = asyncio.run(run())
    print(f"\nLSE_SPOT_TOTAL symbols={result['symbols']} failures={len(result['failures'])}")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
