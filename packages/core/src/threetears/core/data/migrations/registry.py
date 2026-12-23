"""
package-scoped migration registration.

a :class:`PackageMigrations` holds the ordered set of version-tagged
async callables contributed by a single package (e.g. agent-workspace,
agent-memory). the canonical :class:`~threetears.core.data.migrations.
runner.MigrationRunner` composes multiple PackageMigrations into a
single topologically-ordered apply sequence.

package registration replaces the old pattern of each 3tears package
owning its own standalone MigrationRunner. the runner now composes
instead of duplicating, which is what lets the hub produce agent
schemas that include every package's tables in one coherent step.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from types import MappingProxyType
from typing import Any, TYPE_CHECKING

from threetears.core.collections.generation import WriteGeneration
from threetears.core.ddl.errors import DuplicateVersionError
from threetears.core.data.migrations.scope import MigrationScope

__all__ = [
    "MigrationFunc",
    "PackageMigrations",
]

if TYPE_CHECKING:
    from threetears.core.data.store import DataStore


MigrationFunc = Callable[["DataStore"], Awaitable[None]]


class PackageMigrations:
    """
    ordered set of versioned migrations contributed by one package.

    each registered package declares:

    - ``name`` — unique identifier used for dependency resolution and
      for the ``package`` column in ``_schema_migrations``.
    - ``scope`` — whether the migrations target the platform or agent
      schema.
    - ``depends_on`` — tuple of other package names whose migrations
      must complete before this package's migrations run.

    callers add migrations via the ``version`` decorator, which wraps
    an async callable receiving a DataStore and keys it by integer
    version. versions are unique within one package.

    every registration carries a description, the text the runner writes
    to ``_schema_migrations.description`` and compares on every later run
    to prove the ledger names the migration the code has at that version.
    ``version`` describes a migration by its function's ``__name__``;
    ``step`` takes the description explicitly, for generated step bodies
    whose closures all share one ``__name__``.

    :param name: unique package identifier
    :ptype name: str
    :param scope: platform-scope or agent-scope migrations
    :ptype scope: MigrationScope
    :param depends_on: other package names that must complete first
    :ptype depends_on: tuple[str, ...]
    """

    def __init__(
        self,
        name: str,
        scope: MigrationScope,
        depends_on: tuple[str, ...] = (),
    ) -> None:
        """
        initialize an empty registration bound to a package identifier.

        :param name: unique package identifier
        :ptype name: str
        :param scope: migration scope (platform or agent)
        :ptype scope: MigrationScope
        :param depends_on: other package names that must run first
        :ptype depends_on: tuple[str, ...]
        """
        self._name = name
        self._scope = scope
        self._depends_on = tuple(depends_on)
        #: each replaced whole as migrations register
        self._versions: Mapping[int, MigrationFunc] = MappingProxyType({})
        self._descriptions: Mapping[int, str] = MappingProxyType({})
        self._step_names: frozenset[str] = frozenset()
        self._downgrades: Mapping[int, MigrationFunc] = MappingProxyType({})
        self._write_generation_tables: tuple[str, ...] = ()
        self._after_each_run: tuple[MigrationFunc, ...] = ()

    @property
    def name(self) -> str:
        """
        return the unique package identifier.

        :return: package name as registered at construction
        :rtype: str
        """
        return self._name

    def mark_write_generation(self, *tables: Any) -> None:
        """declare tables this package creates whose writes advance a write generation.

        The runner gives each its change-note triggers at the end of every run, under the run's DDL
        lock, so a switched-on table carries them from the run that creates it, and refuses one it cannot give them
        (``threetears.core.collections.lost_writes``). Each is the table's ``TableSchema`` with
        ``write_generation=WRITE_GENERATION`` -- the declaration the collection class reads too -- or, for a
        collection with no ``TableSchema``, its table name.

        :param tables: ``TableSchema`` instances, or table names
        :ptype tables: Any
        :return: nothing
        :rtype: None
        :raises ValueError: for a ``TableSchema`` that does not declare ``write_generation=WRITE_GENERATION``
        """
        for table in tables:
            if isinstance(table, str):
                self._write_generation_tables = (*self._write_generation_tables, table)
                continue
            if not isinstance(getattr(table, "write_generation", None), WriteGeneration):
                raise ValueError(
                    f"{getattr(table, 'name', table)!r} is marked by package {self._name!r} but its schema does "
                    "not declare write_generation=True; the class and the migration would disagree"
                )
            self._write_generation_tables = (*self._write_generation_tables, str(table.name))

    @property
    def write_generation_tables(self) -> tuple[str, ...]:
        """the switched-on tables this package creates, by name.

        :return: the table names, as declared
        :rtype: tuple[str, ...]
        """
        return self._write_generation_tables

    def after_each_run(self, body: MigrationFunc) -> MigrationFunc:
        """declare a body the runner calls at the end of every run that leaves this package at its last migration.

        It runs whether or not the run applied any of the package's migrations, after the run's index repair, under the
        run's DDL lock, on the run's store, in registration order; a preview never runs it. It is for what follows the
        schema as built rather than as asked: a schema keeps what its first run built, and a later run under another
        setting applies nothing, so a declaration made from the setting alone can disagree with the catalog. Reading
        the catalog here, on every run, keeps the two one. An exception it raises fails the run.

        :param body: async callable taking the run's DataStore
        :ptype body: MigrationFunc
        :return: ``body`` unchanged
        :rtype: MigrationFunc
        """
        self._after_each_run = (*self._after_each_run, body)
        return body

    @property
    def after_each_run_bodies(self) -> tuple[MigrationFunc, ...]:
        """the bodies :meth:`after_each_run` declared, in order.

        :return: the bodies
        :rtype: tuple[MigrationFunc, ...]
        """
        return self._after_each_run

    @property
    def scope(self) -> MigrationScope:
        """
        return the migration scope.

        :return: platform-scope or agent-scope enum value
        :rtype: MigrationScope
        """
        return self._scope

    @property
    def depends_on(self) -> tuple[str, ...]:
        """
        return the tuple of package names this package depends on.

        :return: immutable tuple of dependency package names
        :rtype: tuple[str, ...]
        """
        return self._depends_on

    @property
    def versions(self) -> dict[int, MigrationFunc]:
        """
        return the dict of registered migrations keyed by version.

        :return: copy of the version-to-callable mapping
        :rtype: dict[int, MigrationFunc]
        """
        return dict(self._versions)

    @property
    def descriptions(self) -> dict[int, str]:
        """
        return the ledger description of every registered migration keyed by version.

        the description is what the runner records in
        ``_schema_migrations.description`` when it applies a version and
        what it compares against the recorded row on every later run: the
        function's ``__name__`` for a :meth:`version` registration, the
        explicit name for a :meth:`step` registration.

        :return: copy of the version-to-description mapping
        :rtype: dict[int, str]
        """
        return dict(self._descriptions)

    @property
    def downgrades(self) -> dict[int, MigrationFunc]:
        """
        return the dict of registered downgrade callables keyed by version.

        a downgrade callable is the inverse of the upgrade at the same
        version. packages declare downgrades only when they want to be
        rollbackable — packages without downgrades raise at rollback
        time so the operator knows they have to intervene manually.

        :return: copy of the version-to-downgrade-callable mapping
        :rtype: dict[int, MigrationFunc]
        """
        return dict(self._downgrades)

    def version(self, n: int) -> Callable[[MigrationFunc], MigrationFunc]:
        """
        decorator registering a migration callable at an integer version.

        :param n: unique version number within this package
        :ptype n: int
        :return: decorator that records the callable and returns it
        :rtype: Callable[[MigrationFunc], MigrationFunc]
        :raises DuplicateVersionError: if version already registered
        """

        def decorator(func: MigrationFunc) -> MigrationFunc:
            """
            register callable at version n within the enclosing package.

            :param func: async callable taking a DataStore
            :ptype func: MigrationFunc
            :return: input callable unchanged
            :rtype: MigrationFunc
            :raises DuplicateVersionError: if version already registered
            """
            self._register(n, func, func.__name__)
            return func

        return decorator

    def step(self, n: int, *, name: str) -> Callable[[MigrationFunc], MigrationFunc]:
        """
        decorator registering a migration callable at version n under an explicit name.

        for step bodies built at run time, such as the steps a pod's table
        upgrade is generated into. such bodies are closures sharing one
        ``__name__``, so the name the ledger records and verifies has to be
        given: a stable one such as ``v4_step2_rename_title_to_name``, the
        same every time the same step is generated, so a resumed run can
        tell a step it already applied from a different step now at that
        number. steps and :meth:`version` registrations share one numbering,
        and a step name is unique within the package.

        :param n: unique version number within this package
        :ptype n: int
        :param name: stable ledger description for this step; not blank
        :ptype name: str
        :return: decorator that records the callable and returns it
        :rtype: Callable[[MigrationFunc], MigrationFunc]
        :raises ValueError: if name is blank
        :raises DuplicateVersionError: if version or step name already registered
        """
        if not name.strip():
            msg = f"package {self._name!r}: step {n} needs a non-blank name, the ledger records nothing else"
            raise ValueError(msg)

        def decorator(func: MigrationFunc) -> MigrationFunc:
            """
            register callable at version n under the enclosing step name.

            :param func: async callable taking a DataStore
            :ptype func: MigrationFunc
            :return: input callable unchanged
            :rtype: MigrationFunc
            :raises DuplicateVersionError: if version or step name already registered
            """
            if name in self._step_names:
                msg = f"package {self._name!r}: step name {name!r} already registered"
                raise DuplicateVersionError(msg)
            self._register(n, func, name)
            self._step_names = self._step_names | {name}
            return func

        return decorator

    def _register(self, n: int, func: MigrationFunc, description: str) -> None:
        """
        record a migration callable and its ledger description at version n.

        :param n: unique version number within this package
        :ptype n: int
        :param func: async callable taking a DataStore
        :ptype func: MigrationFunc
        :param description: text the ledger records and verifies for version n
        :ptype description: str
        :raises DuplicateVersionError: if version already registered
        """
        if n in self._versions:
            msg = f"package {self._name!r}: migration version {n} already registered"
            raise DuplicateVersionError(msg)
        self._versions = MappingProxyType({**self._versions, n: func})
        self._descriptions = MappingProxyType({**self._descriptions, n: description})

    def downgrade(self, n: int) -> Callable[[MigrationFunc], MigrationFunc]:
        """
        decorator registering a downgrade callable paired with version n.

        the downgrade callable must be the inverse of the upgrade at
        the same version: if the upgrade created a table, the downgrade
        drops it; if the upgrade added a column, the downgrade removes
        it. downgrades are optional — packages without downgrades are
        one-way, and the runner refuses to roll them back.

        :param n: version number whose upgrade this downgrade inverts
        :ptype n: int
        :return: decorator that records the callable and returns it
        :rtype: Callable[[MigrationFunc], MigrationFunc]
        :raises DuplicateVersionError: if downgrade already registered at n
        """

        def decorator(func: MigrationFunc) -> MigrationFunc:
            """
            register downgrade callable at version n.

            :param func: async callable taking a DataStore
            :ptype func: MigrationFunc
            :return: input callable unchanged
            :rtype: MigrationFunc
            :raises DuplicateVersionError: if downgrade already registered
            """
            if n in self._downgrades:
                msg = f"package {self._name!r}: downgrade for version {n} already registered"
                raise DuplicateVersionError(msg)
            self._downgrades = MappingProxyType({**self._downgrades, n: func})
            return func

        return decorator
