# Reconciler

The one role that nothing else in this repo plays: the "broker reconciler"
that both Portfolio Manager (`POST /v1/account/reconcile`) and Risk
Management (`PUT /v1/state`, `POST /v1/heartbeat`) require to have any
real account/market truth, and that Risk Management specifically requires
(as the `reconciler` role) in order to ever leave `STATE_UNAVAILABLE`.

Stateless, long-running Deployment (no PVC). Every `RECONCILER_POLL_SECONDS`
(default 60s) it:

1. Pulls real account/positions/open-orders from Alpaca.
2. Re-attaches the strategy tags Portfolio Manager already has on file for
   each symbol (Alpaca has no concept of strategy attribution), then
   `POST /v1/account/reconcile`s that as the broker's truth.
3. Reads back the account version Portfolio Manager just assigned (must
   match exactly, byte-for-byte as an integer, what gets sent to Risk
   Management -- see `service.py`'s `build_risk_snapshot`).
4. Builds a Risk Management `Snapshot`: per-instrument beta/volume come
   from Feature Engineering's `beta_126`/`adv_20` (the same source
   Portfolio Manager's own `Sources.market()` already uses for its hedge
   math -- not a second, divergent beta calculation), daily returns and
   price from market-data-db bars, asset class from its `reference`
   dataset.
5. `PUT /v1/state` + `POST /v1/heartbeat` (as both `broker-reconciler` and
   `market-data-db`, since the paper-trading policy's `required_services`
   lists both) to Risk Management.

## Known simplifications (read before trusting this for anything but paper)

- **No sector data exists anywhere in this system.** `sector` is reported
  as the symbol itself, so Risk Management's `max_sector_fraction` check
  degrades to redundant with `max_symbol_fraction` instead of silently
  collapsing every position into one fake bucket (which would make that
  limit far more restrictive than intended). Real sector classification
  would need a new data provider integration.
- **Single-factor beta model.** `factors` is always `{"market": beta}`.
  Upgrade this once a real multi-factor model exists in this codebase.
- **Unadjusted returns.** The daily return series handed to Risk
  Management does not correct for splits/dividends (Portfolio Manager's
  own `source.py` does this correctly for its hedge math; duplicating that
  here was out of scope). A split inside the lookback window produces one
  large fake daily return, which only makes Risk Management's checks more
  conservative, never less.
- **`realized_pnl_total` is always reported as `0.0`.** Alpaca's
  `/v2/account` does not expose cumulative realized P&L; getting an exact
  figure needs the account activities API.
- **In-memory state only.** `equity_history`, `weekly_start_equity`, and
  `strategy_peak_equity` live in the process and reset on pod restart.
  Acceptable at this stage; would need a small persistent store (a PVC, or
  folding into Portfolio Manager's own SQLite) to survive restarts.
