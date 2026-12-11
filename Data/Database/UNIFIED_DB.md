# Unified database deployment record

**Status (30 November 2026):** the unified DuckDB service is running on Oracle. Live ingestion writes to it. The retired Parquet and SQLite database, its old Kubernetes Services and schedules, its on-volume files, six OCI backup objects, and its unused local Docker volume were removed after verification.

## Migration and data integrity

The migration committed 850,862 source Parquet files and 6,047,134 physical observations: 1,010,318 bars, 233,289 trades, and 4,803,527 quotes. The other eight datasets had no source rows. The migration ledger reports matching source and migrated counts for every dataset. The old SQLite audit, coverage, and schema history were copied into the unified file.

The old lake is no longer mounted or queried. The unified file retains original observations, including exact duplicates and superseded corrections. Read-time deduplication and point-in-time queries use those retained versions.

## Tests and backups

The Oracle integration Job passed authentication, storage status, migration reconciliation, writes, reads, deduplication, point-in-time queries, latest values, and gap detection. The current unified database suite passes 6 tests; the deployment verifier passes 22 checks after removal of the retired services.

The first OCI backup, `database/unified/unified-20261130T120114Z-scheduled-20261130T120109Z.duckdb` (843,067,392 bytes), was downloaded and opened read-only. It contained all 850,862 ledger files, 6,047,134 migrated observations, and the copied SQLite metadata. A second verified remote backup was made immediately before removal of the old copies. A third backup, `database/unified/unified-20261130T203258Z-scheduled-20261130T203253Z.duckdb` (843,067,392 bytes), captured subsequent live writes and passed remote size verification. Weekly backups are enabled for Sunday 02:45 UTC; the first scheduled run is still pending.

During cutover, Alpaca historical IEX returned zero trades, quotes, and bars for each subscribed symbol (AAPL, MSFT, TSLA) between Sunday 23:00 and Monday 12:00 UTC. A Friday AAPL control query returned 2,844 trades in 30 minutes, confirming the historical endpoint worked.

After cleanup, the Oracle monitor reported the database healthy and the volume at 2.4 GiB used of 79 GiB (4%). The protected PVC and PV retain their original Kubernetes names to preserve the existing block-volume binding.

## Local strategies

The local strategies container is still disconnected from Oracle's private ClusterIP Service. The proposed persistent host tunnel was rejected by automatic approval review because it changes the host network boundary. No tunnel was installed and the strategy URL was not changed. Installing the tunnel and switching the URL require explicit approval.
