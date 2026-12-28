---
schema: 1
type: fix
scope: l1-full-volume-frees-space
date: 2026-12-24
title: An L1 on a full volume can delete again
---
Raised by a consumer's deployment test: a `SQLiteBackend` filled to 0 bytes free on a 64 MB `/dev/shm` refused
writes, as expected, and then refused every delete with the same `database or disk is full`, so the consumer's cull
loops could free nothing and the process was stuck until it restarted.

Reproduced on released 0.101.0 on a 32 MB volume. The file is a WAL database, so a delete appends frames to the WAL
and a checkpoint grows the database by the frames the WAL holds; both need free bytes. At 0 free, deletes,
`evict_keys` and `wal_checkpoint` in every mode (PASSIVE, RESTART, TRUNCATE) all raised. Two cures were tried and
dropped: checkpointing at full (refused), and a reserve file released at full (the delete after it ran, but the first
checkpoint took the released bytes into the database, where a file cannot put them back, so the second fill was
stuck again).

The fix keeps the database from growing into the last bytes of its volume, with SQLite's own page limit
(`PRAGMA max_page_count`, a connection's own setting, so each thread's connection takes the store's limit on its
next use). The limit is the pages held plus half of what the volume has free beyond the reserve
(`THREETEARS_L1_RESERVE_BYTES`, 8 MiB unless set; the WAL's size plus its kept size when that is more): half, because
a page written is in the WAL before it is in the database and holds bytes in both until the checkpoint. SQLite then
does the accounting: a write past the limit raises `database or disk is full`, a write that fits freed pages is
taken, a delete takes no new page and is never refused. `SQLiteBackend.hold_reserve` sets the limit as the file is
opened, the ledger's measure moves it every 30 s, and a refused write measures once more before it raises.

A reading of the volume on every write was the first design and was dropped: it put a file-system call on the write
path, which `l1_lru` keeps free of them, and made every L1-writing test read the host. The reading is the ledger's
instead (`L1Ledger.volume_free`), once a directory unless another store has a file there.

This bends one sentence of `l1_lru`'s docstring, "The L1 does not refuse a `KEEP` write", which now reads "The
budget does not refuse a `KEEP` write": the volume always refused one at 0 free, and now refuses it one reserve
sooner, so that removal still works.

Tests: `packages/core/tests/unit/cache/test_l1_volume_reserve.py` sets the reserve above any volume's free bytes, so
every growing write is inside it (5 of its 8 tests fail without the change). A volume that is really full cannot be
made in the unit suite; the before and after on a 32 MB tmpfs are in the CHANGELOG entry.

One existing test changed how it makes its full disk. `test_a_write_sqlite_rolled_back_itself_raises_its_own_error`
(`test_l1_backend.py`) set `max_page_count` on the pooled connection by hand; the limit is now the store's, and a
refused write that measures the volume again replaced the test's with the store's whenever the volume's free bytes
had moved, so the write was taken: it failed once in the first pool run of the core suite and passed on retry. It
now sets a reserve no volume's free bytes reach, which holds the store's own limit at the pages the file has. What
it asserts is unchanged.

Of the 81 tests in `test_l1_backend.py` and the new file, 8 read the host through the new code (the seven that open
an L1 in a directory of their own or first in their process, and one through the refused write's measure); the
other 73 stay cacheable on the pool.

## Consumer note
Nothing to change. An L1 volume gives 8 MiB less to rows than before. Set `THREETEARS_L1_RESERVE_BYTES=0` only where
something else guards the volume.
