"""Cluster backup sets — every database, the globals, and a manifest that proves coverage.

``BackupEngine`` backs up ONE database per call, which leaves two holes at cluster grain: databases
nobody remembered to list (an agent or tool that created its own is invisible to a hand-maintained
list), and cluster globals (roles, grants) that live outside every database and so outside every
per-database dump. :class:`ClusterBackup` closes both: it ENUMERATES the databases from the cluster
itself at backup time — coverage by construction, never by list — dumps each one plus the globals,
and writes a :class:`~threetears.backup.manifest.BackupManifest` recording the set's stable uuid7
id, its driver, and a per-table row inventory counted INSIDE the snapshot each dump was taken
under, so the manifest describes the bytes it names rather than the database beside them.

The manifest is written last, so its existence asserts a complete set. Restores resolve the driver
FROM the manifest (:func:`~threetears.backup.drivers.driver_by_name`) — the format that wrote a
dump is the only format that can read it back, and trusting the restoring process's own driver is
how a gzipped plain-SQL dump ends up fed to ``pg_restore``.

A DUMP AND A SCHEMA CHANGE IN ONE DATABASE CAN COLLIDE. The dump tool reads the catalog's list of
objects and then asks the server about each one, so DDL landing between the two fails the dump with
"schema with OID N does not exist" -- seen live on a cold start, when the first scheduled backup
dumped ``aibots`` while an agent schema was being created. That one database is dumped again, with
a fresh inventory and snapshot, when the failure is exactly that race
(:func:`is_concurrent_ddl_failure`): bounded by ``BackupConfig.dump_concurrent_ddl_retries``, with
doubling backoff, each retry logged. Nothing else is retried.

WHY THE BACKUP DOES NOT TAKE THE DDL LOCK INSTEAD -- the one home of this decision; the config and
the lock's own docstring point here. It could: the lock
(:func:`threetears.core.data.migrations.database_ddl_lock`) is in ``threetears.core``, a dependency.
But the lock is exclusive, and a dump would have to hold it for the dump's whole run, which grows
with the database. Every other DDL job in that database -- the schema a newly created agent needs,
the tables a pod declares -- then waits for the length of a backup, and a caller that bounds its
wait for the lock (as a request path must) is refused for the whole of it. That moves the failure
from a backup retried seconds later, which nobody waits on, to the provisioning a person is waiting
for.

Like the verifier, the database connection is injected (an ``asyncpg.connect``-shaped callable), so
the orchestration stays unit-testable with fakes and the package keeps asyncpg out of its hard
dependencies.
"""

from __future__ import annotations

import asyncio
import hashlib
import os
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Collection, Mapping
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from typing import Any, Protocol, cast, runtime_checkable
from urllib.parse import urlparse, urlunparse
from uuid import UUID, uuid7

from threetears.core.declared import whole_read
from threetears.interfaces.media import ObjectStore
from threetears.observe import contain, get_logger

from threetears.backup.config import BackupConfig
from threetears.backup.drivers import DbDumpDriver, driver_by_name, driver_for_version
from threetears.backup.gzip import gunzip_stream, gzip_stream
from threetears.backup.manifest import BackupManifest, DatabaseDump, DatabaseFailure, TableCount, manifest_key
from threetears.backup.process import BackupToolError, feed_stdin, stream_stdout
from threetears.backup.retention import BackupRecord, GfsRetention, RetentionDecision
from threetears.backup.store import EngineClosedError, EngineStore

__all__ = [
    "ClusterBackup",
    "ManifestNotFoundError",
    "SetDeleteNotAllowedError",
    "is_concurrent_ddl_failure",
    "replace_database",
]

log = get_logger(__name__)

_ENCRYPTED_CONTENT_TYPE = "application/octet-stream"

#: databases every cluster carries that a backup set must not: templates are scaffolding, and
#: dumping ``template0`` outright fails (it refuses connections by design).
_EXCLUDED_DATABASES = frozenset({"template0", "template1"})

# Which databases are transient now lives on BackupConfig
# (`transient_database_prefixes`), so a deployment can widen it without a
# release. It was a module constant naming only the two prefixes THIS toolchain
# generates, which is why a hand-made `scratch_probe_hub2` sailed past it and
# broke every backup on a live cluster for weeks.

_DATABASES_SQL = "SELECT datname FROM pg_database WHERE NOT datistemplate ORDER BY datname"

#: The inventory and the dump must see ONE instant. This transaction holds it: repeatable read
#: fixes the session's view, `pg_export_snapshot` publishes it, and the dump tool joins it with
#: `--snapshot`. It is held until the dump has finished streaming, which is a CHOICE rather than
#: a requirement -- see `_inventory_snapshot` for what it buys and what it costs.
_BEGIN_SNAPSHOT_SQL = "BEGIN ISOLATION LEVEL REPEATABLE READ"
#: The session is deliberately idle for the whole dump, which is exactly the shape an
#: idle-transaction reaper kills. SET LOCAL, so it expires with the transaction and no other work
#: on this connection inherits it. Both timeouts are 0 on our clusters today; this makes the hold
#: safe on a cluster or pooler where they are not, without anyone having to remember why.
_HOLD_OPEN_SQL = "SET LOCAL idle_in_transaction_session_timeout = 0"
_EXPORT_SNAPSHOT_SQL = "SELECT pg_export_snapshot()"
_ROLLBACK_SQL = "ROLLBACK"
_TABLES_SQL = """
    SELECT table_schema, table_name
      FROM information_schema.tables
     WHERE table_type = 'BASE TABLE'
       AND table_schema NOT IN ('pg_catalog', 'information_schema')
     ORDER BY table_schema, table_name
"""


#: The dump tools whose failures can be a race with concurrent DDL. A restore tool's never is.
_DUMP_TOOLS = frozenset({"pg_dump", "ysql_dump"})

#: What a dump tool says when DDL changed the catalog between the dump reading its list of
#: objects and asking the server about one of them: the object it named by OID is gone. Each
#: names an OID, because each is the server or the tool failing to find an object the dump's own
#: catalog read had just returned. Observed live: "ysql_dump: error: schema with OID 17839 does
#: not exist", while an agent schema was being created under the hub's DDL lock.
_CONCURRENT_DDL_PATTERNS: tuple[re.Pattern[str], ...] = (
    re.compile(r"schema with OID \d+ does not exist"),
    re.compile(r"could not open relation with OID \d+"),
    re.compile(r"cache lookup failed for [a-z ]+ \d+"),
)


def is_concurrent_ddl_failure(exc: BaseException) -> bool:
    """Whether a database dump failed because DDL changed the catalog under it.

    True only for a dump tool (``pg_dump``, ``ysql_dump``) that EXITED non-zero -- not a timeout or
    any other synthetic outcome -- with standard error naming a catalog object, by OID, that
    vanished mid-dump. Read from the exception or anything in its cause chain, since a store may
    wrap the dump stream's failure.

    :param exc: what dumping one database raised
    :ptype exc: BaseException
    :return: True when taking the dump again is the remedy
    :rtype: bool
    """
    tool_error: BackupToolError | None = None
    current: BaseException | None = exc
    seen: set[int] = set()
    while current is not None and tool_error is None and id(current) not in seen:
        seen.add(id(current))
        if isinstance(current, BackupToolError):
            tool_error = current
        current = current.__cause__ or current.__context__
    return (
        tool_error is not None
        and os.path.basename(tool_error.tool) in _DUMP_TOOLS
        and tool_error.returncode > 0
        and any(pattern.search(tool_error.stderr) for pattern in _CONCURRENT_DDL_PATTERNS)
    )


class ManifestNotFoundError(LookupError):
    """No stored manifest carries the requested backup id."""


class ClusterBackupError(RuntimeError):
    """the set could not be taken at all.

    Distinct from an INCOMPLETE set, which is a real backup carrying a record of
    what it is missing. This is raised only when no database dumped, where a
    manifest would be an empty set wearing a backup's name -- and retention
    would go on to count it as one.
    """


class SetDeleteNotAllowedError(RuntimeError):
    """A destructive set operation was attempted while ``config.allow_delete`` is False."""


@runtime_checkable
class _Connection(Protocol):
    async def execute(self, query: str) -> object: ...
    async def fetch(self, query: str) -> list[Any]: ...
    async def fetchval(self, query: str) -> object: ...
    async def close(self) -> None: ...


#: an ``asyncpg.connect``-shaped callable; injected for testability, exactly as the verifier's is.
Connect = Callable[[str], Awaitable[_Connection]]


def replace_database(dsn: str, database: str) -> str:
    """Return ``dsn`` re-pointed at ``database`` on the same host/credentials."""
    parsed = urlparse(dsn)
    return urlunparse(parsed._replace(path=f"/{database}"))


class _HashingStream:
    """Wrap a byte stream, forwarding chunks while accumulating a SHA-256 of the plaintext."""

    def __init__(self, source: AsyncIterator[bytes]) -> None:
        self._source = source
        self._digest = hashlib.sha256()

    def __aiter__(self) -> _HashingStream:
        return self

    async def __anext__(self) -> bytes:
        chunk = await self._source.__anext__()
        self._digest.update(chunk)
        return chunk

    @property
    def hexdigest(self) -> str:
        return self._digest.hexdigest()


class ClusterBackup:
    """Create, list, and restore whole-cluster backup sets.

    :param config: the injected :class:`BackupConfig` (passphrase, prefix, timeouts).
    :param store: the backend :class:`ObjectStore`; wrapped in encryption here, exactly as
        :class:`~threetears.backup.engine.BackupEngine` does — nothing this class writes can be
        plaintext.
    :param connect: an ``asyncpg.connect``-shaped callable used for enumeration and inventory.
    :param env: environment for the dump/restore subprocesses (e.g. ``PGPASSWORD``).
    :param owns_store: whether :meth:`aclose` closes ``store``, as
        :class:`~threetears.backup.engine.BackupEngine` takes it: ``False`` (the default) leaves it to the caller.
    """

    def __init__(
        self,
        config: BackupConfig,
        store: ObjectStore,
        connect: Connect,
        *,
        env: Mapping[str, str] | None = None,
        owns_store: bool = False,
    ) -> None:
        self._config = config
        self._connect = connect
        self._env = env
        self._store = EngineStore(store, config, owns_store=owns_store, engine="ClusterBackup")

    async def aclose(self) -> None:
        """Close this: every later call that reads or writes a set raises
        :class:`~threetears.backup.store.EngineClosedError`.

        The store is closed too when this owns it (``owns_store=True``), once; a second call closes nothing.

        :return: nothing
        :rtype: None
        """
        await self._store.aclose()

    # ------------------------------------------------------------------ create

    async def create_backup(self, admin_dsn: str, *, when: datetime | None = None) -> BackupManifest:
        """Dump every database in the cluster plus the globals, and write the set's manifest.

        :param admin_dsn: a dsn with rights to enumerate databases and dump each one; also the
            dsn the globals dump runs against.
        :param when: backup timestamp (defaults to now, UTC) — also the storage partition; must be
            timezone-aware.
        :return: the written manifest, which is the set's durable identity.
        :raises ValueError: when ``when`` is naive -- refused here, before any dump runs, because the
            manifest written last stores the instant in the one stored form, which refuses it
        """
        if when is not None and when.utcoffset() is None:
            raise ValueError(
                f"refusing to back up under a naive datetime in 'when' ({when.isoformat()}): it names no instant. "
                f"pass it timezone-aware -- datetime.now(UTC), or attach the zone it was measured in"
            )
        moment = when or datetime.now(UTC)
        backup_id = uuid7()
        driver = await self._detect(admin_dsn)
        databases, excluded = await self._list_databases(admin_dsn)
        # the WHOLE id: its leading hex is its millisecond timestamp, so a prefix of it put two sets
        # started in one millisecond under one root, the second's dumps replacing the first's. every
        # reader takes a dump's key from the manifest, so roots already written stay valid.
        set_root = f"{self._config.prefix}/{moment:%Y/%m/%d}/{moment:%Y%m%dT%H%M%SZ}-{backup_id.hex}"

        log.info(
            "cluster backup: starting",
            extra={
                "extra_data": {
                    "backup_id": str(backup_id),
                    "driver": driver.name,
                    "databases": len(databases),
                }
            },
        )

        globals_key = f"{set_root}/globals.sql.gz.enc"
        await self._store.put(
            globals_key,
            gzip_stream(
                stream_stdout(
                    driver.dump_globals_argv(admin_dsn),
                    env=self._env,
                    timeout=self._config.dump_timeout_seconds,
                )
            ),
            content_type=_ENCRYPTED_CONTENT_TYPE,
        )
        log.info(
            "cluster backup: globals dumped",
            extra={"extra_data": {"backup_id": str(backup_id), "key": globals_key}},
        )

        # ONE SICK DATABASE MUST NOT COST THE CLUSTER ITS BACKUP. This loop used
        # to have no handler at all, so a single database the dump tool could not
        # read aborted the whole set and left the cluster with NOTHING -- not
        # five dumps and a gap, nothing. Observed: one database whose
        # `pg_namespace` had lost its DocDB tablet took down every scheduled
        # backup, and the cluster went unbacked-up until somebody read the error.
        #
        # A failure is RECORDED, never skipped. A set that quietly omitted a
        # database would present as a complete backup of a cluster it does not
        # cover, and the first anyone would hear of it is a restore coming up
        # short.
        dumps: list[DatabaseDump] = []
        failures: list[DatabaseFailure] = []
        for position, database in enumerate(databases, start=1):
            # Logged per database, before the work rather than after it. A cluster backup is
            # minutes of silence otherwise, and an operator watching one has exactly one
            # decision to make -- keep waiting, or intervene -- which needs to know WHICH
            # database is slow and how many are left.
            log.info(
                "cluster backup: database starting",
                extra={
                    "extra_data": {
                        "backup_id": str(backup_id),
                        "database": database,
                        "position": position,
                        "of": len(databases),
                    }
                },
            )
            attempt = 0
            while True:
                attempt += 1
                try:
                    dump = await self._dump_database(
                        driver, admin_dsn, database, set_root=set_root, backup_id=backup_id
                    )
                except EngineClosedError:
                    # closed is not a sick database: the engine was closed under the run, and every remaining
                    # database would fail the same way, each logged as FAILED to dump. The close is the run's
                    # one error, raised once, as get_manifest raises it
                    raise
                except Exception as exc:  # prawduct:allow prawduct/broad-except -- see below
                    # Deliberately broad, and deliberately NOT BaseException: the dump
                    # tool fails in as many ways as the databases it reads (a catalog
                    # inconsistency, a permission, a timeout, the store refusing a
                    # put), and every one of them should cost that database and no
                    # other. Cancellation is different -- a drained pod must abandon
                    # the whole set, not record every remaining database as broken --
                    # and CancelledError is a BaseException, so it passes through.
                    if attempt <= self._config.dump_concurrent_ddl_retries and is_concurrent_ddl_failure(exc):
                        # DDL in this database changed the catalog under the dump. Only this
                        # database is taken again -- inventory, snapshot and dump -- and only
                        # for this failure; the module docstring says why the backup does not
                        # hold the DDL lock instead.
                        delay = self._config.dump_concurrent_ddl_retry_delay_seconds * 2 ** (attempt - 1)
                        log.warning(
                            "cluster backup: database dump lost a race with concurrent DDL; dumping it again "
                            "in %.1fs (retry %d of %d): %s",
                            delay,
                            attempt,
                            self._config.dump_concurrent_ddl_retries,
                            exc,
                            extra={
                                "extra_data": {
                                    "backup_id": str(backup_id),
                                    "database": database,
                                    "attempt": attempt,
                                    "error": str(exc),
                                }
                            },
                        )
                        await asyncio.sleep(delay)
                        continue
                    contain(
                        exc,
                        log=log,
                        what="cluster backup: database FAILED to dump; the set will be incomplete",
                        extra={"backup_id": str(backup_id), "database": database, "attempts": attempt},
                        level="error",
                    )
                    failures.append(DatabaseFailure(database=database, error=f"{type(exc).__name__}: {exc}"))
                    break
                dumps.append(dump)
                log.info(
                    "cluster backup: database dumped",
                    extra={
                        "extra_data": {
                            "backup_id": str(backup_id),
                            "database": database,
                            "key": dump.key,
                            "tables": len(dump.tables),
                            "size_bytes": dump.size_bytes,
                            "attempts": attempt,
                        }
                    },
                )
                break

        if not dumps:
            # Nothing was backed up. A manifest here would be an empty set
            # wearing a backup's name, and retention would count it as one.
            raise ClusterBackupError(
                "cluster backup produced no database dumps; every database failed: "
                + "; ".join(f"{f.database} ({f.error})" for f in failures)
            )

        manifest = BackupManifest(
            backup_id=backup_id,
            created_at=moment,
            driver=driver.name,
            databases=tuple(dumps),
            globals_key=globals_key,
            failed_databases=tuple(failures),
            excluded_databases=tuple(excluded),
        )
        await self._store.put(
            manifest_key(self._config.prefix, backup_id),
            _one_chunk(manifest.to_json()),
            content_type="application/json",
        )
        # INCOMPLETE is not "complete with a note". It is its own outcome, and it
        # is logged at a level somebody pages on, because a cluster whose backups
        # silently stopped covering a database is one restore away from finding
        # out the hard way.
        log_at = log.info if manifest.is_complete else log.error
        log_at(
            "cluster backup complete" if manifest.is_complete else "cluster backup INCOMPLETE: some databases failed",
            extra={
                "extra_data": {
                    "backup_id": str(backup_id),
                    "databases": len(dumps),
                    "failed_databases": [f.database for f in failures],
                    "tables": manifest.table_total,
                }
            },
        )
        return manifest

    # ------------------------------------------------------------------ list / get

    async def list_manifests(self) -> list[BackupManifest]:
        """Every stored manifest, newest first — the durable listing UIs should render."""
        prefix = f"{self._config.prefix}/manifests/"
        manifests: list[BackupManifest] = []
        async for entry in self._store.list_entries(prefix):
            manifests.append(await self._read_manifest(entry.key))
        manifests.sort(key=lambda m: m.created_at, reverse=True)
        return manifests

    async def get_manifest(self, backup_id: UUID) -> BackupManifest:
        """The manifest for one backup set.

        :raises ManifestNotFoundError: when no stored manifest carries ``backup_id``.
        """
        key = manifest_key(self._config.prefix, backup_id)
        try:
            return await self._read_manifest(key)
        except EngineClosedError:
            raise  # closed is not missing: the set may be there
        except Exception as exc:
            raise ManifestNotFoundError(f"no manifest for backup {backup_id}") from exc

    # ------------------------------------------------------------------ restore

    async def restore_database(self, manifest: BackupManifest, database: str, target_dsn: str) -> None:
        """Restore ONE database's dump from a set into ``target_dsn``.

        The target must be a fresh, empty database (the verifier's temp db, a scratch db for a
        selective restore) — the drivers' restore argv assumes it. The driver comes from the
        manifest, never from this process's configuration.

        :raises LookupError: when the manifest holds no dump for ``database``.
        """
        dump = next((d for d in manifest.databases if d.database == database), None)
        if dump is None:
            raise LookupError(f"backup {manifest.backup_id} holds no database named {database!r}")
        driver = driver_by_name(manifest.driver)
        # A restore is the longest silence in the system -- one measured run spent 13m34s
        # between claiming the operation and its first line of output, which is
        # indistinguishable from a wedge to whoever is watching. Say what is starting.
        log.info(
            "cluster restore: replaying dump",
            extra={
                "extra_data": {
                    "backup_id": str(manifest.backup_id),
                    "database": database,
                    "driver": driver.name,
                    "size_bytes": dump.size_bytes,
                }
            },
        )
        stream = self._store.open_read(dump.key)
        if not driver.compressed:
            stream = gunzip_stream(stream)
        await driver.restore(
            target_dsn,
            stream,
            env=self._env,
            timeout=self._config.dump_timeout_seconds,
            copy_rows_per_transaction=self._config.restore_copy_rows_per_transaction,
        )
        log.info(
            "cluster restore: database restored",
            extra={"extra_data": {"backup_id": str(manifest.backup_id), "database": database}},
        )

    async def restore_globals(self, manifest: BackupManifest, admin_dsn: str) -> None:
        """Replay the set's globals dump (roles, grants) against ``admin_dsn``.

        :raises LookupError: when the set carries no globals dump.
        """
        if manifest.globals_key is None:
            raise LookupError(f"backup {manifest.backup_id} carries no globals dump")
        driver = driver_by_name(manifest.driver)
        stream = gunzip_stream(self._store.open_read(manifest.globals_key))
        await feed_stdin(
            driver.restore_sql_argv(admin_dsn), stream, env=self._env, timeout=self._config.dump_timeout_seconds
        )

    # ------------------------------------------------------------------ retention / delete

    async def plan_retention(self, *, eligible: Collection[str] | None = None) -> RetentionDecision:
        """Compute (without deleting) which SETS the GFS policy would keep vs prune.

        The unit of retention is the whole set — a manifest and every dump it names live and
        die together, because a set missing one database is not a smaller backup, it is a
        broken one. Each set's record key is its ``backup_id`` in canonical string form.

        :param eligible: the record keys (each set's ``backup_id`` as a string) of the sets retention may judge --
            the ones that passed restore verification -- or ``None`` to judge every listed set. A
            listed set not named here holds no slot and is reported in ``not_judged``, never in
            ``delete``; a key naming no listed set is ignored. The listing cannot tell a set that
            restores from one that does not, so without this a run of failed nights can push the
            restorable ones out.
        :ptype eligible: Collection[str] | None
        :return: the decision: ``keep`` and ``delete`` over the judged sets, ``not_judged`` the rest
        :rtype: RetentionDecision
        :raises TypeError: when ``eligible`` is a ``str`` or ``bytes``, or holds a key that is not a
            ``str`` (a ``UUID`` included: pass each id as a string)
        """
        manifests = await self.list_manifests()
        records = [
            BackupRecord(key=str(m.backup_id), created_at=m.created_at, size_bytes=m.total_size_bytes)
            for m in manifests
        ]
        return GfsRetention.from_config(self._config).select(records, eligible=eligible)

    async def apply_retention(self, *, eligible: Collection[str] | None = None) -> RetentionDecision:
        """Prune the judged sets outside the GFS policy, each whole. Requires ``allow_delete``.

        Only ``decision.delete`` is deleted. A set in ``not_judged`` (listed, not in ``eligible``)
        is never deleted here: removing a set that failed verification is the caller's own
        :meth:`delete_set`.

        :param eligible: as :meth:`plan_retention` takes it; ``None`` judges every listed set
        :ptype eligible: Collection[str] | None
        :return: the decision that was applied
        :rtype: RetentionDecision
        :raises SetDeleteNotAllowedError: when ``config.allow_delete`` is False.
        :raises TypeError: when ``eligible`` is a ``str`` or ``bytes``, or holds a key that is not a ``str``
        """
        if not self._config.allow_delete:
            raise SetDeleteNotAllowedError("retention prune requires config.allow_delete=True")
        decision = await self.plan_retention(eligible=eligible)
        for record in decision.delete:
            await self.delete_set(UUID(record.key))
        log.info(
            "set retention pruned",
            extra={
                "extra_data": {
                    "deleted": len(decision.delete),
                    "kept": len(decision.keep),
                    "not_judged": len(decision.not_judged),
                }
            },
        )
        return decision

    async def delete_set(self, backup_id: UUID) -> None:
        """Delete one whole set — every dump, the globals, then the manifest LAST.

        Order matters the same way it does on write: the manifest asserts a complete set, so
        it must be the last thing standing, never a survivor pointing at deleted dumps.

        :raises SetDeleteNotAllowedError: when ``config.allow_delete`` is False.
        :raises ManifestNotFoundError: when no manifest carries ``backup_id``.
        """
        if not self._config.allow_delete:
            raise SetDeleteNotAllowedError("delete requires config.allow_delete=True")
        manifest = await self.get_manifest(backup_id)
        for dump in manifest.databases:
            await self._store.delete(dump.key)
        if manifest.globals_key is not None:
            await self._store.delete(manifest.globals_key)
        await self._store.delete(manifest_key(self._config.prefix, backup_id))
        log.info("backup set deleted", extra={"extra_data": {"backup_id": str(backup_id)}})

    # ------------------------------------------------------------------ internals

    async def _dump_database(
        self, driver: DbDumpDriver, admin_dsn: str, database: str, *, set_root: str, backup_id: UUID
    ) -> DatabaseDump:
        """Inventory one database inside a snapshot, dump it under that snapshot, and store the dump.

        :param driver: the cluster's dump driver
        :ptype driver: DbDumpDriver
        :param admin_dsn: the dsn the database's own dsn is derived from
        :ptype admin_dsn: str
        :param database: the database to dump
        :ptype database: str
        :param set_root: the set's key prefix
        :ptype set_root: str
        :param backup_id: the set being taken
        :ptype backup_id: UUID
        :return: the stored dump's record
        :rtype: DatabaseDump
        :raises Exception: whatever the inventory, the dump tool or the store raised
        """
        db_dsn = replace_database(admin_dsn, database)
        suffix = "dump" if driver.compressed else "dump.gz"
        key = f"{set_root}/{database}.{driver.name}.{suffix}.enc"
        async with self._inventory_snapshot(db_dsn, backup_id=backup_id, database=database) as (tables, snapshot):
            consistent = snapshot is not None
            log.info(
                "cluster backup: inventory taken",
                extra={
                    "extra_data": {
                        "backup_id": str(backup_id),
                        "database": database,
                        "tables": len(tables),
                        "snapshot_synchronized": consistent,
                    }
                },
            )
            raw = driver.dump(db_dsn, env=self._env, timeout=self._config.dump_timeout_seconds, snapshot=snapshot)
            hashing = _HashingStream(raw)
            stream: AsyncIterator[bytes] = hashing if driver.compressed else gzip_stream(hashing)
            await self._store.put(key, stream, content_type=_ENCRYPTED_CONTENT_TYPE)
        size = await self._size_of(key)
        return DatabaseDump(
            database=database,
            key=key,
            size_bytes=size,
            sha256=hashing.hexdigest,
            tables=tables,
            inventory_snapshot_consistent=consistent,
        )

    async def _detect(self, dsn: str) -> DbDumpDriver:
        conn = await self._connect(dsn)
        try:
            version = await conn.fetchval("SELECT version()")
        finally:
            await conn.close()
        return driver_for_version(str(version))

    async def _list_databases(self, admin_dsn: str) -> tuple[list[str], list[str]]:
        """The databases to dump, and the excluded ones present in the cluster (for the manifest)."""
        conn = await self._connect(admin_dsn)
        try:
            rows = await conn.fetch(_DATABASES_SQL)
        finally:
            await conn.close()
        named = [row["datname"] for row in rows if row["datname"] not in _EXCLUDED_DATABASES]
        transient = [name for name in named if name.startswith(self._config.transient_database_prefixes)]
        if transient:
            # Logged rather than passed over in silence: a scratch that is still
            # here is debris from a drill or a restore that did not finish
            # tidying, and the only reason anyone ever found the one that had
            # wedged this cluster's backups was reading an error it caused.
            log.info(
                "cluster backup: skipping transient databases",
                extra={"extra_data": {"skipped": transient}},
            )
        excluded = [name for name in named if name in self._config.excluded_databases]
        if excluded:
            # WARNING, not INFO: unlike a scratch, an excluded database is real data this set
            # does not hold, and the operator who reads the log must see that it is missing.
            log.warning(
                "cluster backup: leaving out excluded databases",
                extra={"extra_data": {"excluded": excluded}},
            )
        skip = set(transient) | set(excluded)
        return [name for name in named if name not in skip], excluded

    async def _count_tables(self, conn: _Connection) -> tuple[TableCount, ...]:
        """Exact per-table row counts on ``conn``: estimates would poison later verification.

        :param conn: the connection to count on; its transaction state decides which instant
            these counts describe, which is the whole point of the caller holding one.
        :ptype conn: _Connection
        :return: one count per base table, schema-qualified
        :rtype: tuple[TableCount, ...]
        """
        tables = await conn.fetch(_TABLES_SQL)
        counts: list[TableCount] = []
        for row in tables:
            schema, table = row["table_schema"], row["table_name"]
            count = await whole_read(
                conn.fetchval(f'SELECT count(*) FROM "{schema}"."{table}"'),
                kind="backup_verification",
                reason="the manifest's exact counts, taken inside the dump's own snapshot; an estimate would poison every later restore check",
                ruling="Pace 2026-11-12: a backup's own count and checksum may read whole",
                proof="packages/backup/tests/unit/test_cluster_snapshot.py::test_count_tables_is_reached_only_inside_the_inventory_snapshot",
            )
            counts.append(TableCount(schema=schema, table=table, row_count=int(cast(int, count))))
        return tuple(counts)

    @asynccontextmanager
    async def _inventory_snapshot(
        self, db_dsn: str, *, backup_id: UUID, database: str
    ) -> AsyncIterator[tuple[tuple[TableCount, ...], str | None]]:
        """Count every table inside one snapshot and hold that snapshot open for the dump.

        THE BUG THIS EXISTS FOR shipped and was found on a live cluster. The counts used to be
        taken on their own connection and the dump started afterwards under a snapshot of its
        own, so the manifest described the database at count time while the bytes described it
        at dump time. Every row written in between was in the dump and not in the count, and a
        dry run -- which compares a restored copy against the manifest that names it -- reported
        a mismatch for ordinary write traffic. Two audit tables, each off by one, on a cluster
        doing almost nothing. Under real load that verdict is noise, and noise is how a genuinely
        short restore gets waved through.

        The snapshot is not always available. When the export fails the database is still dumped,
        with counts taken beside it and ``None`` returned so the caller can record that the
        inventory is unsynchronized. Refusing the dump would be the wrong trade: the dump is the
        artifact and the count only describes it.

        WHAT THIS COSTS, because it is not free and the next person deserves the number. The
        connection sits idle in transaction for the whole dump: 13m34s on one measured run. A
        server or pooler enforcing ``idle_in_transaction_session_timeout`` will close it, and
        Yugabyte expires read snapshots at ``timestamp_history_retention_interval_sec`` (900s on
        our clusters), a ceiling the dump tool's own transaction was always subject to but which
        this now starts counting from the inventory rather than the dump.

        It also holds ACCESS SHARE on every table it counted for that whole window, so DDL
        against them blocks until the dump finishes. The dump tool takes the same locks for the
        same duration, so this widens an existing window rather than opening a new one.

        Strictly, the exporter only has to outlive the IMPORT, not the dump. Holding to stream
        exhaustion is deliberate conservatism: there is no way to observe the moment the dump
        tool imports, so the alternative is a race with silent corruption on the losing side.
        Releasing early would want a signal from the dump tool that does not exist. The cleanup
        is best-effort precisely so that losing this connection late costs nothing.

        :param db_dsn: dsn of the database to inventory
        :ptype db_dsn: str
        :param backup_id: the set being taken, carried so the warning below can be correlated
        :ptype backup_id: UUID
        :param database: the database being inventoried, for the same reason
        :ptype database: str
        :yield: the counts, and the exported snapshot id or None when it could not be exported
        :rtype: AsyncIterator[tuple[tuple[TableCount, ...], str | None]]
        """
        conn = await self._connect(db_dsn)
        snapshot: str | None = None
        try:
            try:
                # The BEGIN is inside the guard, not before it. A pooler that refuses explicit
                # transaction control would otherwise cost this database its dump entirely,
                # which is the trade this method exists to refuse.
                await conn.execute(_BEGIN_SNAPSHOT_SQL)
                await conn.execute(_HOLD_OPEN_SQL)
                exported = await conn.fetchval(_EXPORT_SNAPSHOT_SQL)
                if exported is None:
                    # str(None) is "None", a perfectly truthy id that would reach the dump tool
                    # as `--snapshot=None`. A missing id takes the same path as a refused one.
                    raise ValueError("pg_export_snapshot() returned no snapshot id")
                snapshot = str(exported)
            except Exception as exc:  # prawduct:allow prawduct/broad-except -- see below
                # Deliberately broad because this package has no database driver to name an
                # exception type FROM: the connection is injected as a callable so asyncpg stays
                # out of the hard dependencies (see the module docstring), and the driver's own
                # error classes are therefore unreachable here. The failure is recorded in the
                # manifest, not swallowed.
                contain(
                    exc,
                    log=log,
                    what="cluster backup: snapshot export unavailable; inventory will not be synchronized with the dump",
                    extra={
                        "backup_id": str(backup_id),
                        "database": database,
                        "error": str(exc),
                    },
                )
                snapshot = None
                # `snapshot` is still None here, which is what stops the post-yield teardown
                # issuing a second ROLLBACK outside any transaction.
                await self._end_transaction_quietly(conn)
            counts = await whole_read(
                self._count_tables(conn),
                kind="backup_verification",
                reason="the inventory of every table, counted in the snapshot the dump then reads, so the manifest matches its bytes",
                ruling="Pace 2026-11-12: a backup's own count and checksum may read whole",
                proof="packages/backup/tests/unit/test_cluster_snapshot.py::test_count_tables_is_reached_only_inside_the_inventory_snapshot",
            )
            try:
                yield counts, snapshot
            finally:
                # Best effort, and that is the point. By the time this runs the dump has already
                # been hashed and stored, so a connection the server closed underneath us -- an
                # idle-in-transaction timeout, a pooler cutoff -- must not turn a backup that
                # SUCCEEDED into a recorded failure whose key is orphaned in the store.
                if snapshot is not None:
                    await self._end_transaction_quietly(conn)
        finally:
            await self._close_quietly(conn)

    async def _end_transaction_quietly(self, conn: _Connection) -> None:
        """Roll back if there is anything to roll back, swallowing a dead connection.

        :param conn: the inventory connection
        :ptype conn: _Connection
        """
        try:
            await conn.execute(_ROLLBACK_SQL)
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- see the call sites
            # Logged, never raised: every caller is cleaning up after work that already
            # committed to the object store.
            contain(exc, log=log, what="cluster backup: could not end the inventory transaction")

    async def _close_quietly(self, conn: _Connection) -> None:
        """Close the connection without letting a close failure fail a finished dump.

        :param conn: the inventory connection
        :ptype conn: _Connection
        """
        try:
            await conn.close()
        except Exception as exc:  # prawduct:allow prawduct/broad-except -- see the call site
            contain(exc, log=log, what="cluster backup: could not close the inventory connection")

    async def _read_manifest(self, key: str) -> BackupManifest:
        chunks = [chunk async for chunk in self._store.open_read(key)]
        return BackupManifest.from_json(b"".join(chunks))

    async def _size_of(self, key: str) -> int:
        size = 0
        async for entry in self._store.list_entries(key):
            if entry.key == key:
                size = entry.size_bytes
                break
        return size


async def _one_chunk(data: bytes) -> AsyncIterator[bytes]:
    yield data
