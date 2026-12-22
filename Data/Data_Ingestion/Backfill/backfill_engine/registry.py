"""Symbol registry lookups against the shared market_data_db REFERENCE dataset.

REFERENCE is the authoritative list of which symbols exist and which
backfill group each belongs to (its `backfill_group` column). Group
backfill scripts call `symbols_for_group` instead of hardcoding a symbol
list, so adding or removing a symbol is a database write (see
deployment/scripts/backfill_groups/seed_registry.py), not a code change.
"""
from __future__ import annotations

from .market_db_client import MarketDBClient

STANDARD = "standard"
LSE_SPOT = "lse_spot"
LSE_YIELD = "lse_yield"
ALL_GROUPS = (STANDARD, LSE_SPOT, LSE_YIELD)


async def symbols_for_group(client: MarketDBClient, group: str) -> list[dict]:
    """Active symbols tagged with the given backfill_group, each as the full
    REFERENCE row (symbol, asset_class, exchange, name, currency, ...).
    """
    if group not in ALL_GROUPS:
        raise ValueError(f"unknown backfill group: {group!r}")
    rows = await client.read("reference", dedup="canonical")
    return [row for row in rows if row.get("backfill_group") == group and row.get("active", True)]


async def symbol_names_for_group(client: MarketDBClient, group: str) -> list[str]:
    return [row["symbol"] for row in await symbols_for_group(client, group)]
