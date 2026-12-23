"""A backup engine closes the object store it owns, once, leaves one it was only handed open, and refuses once closed.

Each engine built over an ``S3ObjectStore`` it could not close left an aiohttp session behind ("Unclosed client
session"). These build the engines over a real ``S3ObjectStore``, a real aiobotocore client and aiohttp session,
against a local server answering S3's listing, so the session the store opens is the one a deployment opens.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path
from typing import Any
from uuid import UUID

import aiohttp
import pytest
from aiohttp import web
from pydantic import SecretStr

from threetears.backup.cluster import ClusterBackup
from threetears.backup.config import BackupConfig
from threetears.backup.drivers import PostgresDriver
from threetears.backup.engine import BackupEngine
from threetears.backup.store import EngineClosedError
from threetears.object_store.filesystem import FilesystemObjectStore
from threetears.object_store.s3 import S3ObjectStore

#: an empty ListObjectsV2 answer: what a bucket holding no backups returns
_EMPTY_LISTING = (
    b'<?xml version="1.0" encoding="UTF-8"?>'
    b'<ListBucketResult xmlns="http://s3.amazonaws.com/doc/2006-03-01/">'
    b"<Name>backups</Name><KeyCount>0</KeyCount><MaxKeys>1000</MaxKeys><IsTruncated>false</IsTruncated>"
    b"</ListBucketResult>"
)


async def _list_bucket(request: web.Request) -> web.Response:
    return web.Response(body=_EMPTY_LISTING, content_type="application/xml")


@pytest.fixture
async def endpoint() -> AsyncIterator[str]:
    app = web.Application()
    app.router.add_route("GET", "/{tail:.*}", _list_bucket)
    runner = web.AppRunner(app)
    await runner.setup()
    site = web.TCPSite(runner, "127.0.0.1", 0)
    await site.start()
    port = runner.addresses[0][1]
    yield f"http://127.0.0.1:{port}"
    await runner.cleanup()


class _CountedS3ObjectStore(S3ObjectStore):
    """a real S3 store that counts its closes."""

    def __init__(self, **kwargs: Any) -> None:
        super().__init__(**kwargs)
        self.closes = 0

    async def aclose(self) -> None:
        self.closes += 1
        await super().aclose()


def _store(endpoint: str) -> _CountedS3ObjectStore:
    return _CountedS3ObjectStore(endpoint_url=endpoint, access_key="AKIATEST", secret_key="secret", bucket="backups")


def _config(*, allow_delete: bool = False) -> BackupConfig:
    return BackupConfig(passphrase=SecretStr("pw"), encryption_work_factor=2**8, allow_delete=allow_delete)


async def _no_connect(dsn: str) -> Any:
    raise AssertionError("listing sets connects to no database")


@pytest.fixture
def sessions(monkeypatch: pytest.MonkeyPatch) -> list[aiohttp.ClientSession]:
    """every aiohttp session opened while the test runs: the ones aiobotocore opens under the store's client.

    A session left open is the one aiohttp warns of as "Unclosed client session" when it is collected, but a pooled
    connection's timers keep it from being collected while the loop runs, so its state is read here instead.
    """
    made: list[aiohttp.ClientSession] = []
    init = aiohttp.ClientSession.__init__

    def recording(self: aiohttp.ClientSession, *args: Any, **kwargs: Any) -> None:
        init(self, *args, **kwargs)
        made.append(self)

    monkeypatch.setattr(aiohttp.ClientSession, "__init__", recording)
    return made


async def test_an_engine_that_owns_its_store_closes_it_once(endpoint: str) -> None:
    store = _store(endpoint)
    engine = BackupEngine(_config(), store, PostgresDriver(), owns_store=True)
    assert await engine.list_backups() == []  # the request opened the store's kept client and its session

    await engine.aclose()
    await engine.aclose()

    assert store.closes == 1


async def test_an_engine_handed_its_store_leaves_it_open(endpoint: str) -> None:
    store = _store(endpoint)
    engine = BackupEngine(_config(), store, PostgresDriver())
    assert await engine.list_backups() == []

    await engine.aclose()

    assert store.closes == 0
    await store.aclose()


async def test_a_closed_engine_leaves_no_session_open(endpoint: str, sessions: list[aiohttp.ClientSession]) -> None:
    engine = BackupEngine(_config(), _store(endpoint), PostgresDriver(), owns_store=True)
    assert await engine.list_backups() == []
    assert len(sessions) == 1
    assert not sessions[0].closed

    await engine.aclose()

    assert sessions[0].closed


async def test_an_engine_handed_its_store_leaves_the_session_to_the_caller(
    endpoint: str, sessions: list[aiohttp.ClientSession]
) -> None:
    store = _store(endpoint)
    engine = BackupEngine(_config(), store, PostgresDriver())
    assert await engine.list_backups() == []

    await engine.aclose()
    assert not sessions[0].closed

    await store.aclose()
    assert sessions[0].closed


async def test_a_cluster_backup_that_owns_its_store_closes_it_once(
    endpoint: str, sessions: list[aiohttp.ClientSession]
) -> None:
    store = _store(endpoint)
    backup = ClusterBackup(_config(), store, _no_connect, owns_store=True)
    assert await backup.list_manifests() == []

    await backup.aclose()
    await backup.aclose()

    assert store.closes == 1
    assert len(sessions) == 1
    assert sessions[0].closed


async def test_a_cluster_backup_handed_its_store_leaves_it_open(endpoint: str) -> None:
    store = _store(endpoint)
    backup = ClusterBackup(_config(), store, _no_connect)
    assert await backup.list_manifests() == []

    await backup.aclose()

    assert store.closes == 0
    await store.aclose()


async def test_closing_an_engine_over_a_store_with_nothing_to_close(tmp_path: Path) -> None:
    engine = BackupEngine(_config(), FilesystemObjectStore(tmp_path), PostgresDriver(), owns_store=True)

    await engine.aclose()
    await engine.aclose()

    with pytest.raises(EngineClosedError, match="BackupEngine is closed"):
        await engine.list_backups()


async def test_a_closed_engine_refuses_and_opens_no_session(
    endpoint: str, sessions: list[aiohttp.ClientSession]
) -> None:
    """after its close, an S3 store would open a new client on the next request, and nothing would close that one."""
    engine = BackupEngine(_config(allow_delete=True), _store(endpoint), PostgresDriver(), owns_store=True)
    assert await engine.list_backups() == []
    await engine.aclose()

    with pytest.raises(EngineClosedError, match="BackupEngine is closed"):
        await engine.list_backups()
    with pytest.raises(EngineClosedError):
        await engine.create_backup("postgresql://src/db")
    with pytest.raises(EngineClosedError):
        await engine.restore_into("postgresql://tmp/verify", "backups/x.enc")
    with pytest.raises(EngineClosedError):
        await engine.apply_retention()
    with pytest.raises(EngineClosedError):
        await engine.delete_backup("backups/x.enc")

    assert len(sessions) == 1
    assert sessions[0].closed


async def test_an_engine_handed_its_store_refuses_once_closed(endpoint: str) -> None:
    store = _store(endpoint)
    engine = BackupEngine(_config(), store, PostgresDriver())
    await engine.aclose()

    with pytest.raises(EngineClosedError):
        await engine.list_backups()
    assert store.closes == 0
    await store.aclose()


async def test_a_closed_cluster_backup_refuses_and_opens_no_session(
    endpoint: str, sessions: list[aiohttp.ClientSession]
) -> None:
    backup = ClusterBackup(_config(), _store(endpoint), _no_connect, owns_store=True)
    assert await backup.list_manifests() == []
    await backup.aclose()

    with pytest.raises(EngineClosedError, match="ClusterBackup is closed"):
        await backup.list_manifests()
    with pytest.raises(EngineClosedError):  # closed, not ManifestNotFoundError: the set may be there
        await backup.get_manifest(UUID("019b4a6e-0000-7000-8000-000000000000"))

    assert len(sessions) == 1
    assert sessions[0].closed
