"""run markers: a whole run of a versioned table deleted as ONE row, "run X gone at epoch E".

Append-only L3 (``design-append-only-l3.md``, decision 5, Pace 2026-11-25). A versioned table
(:func:`~threetears.core.ddl.row_epoch.row_versions`) is never deleted from: a key's delete appends a "gone" marker for
the key. A whole run deleted (a load's gone LSF run, the key prefix ``(join_state_code, run_id)``) would be a marker a
row, ~1.4 M rows for one night's 23 runs, so it is ONE row of this table instead: the table, the prefix and the epoch
of the delete. A read skips every row of the table under the prefix whose epoch is older than the newest marker of the
prefix; cleanup clears the run's rows and its marker together, by the same lifetime rule as a key's marker.

**The row.** ``table_name`` the versioned table; ``scope`` the prefix's value of the table's scope column (the column
a restore reads "changed since epoch X" by, :class:`~threetears.core.ddl.row_epoch.RowEpoch`), so a restore of one
scope finds the scope's run markers by the same key; ``prefix`` the prefix's values as text in key order joined by
:data:`_PREFIX_SEPARATOR` (the form a change note's ``key_text`` takes, so a read compares it with the row's own key
columns cast to text the same way); ``epoch`` the delete's epoch, stamped as every write's is. The prefix must name
the scope column, which makes the scope one of its values.

**Who writes it.** The store that runs the delete: on the L3 rail the hub's broker (``l3.tx.delete_prefixes``, the
request carrying the epoch), on a direct connection 3tears' ``SqlL3Backend.delete_prefixes``, which writes a delete's
markers as ONE statement (:func:`run_markers_insert_sql`, its prefixes unnested; one ``INSERT`` a prefix outran its
transaction on prod 2026-12-20). Every value is cast to text by the database, the same terms as
:func:`run_marker_insert_sql`'s, so the text form of every value is the database's own. Its declaration, the table's DDL
for Postgres and YugabyteDB, is :data:`threetears.core.collections.run_markers.RUN_MARKERS_SCHEMA`.

**A table reset is one row too** (:func:`table_reset_marker_sql`). A ``TRUNCATE`` (an operator's reset, a
super-admin's) leaves no row for a restore or the writers' backstop to read ``epoch >= X`` from, and since the
change-note ring retired (0.95) no note says so. So whatever resets a table that carries an epoch writes, before its
``TRUNCATE`` and on the same connection, the table's reset marker: ``scope`` :data:`TABLE_RESET_SCOPE` and an empty
``prefix``, the whole table, at the reset's epoch. A versioned table is also reset with no ``TRUNCATE`` at all: its
reset marker alone, in a caller's transaction (``SchemaBackedCollection.reset_table``, the store's
``delete_prefixes`` of the one empty prefix), and every read hides each version older than the table's newest reset
marker (``threetears.interfaces.keyed.keys.newest_relation``), so the transaction's own rows appended after it are the
table. A restore, the backstop and a keys-unknown page read it by the key
``(table_name, scope)`` (``table_restore.table_resets``) and hear the whole table cleared, as a reset. No run's marker
takes that key: a run's ``scope`` is a value of the table's scope column, which a scope epochs table names, and
:data:`TABLE_RESET_SCOPE` is no such value; nor does a read of a row probe it, since every row's prefix names values.

A leaf module: the backends and the hub import it, and it imports nothing of 3tears but the dependency-free
interfaces' spelling of a prefix value's text and the restore declaration's mark.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any, Final

from threetears.core.ddl.row_epoch import RESTORE_DECLARATION_MARK
from threetears.interfaces.keyed.keys import OPERATOR_RESET_VERSION, RUN_MARKER_VERSION, prefix_text

__all__ = [
    "RUN_MARKERS_TABLE",
    "RUN_MARKERS_EXPAND",
    "TABLE_RESET_SCOPE",
    "record_table_reset",
    "run_marker_insert_sql",
    "run_markers_insert_sql",
    "table_reset_marker_sql",
]

#: the run-marker table, in the same schema as the versioned tables it marks
RUN_MARKERS_TABLE: Final[str] = "threetears_run_markers"

#: its columns, in order: the table marked, the prefix's scope value, the prefix and the delete's epoch
_RUN_MARKER_COLUMNS: Final[tuple[str, ...]] = ("table_name", "scope", "prefix", "epoch")

#: what a marker's ``prefix`` joins the prefix's values with: chr(31), as a change note's ``key_text`` joins a key's
_PREFIX_SEPARATOR: Final[str] = "\x1f"

#: the expand step adding :data:`RUN_MARKER_VERSION` to a run-marker table made before it (the owner's ruling of
#: 2026-12-13, design A of ``design-dead-write-rows-stay-out``: a dead write's clear of a run counts for no reader).
#: Nullable, no default and no index: on PostgreSQL and YugabyteDB alike a catalog change alone, no row rewritten, and
#: an older writer's insert, which names the four columns, writes NULL, read as "counts". Run it in the consumer's
#: migration of the schema holding the table, before any writer stamps a marker
#: (``SchemaBackedCollection.delete_prefixes(source_version=...)``)
RUN_MARKERS_EXPAND: Final[str] = f"ALTER TABLE {RUN_MARKERS_TABLE} ADD COLUMN IF NOT EXISTS {RUN_MARKER_VERSION} BIGINT"

#: the ``scope`` of a table's reset marker (its ``prefix`` empty): the whole table, emptied at the marker's epoch.
#: chr(30), the record separator: no scope column's value a scope epochs table names, and no run's prefix
TABLE_RESET_SCOPE: Final[str] = "\x1e"


def _text_term(placeholder: str, declared: str) -> str:
    """a bound prefix value as the marker's text holds it, cast by the database from its column's own type: the
    spelling a read's probe of the marker uses on the row's own column
    (:func:`~threetears.interfaces.keyed.keys.prefix_text`), so the two texts are the same.

    :param placeholder: the parameter (``$3``)
    :ptype placeholder: str
    :param declared: its column's type as declared (``format_type``), a TRUSTED string read from the catalog or a
        schema
    :ptype declared: str
    :return: the SQL term
    :rtype: str
    """
    return prefix_text(placeholder, declared)


def run_marker_insert_sql(
    declared: Sequence[str], scope_position: int, *, table: str = RUN_MARKERS_TABLE, stamped: bool = False
) -> str:
    """the statement that writes one run marker: ``$1`` the table marked, ``$2`` the delete's epoch, ``$3``... the
    prefix's values in key order, each bound as its column's type and cast to text by the database; ``stamped``, the
    write's version (:data:`RUN_MARKER_VERSION`) bound after them, so a reader judging which writes count
    (``threetears.interfaces.keyed.keys.CountCut``) judges the marker as it judges a row. Unstamped, the column is left
    out (NULL: counts), so the statement runs on a table the expand step has not reached.

    :param declared: each prefix column's type as declared (``format_type``), in key order; TRUSTED (the catalog's or a
        schema's)
    :ptype declared: Sequence[str]
    :param scope_position: the scope column's place among the prefix's columns
    :ptype scope_position: int
    :param table: the run-marker table as the statement names it (bare, resolved by the session's ``search_path``)
    :ptype table: str
    :param stamped: bind the write's version after the prefix's values (the table holds :data:`RUN_MARKERS_EXPAND`'s
        column)
    :ptype stamped: bool
    :return: the ``INSERT``
    :rtype: str
    :raises ValueError: when the prefix is empty or the scope is not one of its columns
    """
    if not declared:
        raise ValueError("a run marker's prefix names at least one key column")
    if not 0 <= scope_position < len(declared):
        raise ValueError(f"a run marker's scope is one of its prefix's {len(declared)} columns, got {scope_position}")
    terms = [_text_term(f"${index + 3}", kind) for index, kind in enumerate(declared)]
    columns = (*_RUN_MARKER_COLUMNS, RUN_MARKER_VERSION) if stamped else _RUN_MARKER_COLUMNS
    version = f", ${len(declared) + 3}::bigint" if stamped else ""
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"VALUES ($1, {terms[scope_position]}, "
        f"array_to_string(ARRAY[{', '.join(terms)}], chr({ord(_PREFIX_SEPARATOR)})), $2{version})"
    )


def run_markers_insert_sql(
    declared: Sequence[str], scope_position: int, *, table: str = RUN_MARKERS_TABLE, stamped: bool = False
) -> str:
    """the ONE statement that writes every run marker of a delete whose prefixes share their columns: ``$1`` the table
    marked, ``$2`` the delete's epoch, ``$3``... one array a prefix column, in key order, the i-th of each array one
    prefix (``unnest``), each element of its column's type and cast to text by the database exactly as
    :func:`run_marker_insert_sql` casts one; ``stamped``, the write's version bound after them. Each distinct prefix is
    one row, the rows :func:`run_marker_insert_sql` writes one statement a prefix.

    WHY one statement (prod, 2026-12-20): a load replacing 1,400 prefixes (35 states x 40 runs) wrote its markers as
    1,400 single-row INSERTs one after another in one transaction, about 4.5 ms each, 2.2-6.4 s of database time; the
    transaction ran past the 7 s it was given and the load was abandoned. One set-based statement costs one round trip
    and the markers' rows, whatever the number of prefixes.

    :param declared: each prefix column's type as declared (``format_type``), in key order; TRUSTED (the catalog's or a
        schema's)
    :ptype declared: Sequence[str]
    :param scope_position: the scope column's place among the prefix's columns
    :ptype scope_position: int
    :param table: the run-marker table as the statement names it (bare, resolved by the session's ``search_path``)
    :ptype table: str
    :param stamped: bind the write's version after the prefix arrays (the table holds :data:`RUN_MARKERS_EXPAND`'s
        column)
    :ptype stamped: bool
    :return: the ``INSERT ... SELECT``
    :rtype: str
    :raises ValueError: when the prefix is empty or the scope is not one of its columns
    """
    if not declared:
        raise ValueError("a run marker's prefix names at least one key column")
    if not 0 <= scope_position < len(declared):
        raise ValueError(f"a run marker's scope is one of its prefix's {len(declared)} columns, got {scope_position}")
    names = [f"c{index}" for index in range(len(declared))]
    arrays = [f"${index + 3}::{kind}[]" for index, kind in enumerate(declared)]
    terms = [_text_term(f"marked.{name}", kind) for name, kind in zip(names, declared, strict=True)]
    columns = (*_RUN_MARKER_COLUMNS, RUN_MARKER_VERSION) if stamped else _RUN_MARKER_COLUMNS
    version = f", ${len(declared) + 3}::bigint" if stamped else ""
    # DISTINCT: a prefix named twice is one marker (the key is the prefix and the epoch), as the per-prefix writer
    # wrote each prefix once
    return (
        f"INSERT INTO {table} ({', '.join(columns)}) "
        f"SELECT $1::text, {terms[scope_position]}, "
        f"array_to_string(ARRAY[{', '.join(terms)}], chr({ord(_PREFIX_SEPARATOR)})), $2::bigint{version} "
        f"FROM (SELECT DISTINCT * FROM unnest({', '.join(arrays)}) AS named({', '.join(names)})) AS marked"
    )


def table_reset_marker_sql(*, table: str = RUN_MARKERS_TABLE, stamped: bool = False) -> str:
    """the statement that writes one table's reset marker: ``$1`` the table reset, ``$2`` the reset's epoch; its scope
    :data:`TABLE_RESET_SCOPE`, its prefix empty (the whole table). ``stamped``, ``$3`` the write's version
    (:data:`RUN_MARKER_VERSION`), so a reader judging which writes count judges the reset for each row's state as it
    judges a run marker (``threetears.interfaces.keyed.keys.CountCut.reset_epoch``); unstamped, the column is left out
    (NULL: counts for every state), so the statement runs on a table the expand step has not reached.

    Written before the reset's ``TRUNCATE``, on its connection (``SqlL3Backend.truncate``; the hub's broker and its
    data-space truncate the same way): a marker whose ``TRUNCATE`` then fails only has followers read the table again.
    Or, for a versioned table reset with no ``TRUNCATE``, in the caller's transaction (``SqlL3Backend.delete_prefixes``
    of the one empty prefix), every read then hiding the versions older than it.

    :param table: the run-marker table as the statement names it: bare (the session's ``search_path``), or
        ``schema.table`` quoted by the caller, TRUSTED
    :ptype table: str
    :param stamped: bind the write's version after the epoch (the table holds :data:`RUN_MARKERS_EXPAND`'s column). An
        operator's ``TRUNCATE`` (:func:`record_table_reset`) is no write's: it binds
        :data:`~threetears.interfaces.keyed.keys.OPERATOR_RESET_VERSION`
    :ptype stamped: bool
    :return: the ``INSERT``
    :rtype: str
    """
    columns = (*_RUN_MARKER_COLUMNS, RUN_MARKER_VERSION) if stamped else _RUN_MARKER_COLUMNS
    version = ", $3::bigint" if stamped else ""
    return f"INSERT INTO {table} ({', '.join(columns)}) VALUES ($1, chr({ord(TABLE_RESET_SCOPE)}), '', $2{version})"


class _TableResetUnrecordedError(RuntimeError):
    """a reset of a table that carries an epoch, refused before its ``TRUNCATE``: its schema holds no run-marker table,
    so nothing could say the table was emptied, and a restore or the writers' backstop would never hear it."""


#: the table a reset names, as the catalog holds it: its schema, whether one of its indexes carries a restore
#: declaration (a versioned or stamped table, which a restore reads back), and whether its schema holds the run-marker
#: table, and whether that table holds :data:`RUN_MARKERS_EXPAND`'s column. ``$1`` the table as the statement names it,
#: ``$2`` the declaration's ``LIKE`` pattern. A catalog read by oid
_RESET_TARGET_SQL: Final[str] = f"""
SELECT n.nspname::text AS table_schema, c.relname::text AS table_name,
       EXISTS (
           SELECT 1 FROM pg_index i
           JOIN pg_description d ON d.objoid = i.indexrelid AND d.classoid = 'pg_class'::regclass AND d.objsubid = 0
           WHERE i.indrelid = c.oid AND d.description LIKE $2
       ) AS declared,
       to_regclass(quote_ident(n.nspname) || '.{RUN_MARKERS_TABLE}') IS NOT NULL AS run_markers,
       EXISTS (
           SELECT 1 FROM pg_attribute a
           WHERE a.attrelid = to_regclass(quote_ident(n.nspname) || '.{RUN_MARKERS_TABLE}')
             AND a.attname = '{RUN_MARKER_VERSION}' AND NOT a.attisdropped
       ) AS stamps
FROM pg_class c JOIN pg_namespace n ON n.oid = c.relnamespace
WHERE c.oid = to_regclass($1)
"""


async def record_table_reset(conn: Any, table: str, epoch: int) -> bool:
    """write ``table``'s reset marker (:func:`table_reset_marker_sql`) at ``epoch``, before its ``TRUNCATE``, on the
    connection that runs it: a restore, the writers' backstop and a keys-unknown page then hear the whole table cleared.

    A table that carries no restore declaration is read back by no restore, so nothing is written for it. A table that
    carries one, in a schema with no run-marker table, is refused: the reset would be lost with the change log.

    The marker is stamped :data:`~threetears.interfaces.keyed.keys.OPERATOR_RESET_VERSION` where the run-marker table
    holds the write-version column (:data:`RUN_MARKERS_EXPAND`), unstamped where it does not. WHY stamped: an unstamped
    marker is what a writer before the expand step left, which a writer judging a withheld state must doubt (it may be
    a dead write's clear); this one is no write's and counts for every state, so it never makes a state doubted.
    Every reader counts 0 as it counts NULL: a count cut's bounds are all at least 0, and a read judging no cut never
    reads the column.

    WHY before the ``TRUNCATE`` and committed on its own, not in one transaction with it: on YugabyteDB a ``TRUNCATE``
    takes effect apart from the transaction around it, so a marker committed with that transaction could be lost after
    the rows were. Written first, the marker is never missing; a ``TRUNCATE`` that then fails leaves a marker that only
    has followers read the table again.

    :param conn: the connection that runs the reset (asyncpg-shaped: ``fetch``, ``execute``), no transaction open
    :ptype conn: Any
    :param table: the table as the ``TRUNCATE`` names it (``table`` or ``schema.table``), TRUSTED (a plain identifier)
    :ptype table: str
    :param epoch: the reset's epoch (``row_epoch.next_epoch()``)
    :ptype epoch: int
    :return: whether a marker was written
    :rtype: bool
    :raises _TableResetUnrecordedError: when the table carries an epoch and its schema holds no run-marker table
    """
    rows = await conn.fetch(_RESET_TARGET_SQL, table, f'{{"{RESTORE_DECLARATION_MARK}":%')
    if not rows or not rows[0]["declared"]:
        return False
    schema = str(rows[0]["table_schema"])
    if not rows[0]["run_markers"]:
        raise _TableResetUnrecordedError(
            f"refusing to reset {table}: it carries an epoch (a restore reads it back from its rows), and its schema "
            f"{schema!r} holds no {RUN_MARKERS_TABLE} table to record the reset in, so a restore after a NATS loss and "
            f"the writers' backstop would never hear the table emptied. Fix: create the run-marker table in "
            f"{schema!r} (threetears.core.collections.run_markers.RUN_MARKERS_SCHEMA.create_statements) in the "
            f"migration that creates the table, then reset again"
        )
    quoted = '"' + schema.replace('"', '""') + '".' + RUN_MARKERS_TABLE
    # a run-marker table the expand step has not reached takes the marker unstamped, as before it (NULL counts alike);
    # read by name so an answer without the column (an older catalog read's shape) is that same table
    stamped = bool(rows[0].get("stamps"))
    version = (OPERATOR_RESET_VERSION,) if stamped else ()
    await conn.execute(
        table_reset_marker_sql(table=quoted, stamped=stamped), str(rows[0]["table_name"]), epoch, *version
    )
    return True
