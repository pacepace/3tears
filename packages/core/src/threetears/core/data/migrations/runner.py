"""
canonical migration runner.

composes per-package :class:`~threetears.core.data.migrations.registry.
PackageMigrations` into a single apply sequence. the runner knows the
scope (platform vs agent) of each package, performs topological ordering
across packages using declared ``depends_on`` edges, applies every
pending migration against a session bound to the target schema, and
records applied (version, package) tuples in a ``_schema_migrations``
table.

one runner instance owns registrations for the platform schema and for
every agent schema. every entry point takes either a
:class:`~threetears.core.data.store.DataStore` or any
:class:`~threetears.core.data.migrations.session.MigrationSession` -- one
database connection -- already bound to the intended schema via its
search_path. the runner never hard-codes schema names; that stays the
caller's responsibility.

every run that writes holds the database-wide DDL lock
(:func:`~threetears.core.data.migrations.ddl_lock.database_ddl_lock`) from
before it reads ``_schema_migrations`` until after it writes the last row:
one migration per DATABASE at a time, whichever schema it targets, because
two concurrent index builds in one YugabyteDB database hang each other
until the catalog-version wait times out. the lock is a session lock, so
the whole run happens on one connection: a pool-backed DataStore is pinned
to one connection it acquires (:meth:`DataStore.ddl_session`), a plain
session is used as it is, and either way every migration body receives a
DataStore bound to that connection, holding the lock -- its ``execute``,
``query`` and ``create_table`` all reach that one session.
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from datetime import datetime
from types import MappingProxyType
from typing import Any, AsyncIterator, Callable, Iterator, Mapping, Protocol

from threetears.core.ddl.ddl_lock import DdlLockPolicy
from threetears.core.ddl.errors import (
    LedgerMismatchError,
    MigrationError,
    MigrationFailedError,
    MissingDependencyError,
)
from threetears.core.data.migrations.preview import PreviewStore
from threetears.core.data.migrations.registry import MigrationFunc, PackageMigrations
from threetears.core.data.migrations.scope import MigrationScope
from threetears.core.ddl.session import MigrationSession
from threetears.core.data.migrations.epoch_refusals import (
    refuse_moveable_without_moves_here,
    refuse_row_triggers_here,
    switched_tables_without_epoch,
)
from threetears.core.data.store import DataStore
from threetears.core.ddl.index_health import rebuild_unusable_indexes
from threetears.observe import contain, get_logger, traced

__all__ = [
    "MigrationRunner",
]

log = get_logger(__name__)


#: whether ``_schema_migrations`` exists in the session's current schema.
#: a writing run checks before creating it, and a read-only path reads a
#: missing ledger as empty instead of creating it.
_MIGRATIONS_TABLE_PRESENT_SQL = (
    "SELECT to_regclass(quote_ident(current_schema()) || '._schema_migrations') IS NOT NULL AS present"
)

_CREATE_MIGRATIONS_TABLE_SQL = (
    "CREATE TABLE IF NOT EXISTS _schema_migrations ("
    "version INTEGER NOT NULL, "
    "package VARCHAR(255) NOT NULL, "
    "description TEXT, "
    "date_applied TIMESTAMP NOT NULL DEFAULT now(), "
    "PRIMARY KEY (version, package)"
    ")"
)

#: ``description`` rides along because the runner verifies it, not merely
#: records it: it is the only evidence in the database of WHICH migration a
#: version number was, and reading it back is what catches a renumbering.
_SELECT_APPLIED_VERSIONS_SQL = "SELECT version, package, description FROM _schema_migrations ORDER BY version"

_SELECT_APPLIED_HISTORY_SQL = (
    "SELECT version, package, description, date_applied FROM _schema_migrations ORDER BY date_applied, version, package"
)

_SELECT_MAX_VERSION_SQL = "SELECT COALESCE(MAX(version), 0) AS max_version FROM _schema_migrations"

_INSERT_VERSION_SQL = "INSERT INTO _schema_migrations (version, package, description) VALUES ($1, $2, $3)"

_DELETE_VERSION_SQL = "DELETE FROM _schema_migrations WHERE version = $1 AND package = $2"

#: the database's clock, as a change note is stamped by it: a run's window is read on it
_CLOCK_SQL = "SELECT clock_timestamp() AS now, current_schema() AS schema_name"


class _RunWindowAnnouncer(Protocol):
    """announces the writes a migration run made to switched tables, from the change notes of its window.

    A migration writes rows with no collection and no advance, so its writes reach no follower unless its window is
    announced: :meth:`~threetears.core.collections.lost_writes.WriteBackstop.announce_window` is the one.
    """

    async def announce_window(self, since: datetime, until: datetime, *, schema: str | None = None) -> Any:
        """advance every switched table of ``schema`` the window's notes name.

        :param since: the run's start, by the database's clock
        :ptype since: datetime
        :param until: the run's end
        :ptype until: datetime
        :param schema: the schema the run wrote in
        :ptype schema: str | None
        :return: what was done
        :rtype: Any
        """
        ...


class _LivePackages(Mapping[str, PackageMigrations]):
    """a read-only window onto a runner's packages that reads its current snapshot at each access (so a handle taken
    before a registration sees it), the runner replacing that snapshot whole."""

    def __init__(self, current: Callable[[], Mapping[str, PackageMigrations]]) -> None:
        self._current = current

    def __getitem__(self, name: str) -> PackageMigrations:
        return self._current()[name]

    def __iter__(self) -> Iterator[str]:
        return iter(self._current())

    def __len__(self) -> int:
        return len(self._current())


class MigrationRunner:
    """
    canonical migration runner composing registered packages.

    the runner is stateful during registration and stateless at apply
    time: every apply method receives a session bound to the target
    schema and uses it for the database-wide DDL lock, the migration
    bodies and the ``_schema_migrations`` bookkeeping alike.

    :param lock_policy: how a run waits for the database-wide DDL lock;
        defaults to a 1s poll with no deadline, reporting every 30s
    :ptype lock_policy: DdlLockPolicy | None
    """

    def __init__(
        self, *, lock_policy: DdlLockPolicy | None = None, announcer: _RunWindowAnnouncer | None = None
    ) -> None:
        """
        initialize an empty runner with no registered packages.

        :param lock_policy: how a run waits for the database-wide DDL lock;
            defaults to a 1s poll with no deadline, reporting every 30s
        :ptype lock_policy: DdlLockPolicy | None
        :param announcer: announces each run's writes to switched tables
            (:class:`_RunWindowAnnouncer`, the process's
            :class:`~threetears.core.collections.lost_writes.WriteBackstop`); ``None``
            announces none, said at WARNING after every run that applied a migration
        :ptype announcer: _RunWindowAnnouncer | None
        """
        #: replaced whole at each registration
        self._packages: Mapping[str, PackageMigrations] = MappingProxyType({})
        self._lock_policy = lock_policy if lock_policy is not None else DdlLockPolicy()
        self._announcer = announcer

    @property
    def packages(self) -> Mapping[str, PackageMigrations]:
        """return an immutable view of registered migration packages.

        the hub CLI walks this mapping to render ``migrations status``,
        ``migrations history``, and ``migrations current`` for every
        registered package without reaching into the runner's private
        storage. the returned object is a read-only :class:`Mapping` over
        the runner's current snapshot (which :meth:`register` replaces
        whole): it supports ``in``, ``len``, iteration, and
        ``.keys()``/``.values()``/``.items()`` / ``.get()``, but mutation
        attempts (``packages["x"] = y``, ``del packages["x"]``) raise
        :class:`TypeError` and it has no ``pop`` or ``clear``. this protects
        the runner's registration invariants (one :class:`
        PackageMigrations` per name; topological ordering relies on
        consistent membership) from accidental caller-side edits while
        still giving read-only consumers a direct, zero-copy view. the
        view is live: later :meth:`register` calls are visible to
        existing references, so callers holding a ``packages`` handle
        across a registration do not need to re-fetch. call
        :meth:`register` to add a package; there is no public remove
        operation by design (migration registrations are append-only
        within a process lifetime).

        :return: read-only mapping from package name to its
            :class:`PackageMigrations`
        :rtype: Mapping[str, PackageMigrations]
        """
        return _LivePackages(lambda: self._packages)

    def register(self, package: PackageMigrations) -> None:
        """
        register a PackageMigrations instance with the runner.

        the runner holds one registration per package name; registering
        the same name twice replaces the prior entry. callers typically
        register once at import time in a central composition root.

        :param package: package-scoped migration registrations
        :ptype package: PackageMigrations
        """
        self._packages = MappingProxyType({**self._packages, package.name: package})

    @traced
    async def apply_for_platform_schema(self, store: DataStore | MigrationSession, target: int | None = None) -> int:
        """
        apply all pending PLATFORM-scope migrations against store's schema.

        the caller must have bound the session to the target platform
        schema via search_path before calling. the runner does not
        qualify statements with a schema name. the whole run holds the
        database-wide DDL lock.

        :param store: a DataStore (pinned to one connection for the run) or
            one database session, bound to the platform schema via search_path
        :ptype store: DataStore | MigrationSession
        :param target: optional cap (inclusive) on applied version per
            package; if ``None`` apply everything. ignored when the
            package has no versions at or below the target.
        :ptype target: int | None
        :return: number of migrations applied across all platform packages
        :rtype: int
        :raises DdlLockTimeoutError: when the lock stayed held past the
            runner's ``lock_policy.max_wait``
        :raises DdlLockReleaseError: when the lock could not be given back
        :raises MissingDependencyError: on unresolved/cyclic depends_on
        :raises MigrationFailedError: wrapping original migration exception
        """
        async with self._locked(store) as session:
            # the run's window is read only for an announcer: with none there is nothing to announce
            began = await _clock(session) if self._announcer is not None else None
            await self._ensure_migrations_table(session)
            applied = await self._query_applied_versions(session)
            result = await self._apply_scope(session, MigrationScope.PLATFORM, target, applied)
            await _rebuild_unusable_indexes(session)
            await _after_each_run(session, self._topological_sort(MigrationScope.PLATFORM), applied)
            await self._announce_run(session, began, result)
        return result

    @traced
    async def apply_for_agent_schema(self, store: DataStore | MigrationSession, target: int | None = None) -> int:
        """
        apply all pending AGENT-scope migrations against store's schema.

        callers use this after creating an agent schema and setting
        search_path. composes every registered agent-scoped package in
        topological order so every agent schema looks identical after
        provisioning. the whole run holds the database-wide DDL lock, so
        runs against two agent schemas of one database take turns.

        :param store: a DataStore (pinned to one connection for the run) or
            one database session, bound to the agent schema via search_path
        :ptype store: DataStore | MigrationSession
        :param target: optional cap (inclusive) on applied version per
            package; if ``None`` apply everything.
        :ptype target: int | None
        :return: number of migrations applied across all agent packages
        :rtype: int
        :raises DdlLockTimeoutError: when the lock stayed held past the
            runner's ``lock_policy.max_wait``
        :raises DdlLockReleaseError: when the lock could not be given back
        :raises MissingDependencyError: on unresolved/cyclic depends_on
        :raises MigrationFailedError: wrapping original migration exception
        """
        async with self._locked(store) as session:
            # the run's window is read only for an announcer: with none there is nothing to announce
            began = await _clock(session) if self._announcer is not None else None
            await self._ensure_migrations_table(session)
            applied = await self._query_applied_versions(session)
            result = await self._apply_scope(session, MigrationScope.AGENT, target, applied)
            await _rebuild_unusable_indexes(session)
            await _after_each_run(session, self._topological_sort(MigrationScope.AGENT), applied)
            await self._announce_run(session, began, result)
        return result

    @traced
    async def preview_for_scope(
        self,
        store: DataStore | MigrationSession,
        scope: MigrationScope,
        target: int | None = None,
    ) -> PreviewStore:
        """
        simulate an apply and return the PreviewStore holding captured DDL.

        wraps the caller's store in a :class:`PreviewStore` and runs
        the normal apply sequence against the wrapper. the underlying
        store is only read from (for ``_schema_migrations`` bookkeeping
        SELECTs) and is never mutated by the preview sequence itself.

        the preview has no side effect on the underlying store: it reads
        ``_schema_migrations`` to decide which versions are pending -- a
        schema without the table has nothing applied, so a missing ledger
        is read as empty rather than created -- and captures every
        ``execute`` the runner would issue. it takes no lock: nothing it
        runs is DDL, and a captured body's ``create_table`` is captured
        too. that is what lets a preview run against an in-memory shim
        that is not a database at all.

        the returned PreviewStore exposes :meth:`captured_ddl` for a
        plain list of DDL strings and :meth:`captured_statements` for
        the full sequence including bookkeeping entries.

        :param store: a DataStore or one database session, bound to the
            target schema; only read from
        :ptype store: DataStore | MigrationSession
        :param scope: platform or agent scope
        :ptype scope: MigrationScope
        :param target: optional cap (inclusive) on applied version per
            package; if ``None`` preview everything pending.
        :ptype target: int | None
        :return: wrapper holding the captured statements
        :rtype: PreviewStore
        :raises MissingDependencyError: on unresolved/cyclic depends_on
        """
        applied = await self._read_applied_versions(_as_data_store(store))
        preview = PreviewStore(underlying=store)
        await self._apply_scope(_preview_data_store(preview), scope, target, applied)
        return preview

    @traced
    async def downgrade_for_scope(
        self,
        store: DataStore | MigrationSession,
        scope: MigrationScope,
        steps: int = 1,
    ) -> int:
        """
        roll back the last N applied migrations for the given scope.

        resolves the most-recently-applied migrations within the scope
        (ordered by date_applied descending) and executes each package's
        downgrade callable for them, most-recent first. removes the
        corresponding ``_schema_migrations`` rows.

        refuses to run if any targeted migration has no registered
        downgrade callable — raises :class:`MigrationError` naming the
        package and version, so the operator knows exactly which
        migration blocks the rollback. the rollback holds the
        database-wide DDL lock throughout.

        :param store: a DataStore (pinned to one connection for the run) or
            one database session, bound to the target schema
        :ptype store: DataStore | MigrationSession
        :param scope: platform or agent scope
        :ptype scope: MigrationScope
        :param steps: number of most-recent migrations to roll back
        :ptype steps: int
        :return: number of migrations rolled back
        :rtype: int
        :raises DdlLockTimeoutError: when the lock stayed held past the
            runner's ``lock_policy.max_wait``
        :raises DdlLockReleaseError: when the lock could not be given back
        :raises MigrationError: if any targeted migration has no downgrade
        :raises MigrationFailedError: if a downgrade body raises
        """
        if steps <= 0:
            msg = f"downgrade steps must be >= 1, got {steps}"
            raise MigrationError(msg)
        async with self._locked(store) as session:
            # the run's window is read only for an announcer: with none there is nothing to announce
            began = await _clock(session) if self._announcer is not None else None
            await self._ensure_migrations_table(session)
            history = await self._query_history(session)
            in_scope = {p.name for p in self._packages.values() if p.scope == scope}
            scope_history = [row for row in history if row["package"] in in_scope]
            if not scope_history:
                count = 0
            else:
                # roll back from most-recent backwards
                targets = list(reversed(scope_history))[:steps]
                # validate every target has a registered downgrade before
                # running any. partial rollbacks produce ambiguous DB state.
                for row in targets:
                    pkg_name = row["package"]
                    version_num = row["version"]
                    pkg = self._packages[pkg_name]
                    if version_num not in pkg.downgrades:
                        msg = (
                            f"no downgrade registered for {pkg_name}:{version_num}; "
                            "cannot roll back. add a @pkg.downgrade(N) callable "
                            "or use 'stamp --force' to reset bookkeeping manually."
                        )
                        raise MigrationError(msg)
                count = 0
                for row in targets:
                    pkg_name = row["package"]
                    version_num = row["version"]
                    pkg = self._packages[pkg_name]
                    down = pkg.downgrades[version_num]
                    count += await self._run_downgrade(session, pkg_name, version_num, down)
            await self._announce_run(session, began, count)
        return count

    @traced
    async def get_applied_history(self, store: DataStore | MigrationSession) -> list[dict[str, Any]]:
        """
        return the applied-migration history as ordered dict rows.

        rows are ordered by date_applied ascending; each row carries
        keys ``version``, ``package``, ``description``, ``date_applied``.
        a read: it issues no DDL and takes no lock, and a schema without
        ``_schema_migrations`` has an empty history.

        :param store: a DataStore or one database session, bound to the
            target schema
        :ptype store: DataStore | MigrationSession
        :return: chronological list of applied migrations
        :rtype: list[dict[str, Any]]
        """
        result = await self._read_history(_as_data_store(store))
        return result

    @traced
    async def current_versions(
        self,
        store: DataStore | MigrationSession,
        scope: MigrationScope,
    ) -> dict[str, int]:
        """
        return the current max-applied version per package for a scope.

        packages in the requested scope that have no rows applied yet
        return ``0``. packages outside the scope are omitted. a read: it
        issues no DDL and takes no lock.

        :param store: a DataStore or one database session, bound to the
            target schema
        :ptype store: DataStore | MigrationSession
        :param scope: platform or agent scope
        :ptype scope: MigrationScope
        :return: mapping of package name to current version
        :rtype: dict[str, int]
        """
        history = await self._read_history(_as_data_store(store))
        in_scope = {p.name for p in self._packages.values() if p.scope == scope}
        per_package: dict[str, int] = dict.fromkeys(in_scope, 0)
        for row in history:
            pkg = row["package"]
            ver = int(row["version"])
            if pkg in per_package and ver > per_package[pkg]:
                per_package[pkg] = ver
        return per_package

    @traced
    async def stamp_version(
        self,
        store: DataStore | MigrationSession,
        package_name: str,
        version_num: int,
        description: str = "stamped",
    ) -> None:
        """
        insert a ``_schema_migrations`` row without running any migration body.

        for disaster-recovery use when bookkeeping drifts from reality.
        callers MUST verify the schema matches the claimed state before
        stamping; a stamp with no matching schema is a lie the runner
        will trust forever. the stamp holds the database-wide DDL lock,
        so it cannot land in the middle of a run reading the same ledger.

        :param store: a DataStore (pinned to one connection for the run) or
            one database session, bound to the target schema
        :ptype store: DataStore | MigrationSession
        :param package_name: package to stamp
        :ptype package_name: str
        :param version_num: version number to record
        :ptype version_num: int
        :param description: description text to record; defaults to
            ``"stamped"`` so the history reads as operator-intervened
        :ptype description: str
        :raises DdlLockTimeoutError: when the lock stayed held past the
            runner's ``lock_policy.max_wait``
        :raises DdlLockReleaseError: when the lock could not be given back
        """
        async with self._locked(store) as session:
            await self._ensure_migrations_table(session)
            await session.execute(_INSERT_VERSION_SQL, version_num, package_name, description)

    @traced
    async def apply_package(self, store: DataStore | MigrationSession, package_name: str) -> int:
        """
        apply one named package's pending migrations against store's schema.

        used by per-package test harnesses that want to exercise a
        single package in isolation (MIG-07), and by a pod's table upgrade,
        whose generated steps are one package resumed by calling this
        again. does not resolve dependencies; callers must apply any
        depended-on packages first. holds the database-wide DDL lock like
        every other apply, and verifies the ledger's identity for the
        package before any body runs, as a scope apply does: a resumed run
        whose step numbering shifted must refuse rather than read the
        shifted steps as done.

        :param store: a DataStore (pinned to one connection for the run) or
            one database session, bound to the target schema via search_path
        :ptype store: DataStore | MigrationSession
        :param package_name: name of the registered package to apply
        :ptype package_name: str
        :return: number of migrations applied for the named package
        :rtype: int
        :raises KeyError: if package_name is not registered
        :raises DdlLockTimeoutError: when the lock stayed held past the
            runner's ``lock_policy.max_wait``
        :raises DdlLockReleaseError: when the lock could not be given back
        :raises LedgerMismatchError: when the ledger records a different
            migration than the package registers at an applied version
        :raises MigrationFailedError: wrapping original migration exception
        """
        if package_name not in self._packages:
            msg = f"package {package_name!r} not registered"
            raise KeyError(msg)
        package = self._packages[package_name]
        async with self._locked(store) as session:
            # the run's window is read only for an announcer: with none there is nothing to announce
            began = await _clock(session) if self._announcer is not None else None
            await self._ensure_migrations_table(session)
            applied = await self._query_applied_versions(session)
            self._verify_ledger_identity([package], applied)
            count = await self._apply_package_pending(session, package, applied)
            await _rebuild_unusable_indexes(session)
            await _after_each_run(session, [package], applied)
            await self._announce_run(session, began, count)
        return count

    def pending_sequence(self, scope: MigrationScope) -> list[tuple[str, int]]:
        """
        return ordered list of (package_name, version) tuples for a scope.

        returned list reflects topological ordering at the time of call;
        it ignores whether specific versions have already been applied,
        so it is useful for test introspection and migration authoring
        docs. does not touch any database.

        :param scope: platform or agent scope
        :ptype scope: MigrationScope
        :return: ordered (package_name, version) tuples
        :rtype: list[tuple[str, int]]
        :raises MissingDependencyError: on unresolved/cyclic depends_on
        """
        ordered_packages = self._topological_sort(scope)
        sequence: list[tuple[str, int]] = []
        for package in ordered_packages:
            for version_num in sorted(package.versions.keys()):
                sequence.append((package.name, version_num))
        return sequence

    # ------------------------------------------------------------------
    # internals
    # ------------------------------------------------------------------

    @asynccontextmanager
    async def _locked(self, store: DataStore | MigrationSession) -> AsyncIterator[DataStore]:
        """
        hold the database-wide DDL lock across a migration critical section.

        yields a DataStore bound to one connection whose session holds the
        lock: :meth:`DataStore.ddl_session` pins a pool-backed store to a
        connection it acquires, and a plain session is wrapped with
        :meth:`DataStore.over_session` and locked where it is. every
        statement of the section -- bookkeeping and migration bodies alike --
        goes through the yielded store, so all of them run on the session
        that holds the lock, and a body's ``create_table`` does not take the
        lock a second time. the lock is released when the section ends,
        however it ends.

        :param store: a DataStore or one database session
        :ptype store: DataStore | MigrationSession
        :return: async context manager yielding the locked store
        :rtype: AsyncIterator[DataStore]
        """
        async with _as_data_store(store).ddl_session(self._lock_policy) as locked:
            yield locked

    async def _apply_scope(
        self,
        store: DataStore,
        scope: MigrationScope,
        target: int | None,
        applied: dict[tuple[int, str], str | None],
    ) -> int:
        """
        apply every pending migration for the given scope.

        topologically orders packages, then walks them applying any
        version not already recorded in ``applied``, which the caller
        read once. halts on first failure after reverting bookkeeping for
        the failing migration.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :param scope: scope filter for registered packages
        :ptype scope: MigrationScope
        :param target: optional cap (inclusive) on version per package
        :ptype target: int | None
        :param applied: mapping of already-recorded (version, package_name)
            to description; updated as migrations apply
        :ptype applied: dict[tuple[int, str], str | None]
        :return: count of successful migrations applied
        :rtype: int
        :raises MissingDependencyError: on unresolved/cyclic depends_on
        :raises MigrationFailedError: wrapping original migration exception
        """
        ordered = self._topological_sort(scope)
        # before any body runs: a ledger that disagrees with this build is not
        # something to apply the pending tail on top of. doing so would write
        # new rows into bookkeeping already known to be describing a different
        # sequence of migrations than the one that actually ran.
        self._verify_ledger_identity(ordered, applied)
        count = 0
        for package in ordered:
            applied_count = await self._apply_package_pending(store, package, applied, target)
            count += applied_count
        # still under the run's DDL lock: every switched-on table these packages create carries its epoch, the
        # table's switch (threetears.core.collections.lost_writes.tables_switched_by_epoch) and what every reader of
        # what it changed reads (a restore, the writers' backstop, a keys-unknown page). One that does not is refused,
        # naming why (epoch_catalog.refuse_tables_without_epoch). WHY only a package the run brought to its last
        # migration: a run capped by `target` builds an older shape on purpose (an upgrade path's proof builds to the
        # version before the one it proves), and a package's epoch migration may lie past the cap; the run that
        # reaches the package's last migration judges its tables
        tables = sorted(
            {
                name
                for package in ordered
                if all((version, package.name) in applied for version in package.versions)
                for name in package.write_generation_tables
            }
        )
        if tables:
            await switched_tables_without_epoch(store, tables)
        # every run, whatever it declares: no versioned (page-written) table of this schema may carry a per-row
        # trigger, so no migration, hand-written statement or older replica brings the slow path back (append-only
        # L3, decision 4; threetears.core.ddl.epoch_catalog)
        await refuse_row_triggers_here(store)
        # every run: a stamped table a write may move between tenants (TableSchema(moveable=...)) has the moves table
        # its moving writes append to, in its own schema; without it each such write fails at write time
        # (threetears.core.ddl.tenant_moves, epoch_catalog.refuse_moveable_without_moves)
        await refuse_moveable_without_moves_here(store)
        return count

    async def _announce_run(self, store: DataStore, began: datetime | None, count: int) -> None:
        """announce the run's writes to switched tables, from the change notes of its window, once it applied any.

        :param store: the run's locked store
        :ptype store: DataStore
        :param began: the run's start, by the database's clock; ``None`` when the runner has no announcer
        :ptype began: datetime | None
        :param count: the migrations it applied (or rolled back)
        :ptype count: int
        :return: nothing
        :rtype: None
        """
        if count < 1:
            return
        if self._announcer is None or began is None:
            log.warning(
                "a migration run wrote with no announcer: followers of the switched tables it wrote are not told; "
                "give the runner the process's WriteBackstop (MigrationRunner(announcer=...))",
                extra={"extra_data": {"applied": count}},
            )
            return
        rows = await store.query(_CLOCK_SQL)
        ended, schema = rows[0]["now"], str(rows[0]["schema_name"])
        await self._announcer.announce_window(began, ended, schema=schema)

    async def _apply_package_pending(
        self,
        store: DataStore,
        package: PackageMigrations,
        applied: dict[tuple[int, str], str | None],
        target: int | None = None,
    ) -> int:
        """
        apply pending migrations for one package in ascending version order.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :param package: package whose pending migrations run
        :ptype package: PackageMigrations
        :param applied: mapping of already-recorded (version, package_name) to
            description; verified against this build by
            :meth:`_verify_ledger_identity` before this runs
        :ptype applied: dict[tuple[int, str], str | None]
        :param target: optional cap (inclusive) on version within the package
        :ptype target: int | None
        :return: count of migrations this call applied
        :rtype: int
        :raises MigrationFailedError: wrapping original migration exception
        """
        count = 0
        descriptions = package.descriptions
        for version_num, func in sorted(package.versions.items()):
            if target is not None and version_num > target:
                break
            key = (version_num, package.name)
            if key in applied:
                continue
            description = descriptions[version_num]
            count += await self._run_one(store, package.name, version_num, func, description)
            applied[key] = description
        return count

    async def _run_one(
        self,
        store: DataStore,
        package_name: str,
        version_num: int,
        func: MigrationFunc,
        description: str,
    ) -> int:
        """
        execute one migration callable and record it in ``_schema_migrations``.

        on exception, reverts the bookkeeping row for this migration and
        raises :class:`MigrationFailedError` so the caller can drop the
        schema cleanly. previously-applied migrations keep their
        recorded version — only the failing migration is reverted.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :param package_name: name of package owning this migration
        :ptype package_name: str
        :param version_num: version number of this migration
        :ptype version_num: int
        :param func: async migration body taking the run's store
        :ptype func: MigrationFunc
        :param description: the registered ledger description for this version
        :ptype description: str
        :return: 1 on success (return type matches caller's counter)
        :rtype: int
        :raises MigrationFailedError: wrapping original migration exception
        """
        log.info(
            "applying migration package=%s version=%d description=%s",
            package_name,
            version_num,
            description,
        )
        try:
            await func(store)
            await store.execute(_INSERT_VERSION_SQL, version_num, package_name, description)
        except Exception as exc:
            # best-effort revert of the version row in case the migration
            # body partially inserted the bookkeeping (it should not, but
            # belt-and-suspenders is the right default in a runner).
            try:
                await store.execute(_DELETE_VERSION_SQL, version_num, package_name)
            except Exception as revert_exc:
                contain(
                    revert_exc,
                    log=log,
                    what=(
                        f"revert of _schema_migrations row failed: package={package_name} "
                        f"version={version_num} error={revert_exc}"
                    ),
                )
            msg = f"migration {package_name}:{version_num} ({description}) failed: {exc}"
            raise MigrationFailedError(msg) from exc
        log.info(
            "migration applied package=%s version=%d description=%s",
            package_name,
            version_num,
            description,
        )
        return 1

    async def _run_downgrade(
        self,
        store: DataStore,
        package_name: str,
        version_num: int,
        func: MigrationFunc,
    ) -> int:
        """
        execute one downgrade callable and delete its ``_schema_migrations`` row.

        on exception re-raises as :class:`MigrationFailedError` naming
        the package and version so the operator sees which downgrade
        failed. does not attempt to re-apply the upgrade — a failed
        downgrade leaves the bookkeeping row intact so the schema is
        still provably at version N; the operator decides how to
        proceed.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :param package_name: name of package owning the downgrade
        :ptype package_name: str
        :param version_num: version number being rolled back
        :ptype version_num: int
        :param func: async downgrade body taking the run's store
        :ptype func: MigrationFunc
        :return: 1 on success
        :rtype: int
        :raises MigrationFailedError: wrapping original downgrade exception
        """
        description = func.__name__
        log.info(
            "rolling back migration package=%s version=%d description=%s",
            package_name,
            version_num,
            description,
        )
        try:
            await func(store)
            await store.execute(_DELETE_VERSION_SQL, version_num, package_name)
        except Exception as exc:
            msg = (
                f"downgrade {package_name}:{version_num} ({description}) failed: {exc}. "
                f"bookkeeping row left intact so apparent version is unchanged."
            )
            raise MigrationFailedError(msg) from exc
        log.info(
            "migration rolled back package=%s version=%d description=%s",
            package_name,
            version_num,
            description,
        )
        return 1

    async def _query_history(self, store: DataStore) -> list[dict[str, Any]]:
        """
        read the chronological apply-history from ``_schema_migrations``, which exists.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :return: list of rows ordered by date_applied
        :rtype: list[dict[str, Any]]
        """
        rows = await store.query(_SELECT_APPLIED_HISTORY_SQL)
        result = [dict(r) for r in rows]
        return result

    async def _read_history(self, store: DataStore) -> list[dict[str, Any]]:
        """
        read the apply-history for a read-only caller: empty when there is no ledger.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :return: list of rows ordered by date_applied
        :rtype: list[dict[str, Any]]
        """
        result: list[dict[str, Any]] = []
        if await self._ledger_present(store):
            result = await self._query_history(store)
        return result

    async def _ledger_present(self, store: DataStore) -> bool:
        """
        report whether ``_schema_migrations`` exists in the store's current schema.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :return: True when the table exists
        :rtype: bool
        """
        rows = await store.query(_MIGRATIONS_TABLE_PRESENT_SQL)
        present = bool(rows and rows[0]["present"])
        return present

    async def _ensure_migrations_table(self, store: DataStore) -> None:
        """
        create ``_schema_migrations`` when it does not exist, on a store holding the DDL lock.

        only the writing entry points call this, and only on the store
        :meth:`_locked` yielded, whose session already holds the lock -- so
        the create runs under it without taking it again. it looks for the
        table first, so a schema that has its ledger costs one read and no
        DDL; the read-only entry points never create the ledger at all, and
        read a missing one as empty.

        :param store: the locked store of a writing entry point
        :ptype store: DataStore
        """
        if not await self._ledger_present(store):
            await store.execute(_CREATE_MIGRATIONS_TABLE_SQL)

    async def _query_applied_versions(self, store: DataStore) -> dict[tuple[int, str], str | None]:
        """
        query ``_schema_migrations``, which exists, for applied versions and their descriptions.

        a mapping rather than a set because the description is what
        :meth:`_verify_ledger_identity` compares; membership alone cannot
        distinguish a version that ran from a version whose NUMBER ran
        carrying somebody else's migration.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :return: mapping of (version, package_name) to recorded description
        :rtype: dict[tuple[int, str], str | None]
        """
        rows = await store.query(_SELECT_APPLIED_VERSIONS_SQL)
        result = {(row["version"], row["package"]): row.get("description") for row in rows}
        return result

    async def _read_applied_versions(self, store: DataStore) -> dict[tuple[int, str], str | None]:
        """
        read applied versions for a read-only caller: empty when there is no ledger.

        :param store: store bound to the target schema
        :ptype store: DataStore
        :return: mapping of (version, package_name) to recorded description
        :rtype: dict[tuple[int, str], str | None]
        """
        result: dict[tuple[int, str], str | None] = {}
        if await self._ledger_present(store):
            result = await self._query_applied_versions(store)
        return result

    def _verify_ledger_identity(
        self,
        ordered: list[PackageMigrations],
        applied: dict[tuple[int, str], str | None],
    ) -> None:
        """
        refuse to apply when the ledger names a different migration than the code.

        compares the ``description`` recorded at apply time against the
        description the code now registers at that version
        (:attr:`PackageMigrations.descriptions`: a function's ``__name__``,
        or a generated step's explicit name). they diverge when migrations are
        renumbered and the resulting build meets a database that applied
        the old numbering: every shifted version reads as already applied,
        so its body never runs, and the version vacated at the bottom of
        the shift is skipped entirely.

        only versions this build still defines are compared. a ledger row
        AHEAD of the code is an older deployment meeting a database a
        newer one has already migrated -- an ordinary staged rollout, and
        failing it here would make one an outage.

        a row with no recorded description is left alone: it predates the
        runner recording one, and inventing a verdict from its absence
        would fail every database old enough to have one.

        :param ordered: packages in the scope being applied
        :ptype ordered: list[PackageMigrations]
        :param applied: mapping of (version, package_name) to recorded description
        :ptype applied: dict[tuple[int, str], str | None]
        :return: nothing when every comparable row agrees
        :rtype: None
        :raises LedgerMismatchError: naming the version and both migrations
        """
        mismatches: list[str] = []
        for package in ordered:
            for version_num, description in sorted(package.descriptions.items()):
                recorded = applied.get((version_num, package.name))
                if recorded is None:
                    continue
                if recorded != description:
                    mismatches.append(
                        f"{package.name}:{version_num} recorded as '{recorded}' but this build has '{description}'",
                    )
        if mismatches:
            joined = "; ".join(mismatches)
            msg = (
                f"_schema_migrations disagrees with this build about {len(mismatches)} "
                f"migration(s): {joined}. this database applied a different numbering, so "
                f"every listed version reads as already applied and its body never ran. "
                f"recreate the database, or apply the skipped migrations deliberately and "
                f"stamp them -- do not edit the ledger to match"
            )
            raise LedgerMismatchError(msg)

    def _topological_sort(self, scope: MigrationScope) -> list[PackageMigrations]:
        """
        topologically order packages in the given scope by depends_on.

        implements Kahn's algorithm over the scope's registered
        packages. packages outside the requested scope are filtered out
        before sorting so platform/agent scopes order independently.
        depends_on edges that point to packages in a different scope
        still have to resolve — they are treated as missing — because
        platform and agent schemas cannot depend on each other at apply
        time anyway.

        :param scope: scope to filter on
        :ptype scope: MigrationScope
        :return: packages ordered so dependencies precede dependents
        :rtype: list[PackageMigrations]
        :raises MissingDependencyError: on unresolved/cyclic depends_on
        """
        # Filter to the requested scope.
        in_scope: dict[str, PackageMigrations] = {
            name: pkg for name, pkg in self._packages.items() if pkg.scope == scope
        }

        # Build indegree map and adjacency list restricted to in-scope packages.
        indegree: dict[str, int] = dict.fromkeys(in_scope, 0)
        dependents: dict[str, list[str]] = {name: [] for name in in_scope}
        for pkg in in_scope.values():
            for dep_name in pkg.depends_on:
                if dep_name not in in_scope:
                    msg = (
                        f"package {pkg.name!r} (scope={scope.value}) depends_on "
                        f"{dep_name!r} which is not registered in the same scope"
                    )
                    raise MissingDependencyError(msg)
                indegree[pkg.name] += 1
                dependents[dep_name].append(pkg.name)

        # Kahn's algorithm. To make ordering deterministic regardless of
        # Python dict insertion order we pick the alphabetically-smallest
        # zero-indegree node at each step.
        queue: list[str] = sorted(name for name, deg in indegree.items() if deg == 0)
        ordered: list[PackageMigrations] = []
        while queue:
            name = queue.pop(0)
            ordered.append(in_scope[name])
            for dependent in dependents[name]:
                indegree[dependent] -= 1
                if indegree[dependent] == 0:
                    # keep queue sorted so ordering is deterministic
                    queue.append(dependent)
                    queue.sort()

        if len(ordered) != len(in_scope):
            remaining = sorted(name for name, deg in indegree.items() if deg > 0)
            msg = f"cycle detected or unresolved dependency among packages: {remaining!r}"
            raise MissingDependencyError(msg)

        return ordered


def _preview_data_store(preview: PreviewStore) -> DataStore:
    """
    wrap a preview in the DataStore its captured migration bodies receive.

    the store is marked as holding the DDL lock because nothing it runs is
    DDL: every ``execute`` -- a body's ``create_table`` included -- is
    captured, so there is nothing for a lock to guard, and taking one would
    fail against a preview whose underlying store is an in-memory shim.

    :param preview: the capturing wrapper
    :ptype preview: PreviewStore
    :return: a DataStore over the preview
    :rtype: DataStore
    """
    result = DataStore.over_session(preview, holds_ddl_lock=True)
    return result


class _Fetching:
    """a migration store read through ``fetch``, as :mod:`threetears.core.ddl.index_health` reads a connection."""

    def __init__(self, store: DataStore) -> None:
        self._store = store

    async def fetch(self, sql: str, *params: Any) -> list[dict[str, Any]]:
        """the statement's rows.

        :param sql: the statement
        :ptype sql: str
        :param params: its parameters
        :ptype params: Any
        :return: the rows
        :rtype: list[dict[str, Any]]
        """
        return await self._store.query(sql, *params)

    async def execute(self, sql: str, *params: Any) -> str:
        """run a statement.

        :param sql: the statement
        :ptype sql: str
        :param params: its parameters
        :ptype params: Any
        :return: its status
        :rtype: str
        """
        return await self._store.execute(sql, *params)


async def _rebuild_unusable_indexes(store: DataStore) -> None:
    """
    build again every index of the run's schema that a failed build left unusable, still under the run's DDL lock.

    An online ``CREATE INDEX`` on YugabyteDB that fails part way, or races other DDL on the database, leaves its index
    behind not valid, and ``CREATE INDEX IF NOT EXISTS`` takes it as present ever after. Any migration's index
    statement can meet that, so the run repairs its schema once, at its end, rather than each statement after itself
    (:func:`~threetears.core.ddl.index_health.rebuild_unusable_indexes`). A unique index whose table holds duplicate
    keys refuses the run, naming them.

    :param store: the run's locked store, bound to its schema
    :ptype store: DataStore
    :return: nothing
    :rtype: None
    :raises IndexDuplicateKeysError: when an unusable unique index's table holds duplicate keys
    :raises IndexStillUnusableError: when an index is still unusable after it was built again
    """
    rows = await store.query("SELECT current_schema() AS schema_name")
    schema = rows[0]["schema_name"] if rows else None
    if schema:
        await rebuild_unusable_indexes(_Fetching(store), [schema])


async def _after_each_run(
    store: DataStore, packages: list[PackageMigrations], applied: Mapping[tuple[int, str], str | None]
) -> None:
    """call each package's :meth:`~PackageMigrations.after_each_run` bodies, in order, for every package the run left
    at its last migration, still under the run's DDL lock.

    WHY only those: a run capped by ``target`` builds an older shape on purpose, and what a body reads may not exist
    yet; the run that reaches the package's last migration reads the schema it will serve.

    :param store: the run's locked store, bound to its schema
    :ptype store: DataStore
    :param packages: the run's packages, in the order it applied them
    :ptype packages: list[PackageMigrations]
    :param applied: every (version, package) the schema's ledger holds after the run
    :ptype applied: Mapping[tuple[int, str], str | None]
    :return: nothing
    :rtype: None
    """
    for package in packages:
        if all((version, package.name) in applied for version in package.versions):
            for body in package.after_each_run_bodies:
                await body(store)


async def _clock(store: DataStore) -> datetime:
    """the database's clock now, as a change note is stamped by it.

    :param store: the run's store
    :ptype store: DataStore
    :return: ``clock_timestamp()``
    :rtype: datetime
    """
    rows = await store.query(_CLOCK_SQL)
    now: datetime = rows[0]["now"]
    return now


def _as_data_store(store: DataStore | MigrationSession) -> DataStore:
    """
    return ``store`` as a DataStore, wrapping a plain session over itself.

    migration bodies are typed to receive a DataStore, and the runner keeps
    that true: a DataStore is used as it is (and pinned when locked), any
    other session gets :meth:`DataStore.over_session`.

    :param store: a DataStore or one database session
    :ptype store: DataStore | MigrationSession
    :return: the store, as a DataStore
    :rtype: DataStore
    """
    result = store if isinstance(store, DataStore) else DataStore.over_session(store)
    return result
