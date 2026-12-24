"""The encrypted store a backup engine reads and writes through, and its end at the engine's ``aclose()``.

:class:`~threetears.backup.engine.BackupEngine` and :class:`~threetears.backup.cluster.ClusterBackup` both wrap the
store they are handed in an :class:`EncryptedObjectStore`, and both close it the same way: :class:`EngineStore` is
that wrapper with its close. Closed, it refuses every request with :class:`EngineClosedError`, owned store or not: an
``S3ObjectStore`` opens a client again on the next request after its ``aclose``, and nothing would close that one.
"""

from __future__ import annotations

from collections.abc import AsyncIterator

from threetears.interfaces.media import ObjectListing, ObjectStore
from threetears.object_store import EncryptedObjectStore

from threetears.backup.config import BackupConfig

__all__ = ["EngineClosedError", "EngineStore"]


class EngineClosedError(RuntimeError):
    """A backup engine was used after its ``aclose()``."""


class EngineStore:
    """An engine's encrypted store, which refuses every request once the engine is closed.

    :param store: the backend store the engine was handed; wrapped in encryption here
    :ptype store: ObjectStore
    :param config: the engine's config (the passphrase and the scrypt work factor)
    :ptype config: BackupConfig
    :param owns_store: whether :meth:`aclose` closes ``store``
    :ptype owns_store: bool
    :param engine: the engine's name, for the refusal
    :ptype engine: str
    """

    def __init__(self, store: ObjectStore, config: BackupConfig, *, owns_store: bool, engine: str) -> None:
        self._encrypted = EncryptedObjectStore(store, config.passphrase, scrypt_n=config.encryption_work_factor)
        #: what :meth:`aclose` closes: the wrapper, which closes ``store``, when the engine owns it; ``None`` once closed
        self._owned: EncryptedObjectStore | None = self._encrypted if owns_store else None
        self._engine = engine
        self._closed = False

    def _open(self) -> EncryptedObjectStore:
        """the encrypted store, while the engine is open.

        :return: it
        :rtype: EncryptedObjectStore
        :raises EngineClosedError: once :meth:`aclose` has run
        """
        if self._closed:
            raise EngineClosedError(f"{self._engine} is closed: build a new one to read or write backups")
        return self._encrypted

    async def aclose(self) -> None:
        """Refuse every request from now on, and close the handed-in store when the engine owns it, once.

        :return: nothing
        :rtype: None
        """
        self._closed = True
        owned, self._owned = self._owned, None
        if owned is not None:
            await owned.aclose()

    async def put(self, key: str, body: AsyncIterator[bytes], *, content_type: str, size: int | None = None) -> None:
        await self._open().put(key, body, content_type=content_type, size=size)

    def open_read(self, key: str) -> AsyncIterator[bytes]:
        return self._open().open_read(key)

    async def delete(self, key: str) -> None:
        await self._open().delete(key)

    async def delete_many(self, keys: list[str]) -> None:
        await self._open().delete_many(keys)

    def list_keys(self, prefix: str | None = None) -> AsyncIterator[str]:
        return self._open().list_keys(prefix)

    def list_entries(self, prefix: str | None = None) -> AsyncIterator[ObjectListing]:
        return self._open().list_entries(prefix)

    async def presigned_get_url(self, key: str, *, expires_in: int = 300) -> str:
        return await self._open().presigned_get_url(key, expires_in=expires_in)


#: static conformance guarantee: an engine reads and writes through it as through any store
_OBJECTSTORE_IMPL: type[ObjectStore] = EngineStore
