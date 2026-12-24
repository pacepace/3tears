"""Unit tests: ClusterBackup retention judges only the sets the caller names as verified.

A set's listing cannot tell one that restores from one that does not. After nights whose sets
failed verification, judging every listed set keeps the newest per slot, the unrestorable ones
included, and deletes older sets that restore. ``eligible`` names the sets retention may judge (by
``str(backup_id)``, the record key the plan already uses); every other set is left whole.

No database is needed: the sets are written straight into a real filesystem store through the same
encrypted store the cluster reads, and the store records every key it is asked to delete.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID, uuid7

import pytest
from pydantic import SecretStr

from threetears.backup.cluster import ClusterBackup
from threetears.backup.config import BackupConfig
from threetears.backup.manifest import BackupManifest, DatabaseDump, manifest_key
from threetears.backup.store import EngineStore
from threetears.object_store.filesystem import FilesystemObjectStore


class _RecordingStore(FilesystemObjectStore):
    """a real filesystem store that records every key it is asked to delete."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.deleted: list[str] = []

    async def delete(self, key: str) -> None:
        self.deleted.append(key)
        await super().delete(key)


async def _no_connect(dsn: str) -> object:
    raise AssertionError("retention must not connect to a database")


async def _one_chunk(data: bytes) -> AsyncIterator[bytes]:
    yield data


def _config(**kw: object) -> BackupConfig:
    kw.setdefault("encryption_work_factor", 2**8)  # keep scrypt cheap for the suite
    return BackupConfig(passphrase=SecretStr("pw"), **kw)  # type: ignore[arg-type]


class _Cluster:
    """a ClusterBackup over a recording store, plus a writer for sets in it."""

    def __init__(self, root: Path, **cfg: object) -> None:
        self.config = _config(**cfg)
        self.root = root
        self.store = _RecordingStore(root)
        self.cluster = ClusterBackup(self.config, self.store, _no_connect)  # type: ignore[arg-type]
        self._writer = EngineStore(self.store, self.config, owns_store=False, engine="test-seed")

    async def write_set(self, when: datetime) -> BackupManifest:
        """store one set -- a dump, the globals, then its manifest -- taken at ``when``."""
        backup_id = uuid7()
        root = f"{self.config.prefix}/{when:%Y/%m/%d}/{when:%Y%m%dT%H%M%SZ}-{backup_id.hex}"
        dump_key = f"{root}/app.postgres.dump.enc"
        globals_key = f"{root}/globals.sql.gz.enc"
        for key in (dump_key, globals_key):
            await self._writer.put(key, _one_chunk(b"payload"), content_type="application/octet-stream")
        manifest = BackupManifest(
            backup_id=backup_id,
            created_at=when,
            driver="postgres",
            databases=(DatabaseDump(database="app", key=dump_key, size_bytes=7, sha256="0" * 64),),
            globals_key=globals_key,
        )
        await self._writer.put(
            manifest_key(self.config.prefix, backup_id),
            _one_chunk(manifest.to_json()),
            content_type="application/json",
        )
        return manifest

    async def stored_keys(self) -> set[str]:
        """every object on disk, read past the recording store."""
        return {entry.key async for entry in FilesystemObjectStore(self.root).list_entries("")}


def _set_keys(config: BackupConfig, manifest: BackupManifest) -> set[str]:
    """every object one set stored."""
    keys = {dump.key for dump in manifest.databases} | {manifest_key(config.prefix, manifest.backup_id)}
    if manifest.globals_key is not None:
        keys.add(manifest.globals_key)
    return keys


def _ids(manifests: list[BackupManifest]) -> set[str]:
    return {str(m.backup_id) for m in manifests}


def _day(day: int) -> datetime:
    return datetime(2026, 7, day, 3, 0, tzinfo=UTC)


@pytest.mark.asyncio
async def test_plan_retention_eligible_none_is_the_unchanged_plan(tmp_path: Path) -> None:
    c = _Cluster(tmp_path, retention_daily=1, retention_weekly=1, retention_monthly=1)
    for day in (6, 7, 8):
        await c.write_set(_day(day))

    unset = await c.cluster.plan_retention()

    assert await c.cluster.plan_retention(eligible=None) == unset
    assert unset.not_judged == ()
    assert len(unset.keep) == 1 and len(unset.delete) == 2


@pytest.mark.asyncio
async def test_failed_nights_keep_the_verified_sets_and_prune_none_of_the_failed(tmp_path: Path) -> None:
    c = _Cluster(tmp_path, allow_delete=True, retention_daily=2, retention_weekly=1, retention_monthly=1)
    verified = [await c.write_set(_day(day)) for day in (1, 2)]
    failed = [await c.write_set(_day(day)) for day in (3, 4, 5)]
    before = await c.stored_keys()

    judged_all = await c.cluster.plan_retention()
    assert _ids(verified) <= {r.key for r in judged_all.delete}, "the defect: judging every set prunes the verified"

    decision = await c.cluster.apply_retention(eligible=_ids(verified))

    assert {r.key for r in decision.keep} == _ids(verified)
    assert decision.delete == ()
    assert {r.key for r in decision.not_judged} == _ids(failed)
    assert c.store.deleted == []
    assert await c.stored_keys() == before


@pytest.mark.asyncio
async def test_an_unjudged_set_never_occupies_a_slot(tmp_path: Path) -> None:
    c = _Cluster(tmp_path, retention_daily=1, retention_weekly=1, retention_monthly=1)
    older = await c.write_set(_day(7))
    verified = await c.write_set(_day(8))
    failed = await c.write_set(_day(9))  # newer, same week and month: a slot taken here pushes the 8th out

    decision = await c.cluster.plan_retention(eligible=_ids([older, verified]))

    assert [r.key for r in decision.keep] == [str(verified.backup_id)]
    assert [r.key for r in decision.delete] == [str(older.backup_id)]
    assert [r.key for r in decision.not_judged] == [str(failed.backup_id)]


@pytest.mark.asyncio
async def test_apply_retention_deletes_only_judged_sets_outside_the_policy_whole(tmp_path: Path) -> None:
    c = _Cluster(tmp_path, allow_delete=True, retention_daily=1, retention_weekly=1, retention_monthly=1)
    stale_verified = await c.write_set(_day(6))
    stale_failed = await c.write_set(_day(7))
    newest_verified = await c.write_set(_day(8))
    newest_failed = await c.write_set(_day(9))
    before = await c.stored_keys()

    decision = await c.cluster.apply_retention(eligible=_ids([stale_verified, newest_verified]))

    assert [r.key for r in decision.delete] == [str(stale_verified.backup_id)]
    assert set(c.store.deleted) == _set_keys(c.config, stale_verified), "the store deleted that set alone, whole"
    assert c.store.deleted[-1] == manifest_key(c.config.prefix, stale_verified.backup_id), "manifest last"
    assert await c.stored_keys() == before - _set_keys(c.config, stale_verified)
    assert _ids(await c.cluster.list_manifests()) == _ids([stale_failed, newest_verified, newest_failed])


@pytest.mark.asyncio
async def test_empty_eligible_deletes_no_set(tmp_path: Path) -> None:
    c = _Cluster(tmp_path, allow_delete=True, retention_daily=1, retention_weekly=1, retention_monthly=1)
    sets = [await c.write_set(_day(day)) for day in (6, 7, 8)]
    before = await c.stored_keys()

    decision = await c.cluster.apply_retention(eligible=())

    assert decision.keep == () and decision.delete == ()
    assert {r.key for r in decision.not_judged} == _ids(sets)
    assert c.store.deleted == []
    assert await c.stored_keys() == before


@pytest.mark.asyncio
async def test_an_eligible_id_naming_no_set_is_ignored(tmp_path: Path) -> None:
    c = _Cluster(tmp_path, retention_daily=1, retention_weekly=1, retention_monthly=1)
    older = await c.write_set(_day(7))
    newer = await c.write_set(_day(8))
    gone = str(UUID("019470a8-b5c3-7def-8123-456789abcdef"))

    decision = await c.cluster.plan_retention(eligible=_ids([older, newer]) | {gone})

    assert [r.key for r in decision.keep] == [str(newer.backup_id)]
    assert [r.key for r in decision.delete] == [str(older.backup_id)]
    assert decision.not_judged == ()


@pytest.mark.asyncio
async def test_a_string_eligible_is_refused_before_any_set_is_deleted(tmp_path: Path) -> None:
    c = _Cluster(tmp_path, allow_delete=True, retention_daily=1, retention_weekly=1, retention_monthly=1)
    await c.write_set(_day(7))
    newer = await c.write_set(_day(8))

    with pytest.raises(TypeError, match="not one str"):
        await c.cluster.apply_retention(eligible=str(newer.backup_id))
    assert c.store.deleted == []


@pytest.mark.asyncio
async def test_a_uuid_eligible_is_refused_before_any_set_is_deleted(tmp_path: Path) -> None:
    # delete_set takes a UUID, so a caller may hand UUIDs here; none equals a set's str record key.
    c = _Cluster(tmp_path, allow_delete=True, retention_daily=1, retention_weekly=1, retention_monthly=1)
    older = await c.write_set(_day(7))
    newer = await c.write_set(_day(8))

    with pytest.raises(TypeError, match="must be str"):
        await c.cluster.apply_retention(eligible=[older.backup_id, newer.backup_id])  # type: ignore[list-item]
    assert c.store.deleted == []
