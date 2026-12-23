---
schema: 1
type: fix
scope: backup-engine-aclose
date: 2026-12-23
title: A backup engine closes the object store it owns
---
`BackupEngine` and `ClusterBackup` held their store privately, inside an `EncryptedObjectStore`, and neither had an
`aclose()`. An app that built an engine over an `S3ObjectStore` could not close the store's aiobotocore client through
it, so each build left an aiohttp session open ("Unclosed client session"), reported by scriob.

- `threetears.backup`: `BackupEngine` and `ClusterBackup` take `owns_store=False` and gain `aclose()`. Owned, the
  store is closed once; a second `aclose()` closes nothing. Not owned (the default), the store is the caller's, the
  convention for a handed-in resource across 3tears (`BigQueryL3Backend(owns_client=False)`, the asyncpg driver's own
  pool, the scrape drivers' own client). Closed, either engine refuses every store call with `EngineClosedError`, because
  an `S3ObjectStore` reopens a client on its next request and nothing would close it. Both share
  `threetears.backup.store.EngineStore` for the store, its close and the refusal.
- `threetears.object_store.EncryptedObjectStore.aclose()` passes through to the inner store when it has `aclose`.
- `threetears.enforcement.epoch_discipline`: an object store's `delete_many(keys)` (one argument, no keyword) is not a
  row delete; every L3 backend's `delete_many` takes a table and `max_rows`. The gate matched the name alone, and two
  waivers excused object-store calls; both are removed. `delete_many_returning`, unwatched until now, is watched; its
  one call (`SchemaBackedCollection._delete_rows_returning`, `delete_rows`' body) is a listed write-path primitive.
- `threetears.interfaces.media.ClosableObjectStore`: a separate Protocol, not a method on `ObjectStore`, because five
  test fakes declare parity with `ObjectStore` and `FilesystemObjectStore` holds nothing to close.
- Tests: `packages/backup/tests/unit/test_engine_aclose.py` (a real `S3ObjectStore` and aiohttp session against a local
  S3 listing), `packages/object-store/tests/unit/test_encrypted.py`.

## Consumer note
scriob changes at its 0.101.0 relock. In its pushed code (develop `f992ef2`, chore/3tears-0.101 `d88e511`),
`build_backup_engine` (`server/src/scriob_server/backup/store.py`) builds an `S3ObjectStore` as a local and returns only
the `BackupEngine`; `build_backup_runner`, `build_restore_tester` and `build_disaster_recovery` each build one engine
through it at app start. Each engine's store is never closed: one aiohttp session left open per engine per app start,
plus one per build in tests and scripts. At the relock: pass `owns_store=True` in `build_backup_engine`, and
`await engine.aclose()` for each engine at shutdown. A call on a closed engine now raises `EngineClosedError`.

14-eng-ai-bot: nothing to change. Its hub backup engine is retired (`be6eb0a07`), and nothing on its develop builds
`BackupEngine` or `ClusterBackup`.
