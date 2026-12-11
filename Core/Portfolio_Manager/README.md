# AlgoT Portfolio Manager

Independent, non-executing portfolio proposal service in `algot-core`. It reads the Signal Aggregator's version 1 opportunities, point-in-time market bars and features, and dated asset metadata. Its only write to another trading service is `POST /v1/proposals` to Risk Management. No broker credentials or order route exist.

## Interfaces

All `/v1` routes require `X-API-Key: $PORTFOLIO_API_KEY`. Timestamps are timezone-aware UTC. Unknown JSON fields and unsupported contract versions are rejected.

| Route | Caller / purpose |
|---|---|
| `POST /v1/account/reconcile` | Execution/account service posts authoritative cash, positions, P&L, permissions and `report_id` |
| `POST /v1/assets/metadata` | Data steward posts dated symbol class, sector, factor loadings and source |
| `POST /v1/rebalances` | Signal consumer or scheduler requests `signal`, `threshold`, or `scheduled` rebalance with unique `request_id`, `as_of`, method and sizing |
| `GET /v1/proposals/{id}` | Read risk status and full decision evidence |
| `POST /v1/executions` | Execution service reports unique, approved fill ID for ledger reconciliation |
| `GET /v1/portfolio` | Cash, reserve, positions, observed valuation and P&L |
| `GET /v1/allocations/history` | Durable proposal snapshots |
| `GET /health/live`, `/health/ready`, `/metrics` | Operations |

The Risk Management request has `contract_version=1`, `proposal_id`, `created_at`, `expires_at`, `request`, `account_report_id`, `account_version`, `orders`, `portfolio`, `risk_required=true`, and `execution_authorized=false`. Every order has a stable `idempotency_id`. Risk must answer with matching `proposal_id`, `decision_id`, `contract_version=1`, `status` (`approved`, `rejected`, `pending`), and `reasons`. A network failure or invalid reply leaves the proposal `pending_risk` in a durable retry outbox. Neither an approved proposal nor a fill report instructs this service to submit an order.

## Math and safeguards

- Use only complete daily bars before the decision day, fetched with point-in-time ingestion snapshots. Cash dividends are included in total-return estimates; split-contaminated windows, extreme returns, stale bars, missing features, and insufficient aligned history are rejected. Opportunity expected return is a weighted average of the aggregator's empirically calibrated contributions; independent returns are never added together or synthesized from confidence.
- Estimate covariance with oracle approximating shrinkage (OAS), then floor eigenvalues to keep the matrix positive definite. Reconstruct the small covariance matrix with an explicit contraction to avoid ARM64 emulation BLAS anomalies. SLSQP solves mean-variance (`λwᵀΣw/2 − μᵀw + costs`), minimum variance, inverse risk budget risk parity, and equal risk contribution. Costs apply to turnover. Failed or infeasible optimization returns `no_trade`.
- Six size caps: fixed fractional, inverse volatility, horizon risk budget, ADV liquidity, calibrated confidence, and quarter Kelly. Kelly requires at least 100 mature observations and a positive conservative net edge. Constraints cover cash, gross/net/beta, symbol, strategy, sector, class, factor, ADV, and turnover. Final rounded positions are revalidated; tiny trades are omitted.
- A SPY short hedge is considered only with account short permission, explicit SPY permission, broker-reported SPY tradability in `broker_tradable_symbols`, a borrow rate, dated SPY ETF metadata, aligned returns, point-in-time features and a valid observed bid/ask. Hedge cost includes the spread and borrow. Proposal evidence records pre/post beta and estimated beta reduction; `GET /v1/portfolio` compares the latest planned beta with current observed position beta when valid features exist. These are exposure measurements, not realized hedge P&L.
- Rebalance jobs run at 14:00 UTC weekdays. Scheduled requests are gated by `PORTFOLIO_REBALANCE_INTERVAL_HOURS`; threshold requests require the configured allocation drift. The optimizer can produce partial trades under turnover and cash limits. Every proposal is tied to an account version; changes during optimization abort it, and a new authoritative account report supersedes active proposals. No-trade decisions are persisted under the same request ID. SQLite WAL, `BEGIN IMMEDIATE`, unique IDs and a single `Recreate` replica provide restart and concurrency protection.

## Configuration

All numeric limits use `PORTFOLIO_` plus the uppercase Settings field name. Important defaults: minimum cash 10%, symbol 5%, strategy 25%, sector 30%, class 80%, gross/net 90%, beta 0.7, turnover 20%, ADV participation 1%, minimum trade $25, 60 return observations, threshold 0.5%, 24 hour schedule. See `portfolio_manager/config.py` and `.env.example` for the full list. Set `PORTFOLIO_DB_PATH` to a dedicated persistent volume. Required secrets: `PORTFOLIO_API_KEY`, `AGGREGATOR_API_KEY`, `MARKET_DATA_DB_API_KEY`, `FEATURE_API_KEY`, and `RISK_API_KEY`; required URLs: `AGGREGATOR_URL`, `MARKET_DATA_DB_URL`, `FEATURE_URL`, and `RISK_URL`. No Alpaca secret is consumed.

## Verification

Run `python -m pytest Core/Portfolio_Manager/tests -q`, `python Core/Portfolio_Manager/benchmarks/bench_portfolio.py`, `ruff check --select E4,E7,E9,F --ignore E741 Core/Portfolio_Manager`, and `python deployment/scripts/validate-k8s-manifests.py kubernetes/portfolio`. The GitHub portfolio pipeline runs tests, lint, security scans, AMD64 and ARM64 image builds, SBOM, and the benchmark. The manifests are prepared only; Oracle deployment is intentionally deferred.
