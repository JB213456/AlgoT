# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository shape

> **The OCI deployment was torn down on 2026-12-22 at the user's request.**
> All AlgoT namespaces, the OKE cluster and nodes, every block volume
> (including the 80GB market-data DB, deleted with **no backup**), the
> container registry, both buckets, the network, security groups and IAM
> policies are deleted. `terraform destroy` left an empty state. The vault
> `algot-vault` and its 19 secrets are pending deletion; the secrets go on
> 2026-12-23 and the vault on 2027-01-21. Everything below that describes a
> running cluster, live Deployments, paper trading or DB contents is
> **historical**. A rebuild starts from `infrastructure/terraform` and empty
> data; the `prevent_destroy` guards are still in the code. The strategy
> repo is on GitHub (private) at `JB213456/Strategies`, including the
> 2026-12-21/22 intraday/HFT search (`research/`). None of ~550 tested
> variants passed the bar.

This is a monorepo for a trading platform ("AlgoT") deployed to a small OCI
(Oracle Cloud) free-tier Kubernetes cluster. Only a few parts have real
source today:

- `Data/Database` — the market data store (`market_data_db` package +
  `server/` FastAPI app). Everything reads/writes through its HTTP API.
- `Data/Data_Ingestion` — `Live/live_ingestion` (continuous Alpaca live
  ingestion), `Backfill/backfill_engine` (historical backfill CLI/groups,
  Alpaca + "London Strategic Edge"/LSE providers), `ingestion_runtime`
  (glue/runtime for the above). Packaged together into one `ingestion`
  Docker image (`Data/Data_Ingestion/Dockerfile`). The `standard` group's
  phases 1-5 (bars/fundamentals/corporate actions) run by default; phases
  6 (`trades`) and 7 (`quotes`) backfill tick-level data via Alpaca's IEX
  feed and must be requested explicitly (`--phase 6,7`) — tick volume is
  orders of magnitude heavier than bars, so they default to a 30-day
  window, not full history, and LSE returns `DatasetUnavailable` for both
  (tick data is a paid LSE feed).
- `Core/Feature_Engineering`, `Core/Portfolio_Manager`, `Core/Reconciler`,
  `Core/Risk_Management`, `Core/Signal_Aggregator`, and `Core/Execution_Engine`
  — all deployed to `algot-core` and running (confirmed live via `kubectl get
  deploy,pods -n algot-core` on 2026-12-12); a full scheduled rebalance cycle
  (Reconciler → Portfolio Manager → Signal Aggregator → Risk Gateway →
  Execution Engine) has been verified end-to-end in paper mode (**known
  wrong as of 2026-12-20**: the Execution Engine has never placed an order.
  It was suspended 2026-12-11 to 12-21, and until 2026-12-21 **nothing
  called its `POST /v1/orders`**, so approved Risk proposals were never
  submitted. Fixed and deployed 2026-12-21: Portfolio Manager's outbox
  (`portfolio_manager/execution.py`, every `PORTFOLIO_OUTBOX_INTERVAL_SECONDS`
  = 5s; Risk approvals expire after the policy's `max_approval_seconds`, 60)
  now POSTs each approved order (`EXECUTION_URL`, `EXECUTION_API_KEY` from
  `algot-portfolio-keys` `execution-api-key`; egress allowed in
  `kubernetes/portfolio/networkpolicy.yaml`), records it in the
  `execution_submissions` table and gives up after 20 failed attempts. A
  second bug would have rejected every order anyway: Execution capped
  `client_order_id` at 48 characters and PM's ids are 64-character sha256
  hashes (now 64). **First order, 2026-12-21 18:16 UTC**: with Risk's kill
  switch lifted and PM capped by env (1 symbol, 0.3%), one rebalance gave
  `PG buy 1` (HighLow52W). Risk approved it, Execution sent a limit order,
  and it filled at $173.13 0.9s later. Risk took the position without an
  alert. The paper account still holds that 1 PG share. Approved proposals
  are now also sent to Execution at once from `deliver()`, because every
  account reconcile (~1/min) marks still-approved proposals `superseded`,
  and the outbox ignores those. **Paper trading started 2026-12-21 ~18:55
  UTC**: the user approved lifting the kill switch (first tripped 10:23 UTC
  by the paper account switch; restarting Risk with a changed policy trips
  it again, reason `policy changed`). While it is on, Risk rejects every
  proposal as `TRADING_SUSPENDED`. To change it:
  `POST /v1/controls` with the `operator` role, using `RISK_OPERATOR_KEY` in
  the Risk pod (the image has no httpx; use urllib). Execution reports fills
  only to Risk, so nothing calls PM's `POST /v1/executions`. PM's `fills`
  table stays empty and positions show strategy `unassigned`. Proposals are
  all-or-nothing. `MAX_SPREAD` (2%) used to be checked against the
  IEX-only `quotes` table, where IEX's often one-sided book gave 4-11%
  "spreads" on large caps (ABBV 474bp, LYV 1139bp; NBBO ~1-6bp), so nearly
  every basket was rejected (the 14:00 proposal). Since 2026-12-21 the
  Reconciler takes spreads from Alpaca's free 15-minute-delayed SIP NBBO
  (`Alpaca.nbbo_spreads`, one `/v2/stocks/quotes/latest?feed=delayed_sip`
  call per cycle), falling back to the table per symbol. **Risk's live
  policy is the `algot-risk-policy` ConfigMap**, not
  `Core/Risk_Management/policy.paper-trading.example.json` (different
  symbols, strategies and `max_order_value`); edit the ConfigMap's JSON and
  restart Risk. See `reports/HFT latency and speedup options.md`.)
  **Latency settings (2026-12-21)**: aggregator worker loop 10s, rebalance
  cooldown 30s (was 300s), outcome observation every 60s
  (`AGGREGATOR_OBSERVATION_INTERVAL_SECONDS`); a signal expiry also triggers a
  rebalance. `horizon_days` may be fractional (a share of a calendar day,
  e.g. 0.05 = 72 min = a same-day exit) in `strategy_common` and the
  aggregator's contracts; the aggregator grades those from 1Min bars, the
  daily backtest refuses them, and `IntradayBacktest` exits them at the
  first minute bar after the horizon. Intraday-mode strategies poll every
  10s. Execution
  Engine is actively polling Alpaca's **paper** trading API
  (`paper-api.alpaca.markets`) and Risk Management every few seconds — this
  is a real, running, broker-connected paper-trading execution layer, not a
  placeholder. Signal Aggregator's periodic `market observation {'outcomes':
  N, 'contexts': N, 'deferred': N}` log line is **not** a signal-intake
  count and reads `0`/`0`/`0` under entirely normal operation right after
  signals arrive -- `outcomes` only increments once a signal's
  `horizon_days` has actually elapsed (`observe_signal` in
  `signal_aggregator/worker.py`) and `contexts` is a separate per-symbol
  liquidity refresh (it read 0 for every symbol until a 2026-12-21 fix,
  see the aggregator note below; it should now be well above 0); to check whether signals are actually arriving, check
  a live strategy's own log for `POST .../v1/signals/legacy "HTTP/1.1 200
  OK"` / `emitted N signal(s)` instead (see the `Strategies/` bullet below
  for what was blocking that, resolved 2026-12-15). All of `Monitoring/*`
  remains an empty placeholder — no Prometheus/Grafana/Alloy/Loki/
  Alertmanager exists anywhere in the cluster.
- `Strategies/` — a **separate, privately-excluded nested git repo**
  (`.gitignore`: `/Strategies/`, "the entire tree is intentionally
  excluded"). Eleven signal-generation strategies (CatalystDrift,
  MomentumResidual, LiquidityReversion, QualityCompound, AdaptiveTrend,
  LowVolBAB, HighLow52W, Accruals, MacroYieldCurve, CorporateActionDrift,
  SectorReversion) plus a `common` package (`strategy_common`: contracts,
  cost model, point-in-time data access, backtest/walk-forward harness,
  `daemon.py`'s live signal loop). **As of 2026-12-21, six more
  intraday-feature strategies exist in code only** (OrderFlowImbalance,
  OpeningRangeBreakout, IntradaySectorDispersion, SpreadShock, RateShock,
  EarningsGap; shared code in `strategy_common/intraday.py` +
  `runner_kit.py`): unit-tested; a 9-variant PBO grid sweep per strategy over
  2024-12-04..2026-12-18 (2026-12-21, from a one-off local parquet copy of
  the DB) found no edge (best deflated Sharpe 0.40, needs ~0.95;
  OpeningRangeBreakout/IntradaySectorDispersion/EarningsGap negative in every
  variant). Minute bars start 2024-12-04; 2025-03-10 has none and 2024-12-23
  stops at 10:22 ET. The two least-bad, OrderFlowImbalance and RateShock,
  were put on paper 2026-12-21 and **removed the same day** (Deployments
  deleted; still in the image and the aggregator allowlist): their evidence
  didn't justify sharing the one paper account. None of the six is live.
  They compute features from that day's 1Min bars after the close and fill
  at the next **open** (`runner_kit`); live, those 1Min bars come from
  live ingestion's REST snapshot poller (the 21:30 sync is `1Day` only),
  ~300-365 of 390 per symbol on a normal day. Since 2026-12-21 the first 30
  symbols of `ALPACA_SYMBOLS` (index/sector ETFs, then the largest stocks)
  also get complete 1Min bars from the websocket, which now subscribes
  `bars` only. Free IEX websocket: 30 slots per connection, one slot per
  symbol per channel, except trades, which cost 3 (Alpaca adds corrections +
  cancelErrors). That is why trades+quotes+bars only fit 6 symbols;
  `Settings.ws_symbol_cap` enforces the budget. **Intraday mode (code only,
  2026-12-21)**: RateShock, EarningsGap and OrderFlowImbalance also have
  `evaluate(now)`, run at scheduled New York times by
  `strategy_common/intraday_loop.py` (live, selected per Deployment with
  `STRATEGY_MODE=intraday`) and backtested by `intraday_engine.py` (fill at
  the next minute bar's open, exit at the close `horizon_days` later). The
  same 9-variant sweep made RateShock and OrderFlowImbalance worse intraday
  (every variant negative), so both stay in daily mode; EarningsGap went from
  all-negative to best Sharpe 1.12 (`min_gap_vol=2.0`, 31 trades, deflated
  Sharpe 0.13), not deployed. No Deployment sets `STRATEGY_MODE`, and the
  intraday live loop has never run against live minute bars.
  **Rework 2026-12-21, none passed.** Bar fixed before testing: default
  params Sharpe > 0, deflated Sharpe >= 0.5, PBO < 0.3, >= 100 trades,
  still profitable with all costs doubled. OrderFlowImbalance became a
  weekly 5-session flow fade (Sharpe -1.35, fails all but trade count);
  RateShock a daily 5-session rate catch-up with a held-name memory (0.39,
  116 trades, fails DSR/PBO/2x cost); EarningsGap a filing-free intraday
  gap-hold (`require_filing=False`, `min_gap_vol=2.0`: Sharpe 1.11, 349
  trades, survives 2x cost, all 9 variants positive) failed PBO (0.73), and
  its deflated Sharpe counting all 27 EarningsGap variants tried that day is
  0.09; its profit is all from shorts (-0.26 correlation with SPY). Earnings
  rows only arrive via manual sec-edgar/standard backfills (no CronJob runs
  `market-backfill-sec-edgar`), so any filing-based strategy needs one
  first. **Three new intraday ideas, same bar, grids fixed before testing
  (2026-12-21), none passed** (code only, `Strategies/JumpContinuation`,
  `HighVolumePremium`, `MarketIntradayMomentum`): JumpContinuation (trade a
  stock's 5-min jump beyond SPY, hold 5d) Sharpe -0.95; MarketIntradayMomentum
  (ETFs at 15:30 in the direction of close-to-10:00, hold 1d) 0.05;
  HighVolumePremium (long stocks with 3x normal morning volume at 11:00,
  hold 10d) 0.86 with 795 trades and all 9 variants positive, but PBO 0.83,
  beta 0.45 (corr 0.74 with SPY) and market-neutral Sharpe 0.60 (alpha
  t-stat 0.85; ~0 in its first year). Nothing intraday is paper-ready.
  **Later 2026-12-21: OrderFlowImbalance, OpeningRangeBreakout,
  IntradaySectorDispersion and JumpContinuation were deleted** (lost money;
  since removed from the image and the aggregator allowlist). The other five got one
  pre-registered change each (HighVolumePremium long-short on volume
  relative to the day's median; EarningsGap gaps measured beyond SPY's;
  MarketIntradayMomentum also requires the 15:00-15:30 move to agree;
  SpreadShock trades only when SPY's 20d vol is above its 1y median;
  RateShock/MarketIntradayMomentum cost 1.5bp half-spread, from IEX quotes
  showing 0.3-1.2bp for SPY/IWM/TLT/sector SPDRs) and were then run once on
  a holdout of 40 stocks + QQQ/DIA/SMH/EEM/EFA that no test had used.
  None passed the bar in-sample. Holdout Sharpe: HighVolumePremium +0.41
  (in-sample 0.33, fails 2x cost in-sample), SpreadShock +0.20 (in-sample
  0.24), RateShock -0.80 (in-sample 0.54: overfit), MarketIntradayMomentum
  -0.48, EarningsGap -0.86 (in-sample 0.01: its earlier profit was market
  gap-downs). **RateShock, EarningsGap and MarketIntradayMomentum were then
  deleted too**. What each of the seven deleted
  strategies tried, how it scored and what to learn from it is in
  `Strategies/RETIRED_STRATEGIES.md`. **Six paper experiments ran on paper
  for ~1.5h on 2026-12-21 and were removed the same day, never trading** (the
  user wants only strategies that pass the bar on paper; code kept, Deployments
  and manifests deleted, names dropped from the aggregator allowlist; Risk's
  live policy still lists them, harmless): HighVolumePremium,
  SpreadShock, OvernightReversal (09:45, buy stocks that gapped down beyond
  SPY, hold to ~15:55) and three minutes-scale strategies in one package,
  `Strategies/FastIntraday` (`python -m fast_intraday.runner <Name>`):
  MinuteReversal (buy a 5-min drop beyond SPY, hold 15 min), VolumeBurst
  (buy a 1-min up-bar on 5x volume, 10 min), SectorCatchUp (after a SPY
  jump, buy the ETFs lagging their beta, 10 min). They evaluate every
  minute on the 30 websocket-streamed symbols (`STREAMED_SYMBOLS` in
  `strategy_common/intraday.py`, test-checked against the ingestion
  manifest). All six are long-only (Risk policy `allow_short: false`;
  HighVolumePremium/SpreadShock were tested long-short) and each is capped
  at 5% of the account by Portfolio Manager's
  `PORTFOLIO_EXPERIMENTAL_STRATEGIES`/`_WEIGHT` (`Settings.strategy_cap`).
  The cap mechanism stays in PM (unset now). It matters: PM annualises each signal's edge by `252 / horizon_days`, so
  without a cap a 15-minute signal outweighs a daily one ~100x. Same-day
  horizons exit through Signal Aggregator's expiry-triggered rebalance. A
  replay of 2026-12-21's session: MinuteReversal would have fired 15 times,
  VolumeBurst and SectorCatchUp never. Backtests: all but HighVolumePremium
  lose money (RETIRED_STRATEGIES.md). A
  second-scale HFT test (LeadLag/FlowBurst/Overshoot on 6 ETFs, real NBBO
  fills from Alpaca's free historical SIP quotes, 250ms latency) found no
  edge above the spread (same file). **Use SIP, not the `quotes` table, for
  costs**: the table is IEX-only, and IEX's own book is ~60-80bp wide versus
  a 0.2-1bp NBBO half-spread. The original packaging
  (`Strategies/docker-compose.yml`/`DEPLOYMENT.md`, one `algot/strategies`
  image, `supervisord`-managed, JSONL-file signal output only) is for local
  dev/backtesting; `DEPLOYMENT.md` does not describe the live cluster path
  below and is known stale on that point.
  On the cluster, `algot-strategies` runs two different kinds of workload
  from that same image: one-off research/validation Jobs (PBO sweeps,
  walk-forward validation — `Strategies/deployment/kubernetes/job-*.yaml`),
  and three continuous live-signal Kubernetes Deployments
  (`high-low-52w-live`, `low-vol-bab-live`, `sector-reversion-live` since
  2026-12-15 — manifests at
  `Strategies/deployment/kubernetes/deployment-*-live.yaml`, not extended
  to the other eight original strategies) running `strategy_common.daemon`
  (or `intraday_loop` for the intraday-mode experiments),
  which POSTs each new `Signal` straight to `Core/Signal_Aggregator`'s
  `/v1/signals/legacy` over HTTP (`AGGREGATOR_URL`/`AGGREGATOR_API_KEY`),
  which is what carries them into the paper-trading execution layer above.
  The Strategies workload itself still never places an order or holds
  broker credentials directly.
  **NetworkPolicy gotcha**: a Job's pod template carries
  `app.kubernetes.io/name: strategy-runner`, which is what both
  `algot-data`'s `database-ingress-strategies` NetworkPolicy (ingress into
  the DB) and `algot-strategies`'s own `allow-database-egress` NetworkPolicy
  (egress out of this namespace) key on. A Deployment can't reuse that
  label as its own `app.kubernetes.io/name` (Deployment selectors must be
  unique per Deployment), so each live Deployment instead carries a second,
  shared label, `app.kubernetes.io/component: strategy-runner`, and there
  is a second NetworkPolicy object on **each** side keyed on it
  (`database-ingress-strategies.yaml`'s second `from` entry;
  `network-policies.yaml`'s `allow-database-egress-live`). Forgetting
  either side silently drops the traffic (no error, no connection-refused —
  just a timeout) rather than failing loudly; this is exactly what left
  Signal Aggregator reading no signals for the first ~45 minutes after
  these three Deployments were created, and is why any future live
  Deployment for one of the other eight strategies needs that same second
  label, not just the Job-style one. The same gap existed a second time on
  the egress side for reaching `algot-core` (POSTing a `Signal` to Signal
  Aggregator) until `kubernetes/aggregator/network-policy.yaml`'s matching
  ingress rule and `allow-aggregator-egress` were added alongside it.
  A newly-created strategy Deployment's first health check can also take
  several minutes to fail (4 retries × up to 90s each, see
  `strategy_common/http_client.py`), not the few seconds you'd expect from a
  real network failure — don't conclude a NetworkPolicy fix didn't work
  from a quiet pod in the first ~6 minutes after it restarts; check again
  after that, or just delete the pod to force an immediate retry.
  **`bars_as_of`'s default `timeframe="1Day"`** depends on the
  `algot-daily-bars-sync` CronJob (weekdays 21:30 UTC) for freshness, not
  the continuous intraday REST/websocket ingestion -- a live strategy
  self-suspends with `"latest SPY bar is N h old (limit 36.0h)"` if that
  CronJob's last run is stale or partially failed; `market-backfill
  --symbol=SPY --dataset=bars` (single-symbol CLI, `backfill_engine/cli.py`)
  is a much faster targeted fix than re-running the full `standard`
  172-symbol group when only a couple of reference symbols are stale and
  the DB is already under contention.
  **Live daemons froze their view of the DB at pod start (fixed
  2026-12-21).** `PITDataAccess.ingestion_snapshot` is meant to stay fixed
  for a backtest run. The live loop reused one instance forever, so every
  row ingested after the pod started was invisible to the strategy. The
  three live Deployments emitted signals once at startup (2026-12-15) and
  then self-suspended every cycle with an ever-growing "latest SPY bar is
  N h old" while the DB had newer bars. Restarting only hides it for one
  day. `run_live_loop` now calls `pit.refresh()` each cycle (new snapshot,
  caches cleared; test `test_live_loop_sees_bars_ingested_after_startup`).
  First deployed as `algot-strategies@sha256:6d6b967c…` via `kubectl set
  image` on the three `*-live` Deployments (that image is now deleted; all
  three run `334c68f2…`, which includes this fix). If a live strategy reports a bar age
  that doesn't match the newest row in `observations_bars`, suspect this
  class of bug first. On a Monday before the 21:30 UTC daily-bars job,
  "~78h old" is normal (Friday's bar exceeds the 36h limit).
  **Signal Aggregator's `STRATEGIES` allowlist**
  (`Core/Signal_Aggregator/signal_aggregator/contracts.py`) must list every
  strategy name a live Deployment actually sends (`strategy_common.daemon`'s
  `_submit_to_aggregator` deliberately doesn't catch that POST's errors, so
  an unlisted name 500s and crashes the whole live-signal cycle, not just
  that one signal) -- this list was still only the original 5 strategies as
  of 2026-12-15 even though 11 exist; fixed by adding the other 6, and
  OrderFlowImbalance/RateShock added 2026-12-21 -- watch for the same gap
  on any future strategy's first live deploy. Also: `algot-strategies` is
  a private OCIR repo, so `cosign verify` there needs a registry login
  (the build script verifies while logged in); anonymous verify is DENIED.
  **Fixed 2026-12-21: `deployment/scripts/registry-gc.sh --apply` didn't
  protect the strategies image's signatures.** It protected only digests in
  `deployment/manifests/arm64-digests.json` and pods in `algot-data`, so the
  `algot-strategies` image (recorded in the excluded `Strategies/` tree,
  running in `algot-strategies`) had its cosign signature/SBOM manifests
  listed as "untagged, superseded". It now reads pods in every namespace;
  `deployment/scripts/test_registry_gc.py` (run in `reusable-security.yml`)
  covers it. An image not in the digest file and not running in any pod is
  still unprotected, so record it there or keep it running. As of
  2026-12-21 all three `*-live` Deployments run
  `algot-strategies@sha256:334c68f2…` (recorded in
  `Strategies/deployment/image-digest.json`).
  **Fixed 2026-12-21: the aggregator's market-context/outcome reads never
  succeeded.** `worker.py`'s `MarketReader.rows` read `bars` with no
  `timeframes` filter and a 1200-row cap, so 45 days of 1Min bars tripped
  the cap and every symbol logged `market context deferred ... row limit
  reached` (`contexts: 0`): no liquidity context and no observed outcome
  for any signal, so no strategy could ever leave bootstrap mode. It now
  sends `timeframes: ["1Day"]` for `bars` (deployed as
  `algot-signal-aggregator@sha256:74133d8c…`; first cycle after: `contexts:
  76`). `deferred` still counts signals whose horizon hasn't elapsed --
  that part is normal.
  **Reconciler/Risk Management `422 INVALID_STATE_UPDATE`**: Risk
  Management's `Snapshot.consistent()` (`Core/Risk_Management/risk_management
  /contracts.py`) independently recomputes equity as
  `cash + sum(quantity * instrument price)` from the same payload and
  rejects the whole update if that disagrees with `equity_history[-1]` by
  more than ~1bp. `build_risk_snapshot` (`Core/Reconciler/reconciler/
  service.py`) used to source that value from Alpaca's own
  `account["equity"]` -- a separately-marked, separately-timed number that
  almost never agreed that closely with prices this same Reconciler cycle
  had just fetched for `instruments`. Fixed 2026-12-15 by computing
  `equity_history`'s value from the same `cash`/`positions`/`instrument
  price` already in the payload, so the two agree by construction instead
  of by coincidence -- if this 422 ever comes back, suspect a new source of
  cross-service price disagreement before suspecting the tolerance itself.
- `infrastructure/terraform` — the OCI free-tier cluster, VCN, OKE,
  object storage, policies (`infrastructure/terraform/policies/free-tier`).
- `kubernetes/` — raw manifests (not Helm) for `algot-data` (database +
  ingestion) and other namespaces; `deployment/scripts` wraps them.
- `deployment/scripts` — operational tooling: `setup-kubeconfig.sh`,
  `build-arm64-images.sh`, `run-backfill.sh`/`run-group-backfill.sh`,
  `deploy-data-platform.sh`, `registry-gc.sh`, policy/validation scripts.

## Commands

No root-level build/lint/test command — each service is tested independently
(see `.github/workflows/reusable-ci.yml`, which is the authoritative source
for these):

```bash
# database
python -m pip install -c Data/Database/constraints.lock -e './Data/Database[server,dev]' httpx
python -m pytest -q Data/Database/tests --ignore=Data/Database/tests/integration
# Data/Database/tests/integration is the IN-CLUSTER suite only — it expects
# a deployed pod's filesystem and a reachable database Service, run by the
# deployment workflow, not locally.

# ingestion (Live + Backfill + ingestion_runtime share one install step)
python -m pip install -r Data/Data_Ingestion/ci-requirements.txt
python -m pip install --no-deps -e Data/Data_Ingestion/Live -e Data/Data_Ingestion/Backfill -e Data/Data_Ingestion
python -m pytest -q Data/Data_Ingestion/Live/live_ingestion/tests \
  Data/Data_Ingestion/Backfill/backfill_engine/tests \
  Data/Data_Ingestion/ingestion_runtime/tests

# features
python -m pip install -r Core/Feature_Engineering/requirements.lock
python -m pip install --no-deps -e Core/Feature_Engineering
python -m pytest -q Core/Feature_Engineering/tests

# lint (ruff, same invocation for every service, only the DIRS differ)
ruff check --select E4,E7,E9,F --ignore E741 <service dirs>
```

A single test: `python -m pytest path/to/test_file.py::test_name -q`.

Strategies (its own venv per package, e.g. `Strategies/LiquidityReversion/.venv`):
```bash
cd Strategies/<StrategyName> && source .venv/bin/activate
pytest -q
python -m <package>.cli --start YYYY-MM-DD --end YYYY-MM-DD --mode single   # or walk-forward
```
Needs `MARKET_DATA_DB_URL` + `MARKET_DATA_DB_API_KEY` pointed at a reachable
`market-data-db-unified` instance (there is no local one running by
default — see "Point-in-time data model" below for why that matters).

Build/push a service image (full pipeline: build, trivy scan, syft SBOM,
cosign sign+attest, digest merged into `deployment/manifests/arm64-digests.json`):
```bash
eval "$(deployment/scripts/install-security-tools.sh --print-path)"
export KUBECONFIG=~/.kube/algot-oke.config   # see setup-kubeconfig.sh
BUILD_MODE=cluster bash deployment/scripts/build-arm64-images.sh <database|ingestion|features|toolbox>
```
`BUILD_MODE=local` (default) needs ARM64 binfmt registered on the Docker
host first; `BUILD_MODE=cluster` builds natively on the Ampere nodes via an
ephemeral `algot-build` namespace/builder that the script tears down itself
on exit either way.

## Architecture

### The unified database is the only shared state
Everything (live ingestion, backfill, features, strategies) talks to one
service, `market-data-db-unified` (`Data/Database/market_data_db/unified.py`
+ `server/unified_app.py`), over HTTP — never a shared filesystem or direct
DB connection. One DuckDB file holds every dataset as
`observations_<dataset>` tables (bars, trades, quotes, corporate_actions,
earnings, financial_statements, fundamentals, macro, options_*, reference).
Later corrections are retained as new rows, but an **exact re-send is
dropped on insert**: `write()`'s `_duplicate_predicate` skips any incoming
row whose primary key and every value column match a stored row, ignoring
`ingested_at`, `raw` and (since 2026-12-20) `source` -- so a backfill of a
window live ingestion already wrote no longer stores a second copy.
(Several notes below say `write()` "never deduplicates on insert"; that
was wrong -- this check was live from the 2026-12-17 cutover, so the
2026-12-18 quotes "bloat" was most likely real tick volume, not
duplicates; inferred from ~5M quotes/symbol-month, not measured.) Read-time `dedup="exact"|"canonical"|None` still applies
on top (canonical collapses across `provider`, exact doesn't).

This replaced an older, split architecture (separate `market-data-db`
service + per-adapter storage) via a verified migration — the unified
StatefulSet (`kubernetes/database/unified-statefulset.yaml`) mounts the
*same* PVC the old service used and has an init container that refuses to
start unless `/data/unified/.migration-verified` and the duckdb file both
exist. The old service is scaled to zero but its PVC (`market-data-db-data`)
is retained; some older one-off Jobs may still reference its old URL
(`market-data-db:8000` / `.svc...:8000`) instead of the unified one
(`market-data-db-unified:8001`) — check `MARKET_DATA_DB_URL` on any Job
before trusting its output.

**DuckDB single-writer ceiling, and the Postgres migration under way (as
of 2026-12-16)**: DuckDB allows only one write transaction at a time;
`UnifiedMarketDataDB` serializes every call through one
`threading.RLock()`. Under heavy concurrent backfill writes, FastAPI's
threadpool filled up with requests blocked on that lock, leaving no worker
free to answer `/health` — kubelet's liveness probe then killed an
otherwise-healthy pod repeatedly (36 restarts over 8h, 2026-12-16 quotes
backfill). Fixed immediately by bounding `write()`'s lock wait to 2.0s
(mirroring `health()`'s existing bounded wait), returning 503 on
contention, which the backfill client's existing retry logic
(`RETRYABLE_STATUS` in `retry.py`) already handles. Separately, the
underlying ceiling is being removed by migrating the whole backend to
Postgres (real MVCC, many concurrent writers) — `market_data_db/
postgres_backend.py`'s `PostgresMarketDataDB`, selected via
`UNIFIED_DB_BACKEND=postgres` in `server/unified_app.py` (still defaults
to `duckdb`; not wired to anything live). It runs as a second container
(`postgres-backend`) in the *same pod* as the existing `unified-db`
container in `kubernetes/database/unified-statefulset.yaml`, sharing the
existing 80GB PVC under its own `/data/postgres` subdirectory, rather than
a dedicated OCI volume — a new volume needs OCI's 50GB minimum, and this
cluster only has ~20GB of free-tier storage headroom left. Credentials are
in the `market-data-db-postgres-auth` Secret (keys `user`/`password`/`db`).
Image built as `database-postgres` (`Data/Database/postgres/Dockerfile`,
`FROM postgres:16-bookworm`) through the same signed-build pipeline as
every other image — note its apt sources need the same http→https rewrite
as `Data/Database/Dockerfile` (this cluster's build environment only
allows outbound 443), plus a one-time unverified `ca-certificates`
bootstrap first (this base image, unlike that one, starts with none
installed at all), and `gosu` is deleted rather than patched since the
non-root `USER 10001:10001` means it's never actually invoked. Phase 1
(schema init, `write()`/`read()`/`point_in_time()`) and Phase 2 (the
remaining ~27 methods: row_count/coverage/migration_status/duplicates/
dedup-purge/delete-provider/recompute_coverage/gaps/get_latest/
aggregate_bars/task-queue/provider-cooldown/provider-reservation/
monitoring_status) are both ported and parity-tested
(`tests/test_postgres_backend.py`, skipped unless `DATABASE_URL` is set)
against both a throwaway local Postgres and the live in-cluster sidecar.
`backup()`/`restore()` (DuckDB-file-snapshot-specific) and
`storage_status()` (reads a DuckDB file path) are deliberately not
ported — they need a different mechanism (`pg_dump`) or don't apply to a
Postgres connection at all; still open questions for a later phase.

**Phase 3 (historical migration) and Phase 4 (cutover) are done, as of
2026-12-17.** `UNIFIED_DB_BACKEND=postgres` is live; the DuckDB file on the
shared PVC stopped being written at the moment of cutover (its last write,
by mtime, was 2026-12-16 20:44 UTC) and is now kept only as a pre-cutover
reference, not decommissioned yet (Phase 5).

**The cutover immediately broke live writes almost completely, silently,
for ~22 hours — read this before touching `postgres_backend.py`'s write
path again.** `PostgresMarketDataDB.write()`'s dedup check
(`_duplicate_predicate`) compared every column — including `symbol` and
`timestamp`, the leading columns of the only index on each
`observations_<dataset>` table (`{table}_symbol_time`) — using the
null-safe `IS NOT DISTINCT FROM` operator. That operator is not sargable:
Postgres could not use the index at all, and instead hash-joined every
single write's dedup subquery against the *entire* table. At the table
sizes this reached within the first day after cutover (quotes ~68M rows,
bars ~38M, trades ~24M), that full-table join took minutes per write batch
under real traffic and starved everything behind it in the same process,
including `/health` — which is why this surfaced as what looked like
repeated OOM kills (exit code 137) rather than a slow query. It wasn't
memory: `/proc/<pid>/status` and the cgroup's own `memory.current` were
both sampled live, every few seconds, through multiple restart cycles, and
never approached the 2Gi container limit. The actual failing resource was
visible directly in Postgres the whole time — `SELECT * FROM
pg_stat_activity WHERE state = 'active'` showed 17–26 queries stuck for
1–11+ minutes each on `BufFileWrite`/`DataFileRead` (disk-spilled hash
join), which is the fastest way to tell "slow query" apart from "OOM" or
"probe misconfiguration" and should be the first thing checked if
`unified-db` ever crash-loops again. **Fix**: for any column declared
`nullable=False` in `schema.py` (symbol and timestamp always are), `=` is
exactly as correct as `IS NOT DISTINCT FROM` — but sargable. Verified with
`EXPLAIN ANALYZE` against a real 200k-row table: the old predicate did a
`Seq Scan` (353ms); the new one does an `Index Scan` (0.8ms).

Three other fixes landed during the same incident, chasing the wrong
layer before the query itself was found — all still worth keeping as real
improvements, none of them were the actual fix for the crash loop:
- `PostgresMarketDataDB` now uses a real `psycopg2.pool.ThreadedConnectionPool`
  (`_connection()`) instead of one shared connection behind a lock — the
  original motivation (a write-drop regression under the old single-
  connection design) was real and this fixed it. `maxconn: int = 12` in
  `PostgresDBConfig` (see its own comment for the tuning history: raising
  it to 25 CPU-saturated the 1-core `postgres-backend` sidecar via
  parallel-query workers, now disabled via `max_parallel_workers*=0`
  args on that container; shrinking it to 5–8 chasing the OOM theory did
  nothing, because `read()`'s pandas DataFrame is built *after* the
  connection is already back in the pool, so pool size was never what
  bounded that memory).
- `unified_app.py`'s `lifespan()` bounds concurrent request processing via
  `anyio.to_thread.current_default_thread_limiter().total_tokens = 10`,
  and a `malloc_trim(0)` middleware runs after every response to return
  freed glibc heap arenas to the OS. Both reduced a separate, smaller,
  real memory creep under sustained load; neither was the crash-loop fix.
- `ReadRequest.exclude_raw` (and a server-side default cap,
  `_MAX_UNBOUNDED_READ_ROWS = 300_000`, applied whenever a read omits
  `limit`) both still make sense defensively — Feature Engineering and
  Portfolio Manager both pass `exclude_raw: True` since neither reads the
  `raw` JSON payload column — but they were optimizing reads, and the
  incident was a write-path query plan problem.
- `health()`'s Postgres branch now calls a dedicated `ping()` that opens
  its own short-timeout connection outside the shared pool
  (`connect_timeout`/`statement_timeout` both 2s), instead of going
  through `_connection()`. Worth keeping (a saturated pool should never be
  able to take `/health` down with it) but did not fix this incident
  either, since the actual blocker was the slow query holding connections,
  not the pool's own accounting.
`unified-db`'s liveness/readiness probes also gained explicit
`failureThreshold: 6` (mirroring the identical, already-fixed CPU-
saturation issue on `postgres-backend`'s own probe) — again a real
improvement for genuine brief slowness, not sufficient on its own since
the stuck queries outlasted any reasonable threshold.

**Data gap from the incident**: live trades/quotes/bars ingestion for the
full `standard` group was effectively zero from shortly after cutover
(2026-12-16 ~21:17 UTC) through the fix landing (2026-12-17 19:06:55 UTC);
`algot-daily-bars-sync` also failed for the same reason (started 2026-12-16
21:30 UTC, timed out). Recovered via `run-group-backfill.sh standard
--phase 1,4,5,6,7` for that window. Running a backfill concurrently with
live trading-hours ingestion is itself not free — `SYMBOL_CONCURRENCY = 5`
in `groups/standard.py` already reflects an earlier, similar lesson
("enough symbol tasks finished... sent ~20 concurrent requests to the
DB's single 1-CPU pod, which couldn't even answer its own health check in
time").

**Two more real bugs surfaced running that recovery backfill concurrently
with live ingestion (2026-12-18), both now fixed and deployed** — this
confirms the restarts seen while the backfill ran were not "expected,
not alarming" brief contention as first assumed; each had a real,
fixable cause:

- **`algot-data-monitor`'s CronJob and `deployment/scripts/
  assert-data-protection.sh` were both calling `/v1/datasets/{ds}/
  row-count?dedup=none` on `trades`/`quotes`/`bars` every 30 minutes**,
  which does a real `SELECT COUNT(*)` — a full sequential scan, and at
  these tables' size (tens of millions of rows each) that's minutes of
  CPU per call, piling up in `pg_stat_activity` on top of backfill/
  ingestion load. Fixed by adding `approx_row_count()`
  (`postgres_backend.py`) — Postgres's own `pg_class.reltuples` catalog
  estimate, refreshed by autovacuum, instead of a real count — behind a
  new `?approx=true` query param on the same route. `row_count(dedup=
  None)`'s exact `COUNT(*)` path is untouched (the dedup-purge round
  trip and its own tests need the real number); only the two monitoring
  callers were switched to the approximate one.
- **`/health` was a plain sync FastAPI route, so it ran through the same
  shared `anyio` thread limiter (`total_tokens = 10`, see above) as every
  other route** — when 10 concurrent backfill/ingestion reads or writes
  were each legitimately slow (not stuck: real work under real load, a
  sequential scan or a CPU-capped container, confirmed via
  `pg_stat_activity` showing only a handful of ordinary slow `SELECT`s,
  never the old stuck-query pileup pattern), the health check couldn't
  even get a thread to run on, no matter how fast `db.ping()`/`SELECT 1`
  itself was, and queued behind them until kubelet's own probe timeout
  fired first. This is why raising `failureThreshold` and adding the
  pool-bypassing `ping()` (both above) never fully stopped the restarts
  once the system was under enough concurrent load — neither addressed a
  thread-scheduling bottleneck in front of the database layer entirely.
  Fixed with a dedicated `anyio.CapacityLimiter(2)` just for `/health`
  (`unified_app.py`), so it always gets a thread regardless of how busy
  the shared pool is. Verified holding `restartCount` at 0 for a
  sustained 20+ minute window under real concurrent backfill + live-
  ingestion load (previously restarting every 20–30 minutes) — a real
  fix, but not the last one (see below): it stopped the *thread-pool*
  bottleneck, not a separate one in front of even that.
- **A fourth bug, found ~3.5 hours into the same recovery backfill
  (2026-12-18): `/health`'s own `CapacityLimiter(2)` fix above doesn't
  help if the request can't even be dispatched** — `unified_app.py`'s
  `_release_freed_heap_memory` middleware (see the malloc_trim comment
  above) called `_libc.malloc_trim(0)` directly in the `async def`
  middleware body, not offloaded to a thread. That's a blocking glibc
  call that walks the whole heap and gets slower as the heap fragments
  under request churn — called inline like this, it blocks the entire
  single-threaded asyncio event loop for its duration, for *every*
  request, including dispatching `/health`'s own coroutine, regardless
  of any thread limiter downstream of that dispatch. Ruled out CPU
  throttling (`cpu.stat`'s `throttled_usec` was negligible on both
  containers), memory pressure (166Mi/2Gi), and Postgres saturation
  (16/100 connections, no stuck queries in `pg_stat_activity`) before
  landing on this — `/health` had been timing out via kubelet's probe
  for ~150 minutes with none of the previously-fixed symptoms present,
  which is what pointed at something still running synchronously
  in-process rather than a resource ceiling. Fixed by wrapping the call
  in `await anyio.to_thread.run_sync(_libc.malloc_trim, 0)`.

If `unified-db` restarts again under real load in the future, check in
this order: `pg_stat_activity` for a genuine stuck-query pileup (the
original predicate bug's signature) first; if queries look merely slow
but normal, check CPU throttling/memory/connection-pool saturation on
both containers next; if none of those are pegged either, suspect a
blocking call left running inline in an `async def` route or middleware
(the malloc_trim bug's signature) — it starves the event loop itself,
which no per-route thread limiter can fix, and leaves no trace in any
of the above. If it instead hangs at `Waiting for application startup`
until the startup probe (30×5s) kills it, look for a long-running write
transaction (`pg_stat_activity`): `_init_schema`'s DDL used to run `CREATE
INDEX IF NOT EXISTS` on every start, which takes a SHARE lock even when the
index exists and queues behind any open writer (9 restarts on 2026-12-20
during a bulk quotes reload). It now checks `pg_indexes` first
(`ensure_index`, test `test_schema_init_does_not_wait_on_a_long_running_writer`).
Deployed 2026-12-20 together with the `{table}_symbol_timeframe_time` index
line below, after that index had been built by hand.

**Phase 5 (DuckDB decommission) is done, as of 2026-12-18.** The pre-
cutover `/data/unified` tree (the DuckDB file, its local backup
snapshots, and the WAL -- 24GB total) was deleted once the Postgres path
had run clean through the three bug fixes above and a sustained
stability window. It forced recovering 8GB of headroom, not just
tidiness: the shared 80GB PVC had hit 91% full (7.8GB free) with the
recovery backfill's quotes phase self-suspending ("database free space
... is below the safety threshold") because Postgres's own data had
grown to 47GB and the old snapshot was still sitting on the same volume
at 24GB. The PVC itself (`market-data-db-data`, `reclaimPolicy: Retain`)
was not deleted, only its old content -- the policy exists precisely so
a destructive mistake here doesn't take the volume down with it.
The StatefulSet's `verified-migration` init container, which asserted
`/data/unified/.migration-verified` and the DuckDB file existed before
every pod start, was removed in the same change (`kubernetes/database/
unified-statefulset.yaml`) -- deleting those files without also removing
that check would have made every future pod restart fail at startup.

**A second, worse disk incident followed the same day, from a different
cause: `--start`/`--end` silently did nothing for phases 6/7.** The
recovery backfill's quotes phase (`--phase 7`) was relaunched with no
explicit date range, expecting it to target only the real outage gap.
Instead it ran phase 7's hardcoded 30-day default window across all 170
symbols -- and because `write()` never deduplicates on insert (every
observation is retained by design, see "The unified database" above),
most of that 30-day window already had data from normal ingestion, so
this just appended a near-complete second copy of it.
`observations_quotes` grew from ~68M rows (48GB after this) to 251M rows
in a few hours, driving the shared PVC from 61% to 88% full before the
job was caught and killed. **Fixed two ways:**
- `groups/standard.py`'s phases 6/7 now actually honor `--start`/`--end`
  when given (they previously silently applied to phase 1 only, despite
  looking like general overrides from the CLI). When they're *not* given,
  phases 6/7 still fall back to the 30-day default but now print a loud
  warning naming the duplication risk, so an unscoped run is never silent
  again.
- Recovering from the bloat itself needed its own lesson: deduplicating
  251M rows in place is expensive no matter how it's done --
  `remove_duplicate_observations_all_symbols`'s GROUP BY-on-every-column
  approach (including the `raw` text column) took nearly an hour on a
  single heavy symbol before being abandoned; a narrower
  primary-key-only join (`symbol`, `timestamp`, `provider`, matching the
  table's actual unique-tick semantics) was far cheaper per symbol but
  still many minutes each across 169 symbols with no incremental
  visibility if run as one transaction. In the end, since all of
  `quotes`' data turned out to be recent (~36 days old, confirmed by
  checking `min(timestamp)` across several symbols before deciding), it
  was faster and safer to `TRUNCATE TABLE observations_quotes` outright
  (instant, reclaims disk immediately) and re-run a correctly-scoped
  backfill (explicit `--start`/`--end` covering the real window) than to
  dedupe 251M rows row-by-row. TRUNCATE is only safe when the data being
  thrown away is fully reconstructible from the provider within its
  retention window -- check the data's actual age first, the same way,
  before reaching for it again.
If a backfill phase looks like it's writing far more data or taking far
longer than expected, check first whether `--start`/`--end` actually
reached the phase that's running (print the resolved date range, don't
assume a CLI flag's docstring is accurate) before assuming the slowness
is normal tick-data volume.

**Quotes volume doesn't fit, and tick backfills had no coverage tracking
(2026-12-19).** The correctly-scoped quotes re-backfill (2026-11-18 →
12-17) refilled `observations_quotes` to 274M rows / 52GB after only ~46 of
170 symbols, hit the free-space guard at 91%, and failed. That's about
5M rows (~1GB) per symbol-month, so a full 30-day, 170-symbol quotes
history is ~160GB and **cannot fit on the 80GB PVC**. Nothing live needs
it anyway: Feature Engineering reads the last 2 days of quotes, Portfolio
Manager/Reconciler only the latest. Quotes were truncated again; keep any
quotes backfill to a few days. Separately, `backfill_trades`/
`backfill_quotes` (`engine.py`) never consulted or recorded the coverage
store the way bars do, so any rerun or Job retry (`backoffLimit: 2`) of a
tick window re-appended it. They now share `_backfill_ticks`, which skips
already-covered UTC days (`_uncovered_days`, inclusive on both ends;
Alpaca treats a date-only `end` as the whole day) and never records today
as covered. Old tick windows fetched before this change have no coverage
records, so a rerun over them still duplicates once. Duplicate checks on
2026-12-19 found trades and bars essentially clean (SPY: 0 exact trade
dups; 13 bar dups, handled by read-time dedup), so no cleanup was done.
Also found the same day: `market-data-db-unified-backup` (weekly CronJob)
fails with HTTP 501 because `backup()` was never ported to Postgres (see
Phase 2 above) -- **there is no working market-DB backup since the
cutover**. `unified-db` was SIGKILLed once (137, 2026-12-19 18:06 UTC)
while ad-hoc full-table `COUNT`/`GROUP BY` queries over the 274M-row
quotes table ran via `psql` alongside normal load; run such analytics
against a `TABLESAMPLE` or an index-bounded symbol/time range instead.
`build-arm64-images.sh` smoke-tests locally under emulation even with
`BUILD_MODE=cluster`; after a host reboot it fails with `exec format
error` until `docker run --privileged --rm tonistiigi/binfmt --install
arm64` is re-run (the image has already been pushed unsigned by then).

**Re-download safeguards (2026-12-20).** Three layers now stop a backfill
re-fetching or re-storing data it already has: (1) the coverage store
(per-Job sqlite, restored from Object Storage) skips covered bar ranges
and, since 2026-12-19, covered trade/quote days; (2) `restore-
checkpoints.sh` now fails a backfill Job's init container
(`REQUIRE_CHECKPOINT=1` in `backfill-job.yaml`) when the snapshot list or
download errors, instead of silently starting with empty coverage and
re-downloading everything -- an empty bucket is still a normal first run,
and live ingestion (no `REQUIRE_CHECKPOINT`) still only warns; (3) the
DB's insert-time duplicate check ignores `source`, so even a re-download
that gets past (1) stores nothing new. `approx_row_count()` also now
clamps Postgres's `reltuples = -1` (never-analyzed table) to 0.

**Data usage and retention review (2026-12-20).** What actually reads the
big tables: daily bars (Feature Engineering filters `timeframe ==
"1Day"`; every strategy's `bars_as_of` defaults to it); quotes only over
the last 5 days (Reconciler `spread_fraction`, Portfolio Manager's hedge
check) or 2 days (Feature Engineering). **Nothing reads `trades` or any
intraday bar timeframe** -- trades were collected for trade-based
features that `Core/Feature_Engineering/README.md` says are not
implemented. The user chose to keep trades and all intraday bars for now.
Quotes were cut to 12-17/12-18 only. With trades kept, there wasn't room
for an in-place `VACUUM FULL`, so the kept rows were exported (`COPY ...
TO STDOUT | gzip`), the table truncated, and the rows reloaded. Lesson:
streaming a multi-GB `COPY FROM STDIN` through `kubectl exec -i` drops
with `i/o timeout` partway and leaves orphaned server-side COPYs blocking
each other. Copy the files onto the PVC (`/data/reload`) and load them
inside the pod with `COPY stg FROM PROGRAM 'gunzip -c ...'` plus
`INSERT ... ON CONFLICT (_observation_id) DO NOTHING`, which makes any
retry idempotent. There is still **no automatic quotes retention**: each
quotes backfill adds ~7-9GB per trading day across 168 symbols, so trim
old quotes by hand after any quotes backfill.

**No paper trades since ~2026-12-16: daily-bar reads too slow
(diagnosed 2026-12-20).** Symptom: Reconciler logs `reconciler cycle
failed: timed out` every cycle, so Risk Management never gets a snapshot
and stays unready (503 `/health/ready`), nothing is approved, and Execution
Engine has nothing to place. Cause: `observations_bars`' only index was
`(symbol, timestamp)`, but each symbol has ~550 intraday rows (1Min/5Min/
...) per `1Day` bar, so every `timeframes=["1Day"]` read (Reconciler,
Feature Engineering, every strategy's `bars_as_of`) fetches all intraday
rows from disk to keep a few hundred: 2 symbols took 43.7s against the
Reconciler's 45s client timeout. Those reads pile up in `pg_stat_activity`
on `BufferIO`/`DataFileRead`. Fix: a `(symbol, timeframe, timestamp)` index
(`postgres_backend.py` schema init). On the live 39M-row table, build it by
hand with `CREATE INDEX CONCURRENTLY` **before** deploying any database
image that contains it: otherwise `ensure_index` builds it at startup,
non-concurrently, on 39M rows, which locks writes and outlasts the 150s
startup probe, so `unified-db` crash-loops. **Done 2026-12-20 23:48 UTC**
(`CREATE INDEX CONCURRENTLY`, 38 min, 1.46GB). A 2-symbol 1Day read went
from 43.7s to 1ms. Reconciler cycles succeed again and Risk Management is
ready. While the index was building, the old slow reads still piled up and
`unified-db` failed its liveness probe 3 times; that stopped once the index
was valid. Its last phase ("waiting for old snapshots") waits for every
query that started before it, so it ends only once those slow reads drain.
**Execution Engine was suspended 2026-12-11 → 2026-12-21.** The Alpaca paper
account held July positions and orders the engine hadn't placed.
`reconcile()` flags every broker order in `GET /v2/orders?status=all` that
isn't in its own ledger, and filled orders stay in that history forever, so
closing positions via the API can never clear it. While suspended, it
appended a "suspend" audit row every ~6s (128k rows), and `/health/ready`
(an `async def`) re-verified that whole hash chain synchronously on every
probe. That blocked the event loop, `/health/live` timed out, and the pod
restarted about hourly (~244 restarts).
Fixed 2026-12-21:
- Probe/suspend fix deployed as `algot-execution-engine@sha256:84ab2d1f…`.
- Switched to a fresh paper account (account number `PA31W3LO1`). New
  key/secret/account-id rotated in Vault (`algot-alpaca-api-key`,
  `-secret-key`, `-account-id`, shared with live ingestion and the
  daily-bars CronJob) and in the local `Data/Data_Ingestion/.env`, then
  `vault-secrets.sh sync` + `sync-core` and a rollout restart of
  execution-engine, reconciler and data-ingestion.
- First reconcile recorded `initial_cash` 100000, and
  `POST /v1/controls/resume` succeeded.
`ALPACA_ACCOUNT_ID` must be the account's UUID (`/v2/account` `id`), not the
`PA…` account number. Rotate keys only for the specific secrets, not via
`vault-secrets.sh push`: `push` re-sends every secret from local `.env`
files and can overwrite others with stale local values.

### Point-in-time data model — the sharp edge
Every row has both `timestamp` (when the thing happened) and `ingested_at`
(when *this system* learned it). Point-in-time reads
(`/v1/datasets/{dataset}/point-in-time`) filter `ingested_at <= as_of`
specifically so a backtest/feature computation can't see information it
wouldn't really have had yet — this is the whole mechanism that keeps
CatalystDrift's earnings-surprise logic, QualityCompound's financial
restatements, etc. free of look-ahead bias. `Core/Feature_Engineering`'s
README spells out the same rule explicitly (bars available D+1, financial
statements need `filed_date < as_of`, etc.).

**The failure mode to know about**: if a writer doesn't supply `ingested_at`
per record, the server defaults it to wall-clock `now()`
(`market_data_db/unified.py`'s `_prepared_table`). For a *backfill* (writing
years-old history in one burst), that stamps everything as "ingested right
now," which makes every point-in-time query for any `as_of` before today
return nothing — the data is present but invisible. The backfill client
(`Data/Data_Ingestion/Backfill/backfill_engine/market_db_client.py`) fixes
this by defaulting each record's `ingested_at` to its own `timestamp`
before writing. If you see a backtest with zero trades and a dead-flat
equity curve, suspect this before suspecting the strategy — check whether
`ingested_at` values cluster around a single recent wall-clock time instead
of spreading across the data's real date range. Already-written rows can be
repaired in place (no re-backfill needed) with a one-off
`UPDATE observations_<table> SET ingested_at = timestamp WHERE source =
'backfill'`, but DuckDB allows only one writer, so the StatefulSet must be
scaled to 0 first.

### CI/CD layering
`monorepo-pipeline.yml` is the dispatcher: it detects affected services on
PRs/pushes and requires every selected service's gate plus the system
integration gate. `reusable-ci.yml`/`reusable-docker-build.yml`/
`reusable-container-security.yml`/etc. are shared steps parameterized by
`service`. `infrastructure-validate`, `kubernetes-validate`,
`kubernetes-security`, and `database-migration-validate` are the
credential-free gates (no secret, no OCI call, safe for fork PRs);
`kubernetes-security`'s most authoritative check is a server-side admission
dry-run against a throwaway `kind` cluster namespace labelled `restricted`.
Image builds are scanned with trivy (fails on any HIGH/CRITICAL CVE *with a
released fix*; unfixed findings are tracked in `docs/ci-cd/ARCHITECTURE.md`)
and signed with cosign against a Vault-held key, verified against the
committed `deployment/security/cosign.pub` — `deploy-data-platform.sh`
re-verifies the signature before applying anything and refuses an unsigned
image.

### Infra notes
- OCI free tier only (`freeform-tags.cost-tier: always-free` on the
  cluster) — small nodes (2 vCPU/~11GiB each), so resource requests in
  manifests are deliberately tight; see `infrastructure/terraform/policies/free-tier`.
- The cluster's public API endpoint IP can change across rebuilds; don't
  assume `~/.kube/config` is current — regenerate with
  `deployment/scripts/setup-kubeconfig.sh` (writes to
  `~/.kube/algot-oke.config`, short-lived exec credential via the OCI CLI,
  no long-lived token on disk).
- Only one backfill Job is allowed active at a time
  (`run-backfill.sh`/`run-group-backfill.sh` enforce this) — concurrent
  historical downloads would compete with live ingestion for node CPU and
  blow through provider (Alpaca/LSE) rate limits.
- Several sessions may share this repo and the live cluster at once — check
  for other active jobs/pods before destructive or shared-state changes.

## Working rules

### Ship fixes, don't just describe them
When a bug is found and fixed in code that is already running (a live
Deployment, an in-flight Job), "fixed" is not done until it's deployed and
any already-running instance of the broken behavior is actually replaced:
- Rebuild and deploy the affected image(s) right away, not as a follow-up.
- A fix deployed to a Deployment does **not** retroactively apply to an
  already-running Job — Jobs keep whatever image they started with. If a
  Job is actively exhibiting the bug (e.g. stuck in a multi-hour retry), kill
  it and restart it with the fixed image rather than leaving it to run out
  the old, broken behavior.
- Killing/restarting a running Job is a destructive action and needs the
  user's go-ahead first (per this repo's shared-cluster rule above) — ask,
  don't silently let a known-broken run continue on the assumption that
  "the fix is deployed" already covers it.

### If a service/module has no tests, that's a gap to fix, not a gap to report around
"Completely tested" means every service and module that has real logic has
a test suite exercising it — not just the ones that already happen to have
one. Before reporting testing as done:
- Check each touched (or claimed-covered) module for an existing test file.
  If there isn't one, write one before saying anything is tested — don't
  settle for running whatever suites already exist and calling that
  "complete."
- This applies to operational/glue scripts too (CLI entrypoints, group/
  backfill driver scripts, seed scripts), not just library code — if it has
  branching logic, it needs a test, even if it's normally invoked by a
  human or a Job rather than imported.

### Test completely before saying something is done
Do not tell the user a change is ready, or ask them to deploy/commit/approve
it, until it has actually been run and verified — not just written, not just
plausible from reading the code:
- Run the real test suite for every service touched (not a subset chosen for
  speed) and show the pass/fail result, not a summary that omits it.
- For anything that can't be covered by unit tests (a live API's real
  response shape, a multi-hour job actually completing, a cluster-level
  network/build condition), say explicitly that it hasn't been exercised yet
  — do not imply it's covered because the surrounding code is.
- "The code looks right" and "I tested it" are different claims. Only make
  the second one when it's true.
- If time/cost makes full end-to-end verification impractical before
  reporting progress, say exactly what was and wasn't verified instead of
  rounding up to "done."

### Image builds / deploys
Once an image is fully built and deployed to Oracle (OCI/OKE), clean up:
- Locally: remove the build's own leftovers (buildx builder, temp build
  namespace resources, dangling local images from the build).
- On Oracle: remove/untag the old image digest that was deployed previously
  (the one the new image replaced) from the registry, and confirm no running
  pod/Job on the cluster is still pinned to it.

Don't leave both the old and new image sitting around after a successful
deploy — clean up as the last step of the build-and-deploy flow, not a
separate "someone will get to it" task.

### Keep this file (and the docs it points at) current as you go
This file, and the READMEs/DEPLOYMENT.md files it describes, are guidance
for whoever (human or Claude) picks this repo up next — including you,
later in a context-compacted session. Treat a stale fact here the same as
a bug: fix it in the same piece of work that made it stale, not as a
follow-up someone else does later.
- When you deploy new infra (a new Deployment/CronJob/NetworkPolicy, a
  renamed service, a changed URL or port, a new namespace), update the
  relevant section of this file before ending your turn — not just when the
  user separately asks for a documentation pass.
- When you find and fix a bug whose root cause wasn't obvious from the code
  (a silent timeout, a label/selector mismatch, a contract drift between
  two services), write down the symptom and the cause here, briefly, so the
  next session recognizes it immediately instead of re-diagnosing it from
  scratch.
- When you discover that an existing doc describes something the cluster no
  longer does (or never did the way the doc says), say so in this file at
  minimum (a one-line "known stale" pointer), even if you don't have budget
  to rewrite that doc itself in the same turn.
- Prefer a short, dated note ("as of 2026-12-15, ...") over a confident
  timeless claim for anything that depends on live cluster state — it will
  go stale regardless; a date lets the next reader judge whether to trust
  it or re-check.

## Installed skills

These are the Claude Code skills available in this environment and what
each is for:

- **artifact-design** — design guidance/fundamentals to load before writing
  any published Artifact page.
- **artifact-diagramming** — how to draw a legible, mechanism-accurate
  inline-SVG diagram inside an Artifact.
- **artifact-capabilities** — reference for runtime capabilities (live data,
  persistence, connectors, device access) an Artifact page can declare.
- **commit-commands:commit** — create a git commit.
- **commit-commands:commit-push-pr** — commit, push, and open a PR.
- **commit-commands:clean_gone** — delete local git branches/worktrees whose
  remote branch is gone.
- **code-review** — review a diff/PR/branch for correctness bugs at a chosen
  effort level; supports `--comment`, `--fix`, `--max-findings`, and an
  `ultra` multi-agent cloud mode.
- **simplify** — review changed code for reuse/simplification/efficiency
  and apply the fixes (not a bug hunt).
- **security-review** — security review of the pending changes on the
  current branch.
- **ship-local (ship)** — commit, push, open a PR, review and fix it, then
  babysit it (CI/conflicts/comments) until merged or closed; user-triggered
  only.
- **steward** — babysit an already-open PR (CI/conflicts/comments) until
  merged or closed, without reviewing the code first; user-triggered only.
- **init** — generate/update this file.
- **claude-approvals** — guidance for creating/editing
  `.claude/approvals.yml` auto-merge policies and their classifiers.
- **fewer-permission-prompts** — scan past transcripts and propose a
  read-only Bash/MCP allowlist for `.claude/settings.json`.
- **update-config** — configure the Claude Code harness itself (hooks,
  permissions, env vars) via `settings.json`.
- **keybindings-help** — customize `~/.claude/keybindings.json`.
- **loop** — run a prompt/slash-command on a recurring or self-paced
  interval.
- **schedule** — create/manage cloud scheduled tasks (cron or one-off).
- **claude-api** — reference for the Claude API/Anthropic SDK (models,
  pricing, tool use, caching, etc.).
- **quantitative-research** — third-party (community) systematic-trading
  research persona: backtesting methodology, alpha validation, factor
  models, statistical arbitrage, walk-forward analysis. Use for
  `Strategies/` work.
- **strategy-critique** — third-party (community) adversarial review of a
  trading strategy: tries to find why it will blow up (edge rationale,
  capacity/scaling, failure modes, hidden risks, operational readiness).
  Use before scaling up capital on a `Strategies/` strategy or when a
  backtest looks "too good."
- **claude-in-chrome** — drive the Claude-in-Chrome browser extension.
- **run** — launch/drive this project's app to see a change working (falls
  back to generic patterns per project type since there's no app-launch
  skill specific to this repo yet).
- **plugin-authoring** — build/modify Claude Code mods (panels, slash
  commands, hooks on tool calls).
- **ponytail / ponytail-audit / ponytail-review / ponytail-debt /
  ponytail-gain / ponytail-help** — "smallest complete change" mode and its
  companion audit/review/debt-ledger/savings/help reports.
- **unslop** — de-AI-ify a vibecoded UI (spacing, color, icons, copy, type,
  layout, motion).
- **dataviz** — reference for building any chart/graph/dashboard
  consistently (palette, form heuristic, interaction rules).
- **design / design-system / banner-design / ui-styling / ui-ux-pro-max /
  slides** (ui-ux-pro-max plugin) — visual design, design tokens, brand
  identity, banners, shadcn/Tailwind UI, and HTML slide decks.
- **brand** — brand voice/visual identity/messaging frameworks.
- **anthropic-skills:docs / docx / xlsx / pptx / pdf** — create/edit
  documents, Word files, spreadsheets, slide decks, and PDFs respectively,
  per the file-format/intent rules each one documents.
- **anthropic-skills:google-workspace** — create/edit Google Docs/Sheets/
  Slides/Drive files via the Google connector.
- **anthropic-skills:deep-research** — multi-source research synthesized
  into a narrative report (spawns research subagents).
- **anthropic-skills:built-in-browser / chrome-browser / computer-use** —
  use Claude's in-app browser pane, the Chrome extension, or full desktop
  control, respectively.
- **anthropic-skills:morning** — render or schedule the user's morning
  brief.
- **anthropic-skills:import-memory** — import a memory export from another
  AI assistant into Claude's memory.
- **anthropic-skills:skill-creator** — create, edit, or benchmark skills.
- **claude_ai_Atlassian_MCP:\*** (assess-release, before-you-start,
  catch-up, decision-trace, dependency-map, how-it-works, organize-space,
  spec-to-backlog, teamwork-graph-context, whos-the-expert,
  atlassian-design) — Jira/Confluence/Teamwork-Graph-backed reports
  (release readiness, prior-art checks, catch-up briefs, decision tracing,
  dependency mapping, code-behavior explanations, etc.), plus Atlassian
  Design System styling guidance.
- **claude-code-guide** — answers questions about Claude Code itself, the
  Agent SDK, the Claude API, or Claude Tag (Claude in Slack).
