"""Master backfill entry point: runs every backfill group against the
symbol registry (market_data_db's REFERENCE dataset), or just one.

Three groups exist because they need different providers and produce
different data shapes:
  - standard:  Alpaca + LSE, OHLCV bars + fundamentals + corporate actions
               (equities, ETFs, crypto)
  - lse_spot:  LSE only, OHLCV bars (spot FX, spot commodities, VIX)
  - lse_yield: LSE only, macro percent series (Treasury yields)

No symbol lists are hardcoded here or in the group modules themselves:
each group queries the registry for its own assigned symbols at run time,
so adding/removing a symbol is a database write (see groups.seed_registry),
not a code change. A single symbol can still be backfilled directly with
the existing `market-backfill --symbol X` CLI, unchanged by any of this.

    market-backfill-full                  # every group
    market-backfill-full --group standard # one group only
"""
from __future__ import annotations

import argparse
import asyncio
import sys
from datetime import datetime

from . import lse_spot, lse_yield, standard

GROUP_MODULES = {"standard": standard, "lse_spot": lse_spot, "lse_yield": lse_yield}


async def run(group: str | None) -> int:
    print("=" * 80)
    print("AlgoT Market Data Backfill")
    print("=" * 80)
    print(f"Start time: {datetime.now().isoformat()}")

    targets = [group] if group else list(GROUP_MODULES)
    results = []
    for name in targets:
        results.append(await GROUP_MODULES[name].run())

    print("\n" + "=" * 80)
    print("BACKFILL SUMMARY")
    print("=" * 80)
    print(f"End time: {datetime.now().isoformat()}")
    total_failures = 0
    for result in results:
        failures = result["failures"]
        total_failures += len(failures)
        print(f"  {result['group']:10s}: {result['symbols']} symbols, {len(failures)} failures"
              + (f" ({', '.join(failures)})" if failures else ""))
    return 1 if total_failures else 0


def main(argv: list[str] | None = None) -> int:
    parser = argparse.ArgumentParser(prog="market-backfill-full", description=__doc__)
    parser.add_argument("--group", choices=sorted(GROUP_MODULES), default=None,
                         help="run only this group (default: run all groups)")
    args = parser.parse_args(argv)
    return asyncio.run(run(args.group))


if __name__ == "__main__":
    sys.exit(main())
