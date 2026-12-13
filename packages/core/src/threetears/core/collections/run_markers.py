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
from threetears.core.eviction import Declared, Policy
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.interfaces.errors import PicklesWhole

__all__ = ["RUN_MARKERS_SCHEMA", "MarkerVersionsMissingError", "require_marker_versions"]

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
