# AlgoT Signal Aggregator

Independent internal service. It journals strategy signals and mature observed
outcomes on its own SQLite PVC; the market-data lake is never used for operational
state. It has no broker connection, capital allocation, risk approval, or order API.

## Interfaces

All `/v1/*` endpoints require `X-API-Key: $AGGREGATOR_API_KEY`.

- `POST /v1/signals`: `SignalV1` in `signal_aggregator/contracts.py`.
- `POST /v1/signals/legacy`: existing strategy JSONL record from
  `strategy_common.daemon._publish`; deterministic ID and expiry are added.
  The optional file bridge below consumes those records directly from the
  existing persistent strategy volume.
- `POST /v1/market-context`: latest symbol liquidity and regime observation.
  Context can fill missing liquidity for ranking; regime-specific history must
  itself have sufficient observed outcomes or ranking abstains.
- `POST /v1/outcomes`: one realized, horizon-matured observation per signal.
  This is a trusted research/evaluation input, not inferred from forecasts.
- `PUT /v1/strategies/{name}/availability`: availability control.
- `GET /v1/opportunities`: ranked, explained opportunities plus exclusions.
- `GET /v1/evaluation`: rolling strategy hit rate and degradation summary.
- `/health/live`, `/health/ready`, `/metrics`: public cluster probes.

A v1 signal needs `contract_version`, `signal_id`, `strategy`, `symbol`, `action`,
`emitted_at`, `expires_at`, `horizon_days`, `confidence`, and `provenance`.
`expected_return`, `risk`, `estimated_cost`, and `liquidity_usd` are nullable.
Missing cost, risk, or liquidity causes an abstention during ranking. Set
`AGGREGATOR_ALLOWED_SYMBOLS` to a maintained comma-separated universe for
semantic symbol rejection; the schema always rejects malformed symbols. The
existing strategy JSONL format lacks liquidity, which the market reader fills
from observed 20-bar average dollar volume when configured. `expected_return`
is displayed as a claim only; ranking uses observed realized returns. The
strategy-produced confidence is calibrated in a ±0.1 bin using matured,
non-backtest outcomes. No observations means no opportunity.

Ranking uses the lower 95% confidence bound of observed mean directional
return, subtracts estimated transaction cost, divides by horizon volatility,
and scales by Wilson lower hit-rate bound and remaining signal lifetime.
At least 30 observations per strategy and confidence bin are required by
default. Contradictory directions for the same symbol are suppressed. For
same-side signals, strategies with insufficient paired history or absolute
historical return correlation above the configured threshold count as one
confirmation. Historical outcomes and scoring are point-in-time relative to
request time; supplied outcome timestamps must be truthful and horizon-matured.

## Operations

Configuration is in `.env.example`. Supply the API key as a Kubernetes Secret
`algot-aggregator-keys/aggregator-api-key` and
`algot-aggregator-keys/database-api-key`, then mount a dedicated RWO PVC at
`/data`. The Deployment uses one replica and Recreate strategy because SQLite
has one writer. Back up the PVC with SQLite's online backup API or a consistent
volume snapshot. Restart recovers signals, outcomes, availability, and prior
snapshots from the SQLite WAL. Run:

```bash
python -m pip install -e 'Core/Signal_Aggregator[dev]'
python -m pytest -q Core/Signal_Aggregator/tests
python Core/Signal_Aggregator/benchmarks/bench_rank.py
```

The image name is `algot-signal-aggregator`; the CI pipeline builds AMD64 and
ARM64 candidates and scans the AMD64 candidate. Manifests are prepared for
`algot-core` but intentionally have no deploy job. They have not been applied
on Oracle.

**Before enabling any strategy for paper trading**, check the 2026-12-11
readiness assessment (Confluence: "AlgoT — Paper Trading Readiness
Assessment", Jira AT-33): MomentumResidual and AdaptiveTrend's own PBO
(probability-of-backtest-overfitting) diagnostics reported ≈0.92 and ≈0.78
respectively, meaning their own validation tooling assesses a high chance
their backtested edge isn't real. A fresh deployment of this service starts
every strategy `available` by default (`store.available()` returns `True`
when no row exists), so disable those two explicitly before going live:

```bash
curl -X PUT "$AGGREGATOR_URL/v1/strategies/MomentumResidual/availability" \
  -H "X-API-Key: $AGGREGATOR_API_KEY" -d '{"available": false}'
curl -X PUT "$AGGREGATOR_URL/v1/strategies/AdaptiveTrend/availability" \
  -H "X-API-Key: $AGGREGATOR_API_KEY" -d '{"available": false}'
```

Re-enable only after they've been re-validated on fresh out-of-sample data —
this review does not consider that call, it only disables the two strategies
whose own diagnostics flagged them.

## Automatic strategy and market-data bridge

The service worker can read the five existing JSONL filenames from a read-only
mounted signal directory (`AGGREGATOR_SIGNAL_DIR`). It stores inode and byte
offset per file in the operational SQLite database; replay after a crash is
idempotent. It ignores incomplete trailing lines until the writer finishes,
then advances past valid or invalid complete lines. The optional
`docker-compose.bridge.yml` mounts the current Strategies Compose named volume
as read-only, alongside a separate aggregator state volume. Set the API and
market database keys in `.env`; this local bridge uses the existing host
port-forward on `18001` and serves the aggregator only on `127.0.0.1:18080`.
No strategy process needs changing. The Kubernetes Deployment does not mount
this local Docker volume; native API producers or a cluster relay are needed
when strategies are moved to Kubernetes.

With `MARKET_DATA_DB_URL` and `MARKET_DATA_DB_API_KEY`, the worker reads only
point-in-time bars and corporate actions from the unified database HTTP API.
For each matured entry signal it takes the strategy's as-of closing bar and
its Nth subsequent trading bar, where N is the expected holding period.
It waits for the following UTC midnight before using an end bar and skips
intervals with any corporate action, since stored bars are unadjusted. It
records the observed gross return as a live outcome; a missing bar or market
API failure leaves the signal unevaluated for retry. It also computes 20-bar
average dollar volume for current symbols from complete, recent bars and
stores that as liquidity context. No observed price is fabricated or written
to the analytical market database. The worker uses the same separate SQLite
volume as the HTTP service and resumes after restart. A durable rotating cursor
prevents older, unresolvable signals from starving later outcomes.

The local 1,000 calibrated-opportunity benchmark took 0.264 seconds on 3 December 2026.
