"""Backfill groups: the Alpaca/LSE OHLCV path (standard), LSE-only spot
bars (lse_spot), and LSE-only macro yield series (lse_yield). Each module
here queries market_data_db's REFERENCE dataset for its own assigned
symbols via backfill_engine.registry rather than hardcoding a symbol list.

These ship inside the ingestion image (installed as part of the
backfill-engine wheel, see Backfill/pyproject.toml's [project.scripts]),
so running a group backfill as a Kubernetes Job is just overriding the
container command to one of market-backfill-standard / -lse-spot /
-lse-yield / -full / -seed-registry -- no script needs to be copied into
a pod first.
"""
