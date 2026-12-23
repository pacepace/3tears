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
  pool, the scrape drivers' own client).
- `threetears.object_store.EncryptedObjectStore.aclose()` passes through to the inner store when it has `aclose`.
- `threetears.interfaces.media.ClosableObjectStore`: a separate Protocol, not a method on `ObjectStore`, because five
  test fakes declare parity with `ObjectStore` and `FilesystemObjectStore` holds nothing to close.
- Tests: `packages/backup/tests/unit/test_engine_aclose.py` (a real `S3ObjectStore` and aiohttp session against a local
  S3 listing), `packages/object-store/tests/unit/test_encrypted.py`.

## Consumer note
Nothing to change. scriob closes its own `S3ObjectStore` handle at shutdown today; on 0.101.0 it can build the engine
with `owns_store=True` and call `engine.aclose()` instead.
