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
The connection string's password wins over a caller's `PGPASSWORD`, as libpq's own order had it, and an empty
password hands the tool nothing (an empty user-info one is left as given; an empty last parameter or pair is kept,
every earlier password taken out). A URI is split by libpq's rules (`conninfo_uri_parse_options`): the user info
ends at the first `@` before any `/`, the host list at the first `/` or `?` outside brackets, and `#` is nothing
special, so a password holding `?`, `#`, `[` or `]` unencoded is taken out, where `urllib.parse.urlsplit` cut it into
a query or fragment or raised `Invalid IPv6 URL` (review rev-20261224T024037Z-ac0bdb0c R-1). The conninfo parser moved
from `drivers` unchanged (private), and `dsn_database` replaces `drivers._dsn_database`, so the globals dump reads a DSN's
database by the same rules (it raised on a bracketed password or an IPv6 host list before this change, and read
`+` as a space, which libpq never does). A live test connects a real psql, over scram, as a role whose password
holds all four characters unencoded.

Tests start real children through `stream_stdout` and `feed_stdin` and read each child's own `/proc/self/cmdline`,
for every driver command (dump, restore, globals, SQL replay, both drivers); with the strip removed 12 of them fail.

## Consumer note
Nothing to change. A deployment that hands the password through `env=` (`PGPASSWORD`) with a password-free DSN
behaves as before.
