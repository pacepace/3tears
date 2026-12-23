"""Unit tests for BackupEngine — orchestration over a real filesystem store + a fake driver.

The store is a real :class:`FilesystemObjectStore`, so encryption (by construction) and gzip
genuinely round-trip to disk; the driver is faked so no database is needed. The pg/yuga dump tools
are proven separately in the integration tier.
"""

from __future__ import annotations

from collections.abc import AsyncIterator, Mapping
from datetime import UTC, datetime
from pathlib import Path
from uuid import UUID

import pytest
from pydantic import SecretStr

from threetears.backup import engine as engine_module
from threetears.backup.config import BackupConfig
from threetears.backup.drivers import DbDumpDriver
from threetears.backup.engine import BackupEngine, DeleteNotAllowedError
from threetears.object_store.filesystem import FilesystemObjectStore


class _FakeDriverBase(DbDumpDriver):
    def __init__(self, payload: bytes = b"DUMP-PAYLOAD-CONTENTS") -> None:
        self.payload = payload
        self.restored: bytes | None = None
        self.restored_dsn: str | None = None

    def dump_argv(self, dsn: str, *, snapshot: str | None = None) -> list[str]:
        return ["true"]

    def restore_argv(self, dsn: str) -> list[str]:
        return ["true"]

    def dump(
        self,
        dsn: str,
        *,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        snapshot: str | None = None,
    ) -> AsyncIterator[bytes]:
        # Matches the production signature deliberately: a fake that keeps the OLD shape swallows
        # the snapshot silently, so every test that goes through it proves the pre-change
        # behaviour while reading like it covers the new one.
        return self._emit()

    async def _emit(self) -> AsyncIterator[bytes]:
        yield self.payload[:5]
        yield self.payload[5:]

    async def restore(
        self,
        dsn: str,
        source: AsyncIterator[bytes],
        *,
        env: Mapping[str, str] | None = None,
        timeout: float | None = None,
        copy_rows_per_transaction: int | None = None,
    ) -> None:
        buf = bytearray()
        async for chunk in source:
            buf += chunk
        self.restored = bytes(buf)
        self.restored_dsn = dsn


class FakePlainDriver(_FakeDriverBase):
    name = "fakeplain"
    compressed = False  # engine will gzip


class FakeCompressedDriver(_FakeDriverBase):
    name = "fakecomp"
    compressed = True  # engine skips gzip


def _config(**kw: object) -> BackupConfig:
    kw.setdefault("encryption_work_factor", 2**8)  # keep scrypt cheap for the suite
    return BackupConfig(passphrase=SecretStr("pw"), **kw)  # type: ignore[arg-type]


def _engine(tmp_path: Path, driver: DbDumpDriver, **cfg: object) -> BackupEngine:
    return BackupEngine(_config(**cfg), FilesystemObjectStore(tmp_path), driver, env={"scrypt": "fast"})


@pytest.mark.asyncio
async def test_create_then_restore_round_trip_plain(tmp_path: Path) -> None:
    driver = FakePlainDriver(payload=b"hello-database-dump" * 50)
    engine = _engine(tmp_path, driver)

    record = await engine.create_backup("postgresql://src/db")
    await engine.restore_into("postgresql://tmp/verify", record.key)

    assert driver.restored == driver.payload  # decrypt -> gunzip -> driver got the original
    assert driver.restored_dsn == "postgresql://tmp/verify"
    # what landed on disk is ciphertext, and the key marks it gzipped + encrypted
    on_disk = (tmp_path / record.key).read_bytes()
    assert on_disk.startswith(b"3TB1")
    assert driver.payload not in on_disk
    assert record.key.endswith(".fakeplain.dump.gz.enc")
    assert record.size_bytes > 0


@pytest.mark.asyncio
async def test_compressed_driver_skips_gzip_suffix(tmp_path: Path) -> None:
    driver = FakeCompressedDriver(payload=b"already-compressed-archive")
    engine = _engine(tmp_path, driver)

    record = await engine.create_backup("postgresql://src/db")
    await engine.restore_into("postgresql://tmp/verify", record.key)

    assert driver.restored == driver.payload
    assert record.key.endswith(".fakecomp.dump.enc")  # no .gz


@pytest.mark.asyncio
async def test_list_backups_newest_first_with_key_timestamps(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FakePlainDriver())
    r1 = await engine.create_backup("dsn", when=datetime(2026, 7, 1, 3, 0, tzinfo=UTC))
    r2 = await engine.create_backup("dsn", when=datetime(2026, 7, 9, 3, 0, tzinfo=UTC))
    r3 = await engine.create_backup("dsn", when=datetime(2026, 7, 5, 3, 0, tzinfo=UTC))

    listed = await engine.list_backups()

    assert [r.key for r in listed] == [r2.key, r3.key, r1.key]  # newest first
    assert listed[0].created_at == datetime(2026, 7, 9, 3, 0, tzinfo=UTC)  # parsed from the key


@pytest.mark.asyncio
async def test_apply_retention_requires_allow_delete(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FakePlainDriver(), allow_delete=False)
    await engine.create_backup("dsn")
    with pytest.raises(DeleteNotAllowedError):
        await engine.apply_retention()


@pytest.mark.asyncio
async def test_apply_retention_prunes_beyond_the_policy(tmp_path: Path) -> None:
    engine = _engine(
        tmp_path,
        FakePlainDriver(),
        allow_delete=True,
        retention_daily=1,
        retention_weekly=1,
        retention_monthly=2,
    )
    # three mid-month backups (none on the 1st/Sunday); monthly=2 keeps the two newest months.
    keep_jul = await engine.create_backup("dsn", when=datetime(2026, 7, 15, tzinfo=UTC))
    keep_jun = await engine.create_backup("dsn", when=datetime(2026, 6, 17, tzinfo=UTC))
    drop_may = await engine.create_backup("dsn", when=datetime(2026, 5, 20, tzinfo=UTC))

    decision = await engine.apply_retention()

    assert {r.key for r in decision.delete} == {drop_may.key}
    surviving = {r.key for r in await engine.list_backups()}
    assert surviving == {keep_jul.key, keep_jun.key}


@pytest.mark.asyncio
async def test_plan_retention_is_non_destructive(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FakePlainDriver(), retention_daily=1, retention_weekly=1, retention_monthly=1)
    await engine.create_backup("dsn", when=datetime(2026, 7, 7, tzinfo=UTC))
    await engine.create_backup("dsn", when=datetime(2026, 7, 8, tzinfo=UTC))

    decision = await engine.plan_retention()

    assert len(decision.delete) == 1  # would prune one
    assert len(await engine.list_backups()) == 2  # but nothing was deleted


@pytest.mark.asyncio
async def test_delete_backup_guard_and_success(tmp_path: Path) -> None:
    guarded = _engine(tmp_path, FakePlainDriver(), allow_delete=False)
    record = await guarded.create_backup("dsn")
    with pytest.raises(DeleteNotAllowedError):
        await guarded.delete_backup(record.key)

    allowed = BackupEngine(_config(allow_delete=True), FilesystemObjectStore(tmp_path), FakePlainDriver())
    await allowed.delete_backup(record.key)
    assert await allowed.list_backups() == []


@pytest.mark.asyncio
async def test_two_backups_in_one_millisecond_are_two_objects(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A key cut from the head of a uuid7 is its timestamp, so a second backup overwrote the first.

    The stamp is to the second and the uuid7's leading hex to the millisecond: two backups taken in
    one millisecond (two schedulers, a retry racing its original) named ONE object, and the second
    silently replaced the first.
    """
    same_millisecond = iter(
        [UUID("019470a8-b5c3-7def-8123-456789abcdef"), UUID("019470a8-b5c3-7a01-9fed-cba987654321")]
    )
    monkeypatch.setattr(engine_module, "uuid7", lambda: next(same_millisecond))
    engine = _engine(tmp_path, FakePlainDriver())
    when = datetime(2026, 7, 1, 3, 0, tzinfo=UTC)

    first = await engine.create_backup("dsn", when=when)
    second = await engine.create_backup("dsn", when=when)

    assert first.key != second.key
    assert len(await engine.list_backups()) == 2
    assert (await engine.list_backups())[0].created_at == when, "the stamp still leads the key"


class _RecordingStore(FilesystemObjectStore):
    """a real filesystem store that records every key it is asked to delete."""

    def __init__(self, root: Path) -> None:
        super().__init__(root)
        self.deleted: list[str] = []

    async def delete(self, key: str) -> None:
        self.deleted.append(key)
        await super().delete(key)


def _recording_engine(tmp_path: Path, **cfg: object) -> tuple[BackupEngine, _RecordingStore]:
    store = _RecordingStore(tmp_path)
    return BackupEngine(_config(**cfg), store, FakePlainDriver(), env={"scrypt": "fast"}), store


@pytest.mark.asyncio
async def test_plan_retention_eligible_none_is_the_unchanged_plan(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FakePlainDriver(), retention_daily=1, retention_weekly=1, retention_monthly=1)
    for day in (6, 7, 8):
        await engine.create_backup("dsn", when=datetime(2026, 7, day, tzinfo=UTC))

    assert await engine.plan_retention(eligible=None) == await engine.plan_retention()
    assert (await engine.plan_retention()).not_judged == ()


@pytest.mark.asyncio
async def test_apply_retention_keeps_the_verified_backup_after_failed_nights(tmp_path: Path) -> None:
    """Failed nights newer than the last verified backup must not push it out, nor be pruned themselves."""
    engine, store = _recording_engine(
        tmp_path, allow_delete=True, retention_daily=2, retention_weekly=1, retention_monthly=1
    )
    older_verified = await engine.create_backup("dsn", when=datetime(2026, 7, 1, tzinfo=UTC))
    verified = await engine.create_backup("dsn", when=datetime(2026, 7, 2, tzinfo=UTC))
    failed = [await engine.create_backup("dsn", when=datetime(2026, 7, day, tzinfo=UTC)) for day in (3, 4, 5)]

    decision = await engine.apply_retention(eligible=[older_verified.key, verified.key])

    assert {r.key for r in decision.keep} == {older_verified.key, verified.key}
    assert decision.delete == ()
    assert {r.key for r in decision.not_judged} == {r.key for r in failed}
    assert store.deleted == [], "retention deleted nothing: every verified backup is kept, no failed one is judged"
    surviving = {r.key for r in await engine.list_backups()}
    assert surviving == {older_verified.key, verified.key} | {r.key for r in failed}


@pytest.mark.asyncio
async def test_apply_retention_deletes_only_judged_backups_outside_the_policy(tmp_path: Path) -> None:
    engine, store = _recording_engine(
        tmp_path, allow_delete=True, retention_daily=1, retention_weekly=1, retention_monthly=1
    )
    stale_verified = await engine.create_backup("dsn", when=datetime(2026, 7, 6, tzinfo=UTC))
    stale_failed = await engine.create_backup("dsn", when=datetime(2026, 7, 7, tzinfo=UTC))
    newest_verified = await engine.create_backup("dsn", when=datetime(2026, 7, 8, tzinfo=UTC))
    newest_failed = await engine.create_backup("dsn", when=datetime(2026, 7, 9, tzinfo=UTC))

    decision = await engine.apply_retention(eligible={stale_verified.key, newest_verified.key})

    assert [r.key for r in decision.delete] == [stale_verified.key]
    assert store.deleted == [stale_verified.key], "the store was asked to delete the judged one alone"
    surviving = {r.key for r in await engine.list_backups()}
    assert surviving == {newest_verified.key, stale_failed.key, newest_failed.key}


@pytest.mark.asyncio
async def test_apply_retention_with_empty_eligible_deletes_nothing(tmp_path: Path) -> None:
    engine, store = _recording_engine(
        tmp_path, allow_delete=True, retention_daily=1, retention_weekly=1, retention_monthly=1
    )
    for day in (6, 7, 8):
        await engine.create_backup("dsn", when=datetime(2026, 7, day, tzinfo=UTC))

    decision = await engine.apply_retention(eligible=[])

    assert decision.keep == () and decision.delete == ()
    assert len(decision.not_judged) == 3
    assert store.deleted == []
    assert len(await engine.list_backups()) == 3


@pytest.mark.asyncio
async def test_plan_retention_ignores_an_eligible_key_naming_no_backup(tmp_path: Path) -> None:
    engine = _engine(tmp_path, FakePlainDriver(), retention_daily=1, retention_weekly=1, retention_monthly=1)
    older = await engine.create_backup("dsn", when=datetime(2026, 7, 7, tzinfo=UTC))
    newer = await engine.create_backup("dsn", when=datetime(2026, 7, 8, tzinfo=UTC))

    decision = await engine.plan_retention(eligible=[older.key, newer.key, "backups/2026/06/01/gone.enc"])

    assert [r.key for r in decision.keep] == [newer.key]
    assert [r.key for r in decision.delete] == [older.key]
    assert decision.not_judged == ()


@pytest.mark.asyncio
async def test_apply_retention_refuses_a_string_eligible_before_deleting(tmp_path: Path) -> None:
    engine, store = _recording_engine(
        tmp_path, allow_delete=True, retention_daily=1, retention_weekly=1, retention_monthly=1
    )
    await engine.create_backup("dsn", when=datetime(2026, 7, 7, tzinfo=UTC))
    newer = await engine.create_backup("dsn", when=datetime(2026, 7, 8, tzinfo=UTC))

    with pytest.raises(TypeError, match="not one str"):
        await engine.apply_retention(eligible=newer.key)
    assert store.deleted == []
