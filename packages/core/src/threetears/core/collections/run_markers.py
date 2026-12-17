"""the run-marker table's declaration: one row a whole run of a versioned table deleted (:mod:`~threetears.core.ddl.run_markers`).

A consumer that declares versioned tables (``TableSchema(row_epoch=row_versions(...))``) and deletes whole runs of them
(``delete_prefixes``) declares this table beside them, in the same schema, so it is created with them: its DDL is
``RUN_MARKERS_SCHEMA.create_statements(yugabyte=...)``. Its rows are written by the store running the delete (the hub's
broker on the L3 rail, 3tears' ``SqlL3Backend`` on a direct connection), never by a collection of its own.

**Its key**: ``(table_name, scope, prefix, epoch)``, every marker of a run of a table together, oldest first (on
YugabyteDB the first column hashed, the rest ascending). A read of "is this run gone, and since which epoch" is one
probe of the key's first three columns; the restore of one scope finds its markers by ``(table_name, scope)``. The
table holds a row a run deleted (23 on the night of 2026-11-03), so one tablet a table is no hot spot.

**A writer that stamps its markers requires the hub that writes them** (:func:`require_marker_versions`). The stamp
(``delete_prefixes(source_version=...)``, ``reset_table(source_version=...)``) rides the request on the L3 rail, and a
broker built before it reads the field ignores it without an error: the marker is written unversioned and counts for
every reader, a dead write's clear included. The writer asks once, at its start, before any write can begin.
"""

from __future__ import annotations

from typing import Any, Final

from threetears.core.backends.broker_generation import MARKER_VERSIONS
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.ddl.run_markers import RUN_MARKERS_TABLE, TABLE_RESET_SCOPE
from threetears.core.eviction import Declared, Policy
from threetears.core.keyed import AnyOf, Sort, keyset_rows
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.interfaces.errors import PicklesWhole
from threetears.interfaces.keyed.keys import OPERATOR_RESET_VERSION, RUN_MARKER_VERSION

__all__ = ["RUN_MARKERS_SCHEMA", "MarkerVersionsMissingError", "newest_unstamped_clear", "require_marker_versions"]

#: the run-marker table: the table a run of was deleted, the run's scope and key prefix as text, the delete's epoch
RUN_MARKERS_SCHEMA: Final = TableSchema(
    # the name and key spelled here, not by RUN_MARKERS_TABLE and its column constant: the no-whole-reads walk reads a
    # declaration's names only from its own module, and judges every read of the table by this key
    # (test_run_markers_schema holds them equal)
    name="threetears_run_markers",
    primary_key=("table_name", "scope", "prefix", "epoch"),
    columns=[
        Column("table_name", STRING_TYPE),
        Column("scope", STRING_TYPE),
        Column("prefix", STRING_TYPE),
        Column("epoch", BIGINT_TYPE),
        # the write that wrote the marker (owner, 2026-12-13: a dead write's clear counts for no reader); nullable, an
        # older writer's marker NULL, read as "counts". A table made before it gains it by
        # threetears.core.ddl.run_markers.RUN_MARKERS_EXPAND (the expand step)
        Column("source_version", BIGINT_TYPE, nullable=True),
    ],
    # it lives among the owner's versioned tables, in the owner's own schema, so its tenancy is that schema
    tenancy=TENANT_BY_SCHEMA,
    l1_eviction=Declared(Policy.EVICTABLE, "a run's markers are read by key from L3; a cache of them may be dropped"),
)


class MarkerVersionsMissingError(PicklesWhole, RuntimeError):
    """the hub's broker does not write a marker's write version: a writer's markers would be unversioned without a word,
    so it never begins a write.

    :ivar capability: the capability's name (:data:`~threetears.core.backends.broker_generation.MARKER_VERSIONS`)
    """

    def __init__(self, capability: str = MARKER_VERSIONS) -> None:
        self.capability = capability
        super().__init__(
            f"the hub does not announce {capability!r}: its broker ignores the source_version a prefix delete or a "
            f"table reset carries, so every run and reset marker this writer wrote would be unversioned and a dead "
            f"write's clear would count for every reader. Roll the hub to a build that announces {capability!r} "
            f"before the pods; this writer begins no write until then"
        )


async def require_marker_versions(l3: Any) -> None:
    """refuse, at a writer's start and before any write begins, a hub whose broker does not write the run and reset
    markers' write versions (:data:`~threetears.core.backends.broker_generation.MARKER_VERSIONS`).

    An L3 reached through the hub's broker (anything with ``hub_capabilities``) is asked once. An L3 reached directly (a
    SQL pool, a test's) has no broker between: ``SqlL3Backend`` writes the version itself, and nothing is asked.

    :param l3: the writer's L3
    :ptype l3: Any
    :return: nothing
    :rtype: None
    :raises MarkerVersionsMissingError: when the hub does not announce it
    """
    probe = getattr(l3, "hub_capabilities", None)
    if probe is None:
        return
    if MARKER_VERSIONS not in await probe():
        raise MarkerVersionsMissingError(MARKER_VERSIONS)


async def newest_unstamped_clear(l3: Any, name: str, schema: str | None, text: str) -> int | None:
    """the epoch of the newest marker no write version names that applies to the state ``text`` of the table its
    markers name ``name``: its run markers and the table's resets, read by the run markers' key ``(table_name,
    scope)``; the rows read are the state's markers and the table's resets alone, never another state's. None of
    them older than the table's newest operator's reset (:data:`OPERATOR_RESET_VERSION`), which that same read holds.

    :param l3: the L3 the markers are read from
    :ptype l3: Any
    :param name: the table's name, as its markers name it
    :ptype name: str
    :param schema: the schema the markers live in, or None to read them bare by the session's search path
    :ptype schema: str | None
    :param text: the state, as its markers' scope names it
    :ptype text: str
    :return: the newest such marker's epoch, or None
    :rtype: int | None
    """
    # the markers are in the table's own schema: named as the table is read (bare, by the session's search path)
    if schema is None:
        rows = await keyset_rows(
            l3,
            RUN_MARKERS_TABLE,
            columns=("scope", "prefix", "epoch", RUN_MARKER_VERSION),
            by={"table_name": name, "scope": AnyOf([text, TABLE_RESET_SCOPE])},
            order=[Sort("scope"), Sort("prefix"), Sort("epoch", cast="bigint")],
        )
    else:
        rows = await keyset_rows(
            l3,
            f"{schema}.{RUN_MARKERS_TABLE}",
            columns=("scope", "prefix", "epoch", RUN_MARKER_VERSION),
            by={"table_name": name, "scope": AnyOf([text, TABLE_RESET_SCOPE])},
            order=[Sort("scope"), Sort("prefix"), Sort("epoch", cast="bigint")],
        )
    # function-local: one state's markers, each a scalar compared once. An operator's reset (stamped
    # OPERATOR_RESET_VERSION, a TRUNCATE or a table the hub created or recreated) counts for every state, so every read
    # hides each version older than it: an unstamped clear older than the newest one hid nothing a read still reads, and
    # is no doubt (CountCut's "a clear no write version names"). Strictly older: one at the same stamp is still doubted
    operator = max(
        (
            int(row["epoch"])
            for row in rows
            if row["scope"] == TABLE_RESET_SCOPE
            and row["prefix"] == ""
            and row[RUN_MARKER_VERSION] is not None
            and int(row[RUN_MARKER_VERSION]) == OPERATOR_RESET_VERSION
        ),
        default=None,
    )
    epochs = [
        int(row["epoch"])
        for row in rows
        if row[RUN_MARKER_VERSION] is None
        and (row["scope"] == text or row["prefix"] == "")
        and (operator is None or int(row["epoch"]) >= operator)
    ]
    return max(epochs) if epochs else None
