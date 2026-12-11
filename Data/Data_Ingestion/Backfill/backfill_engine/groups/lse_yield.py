"""Backfill group: LSE_YIELD.

LSE only, macro percent-value series -- not OHLCV bars at all. US Treasury
yields.

Symbols are read from market_data_db's REFERENCE dataset
(backfill_group='lse_yield'), via backfill_engine.registry. The
provider-side series code per symbol lives in LSE_CODES below (provider
wire-format, not symbol selection).
"""
from __future__ import annotations

import asyncio
import os
import sys
from datetime import datetime, timezone

from ..market_db_client import build_market_db_client
from ..providers.lse import LSEProvider
from ..registry import LSE_YIELD, symbols_for_group

# symbol -> LSE provider series code
LSE_CODES: dict[str, str] = {
    "US02Y": "US2Y",
    "US10Y": "US10Y",
    "US30Y": "US30Y",
}

START = "2000-01-01"


def macro_records(symbol: str, rows: list[dict]) -> list[dict]:
    return [
        {
            "series_id": symbol,
            "timestamp": f"{row['day']}T00:00:00Z",
            "value": float(row["close"]),
            "unit": "percent",
        }
        for row in rows
        if row.get("day") and row.get("close") is not None
    ]


async def backfill_one(provider, client, symbol, end) -> int:
    provider_code = LSE_CODES[symbol]
    payload = await provider._get_json(
        "/v3/macro/series",
        {"kind": "yield", "code": provider_code, "from": START, "to": end, "format": "csv"},
    )
    records = macro_records(symbol, payload.get("rows") or [])
    for index in range(0, len(records), 500):
        await client.assert_backfill_capacity()
        await client._write("macro", records[index:index + 500], "lse_bond_yields")
    return len(records)


async def run() -> dict:
    client = build_market_db_client()
    if client is None:
        raise RuntimeError("MARKET_DATA_DB_URL must be set")
    try:
        rows = await symbols_for_group(client, LSE_YIELD)
    finally:
        await client.close()

    if not rows:
        print("LSE_YIELD group: no active symbols in the registry; nothing to do.")
        return {"group": "lse_yield", "symbols": 0, "failures": []}

    print("=" * 80)
    print(f"BACKFILL GROUP: lse_yield ({len(rows)} symbols)")
    print("=" * 80)

    provider = LSEProvider(os.environ["LSE_API_KEY"], rate_limit_per_minute=30)
    client = build_market_db_client()
    end = datetime.now(timezone.utc).strftime("%Y-%m-%d")
    failures: list[str] = []
    try:
        for row in rows:
            symbol = row["symbol"]
            try:
                count = await backfill_one(provider, client, symbol, end)
                print(f"LSE_YIELD {symbol}: {count} observations", flush=True)
                if count == 0:
                    failures.append(symbol)
            except Exception as exc:
                failures.append(symbol)
                print(f"LSE_YIELD_FAILED {symbol}: {exc}", flush=True)
    finally:
        await client.close()
        await provider.close()

    return {"group": "lse_yield", "symbols": len(rows), "failures": failures}


def main(argv: list[str] | None = None) -> int:
    result = asyncio.run(run())
    print(f"\nLSE_YIELD_TOTAL symbols={result['symbols']} failures={len(result['failures'])}")
    return 1 if result["failures"] else 0


if __name__ == "__main__":
    sys.exit(main())
