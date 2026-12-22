"""Create the separate single-file market database without touching the old lake.

From Data/Database: python -m scripts.init_unified_db --path /some/new/path/market_data.duckdb
"""
from __future__ import annotations

import argparse
from pathlib import Path

from market_data_db.schema import Dataset
from market_data_db.unified import UnifiedDBConfig, UnifiedMarketDataDB


def main() -> None:
    parser = argparse.ArgumentParser(description=__doc__)
    parser.add_argument("--path", required=True, type=Path, help="new DuckDB file path")
    args = parser.parse_args()
    if args.path.exists():
        parser.error(f"refusing to initialise an existing file: {args.path}")
    with UnifiedMarketDataDB(UnifiedDBConfig(path=args.path)) as db:
        tables = db._con.execute("SHOW TABLES").fetchall()
        print(f"created {db.config.path} with {len(Dataset)} dataset tables and metadata tables")
        print(", ".join(name for (name,) in tables))


if __name__ == "__main__":
    main()
