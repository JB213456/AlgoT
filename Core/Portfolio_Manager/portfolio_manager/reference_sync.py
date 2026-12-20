"""One-way sync: market-data-db's REFERENCE dataset -> this service's own
/v1/assets/metadata, so position sizing has sector/asset_class
classification for every symbol a seeded registry row covers. Without
this, optimise() rejects every symbol with "missing or ineligible dated
classification" -- observed live, 2026-12-15: no reference pipeline had
ever existed, so no real rebalance had ever reached position sizing.

Idempotent: a row's effective_at is the reference row's own (fixed,
past) timestamp, so re-syncing an unchanged row is a no-op re-POST, not a
revision (see store.put_metadata). Run periodically, e.g. via
kubernetes/portfolio/reference-sync-cronjob.yaml.
"""
from __future__ import annotations

import os
from datetime import datetime, timezone

import httpx


def fetch_reference_rows(
    market_data_url: str,
    market_data_api_key: str,
    as_of: datetime,
    client: httpx.Client,
) -> list[dict]:
    response = client.post(
        market_data_url.rstrip("/") + "/v1/datasets/reference/point-in-time",
        json={"as_of": as_of.isoformat(), "dedup": "canonical"},
        headers={"X-API-Key": market_data_api_key},
    )
    response.raise_for_status()
    return response.json()["rows"]


def sync_metadata(
    market_data_url: str,
    market_data_api_key: str,
    portfolio_url: str,
    portfolio_api_key: str,
    as_of: datetime | None = None,
    client: httpx.Client | None = None,
) -> dict[str, int]:
    as_of = as_of or datetime.now(timezone.utc)
    client = client or httpx.Client(timeout=30)
    rows = fetch_reference_rows(market_data_url, market_data_api_key, as_of, client)
    posted = skipped = 0
    for row in rows:
        sector = row.get("sector")
        asset_class = row.get("asset_class")
        # Not every reference row is a single-sector tradeable instrument
        # (FX/commodity/yield symbols have no GICS sector) -- Portfolio
        # Manager requires both fields, so there's nothing useful to post.
        if not sector or not asset_class:
            skipped += 1
            continue
        payload = {
            "contract_version": "1",
            "symbol": row["symbol"],
            "effective_at": row["timestamp"],
            "asset_class": asset_class,
            "sector": sector,
            "factors": {},
            "source": "reference_sync",
        }
        response = client.post(
            portfolio_url.rstrip("/") + "/v1/assets/metadata",
            json=payload,
            headers={"X-API-Key": portfolio_api_key},
        )
        response.raise_for_status()
        posted += 1
    return {"posted": posted, "skipped": skipped}


def main() -> int:
    result = sync_metadata(
        os.environ["MARKET_DATA_DB_URL"],
        os.environ["MARKET_DATA_DB_API_KEY"],
        os.environ["PORTFOLIO_MANAGER_URL"],
        os.environ["PORTFOLIO_API_KEY"],
    )
    print(f"reference_sync: posted={result['posted']} skipped={result['skipped']}")
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
