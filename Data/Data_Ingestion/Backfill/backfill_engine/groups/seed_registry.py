"""Seed (or re-seed) the symbol registry: writes one REFERENCE row per
symbol in seed_universe.py, tagged with its backfill_group. Run this once
against a fresh database, and again whenever the seed universe changes.

Requires MARKET_DATA_DB_URL / MARKET_DATA_DB_API_KEY (same as every other
backfill script in this image).
"""
from __future__ import annotations

import asyncio
import sys
from datetime import datetime, timezone

from ..market_db_client import build_market_db_client
from ..registry import LSE_SPOT, LSE_YIELD, STANDARD
from .seed_universe import (
    LSE_SPOT_SEED,
    LSE_YIELD_SEED,
    STANDARD_ASSET_CLASS,
    STANDARD_SECTOR,
)

AS_OF = datetime.now(timezone.utc).strftime("%Y-%m-%dT00:00:00Z")


def _row(
    symbol: str,
    asset_class: str,
    backfill_group: str,
    preferred_provider: str | None = None,
    sector: str | None = None,
) -> dict:
    return {
        "symbol": symbol, "asset_class": asset_class, "sector": sector,
        "exchange": None, "name": None,
        "currency": None, "active": True, "backfill_group": backfill_group,
        "preferred_provider": preferred_provider, "coverage_start": None, "timestamp": AS_OF,
    }


async def run() -> int:
    client = build_market_db_client()
    if client is None:
        raise RuntimeError("MARKET_DATA_DB_URL must be set")

    # STANDARD is exactly the equity/ETF/crypto classes req 4 asks to prefer
    # Alpaca for (LSE_SPOT/LSE_YIELD are LSE-only series with no Alpaca
    # equivalent, so they're left with no preference). This is a default,
    # not a verified entitlement check -- see groups/standard.py's docstring.
    records = (
        [_row(symbol, asset_class, STANDARD, preferred_provider="alpaca",
              sector=STANDARD_SECTOR.get(symbol))
         for symbol, asset_class in STANDARD_ASSET_CLASS.items()]
        + [_row(symbol, asset_class, LSE_SPOT) for symbol, (_, _, asset_class) in LSE_SPOT_SEED.items()]
        + [_row(symbol, "yield", LSE_YIELD) for symbol in LSE_YIELD_SEED]
    )
    try:
        written = await client._write("reference", records, "algot", source="reference")
        print(f"SEEDED {written} registry rows ({len(records)} symbols)")
    finally:
        await client.close()
    return written


def main(argv: list[str] | None = None) -> int:
    asyncio.run(run())
    return 0


if __name__ == "__main__":
    sys.exit(main())
