---
schema: 1
type: fix
scope: backup-globals-own-database
date: 2026-12-22
title: The globals dump connects to the dsn's own database
---
`pg_dumpall` and `ysql_dumpall` ignore the database in `--dbname` and connect to `postgres`, then `template1`,
unless `--database` names one. A backup role with LOGIN, CREATEDB and pg_read_all_data but no CONNECT on either got
rc=1 on Postgres 17.12, and `ClusterBackup.create_backup` failed at its first step.

- `threetears.backup.drivers`: both drivers' `dump_globals_argv` pass `--database=<the dsn's database>`, parsed from
  a URI (path, or `dbname` query parameter) or `key=value` conninfo, never expanded. No database in the dsn, or a
  name libpq would expand as a connection string (`=`, or a `postgres://` / `postgresql://` prefix): argv unchanged.
  `ysql_dumpall --help` (yugabytedb/yugabyte:2026.1.1.2-b9) lists `-l, --database=DBNAME`, the same option.
- `threetears.backup.verify.make_temp_db_provisioner`: optional `template`, quoted as an identifier.
- `BackupConfig.excluded_databases`: optional exact names (tuple or list; anything else is refused) a cluster backup
  leaves out, logged at WARNING and recorded in `BackupManifest.excluded_databases` (absent reads as empty). Not
  automatic: an unconnectable database is still recorded failed unless named.
- Tests: `packages/backup/tests/unit/test_drivers.py`, `test_verify.py`, `test_cluster_snapshot.py`; integration case
  in `packages/backup/tests/integration/test_cluster_partial_failure.py` with a role lacking CONNECT on `postgres`
  and `template1`.

## Consumer note
Nothing to change. A host whose backup role may connect only to its own databases names every other database in
`excluded_databases`, or each is recorded failed and the set is incomplete.
