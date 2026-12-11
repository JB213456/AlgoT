# AlgoT Feature Engineering

Independent Python package and internal HTTP service. It reads only the unified
`market-data-db` API, stores derived snapshots in a small SQLite cache, and
never writes or duplicates raw market data. The image is
`algot-feature-engineering`; manifests target `algot-core`. It was deployed to
the Oracle ARM64 cluster on 1 December 2026 by signed image digest.

## Run and use

```bash
cd Core/Feature_Engineering
python3 -m venv .venv
.venv/bin/python -m pip install -e '.[dev]'
set -a; . ./.env; set +a
.venv/bin/uvicorn feature_engineering.api:app --host 127.0.0.1 --port 8080
```

The database key and feature key must be different secrets. `FEATURE_API_KEY`
authenticates `/v1/*`; `/health/live`, `/health/ready`, and `/metrics` are
unauthenticated for probes. `/metrics` uses Prometheus text format. The service
does not connect to Alpaca or London Strategic Edge.

```bash
curl -H "X-API-Key: $FEATURE_API_KEY" -H 'Content-Type: application/json' \
  -d '{"symbols":["AAPL"],"as_of":"2026-11-30T00:00:00Z", "ingestion_snapshot":"2026-11-30T00:00:00Z", "features":["return_1d","beta_126","relative_volume_20"]}' \
  http://127.0.0.1:8080/v1/features/compute
```

`GET /v1/catalogue` lists definitions, dependencies, and availability policy.
`POST /v1/features/history` accepts the same body plus an ordered `dates` list
(up to 31 per request). `POST /v1/options/observed-surface` accepts `symbol`,
`as_of`, and `ingestion_snapshot`; it returns only observed stored contract IV
points from matching provider, contract, and timestamp rows in the preceding
seven days. Missing coverage returns an empty `points` list and a reason.
There is no strike interpolation or synthesized volatility surface. The Python
interface is:

```python
from datetime import datetime, timezone
from feature_engineering import FeatureEngine, FeatureRequest, MarketDataClient

reader = MarketDataClient("http://market-data-db-unified:8001", "database-key")
engine = FeatureEngine(reader)
result = engine.compute(FeatureRequest(
    ("AAPL",), datetime(2026, 11, 30, tzinfo=timezone.utc),
    datetime(2026, 11, 30, tzinfo=timezone.utc),
    ("return_1d", "realized_vol_20"),
))
surface = engine.observed_iv_surface(
    "AAPL", datetime(2026, 11, 30, tzinfo=timezone.utc),
    datetime(2026, 11, 30, tzinfo=timezone.utc),
)
reader.close()
```

The explicit `ingestion_snapshot` freezes database revisions. `as_of` cuts
off source timestamps at the start of that UTC date. A daily bar stamped on
day D is considered available only from D+1 UTC. Thus a request dated D
uses completed bars through D-1. Earnings and actions with only a calendar
date follow the same conservative rule. Financial statements require
`filed_date < as_of`; late filed or restated rows cannot enter before their
ingestion snapshot. The service requires an active `reference` row as of the
requested date for every symbol, and returns null plus a reason otherwise.
Historical snapshots do not use today's membership. For newly backfilled
history, use a fixed snapshot after ingestion and understand that this
reconstructs historical event availability from timestamps; it cannot prove
when the provider first published each value.

## Feature catalogue, definition version 1.0.0

All rolling windows count **observations**, not calendar days. Unless stated,
the current observation is the latest completed daily bar. Estimates such as
beta, z-score, volatility, relative volume, and ADV use strictly preceding
observations. Missing values remain null; there is no forward filling.

| Family | Features | Formula or source |
| --- | --- | --- |
| Price and trend | `return_1d`, `log_return_1d`, `return_5d`, `return_21d`, `ma_20`, `ma_50`, `ema_20`, `momentum_63`, `momentum_252_21`, `rsi_14`, `trend_strength_20`, `trend_score_multi`, `trend_acceleration` | Raw close returns, moving averages, 14 day RSI, normalized 20 day price slope; 252 to 21 day skip momentum; volatility-scaled 21/63/126/252 day trend and 21 minus 126 day acceleration. |
| Statistics | `rolling_mean_20`, `rolling_variance_20`, `rolling_std_20`, `zscore_20`, `covariance_60`, `correlation_60`, `beta_126`, `residual_return`, `autocorrelation_20`, `skew_60`, `kurtosis_60`, `return_q05_60`, `return_q95_60`, `median_return_60`, `cross_sectional_rank` | Trailing daily returns; market model on 126 aligned prior returns; residual uses latest return and prior beta; rank is percentile of 63 day momentum among the active requested symbols. |
| Volatility | `realized_vol_20`, `historical_vol_60`, `downside_vol_20`, `volatility_regime`, `range_vol_20` | Annualized trailing return volatility, downside semideviation, percentile of trailing 20 day vol against prior 100 windows, Parkinson high low range estimator. |
| Liquidity | `volume`, `relative_volume_20`, `dollar_volume`, `adv_20`, `amihud_20`, `trade_count`, `bid_ask_spread_bps`, `quote_activity`, `estimated_cost_bps` | Daily activity; Amihud abs return per dollar volume; observed quote spread and half spread as a crossing cost floor. This is **not** an all-in transaction-cost estimate. |
| Relative | `market_relative_return`, `sector_relative_return` | Market uses same date SPY return; sector is unavailable until point-in-time sector membership exists. |
| Fundamental and event | `gross_profit_to_assets`, `roic_proxy`, `fcf_to_assets`, `accrual_quality`, `revenue_growth_yoy`, `revenue_growth_acceleration`, `earnings_surprise`, `earnings_surprise_pct`, `earnings_surprise_z`, `earnings_surprise_acceleration`, `revenue_surprise`, `revenue_surprise_z`, `earnings_car_3d`, `days_since_earnings`, `days_since_corporate_action`, `split_ratio`, `dividend_amount` | Filed statement XBRL tags, earnings estimate vs actual, prior-eight-report surprise z-scores with at least three observations, three completed-bar announcement CAR, and reported actions, only when present in the database. ROIC and FCF ratios are named proxies, not conventional NOPAT ROIC or market-cap FCF yield. |
| Options | `option_iv_atm`, `option_iv_term_slope` | Stored `options_greeks.implied_volatility` joined to stored contract quotes, nearest strike by expiry. Never inferred from underlying realized volatility. |

`sector_relative_return` is deliberately null: the current `reference` schema
has no point-in-time sector field. The database exposes quote, earnings,
statement, and option schemas, but a schema alone does not establish populated
coverage. Alpaca backfill currently supplies bars and options bars; its
historical quote and fundamental methods are unavailable. London Strategic
Edge supplies spot and yield bars, company profile records, corporate actions,
and an indicative option chain. Its historical quote feed is paid and not
used. Company profiles are not treated as XBRL statements. No proxy is used
for missing earnings, implied volatility, quote spreads, or sector membership.

Both Alpaca and LSE backfill request **raw, unadjusted bars**. A known split
within the trailing 252 observations invalidates price-derived features until
the window clears; those values are returned null with a split reason. Missing
corporate-action coverage cannot prove that no split occurred, so consumers
must inspect source coverage before trusting long-horizon raw-price features.
There is no complete survivorship-safe universe without historical reference
coverage; absence fails closed. Trades and options surface interpolation are
not implemented because the current stored data do not establish reliable
coverage for them. The observed option point endpoint reports only source rows
that exist in the database.

## Resource and operational bounds

Requests are capped at 100 symbols, 900 calendar days, and 250,000 input rows.
The cache key includes feature definition version, symbols, as-of time, and
ingestion snapshot. Cached records contain derived outputs only and can be
discarded. The ARM64 manifest requests 100m CPU and 256 MiB, limits at 500m
and 768 MiB, and uses a 256 MiB ephemeral cache volume. Readiness checks the
database `/health` endpoint. The namespace and network policies only permit
DNS and database egress.

## Oracle deployment

The signed ARM64 image is built and published with the shared
`deployment/scripts/build-arm64-images.sh feature-engineering` command. The
`deployment/scripts/deploy-features.sh` command verifies the image signature,
creates the `algot-core` namespace and Vault-backed secrets, applies the
network policies and manifests, and waits for rollout. Set `KUBECONFIG` to
the current OKE config and place the pinned security tools on `PATH` first.
The deployment is internal ClusterIP only.

On 1 December 2026 the deployed service passed live readiness and liveness,
authenticated catalogue and computation, history, observed-surface missing
coverage, Prometheus metrics, ClusterIP DNS, and invalid-future-request checks.
AAPL and SPY current-day requests produced non-null returns, beta, realized
volatility and relative volume from the Oracle market database. A two-symbol
request took 0.494 seconds on the new image's first call and 0.005 seconds
when cached. A bounded native ARM64 calculation of 63 definitions across 100
symbols and 380 daily bars took 2.354 seconds with 104 MiB peak process RSS.
Historical AAPL requests before its reference record returned null with
`no active point-in-time reference row`; historical reference coverage is
required before those dates can yield survivorship-safe features. The Oracle
database currently has AAPL and SPY reference rows from 30 November 2026;
its current seed data cannot establish earlier membership without guessing.
The deployed
pod was Ready with zero restarts. The cluster Metrics API was unavailable, so
live CPU and memory usage could not be read with `kubectl top`.

## Verification

`PYTHONPATH=Core/Feature_Engineering:Data/Database Data/Database/.venv/bin/python -m pytest -q Core/Feature_Engineering/tests`
passed **11 tests** on 1 December 2026. These cover the real temporary
unified DuckDB store through the feature HTTP client contract, source API contract,
trailing calculations, late ingestion exclusion, reference gating, unavailable
features, filed-statement period alignment, quote cost, split handling,
historical batch reuse, earnings event features, observed IV provider/snapshot
alignment, and derived-cache reuse. The bounded synthetic benchmark measured
**0.040 seconds / 385 KB peak Python allocation** for one symbol plus SPY, and
**2.514 seconds / 9.12 MB peak Python allocation** for 100 symbols plus SPY,
each with 380 bars. Peak process RSS was **147 MB** in the 100-symbol run.
Ruff, Actionlint, manifest policy validation, and an AMD64 Docker build/import
smoke test passed; the authenticated catalogue returned HTTP 200 from a local
container. The ARM64 image was later built and smoke-tested under emulation,
scanned with zero fixable high or critical findings, signed, attested and
deployed by immutable digest. The [Feature Engineering GitHub Actions run](https://github.com/JB213456/AlgoT/actions/runs/46683435768)
passed all seven jobs, including native ARM64 build/import, shared CI, security,
container scan, performance and quality gate. The deployed CI-validated digest
is `sha256:c5f75aef0af7bf10c87a2ebd25906ac213f31c166f21828995f681041d422154`.
