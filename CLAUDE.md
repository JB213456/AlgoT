# CLAUDE.md

This file provides guidance to Claude Code (claude.ai/code) when working with code in this repository.

## Repository shape

This is a monorepo for a trading platform ("AlgoT") deployed to a small OCI
(Oracle Cloud) free-tier Kubernetes cluster. Only a few parts have real
source today:

- `Data/Database` — the market data store (`market_data_db` package +
  `server/` FastAPI app). Everything reads/writes through its HTTP API.
- `Data/Data_Ingestion` — `Live/live_ingestion` (continuous Alpaca live
  ingestion), `Backfill/backfill_engine` (historical backfill CLI/groups,
  Alpaca + "London Strategic Edge"/LSE providers), `ingestion_runtime`
  (glue/runtime for the above). Packaged together into one `ingestion`
  Docker image (`Data/Data_Ingestion/Dockerfile`).
- `Core/Feature_Engineering` — independent point-in-time feature service,
  reads only the database's HTTP API. Deployed to `algot-core` and running.
  `Core/Portfolio_Manager`, `Core/Execution_Engine`, `Core/Risk_Management`
  and `Core/Signal_Aggregator` also have complete, tested source and their
  own CI pipelines (`portfolio-pipeline.yml` etc., wired to the same
  reusable CI/security/docker-build workflows as every other service) —
  but as of the 2026-12-11 paper-trading readiness audit none of the four
  has ever been deployed to the cluster or committed to git (`git status`
  still shows them `??` untracked), so their pipelines have real test
  coverage but zero run history. All of `Monitoring/*` remains an empty
  placeholder — no Prometheus/Grafana/Alloy/Loki/Alertmanager exists
  anywhere in the cluster.
- `Strategies/` — a **separate, privately-excluded nested git repo**
  (`.gitignore`: `/Strategies/`, "the entire tree is intentionally
  excluded"). Five signal-generation strategies (CatalystDrift,
  MomentumResidual, LiquidityReversion, QualityCompound, AdaptiveTrend) plus
  a `common` package (`strategy_common`: contracts, cost model, point-in-time
  data access, backtest/walk-forward harness). Containerized together
  (`Strategies/docker-compose.yml`, image `algot/strategies:latest`,
  container `algot-strategies`) as **signal generation only** — it writes
  `Signal` records to `/data/signals/*.jsonl`; it never places an order and
  has no broker connectivity. No paper-trading or execution layer exists
  anywhere in this repo yet.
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
Every observation is retained, including exact duplicates and later
corrections; deduplication happens only at read time via `dedup=
"exact"|"canonical"|None` (canonical collapses across `provider`, exact
doesn't).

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
