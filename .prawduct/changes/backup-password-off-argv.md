---
schema: 1
type: fix
scope: backup-password-off-argv
date: 2026-12-24
title: No backup tool is started with a password on its command line
---
Raised by scriob (a ranch deploy agent's finding): `PostgresDriver` and `YugabyteDriver` built every tool's
command with the whole DSN as `--dbname`, password included, so for the length of a backup, verify or restore the
application role's password sat in the pod's process list (`ps`, `/proc/<pid>/cmdline`, any process-listing tool).

The fix sits at the one place every tool is started, `process._spawn`: each `--dbname` value (separate or
`--dbname=`) has its password taken out by `threetears.backup.conninfo.without_password`, and the password goes to
the child as `PGPASSWORD`, which only the child's own user can read. A URI's user-info password and its `password`
query parameter (the query's wins, as libpq applies it last) are both taken, percent-decoded; a key=value string is
written again without its `password` pair. A string naming none, or one libpq cannot read whole, is left as given.
The connection string's password wins over a caller's `PGPASSWORD`, as libpq's own order had it. `conninfo_pairs`
moved from `drivers` to `conninfo` unchanged, so the globals dump's database read and the password split parse alike.

Tests start real children through `stream_stdout` and `feed_stdin` and read each child's own `/proc/self/cmdline`,
for every driver command (dump, restore, globals, SQL replay, both drivers); with the strip removed 12 of them fail.

## Consumer note
Nothing to change. A deployment that hands the password through `env=` (`PGPASSWORD`) with a password-free DSN
behaves as before.
