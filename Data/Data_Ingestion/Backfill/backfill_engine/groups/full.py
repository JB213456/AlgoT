"""Master backfill entry point: runs every backfill group against the
symbol registry (market_data_db's REFERENCE dataset), or just one.

Four groups exist because they need different providers and produce
different data shapes:
  - standard:  Alpaca + LSE, OHLCV bars + fundamentals + corporate actions
               (equities, ETFs, crypto)
  - lse_spot:  LSE only, OHLCV bars (spot FX, spot commodities, VIX)
  - lse_yield: LSE only, macro percent series (Treasury yields)
  - sec_edgar: SEC EDGAR only, financial-statement fundamentals (equities,
               ETFs) -- independent of standard's own fundamentals phase,
               see groups/sec_edgar.py; skipped here unless SEC_EDGAR_ENABLED.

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

from ..config import Settings
from . import lse_spot, lse_yield, sec_edgar, standard

GROUP_MODULES = {"standard": standard, "lse_spot": lse_spot, "lse_yield": lse_yield, "sec_edgar": sec_edgar}


async def run(group: str | None) -> int:
    print("=" * 80)
    print("AlgoT Market Data Backfill")
    print("=" * 80)
    print(f"Start time: {datetime.now().isoformat()}")

    targets = [group] if group else list(GROUP_MODULES)
    if group is None and not Settings.from_env().sec_edgar_enabled:
        # Opt-in provider (see config.py): a full run must not fail just
        # because this one group's credential-free-but-opt-in flag is unset.
        targets = [name for name in targets if name != "sec_edgar"]
        print("SEC_EDGAR_ENABLED is not set -- skipping sec_edgar group")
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
