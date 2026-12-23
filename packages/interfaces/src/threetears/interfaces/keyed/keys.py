"""The keys each declared L3 table holds: what a keyset pager's pins and order must hold to read every row.

A keyset page after the first starts past the last row read in the page's order. When the order (with the columns
the read pins to one value) holds no key of the table, every other row sharing that row's order values is never read:
a listing, a copy or a drain comes back short, silently. The no-whole-reads rule names such a call where its order is
written out (``non-unique-order``); an order built at run time it cannot see, so the runners refuse it as well
(:func:`refuse_non_unique_order`), against the keys the process's table declarations register here.

What registers: each ``TableSchema`` (``threetears.core.collections.schema_backed``) on construction, its primary
key, its ``UNIQUE`` constraints and its unique indexes. A partial unique index is a key of the rows its predicate
holds: one whose predicate says a column ``IS NOT NULL`` is a key where the read pins that column to a value. A key's
partition column (``Column(..., partition=True)``) places a row; it never tells two rows apart within the rest of the
key, so a read need not hold it. A partial unique index whose predicate says a column ``IS NULL`` is a key where the
read pins that column to NULL. Keys of one relation from several declarations (its ``TableSchema`` and its
migration's keys registered beside it) are all kept: an order holding any of them reads every row.

**A table is known by its identity, never its bare name.** Every declaration here is an L3 table's (PostgreSQL or
YugabyteDB, as its ``TableSchema`` or migration creates it), registered under the name it declares: ``schema.table``
when it names its schema, else the bare name the connection's search path finds. A read is judged only when it goes to
L3 (the pager says so: a datasource's reader, a warehouse's, an in-process DuckDB or SQLite never does) and names that
same relation: ``"platform_audit"."audit_events"`` is the declaration ``platform_audit.audit_events``, ``memories`` is
the bare declaration ``memories``. A warehouse relation that shares a bare name with an L3 table, the same name in
another schema, or a schema-qualified read of a table declared bare is another relation, unregistered here, and passes:
judging it by another table's keys could refuse a read that holds its own key (an outage) or pass one that does not.

The refusal never refuses what the declarations cannot prove: a relation no declaration registers (a derived one, a
warehouse's, one whose collection names it per instance) passes, and so does a unique index whose predicate is
anything but one ``IS NOT NULL`` or ``IS NULL``. The static rule stays the gate; this catches the order a run builds.

**Indexes, and the one a read names to YugabyteDB** (:func:`serving_index`, :func:`index_hint`).
YugabyteDB's planner costs a secondary index it would have to read the table through above the primary key, even when
the primary key holds only the read's tenant and the secondary index holds the tenant, the read's other pins and its
order. One agent's conversations of one status, newest first: the primary key ``(agent_id, conversation_id)`` filtering
the status read 13-17 rows for a page of 9, against 9 through ``(agent_id, status, conversation_id)``; it chose so on
every one of 15 fresh worlds, its estimate one row whatever the statistics said (``ANALYZE`` and
``yb_enable_optimizer_statistics`` on or off). So a keyed read names the index its declaration says serves it, as
pg_hint_plan reads a statement's first comment: ``/*+ IndexOnlyScan(t <index>) */``, an index-only scan where the index
holds every column read, else an index scan of that same index.

What registers: each ``TableSchema`` (``threetears.core.collections.schema_backed``) on construction, its primary key
and each plain B-tree index it declares (no operator class, no collation, no other access method; no predicate, or one
of nothing but ``column = 'text'`` conjuncts, which serves only a read pinning each to that text). A table
is known by its identity, as for its keys: ``schema.table`` when declared so, else the bare name the search path
finds.

Which index serves a read (:func:`serving_index`): one whose leading columns are each pinned to one value by the read
(``by``; a set, ``AnyOf``, is no single value), followed by the read's sort columns in its order (a sort column ``by``
pins is a constant, and orders nothing), every one in the sort's direction or every one against it (a backward scan).
Of those, the one holding the most pins; then the fewest columns; the primary key over a secondary index holding as
many, which needs no hint. No index at all for a relation no declaration registers, a sort by an expression, or a read
with nothing left to sort by. Before any of that, a unique index whose every column the read binds (each to a value or
a set) serves it whatever its order: it reads at most one row a value.
"""

from __future__ import annotations

import re
import threading
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from contextlib import contextmanager
from contextvars import ContextVar
from dataclasses import dataclass, replace
from types import MappingProxyType
from typing import Any, Final

from threetears.interfaces.keyed.filters import (
    AnyOf,
    Fragment,
    Selected,
    by_conditions,
    narrowing,
    quote_identifier,
    quoted_table,
    selected_column,
)
from threetears.interfaces.keyed.page import Sort, past_condition

__all__ = [
    "OPERATOR_RESET_VERSION",
    "RUN_MARKER_VERSION",
    "CountCut",
    "DeclaredIndex",
    "Declarations",
    "StampedTable",
    "TableKey",
    "VersionedTable",
    "NEWEST_KEPT",
    "NEWEST_LIVE",
    "NEWEST_READ",
    "NEWEST_VERSIONS",
    "KnownFloor",
    "key_pins_within",
    "marker_seek",
    "newest_lateral",
    "newest_page_statement",
    "newest_relation",
    "newest_settings",
    "next_newest_keys",
    "prefix_text",
    "register_versioned_table",
    "reset_cut",
    "reset_floor_read",
    "registered_generation",
    "versioned_table",
    "counting",
    "declared_columns",
    "declarations",
    "default_projection",
    "live_guard",
    "live_relation",
    "register_stamped_table",
    "restore_declarations",
    "stamped_table",
    "index_hint",
    "index_scan_hint",
    "not_null_predicate",
    "null_predicate",
    "refuse_non_unique_order",
    "register_table_indexes",
    "register_table_keys",
    "register_table_setting",
    "serving_index",
    "register_partial_predicates",
    "not_null_guards",
    "partial_predicate",
    "primary_key",
    "stated_literals",
]


@dataclass(frozen=True)
class TableKey:
    """one key of a table: columns no two of its rows share every value of.

    :ivar columns: the key's columns, in order
    :ivar not_null: a partial unique index's predicate columns (``WHERE customer_id IS NOT NULL``): the key holds only
        among rows where each is a value, so a read must pin each to one
    :ivar placement: the key's partition columns: they place a row and never tell two apart, so a read need not hold
        them
    :ivar null: a partial unique index's predicate columns that are NULL (``WHERE customer_id IS NULL``): the key
        holds only among rows where each is NULL, so a read must pin each to NULL
    """

    columns: tuple[str, ...]
    not_null: tuple[str, ...] = ()
    placement: tuple[str, ...] = ()
    null: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        """refuse a key naming anything but columns: an expression index (``lower(name)``) is no key a read's pins
        or sort columns can hold, and taken as one it would stand for columns it does not name.

        :raises ValueError: when a name is not a plain column name, or the key names no column
        """
        if not self.columns:
            raise ValueError("a key names at least one column")
        for name in (*self.columns, *self.not_null, *self.placement, *self.null):
            if not isinstance(name, str) or _COLUMN.fullmatch(name) is None:
                raise ValueError(f"a key names columns only, not {name!r}: an expression index is no column key")


#: a plain column name, as a pager's pins and sort columns name one
_COLUMN: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_$]*")


#: an L3 relation's identity: its schema as declared (None for a bare name, which the search path finds) and its
#: table, each as the database folds it (an unquoted name lower-cased, a quoted one as written)
Relation = tuple[str | None, str]

#: every ``(relation, key)`` a declaration registered, once each: a tuple replaced whole, never changed in place, so a
#: reader walking it while another thread registers walks one whole value
_KEYS: tuple[tuple[Relation, TableKey], ...] = ()

#: one SQL identifier: a quoted one (``""`` an escaped quote) or a plain one
_IDENTIFIER: Final = r'"(?:[^"]|"")+"|[A-Za-z_][A-Za-z0-9_$]*'

#: a relation's name: a table, or a schema and a table
_RELATION: Final[re.Pattern[str]] = re.compile(rf"\s*({_IDENTIFIER})(?:\s*\.\s*({_IDENTIFIER}))?\s*")

#: a partial index's predicate that one column is not NULL
_NOT_NULL: Final[re.Pattern[str]] = re.compile(r'\s*\(?\s*"?(\w+)"?\s+IS\s+NOT\s+NULL\s*\)?\s*', re.IGNORECASE)

#: a partial index's predicate that one boolean column is false: a stamped table's live rows (``NOT gone``)
_NOT_FLAG: Final[re.Pattern[str]] = re.compile(r'\s*\(?\s*NOT\s+"?(\w+)"?\s*\)?\s*', re.IGNORECASE)

#: a partial index's predicate that one column is NULL
_NULL: Final[re.Pattern[str]] = re.compile(r'\s*\(?\s*"?(\w+)"?\s+IS\s+NULL\s*\)?\s*', re.IGNORECASE)


def _folded(identifier: str) -> str:
    """an identifier as the database holds it: a quoted one as written (``""`` one quote), a plain one lower-cased."""
    if identifier.startswith('"'):
        return identifier[1:-1].replace('""', '"')
    return identifier.lower()


def _relation(table: str) -> Relation | None:
    """the relation ``table`` names (``schema.table`` or a bare table, either part quoted or not); None for any other
    text (a subquery, a three-part name, an alias), which names no declared table.

    :param table: the name
    :ptype table: str
    :return: its schema (None when bare) and table, folded, or None
    :rtype: Relation | None
    """
    found = _RELATION.fullmatch(table)
    if found is None:
        return None
    first, second = found.group(1), found.group(2)
    return (None, _folded(first)) if second is None else (_folded(first), _folded(second))


def not_null_predicate(where: str) -> str | None:
    """the column a partial index's predicate says is not NULL (``customer_id IS NOT NULL``); None for any other.

    :param where: the predicate as declared
    :ptype where: str
    :return: the column, or None
    :rtype: str | None
    """
    found = _NOT_NULL.fullmatch(where)
    return found.group(1) if found is not None else None


def null_predicate(where: str) -> str | None:
    """the column a partial index's predicate says is NULL (``customer_id IS NULL``); None for any other.

    :param where: the predicate as declared
    :ptype where: str
    :return: the column, or None
    :rtype: str | None
    """
    found = _NULL.fullmatch(where)
    return found.group(1) if found is not None else None


def register_table_keys(table: str, keys: Iterable[TableKey]) -> None:
    """record the keys of the L3 table ``table`` names, beside any another declaration of that same relation
    registered.

    :param table: the table's name as declared: ``schema.table``, or bare for the one the search path finds
    :ptype table: str
    :param keys: its keys
    :ptype keys: Iterable[TableKey]
    :return: nothing
    :rtype: None
    :raises ValueError: when ``table`` is no relation's name
    """
    relation = _relation(table)
    if relation is None:
        raise ValueError(f"{table!r} names no table (schema.table, or a bare table): its keys cannot be registered")
    # every writer of the keys under one lock: one racing a setting's keys would otherwise read the keys before the
    # other stored, and store over them
    with _SETTINGS_LOCK:
        _append_keys(relation, keys)


def _append_keys(relation: Relation, keys: Iterable[TableKey]) -> None:
    """add ``keys`` for ``relation``, each once. The caller holds :data:`_SETTINGS_LOCK`.

    :param relation: the table
    :ptype relation: Relation
    :param keys: its keys
    :ptype keys: Iterable[TableKey]
    :return: nothing
    :rtype: None
    """
    # a schema built again (``dataclasses.replace``) registers nothing new: the list stays one entry a key however
    # often its declarations are built
    global _KEYS
    _KEYS = (*_KEYS, *(pair for pair in {(relation, key) for key in keys} if pair not in _KEYS))


#: each table's declared settings (``register_table_setting``): one value a setting a process, for a declaration
#: whose keys follow a setting (agent-acl's ``groups``, whose names are unique or labels)
_SETTINGS: tuple[tuple[Relation, str, object], ...] = ()


#: held while a setting is looked at and stored (:func:`register_table_setting`), and while any writer reads and
#: replaces the keys (:func:`register_table_keys`, :func:`register_table_setting`, :func:`restore_declarations`): each
#: read-modify-write of :data:`_KEYS` is one step, so no writer stores over another's keys
_SETTINGS_LOCK: Final = threading.Lock()


def _settings_with(
    held: tuple[tuple[Relation, str, object], ...], table: str, relation: Relation, name: str, value: object
) -> tuple[tuple[Relation, str, object], ...]:
    """``held`` with ``relation`` declared with ``name`` set to ``value``: unchanged when it already is.

    :param held: the settings declared so far
    :ptype held: tuple[tuple[Relation, str, object], ...]
    :param table: the table's name as declared, for the refusal
    :ptype table: str
    :param relation: the table
    :ptype relation: Relation
    :param name: the setting
    :ptype name: str
    :param value: its value
    :ptype value: object
    :return: the settings with it
    :rtype: tuple[tuple[Relation, str, object], ...]
    :raises ValueError: when ``relation`` is already declared with another value of ``name``
    """
    declared = [setting for named, setting_name, setting in held if named == relation and setting_name == name]
    if declared and declared[0] != value:
        raise ValueError(
            f"{table} is already declared with {name}={declared[0]!r} in this process; a "
            f"declaration with {name}={value!r} would register keys the table does not hold"
        )
    return held if declared else (*held, (relation, name, value))


def register_table_setting(table: str, name: str, value: object, keys: Iterable[TableKey] = ()) -> None:
    """record that the L3 table ``table`` names is declared with ``name`` set to ``value`` in this process, refusing a
    second declaration of another value: the table is one table, and keys registered under one value would be wrong
    under the other (a read let through on a key the table does not hold skips rows). ``keys`` are the keys the value
    gives the table, registered with it in the same call: a test harness that puts back each test's declarations
    (``threetears.core.testing.declaration_isolation``) then puts back both together, never a setting without its keys.

    :param table: the table's name as declared: ``schema.table``, or bare for the one the search path finds
    :ptype table: str
    :param name: the setting's name
    :ptype name: str
    :param value: its value
    :ptype value: object
    :param keys: the keys the table holds under this value, beyond those its declaration registers
    :ptype keys: Iterable[TableKey]
    :return: nothing
    :rtype: None
    :raises ValueError: when ``table`` is no relation's name, or is already declared with another value of ``name``
    """
    global _SETTINGS
    relation = _relation(table)
    if relation is None:
        raise ValueError(f"{table!r} names no table (schema.table, or a bare table): its setting cannot be registered")
    # the look and the store in one step: two threads declaring conflicting values at once would otherwise both
    # look before either stored, and both pass the refusal
    with _SETTINGS_LOCK:
        _SETTINGS = _settings_with(_SETTINGS, table, relation, name, value)
        _append_keys(relation, keys)


def _registered_keys(table: str) -> frozenset[TableKey]:
    """every key registered for the L3 relation ``table`` names; empty when no declaration names that relation.

    :param table: the relation's name as read (``schema.table`` or bare)
    :ptype table: str
    :return: the keys
    :rtype: frozenset[TableKey]
    """
    relation = _relation(table)
    if relation is None:
        return frozenset()
    return frozenset(key for named, key in _KEYS if named == relation)


def refuse_non_unique_order(table: Any, by: Mapping[Any, Any], order: Sequence[Sort], *, l3: bool) -> None:
    """refuse a keyset read of the L3 table ``table`` whose pins and order hold none of its registered keys.

    A column pinned to one value (or to NULL) holds it; one pinned to a set (:class:`AnyOf`) does not. A sort by an
    expression holds no column. A read that does not go to L3, a relation that is not a table's name (a derived one),
    and a relation no declaration registers under that same identity pass.

    :param table: the relation read
    :ptype table: Any
    :param by: the read's pins
    :ptype by: Mapping[Any, Any]
    :param order: the read's sort
    :ptype order: Sequence[Sort]
    :param l3: whether the read goes to L3 (PostgreSQL or YugabyteDB, where the declarations' tables are); a
        datasource's reader (a warehouse), an in-process DuckDB or SQLite does not
    :ptype l3: bool
    :return: nothing
    :rtype: None
    :raises ValueError: when the pins and order hold no registered key
    """
    if not l3 or not isinstance(table, str):
        return
    keys = _registered_keys(table)
    if not keys:
        return
    valued = {column for column, value in by.items() if isinstance(column, str) and not isinstance(value, AnyOf)}
    nulls = {column for column, value in by.items() if isinstance(column, str) and value is None}
    valued -= nulls
    held = valued | nulls | {sort.column for sort in order if sort.expression is None}
    for key in keys:
        if (
            all(column in held or column in key.placement for column in key.columns)
            and all(column in valued for column in key.not_null)
            and all(column in nulls for column in key.null)
        ):
            return
    named = " | ".join("(" + ", ".join(key.columns) + ")" for key in sorted(keys, key=lambda k: k.columns))
    raise ValueError(
        f"a keyset read of {table} pinning ({', '.join(sorted(valued | nulls))}) in order "
        f"({', '.join(sort.column for sort in order)}) holds none of its keys {named}: every row sharing a page's "
        "last order values would be skipped; end the order with the key"
    )


@dataclass(frozen=True)
class DeclaredIndex:
    """one B-tree index a table declares, as a read's pins and order can be served by it.

    :ivar name: the index's name, a plain SQL identifier (the hint names it unquoted)
    :ivar columns: its columns, in order
    :ivar descending: the columns it sorts descending
    :ivar primary: whether it is the table's primary key (the planner's own choice; never hinted)
    :ivar stated: a partial index's predicate as the ``(column, text)`` pairs it names (``WHERE status = 'proposed'``,
        :func:`partial_predicate`): it serves only a read pinning each column to exactly that text; empty for a whole
        index
    :ivar guarded: the columns a partial index's predicate holds ``IS NOT NULL`` (``WHERE alias IS NOT NULL``,
        :func:`partial_predicate`): it serves only a read whose own guards state exactly that of each; empty for none
    :ivar live: the flag columns a partial index's predicate holds false (``WHERE NOT gone``: a stamped table's unique
        index among live rows only, :func:`partial_predicate`): it serves only a read answering live rows alone, which
        states ``NOT gone`` (every shared keyed read of a stamped L3 table); never a read of the table as stored
        (``with_gone``), which it would answer without its gone rows; empty for none
    :ivar unique: whether no two rows share every value of its columns (a unique index or ``UNIQUE`` constraint): a
        read binding each of its columns, a set of values allowed (``AnyOf``), reads one row a value
    """

    name: str
    columns: tuple[str, ...]
    descending: frozenset[str] = frozenset()
    primary: bool = False
    stated: frozenset[tuple[str, str]] = frozenset()
    guarded: frozenset[str] = frozenset()
    unique: bool = False
    live: frozenset[str] = frozenset()

    def __post_init__(self) -> None:
        """refuse an index naming anything but plain columns, or a name a hint could not carry unquoted.

        :raises ValueError: for such an index
        """
        if not self.columns:
            raise ValueError(f"index {self.name!r} names at least one column")
        stated = (column for column, _ in self.stated)
        for name in (self.name, *self.columns, *self.descending, *stated, *self.guarded, *self.live):
            if not isinstance(name, str) or _COLUMN.fullmatch(name) is None:
                raise ValueError(f"a declared index names plain identifiers only, not {name!r}")
        stray = self.descending - set(self.columns)
        if stray:
            raise ValueError(f"index {self.name!r}: descending names {sorted(stray)}, not among its columns")


#: every ``(relation, column, text)`` a declared partial index's predicate names as ``column = 'text'``, once each,
#: a tuple replaced whole (as the keys are): a keyed read pinning that column to that text writes it as the literal
#: (:func:`stated_literals`, ``by_conditions(stated=)``)
_STATED: tuple[tuple[Relation, str, str], ...] = ()

#: one conjunct of a partial index's predicate naming a column equal to a text literal: ``status = 'proposed'``
_STATED_EQUALITY: Final[re.Pattern[str]] = re.compile(r"\s*\(?\s*\"?(\w+)\"?\s*=\s*'((?:[^']|'')*)'\s*\)?\s*")


#: a read's guard that one column (of its alias, or bare) is not NULL: the column captured
_NOT_NULL_GUARD: Final[re.Pattern[str]] = re.compile(
    r"\s*\(?\s*(?:\w+\.)?\"?(\w+)\"?\s+IS\s+NOT\s+NULL\s*\)?\s*", re.IGNORECASE
)


def partial_predicate(
    where: str,
) -> tuple[frozenset[tuple[str, str]], frozenset[str], frozenset[str]] | None:
    """a partial index's predicate as the ``(column, text)`` pairs it names, the columns it holds ``IS NOT NULL`` and
    the flag columns it holds false (``NOT gone``), when it is nothing but ``column = 'text'``, ``column IS NOT NULL``
    and ``NOT column`` conjuncts; None for any other predicate, which no keyed read is judged to state.

    WHY ``NOT gone`` (live-only unique indexes, Pace 2026-11-25; coordinator ruling 2026-11-26): a stamped table's
    unique names hold its live rows only (``core.data.migrations.live_unique``), and every shared keyed read of a
    stamped L3 table answers live rows alone (``live_only`` adds ``NOT t."gone"``), so it states that predicate. Left
    unstateable, datasources' live-only ``idx_datasources_name`` was never named to YugabyteDB, and schema priming's
    set of names was hinted to the status index again: 4,900 rows read for 2 names (the D8 regression back). A read of
    the table as stored (``with_gone``) states no such guard and is never served by it (:func:`_states`).

    WHY ``IS NOT NULL`` (D7, coordinator ruling 2026-11-15): left out, ``ix_memories_user_alias (agent_id, user_id,
    alias) WHERE alias IS NOT NULL`` was never named to YugabyteDB, so a user merge's alias-collision lock (pinning the
    agent and the user, guarded ``t.alias IS NOT NULL``) was hinted to the user's every memory by date. A read states
    the guard in its own ``where=`` (:func:`not_null_guards`), never by its pins, so the index serves only a read
    carrying exactly that guard; nothing measured argued against it (it was left out only as unstateable).

    :param where: the predicate, as declared
    :ptype where: str
    :return: the pairs, the guarded columns and the flag columns held false, or None
    :rtype: tuple[frozenset[tuple[str, str]], frozenset[str], frozenset[str]] | None
    """
    pairs: set[tuple[str, str]] = set()
    guarded: set[str] = set()
    live: set[str] = set()
    for conjunct in re.split(r"\s+AND\s+", where, flags=re.IGNORECASE):
        equal = _STATED_EQUALITY.fullmatch(conjunct)
        held = None if equal is not None else _NOT_NULL.fullmatch(conjunct)
        flag = None if equal is not None or held is not None else _NOT_FLAG.fullmatch(conjunct)
        if equal is not None:
            pairs.add((equal.group(1).lower(), equal.group(2).replace("''", "'")))
        elif held is not None:
            guarded.add(held.group(1).lower())
        elif flag is not None:
            live.add(flag.group(1).lower())
        else:
            return None
    return (frozenset(pairs), frozenset(guarded), frozenset(live)) if pairs or guarded or live else None


def not_null_guards(guards: Iterable[str]) -> frozenset[str]:
    """the columns a read's guards hold ``IS NOT NULL``, each a guard of nothing else (``t.alias IS NOT NULL``): what
    the read states of a ``column IS NOT NULL`` partial index (:func:`partial_predicate`).

    :param guards: the read's guards, as SQL
    :ptype guards: Iterable[str]
    :return: the columns
    :rtype: frozenset[str]
    """
    return frozenset(
        found.group(1).lower() for guard in guards if (found := _NOT_NULL_GUARD.fullmatch(guard)) is not None
    )


def register_partial_predicates(table: str, predicates: Iterable[str]) -> None:
    """record each ``column = 'text'`` a partial index of the L3 table ``table`` names in its predicate (each conjunct
    of an ``AND``), beside any another declaration of that same relation registered. A predicate of any other shape
    names none; nothing is written as a literal for it.

    WHY (coordinator ruling 2026-11-14, as Pace's boolean ruling): ``status = $3`` cannot prove a partial index's
    ``WHERE status = 'proposed'`` under PostgreSQL's generic plan (a prepared statement's after five runs), so the
    planner passes over the index the read pins; written ``status = 'proposed'`` it states the predicate every time.
    Pace extended the ruling 2026-11-16 to any fixed text from our own code, never a caller's or an end user's
    (:class:`~threetears.interfaces.keyed.filters.Const`): a bound discriminator also kept the generic plan from
    being cached at all (the why and numbers at ``Const``).

    :param table: the table's name as declared: ``schema.table``, or bare for the one the search path finds
    :ptype table: str
    :param predicates: its partial indexes' predicates, as declared
    :ptype predicates: Iterable[str]
    :return: nothing
    :rtype: None
    :raises ValueError: when ``table`` is no relation's name
    """
    global _STATED
    relation = _relation(table)
    if relation is None:
        raise ValueError(
            f"{table!r} names no table (schema.table, or a bare table): its predicates cannot be registered"
        )
    _STATED = _with_stated(_STATED, relation, predicates)


def _with_stated(
    known: tuple[tuple[Relation, str, str], ...], relation: Relation, predicates: Iterable[str]
) -> tuple[tuple[Relation, str, str], ...]:
    """``known`` with each ``column = 'text'`` conjunct of ``predicates`` on ``relation`` it lacks, in order.

    :param known: the stated equalities so far
    :ptype known: tuple[tuple[Relation, str, str], ...]
    :param relation: the table
    :ptype relation: Relation
    :param predicates: the partial predicates
    :ptype predicates: Iterable[str]
    :return: the stated equalities next
    :rtype: tuple[tuple[Relation, str, str], ...]
    """
    for predicate in predicates:
        for conjunct in re.split(r"\s+AND\s+", predicate, flags=re.IGNORECASE):
            found = _STATED_EQUALITY.fullmatch(conjunct)
            if found is None:
                continue
            stated = (relation, found.group(1).lower(), found.group(2).replace("''", "'"))
            if stated not in known:
                known = (*known, stated)
    return known


def _states(
    index: DeclaredIndex,
    by: Mapping[Any, Any],
    guarded: frozenset[str] = frozenset(),
    live: frozenset[str] = frozenset(),
) -> bool:
    """whether a read pinning ``by`` states ``index``'s partial predicate: each of its columns pinned to exactly its
    text, each column it holds ``IS NOT NULL`` among the read's ``guarded`` and each flag it holds false among the
    read's ``live`` (a whole index's empty predicate is stated by every read).

    WHY: a partial index holds only the rows its predicate admits; named to YugabyteDB for a read that does not state
    it, the read would miss every other row. Stated, the index holds every row asked for (identity's pending queue:
    ``(agent_id, user_id, date_created) WHERE status = 'proposed'``; unhinted, YugabyteDB read 400 rows and
    sorted them for a page of 10, 3tears #98).
    """
    return (
        index.guarded <= guarded
        and index.live <= live
        and all(isinstance(by.get(column), str) and by[column] == text for column, text in index.stated)
    )


def stated_literals(table: Any) -> frozenset[tuple[str, str]]:
    """the ``(column, text)`` pairs the partial indexes declared for the relation ``table`` names state; none for a
    relation no declaration registers (a derived one, a warehouse's), which writes every pin as ``$n``.

    :param table: the relation a read names
    :ptype table: Any
    :return: the pairs
    :rtype: frozenset[tuple[str, str]]
    """
    relation = _relation(table) if isinstance(table, str) else None
    if relation is None:
        return frozenset()
    return frozenset((column, text) for named, column, text in _STATED if named == relation)


#: every ``(relation, index)`` a declaration registered, once each, a tuple replaced whole (as the keys are)
_INDEXES: tuple[tuple[Relation, DeclaredIndex], ...] = ()


def register_table_indexes(table: str, indexes: Iterable[DeclaredIndex]) -> None:
    """record the B-tree indexes of the L3 table ``table`` names, beside any another declaration of that same
    relation registered.

    :param table: the table's name as declared: ``schema.table``, or bare for the one the search path finds
    :ptype table: str
    :param indexes: its indexes
    :ptype indexes: Iterable[DeclaredIndex]
    :return: nothing
    :rtype: None
    :raises ValueError: when ``table`` is no relation's name
    """
    relation = _relation(table)
    if relation is None:
        raise ValueError(f"{table!r} names no table (schema.table, or a bare table): its indexes cannot be registered")
    global _INDEXES
    _INDEXES = (*_INDEXES, *(pair for pair in {(relation, index) for index in indexes} if pair not in _INDEXES))


def primary_key(table: Any) -> tuple[str, ...] | None:
    """the primary key columns of the table ``table`` names, as its declaration registered them; None for a derived
    relation, a name no declaration registers, or one registering no primary key.

    :param table: the relation read
    :ptype table: Any
    :return: the key's columns, in order, or None
    :rtype: tuple[str, ...] | None
    """
    relation = _relation(table) if isinstance(table, str) else None
    if relation is None:
        return None
    return next((index.columns for named, index in _INDEXES if named == relation and index.primary), None)


def _rank(index: DeclaredIndex, pinned: set[str], sorts: Sequence[Sort]) -> tuple[int, int, bool, bool] | None:
    """how well ``index`` serves a read pinning ``pinned`` sorted by ``sorts`` (more pins held, then fewer columns,
    then a partial index whose predicate the read states, then the primary key); None when it does not serve it.

    WHY a stated partial index before the primary key of the same shape (no-whole-reads, coordinator 2026-11-26): it
    holds only the rows the read asks. A group's live members a page at a time (agent_acl v010's
    ``group_members_live_by_group`` (group_id, id ASC) WHERE NOT gone, the primary key (group_id, id)): named the
    primary key, YugabyteDB walked the group's 2,000 gone memberships for a page of 51, filtering each in storage
    (acl ``test_group_members_live_page`` on YugabyteDB: 2,051 rows scanned). Only an index :func:`_states` admits is
    ranked, so the read always states its predicate."""
    held = _leading_held(index, pinned)
    if held == 0 or index.columns[held : held + len(sorts)] != tuple(sort.column for sort in sorts):
        return None
    against = {(column in index.descending) != sort.descending for column, sort in zip(index.columns[held:], sorts)}
    if len(against) > 1:
        return None
    partial = bool(index.live or index.stated or index.guarded)
    return held, -len(index.columns), partial, index.primary


def _leading_held(index: DeclaredIndex, pinned: set[str]) -> int:
    """how many of ``index``'s leading columns ``pinned`` binds."""
    held = 0
    while held < len(index.columns) and index.columns[held] in pinned:
        held += 1
    return held


def _unordered_serving(
    relation: Relation,
    pinned: set[str],
    by: Mapping[Any, Any],
    guarded: frozenset[str] = frozenset(),
    sets: frozenset[str] = frozenset(),
    live: frozenset[str] = frozenset(),
) -> DeclaredIndex | None:
    """the declared index that serves an unordered read of ``relation`` pinning ``pinned``: a secondary index binding
    more of the pins than the primary key (the one binding most, then the one binding more leading columns, then a
    live-only one the read's live guard states, then the narrower); else the primary key where it binds any (always
    when it binds all its columns: a point read); else None. A secondary index binds its leading columns the read pins
    to a value or a set of values (``sets``) and, when it binds at least one, each column its partial predicate names
    that the read pins to exactly the predicate's text.

    YugabyteDB plans such a read through the primary key's prefix and filters the rest (3tears #95: 100 rows scanned
    for 20); the coordinator's ruling (#96) names the index that binds more of the pins.

    WHY a stated predicate column counts as bound (coordinator ruling, 3tears #100): ``idx_wake_schedules_conv_active``
    ``(conversation_id) WHERE status = 'active'`` binds one leading column, as the primary key ``(conversation_id,
    schedule_id)`` does, so it was never named; YugabyteDB counted a conversation's 10 active schedules through the
    primary key, reading all 400 of its rows, on 6 of 6 fresh ANALYZEs (S/o99/probe/wakecount-yb.log). The index holds
    only the rows its predicate admits, so a read pinning the predicate's exact text is narrowed by it as by a key
    column. :func:`_states` has already refused an index whose text the read does not pin exactly (another text, a
    set, none): naming it there would miss every other row. At equal binding the index binding more leading columns
    wins (it narrows inside the index too; the earlier contract, test_keyed_index_hint's
    ``o88_conv_agent_user_status``)."""
    indexes = [index for named, index in _INDEXES if named == relation and _states(index, by, guarded, live)]
    primary = next((index for index in indexes if index.primary), None)
    floor = _leading_held(primary, pinned) if primary is not None else 0
    if primary is not None and floor == len(primary.columns):
        return primary
    # WHY a set binds a unique index (D8 via the coordinator, 2026-11-15): an ``AnyOf`` pins no single value, so it
    # bound nothing here, and datasources' schema priming (``name = ANY(...)`` and ``status = 'active'``) was hinted on
    # YugabyteDB to idx_datasources_status, every active datasource read and filtered, rather than the unique name
    # index, one row a name. A unique index whose every column is pinned or bound to a set reads one row a value: it
    # serves the read before any index binding more pins one value each (the narrowest such index)
    keyed = [index for index in indexes if index.unique and not index.primary and set(index.columns) <= pinned | sets]
    if keyed:
        return min(keyed, key=lambda index: len(index.columns))
    # WHY a set binds a leading column for the ranking (the hub's outside grants, 2026-11-26): an agent's grants on its
    # namespaces are read by ``scope_namespace_id = ANY(...)`` and ``scope_type = 'namespace'``, the namespace index's
    # ``IS NOT NULL`` stated. Binding no set, the ranking saw only the constant scope type and hinted YugabyteDB to
    # (scope_type, assignment_id), every namespace grant read and filtered, rather than the namespace index, which
    # reads each named namespace's grants alone; the hub read once a namespace to reach it. A set narrows the index's
    # lead as a value does (one seek a value), so it counts as binding that column here. Against the primary key a set
    # counts on both sides: an index whose lead only a set binds serves the read only where it binds more than the
    # primary key binds by the same pins and sets (a set of an agent's ids, which the primary key leads with too,
    # names no narrower secondary index). An index binding a value outright is admitted as before
    # (test_keyed_index_hint's ``d7_ds_status`` for a set of ids beside a status)
    # WHY a live-only index wins a tie before the narrower one (hub v198, 2026-11-26): the hub declared whole indexes
    # beside its live-only ones (channel_configs.realm_id, datasource_tables.datasource_id, ...) so the database's
    # foreign-key check during cleanup finds gone children. Ranked by binding and width alone, a live read pinning the
    # lead was hinted to the whole (ds) over the live-only (ds, ...), which holds only the live rows it asks; and a
    # same-shape whole/live pair tied, the winner left to the order of a set, which no run fixes. The live-only index
    # is ranked first among equals only when the read states the live guard (an index :func:`_states` admits): a read
    # of the table as stored never sees it, and only the database's own foreign-key check reads the whole one
    bound = pinned | sets
    set_floor = _leading_held(primary, bound) if primary is not None else 0
    ranked = [
        ((held + len(index.stated) + len(index.guarded), held, bool(index.live & live), -len(index.columns)), index)
        for index in indexes
        if not index.primary
        and (held := _leading_held(index, bound)) > 0
        and (
            held + len(index.stated) + len(index.guarded) > set_floor
            or (
                (valued := _leading_held(index, pinned)) > 0 and valued + len(index.stated) + len(index.guarded) > floor
            )
        )
    ]
    if ranked:
        return max(ranked, key=lambda pair: pair[0])[1]
    return primary if floor else None


def _unique_bound(
    relation: Relation,
    pinned: set[str],
    by: Mapping[Any, Any],
    guarded: frozenset[str],
    sets: frozenset[str],
    live: frozenset[str],
) -> DeclaredIndex | None:
    """the narrowest unique secondary index whose every column the read binds to a value or a set of values, its
    predicate stated; None when none is.

    WHY an ordered read takes it (agent-acl's grant indexes declared, 2026-11-26): such a read finds at most one row a
    value through it, so its order sorts that handful and no index need hold it. A grant's natural-key read
    (``grant_winner``, oldest first by ``(date_granted, assignment_id)``) found no declared index holding its order and
    was left to the planner; through ``uq_role_assignments_namespace_grant`` it reads the one row the grant holds. A
    column pinned to NULL binds no single row (two NULLs are distinct in a unique index), so such a pin binds nothing
    here.
    """
    bound = {column for column in pinned if by.get(column) is not None} | sets
    keyed = [
        index
        for named, index in _INDEXES
        if named == relation
        and index.unique
        and not index.primary
        and set(index.columns) <= bound
        and _states(index, by, guarded, live)
    ]
    return min(keyed, key=lambda index: len(index.columns)) if keyed else None


def serving_index(
    table: Any,
    by: Mapping[Any, Any],
    order: Sequence[Sort],
    *,
    guarded: frozenset[str] = frozenset(),
    live: frozenset[str] = frozenset(),
) -> DeclaredIndex | None:
    """the declared index that serves a keyed read of ``table`` pinning ``by``, in ``order``; None when none does.

    An unordered read (no sort, or one sorting only pinned columns) is served by the index binding most of its pins
    (:func:`_unordered_serving`); an ordered one binding every column of a unique index by that index
    (:func:`_unique_bound`); a read sorting by an expression, which no plain index holds, as an unordered one is,
    unless only the primary key binds its pins (None: the planner's own choice).

    :param table: the relation read (a derived relation, or a name no declaration registers, has none)
    :ptype table: Any
    :param by: the read's pins (a column to a value or None; an ``AnyOf`` pins no single value)
    :ptype by: Mapping[Any, Any]
    :param order: the read's sort
    :ptype order: Sequence[Sort]
    :param guarded: the columns the read's own guards hold ``IS NOT NULL`` (:func:`not_null_guards`), which a
        ``column IS NOT NULL`` partial index needs stated
    :ptype guarded: frozenset[str]
    :param live: the flag columns the read holds false: a stamped table's gone flag when the read answers live rows
        alone (``live_only``), which a live-only partial index (``WHERE NOT gone``) needs stated; empty for a read of
        the table as stored (``with_gone``) and for a caller that does not say (quiet cleanup), which no live-only
        index then serves
    :ptype live: frozenset[str]
    :return: the index, or None
    :rtype: DeclaredIndex | None
    """
    relation = _relation(table) if isinstance(table, str) else None
    if relation is None:
        return None
    pinned = {column for column, value in by.items() if isinstance(column, str) and not isinstance(value, AnyOf)}
    sorts = [sort for sort in order if sort.expression is not None or sort.column not in pinned]
    sets = frozenset(column for column, value in by.items() if isinstance(column, str) and isinstance(value, AnyOf))
    if not sorts:
        return _unordered_serving(relation, pinned, by, guarded, sets, live)
    keyed = _unique_bound(relation, pinned, by, guarded, sets, live)
    if keyed is not None:
        return keyed
    if any(sort.expression is not None for sort in sorts):
        # WHY an order by an expression names the index binding most pins (D5 via the coordinator, 2026-11-15): no
        # plain B-tree index holds such an order, so the read sorts whatever rows it reads and the fewest is the best
        # it can do: the unordered read's choice. Unnamed, YugabyteDB read a user's enabled skills (recency first,
        # COALESCE(last_used_at, '-infinity')) through the user's prefix of uq_skills_agent_user_name, all 2,000 of
        # them, rather than the 200 enabled ones of idx_skills_agent_user_enabled, which binds all three pins
        # (skills' test_skills_agent_user_enabled on YugabyteDB: 2,000 rows scanned before, 200 after).
        # WHY not an order by plain columns that no declared index holds: an index the declarations do not name may
        # hold it, and naming a declared one overrides it. The hub's provider model pages (gateway_models by
        # provider, by status / type / dates) read v160's (provider_id, <sort>, id) indexes, which its TableSchema
        # does not declare; named its declared idx_gw_models_provider_model instead, YugabyteDB read 333 and 1,021
        # rows for a page of 21 (YB1, 2026-11-16). The primary key stays unnamed (the planner's own choice).
        fallback = _unordered_serving(relation, pinned, by, guarded, sets, live)
        return None if fallback is None or fallback.primary else fallback
    ranked = [
        (rank, index)
        for named, index in _INDEXES
        if named == relation and _states(index, by, guarded, live) and (rank := _rank(index, pinned, sorts)) is not None
    ]
    if not ranked:
        return None
    return max(ranked, key=lambda pair: pair[0])[1]


def index_hint(index: DeclaredIndex | None, alias: str = "t") -> str:
    """the hint naming ``index`` as the read of ``alias``, as a statement's first words; nothing for no index or the
    primary key (the planner's own choice).

    ``IndexOnlyScan``: pg_hint_plan reads the index alone where it holds every column read, else scans that same index
    and reads the table by it. Every leg of a page (each ``... FROM <table> AS t`` of its ``WITH``) takes it.

    :param index: the index, or None
    :ptype index: DeclaredIndex | None
    :param alias: the alias the statement reads the table by
    :ptype alias: str
    :return: the hint and a space, or the empty string
    :rtype: str
    """
    if index is None or index.primary:
        return ""
    return f"/*+ {index_scan_hint(index.name, alias)} */ "


def index_scan_hint(index: str, alias: str = "t") -> str:
    """the pg_hint_plan words naming ``index`` as the read of ``alias`` (no comment around them): what
    :func:`index_hint` writes, and what a keyed read that must reach its table by one index writes beside its join hint
    (``threetears.core.keyed.read_keyed_arrow``'s ``index``).

    ``IndexOnlyScan`` reads the index alone where it holds every column read, else scans that same index and reads the
    table by it; named a YugabyteDB table's primary key (the table itself), it is that key's ``Index Scan``.

    :param index: the index's name, a plain SQL identifier
    :ptype index: str
    :param alias: the alias the statement reads the table by
    :ptype alias: str
    :return: the hint's words
    :rtype: str
    :raises ValueError: when ``index`` is no plain identifier (a hint carries it unquoted)
    """
    if _COLUMN.fullmatch(index) is None:
        raise ValueError(f"an index hint names a plain identifier, not {index!r}")
    return f"IndexOnlyScan({alias} {index})"


# ---------------------------------------------------------------------------------------------------------------------
# versioned tables: every read sees the newest live version of each key
# ---------------------------------------------------------------------------------------------------------------------

#: what a run marker's ``prefix`` joins a prefix's values with, chr(31) (``threetears.core.ddl.run_markers``)
_PREFIX_SEPARATOR_CODE: Final = 31

#: a table reset marker's ``scope``, chr(30) (``threetears.core.ddl.run_markers.TABLE_RESET_SCOPE``), its ``prefix``
#: empty: the whole table, emptied at the marker's epoch
_TABLE_RESET_SCOPE_CODE: Final = 30

#: the lowest ``bigint``: the reset cut of a table no reset marker names, below every epoch
_NO_RESET: Final = -9_223_372_036_854_775_808

#: a ``timestamptz`` value's text: its UTC instant to the microsecond, never the session's time zone
_UTC_MICROS: Final[str] = '\'YYYY-MM-DD"T"HH24:MI:SS.US"+00:00"\''

#: the declared types (``format_type``) whose text is :data:`_UTC_MICROS`
_TIMESTAMPTZ: Final = frozenset({"timestamp with time zone", "timestamptz"})


def prefix_text(term: str, declared: str) -> str:
    """a key value as a run marker's text holds it, cast by the database from its column's own type: the one spelling
    the marker's write (``threetears.core.ddl.run_markers.run_marker_insert_sql``, ``term`` a bound value) and a
    read's probe of it (:func:`newest_relation`, ``term`` the row's column) both use, so the two texts are the same.

    :param term: the SQL term, a bound placeholder (``$3``) or a row's column (``t."state"``)
    :ptype term: str
    :param declared: its column's type as declared (``format_type``), a TRUSTED string read from the catalog or a
        schema
    :ptype declared: str
    :return: the SQL text term
    :rtype: str
    """
    typed = f"({term}::{declared})"
    if declared in _TIMESTAMPTZ:
        return f"to_char({typed} AT TIME ZONE 'UTC', {_UTC_MICROS})"
    return f"{typed}::text"


#: the run-marker table's column naming the write version that wrote a marker (``threetears.core.ddl.run_markers``):
#: NULL for a marker an older writer wrote, which always counts (the expand step)
RUN_MARKER_VERSION: Final[str] = "source_version"

#: the :data:`RUN_MARKER_VERSION` of an operator's table reset (``threetears.core.ddl.run_markers.record_table_reset``:
#: a ``TRUNCATE``, or a table the hub created or recreated), no write's. WHY 0: every scope's committed bound is at
#: least 0, so :class:`CountCut` counts it for every scope exactly as it counts NULL, and a read that judges no cut never
#: reads the column; what it adds is that it is stamped, so :meth:`CountCut.doubts` never takes it for a dead write's
#: clear, and it ends the doubt of every unstamped clear older than it (``run_markers.newest_unstamped_clear``)
OPERATOR_RESET_VERSION: Final[int] = 0


@dataclass(frozen=True, slots=True)
class CountCut:
    """which versions of a versioned table count for a read: the owner's ruling of 2026-12-13 (design A of
    ``design-dead-write-rows-stay-out``), "a row counts for a state only once that state has committed at the row's own
    write, and every reader obeys it".

    **The one place the rule is written.** :meth:`counts` says it of one row in Python, :meth:`condition` spells the
    same thing in SQL; nothing else in 3tears decides whether a row's write counts for its scope. A tighter rule (a
    study of 2026-12-13 found two lanes commit the same scopes) changes these two methods and nothing else.

    A row counts for its scope when its write version is NULL (an older writer's row: the expand step), at most the
    scope's committed bound (:attr:`bounds`, else :attr:`floor`), or at least :attr:`open_from` (a write still open
    when the read began: its rows are applied again over the read, as any commit landing during a read is, and the
    reader tracks those scopes as not yet vouched). So a write that ended without committing the scope (one that died
    part way, or whose commit withheld it) is never read: each key reads its newest version that counts, judged inside
    the newest relation's ``DISTINCT ON`` (:func:`newest_relation`), so a key a dead write changed reads its version
    from before, and a key only a dead write wrote reads as absent.

    :ivar column: the scope column, judged as its text (``CAST(... AS text)``): the scope's name without its prefix
    :ivar version: the column holding each row's write version (reports' ``source_version``)
    :ivar floor: the bound of a scope :attr:`bounds` does not name
    :ivar bounds: each scope's committed bound, by its column's text, sorted
    :ivar open_from: the oldest write still open when the read began: its versions and later count; None when none
    """

    column: str
    version: str
    floor: int
    bounds: tuple[tuple[str, int], ...] = ()
    open_from: int | None = None

    def __post_init__(self) -> None:
        """refuse a cut naming anything but plain columns.

        :raises ValueError: for such a cut
        """
        for column in (self.column, self.version):
            if _COLUMN.fullmatch(column) is None:
                raise ValueError(f"a count cut names plain columns only, not {column!r}")

    def counts(self, scope: str, version: int | None) -> bool:
        """whether a row of ``scope`` written by ``version`` counts (the class's rule, in Python).

        :param scope: the scope column's text (its name without its prefix)
        :ptype scope: str
        :param version: the row's write version; None for an older writer's row
        :ptype version: int | None
        :return: whether it counts
        :rtype: bool
        """
        if version is None or (self.open_from is not None and version >= self.open_from):
            return True
        return version <= dict(self.bounds).get(scope, self.floor)

    def condition(self, scope: str, version: str) -> str:
        """the class's rule in SQL, of a row whose scope text is ``scope`` and write version ``version`` (SQL terms):
        the bounds a ``CASE`` of literals, never a parameter, so the condition binds nothing and a statement's shape
        follows the cut (:attr:`VersionedTable.counts`). About 372 bounds at most on reports' dev (2026-12-13), one
        integer compare a row.

        :param scope: the row's scope as text, TRUSTED SQL
        :ptype scope: str
        :param version: the row's write version, TRUSTED SQL
        :ptype version: str
        :return: the condition
        :rtype: str
        """
        return self._under(version, self._bound(scope))

    def _bound(self, scope: str) -> str:
        """the committed bound of a row whose scope text is ``scope`` (SQL): a ``CASE`` of literals, else the floor."""
        if not self.bounds:
            return str(int(self.floor))
        cases = " ".join(
            f"WHEN '{value.replace(chr(39), chr(39) * 2)}' THEN {int(bound)}" for value, bound in self.bounds
        )
        return f"CASE {scope} {cases} ELSE {int(self.floor)} END"

    def _under(self, version: str, bound: str) -> str:
        """the rule of a write version ``version`` under the committed bound ``bound`` (SQL terms)."""
        terms = [f"{version} IS NULL", f"{version} <= {bound}"]
        if self.open_from is not None:
            terms.append(f"{version} >= {int(self.open_from)}")
        return f"({' OR '.join(terms)})"

    def reset_epoch(self, scope: str, marker: str, newest: Callable[[str], str]) -> str:
        """the epoch of the table's newest reset marker that counts for a row whose scope text is ``scope``: the same
        rule as a row's and a run marker's, judged for the row's state (a reset clears every state, so a dead write's
        reset hides only the states that write committed). ``newest(condition)`` answers the newest reset marker read
        as ``marker`` passing ``condition`` (a scalar subquery); it is asked once a distinct bound, each condition
        naming its bound as a literal, so no subquery names the row: each is uncorrelated, read once a statement, and
        a ``CASE`` on the row's bound picks among them.

        WHY not one subquery naming the row's scope: correlated, it is a read of the run-marker table a row (a
        rebuild of a state's part reads every version of it); uncorrelated, a branch is read at most once a statement,
        a backward seek of the run-marker table's key that stops at the first reset counting under its bound.

        :param scope: the row's scope as text, TRUSTED SQL
        :ptype scope: str
        :param marker: the alias ``newest`` reads the reset markers by
        :ptype marker: str
        :param newest: the newest reset marker's epoch passing a condition, as a scalar subquery (SQL)
        :ptype newest: Callable[[str], str]
        :return: the epoch, NULL when no reset counts (SQL)
        :rtype: str
        """
        version = f"{marker}.{quote_identifier(RUN_MARKER_VERSION)}"
        floor = int(self.floor)
        named = sorted({int(bound) for _, bound in self.bounds} - {floor})
        otherwise = newest(self._under(version, str(floor)))
        if not named:
            return otherwise
        cases = " ".join(f"WHEN {bound} THEN {newest(self._under(version, str(bound)))}" for bound in named)
        return f"CASE {self._bound(scope)} {cases} ELSE {otherwise} END"

    def of_row(self, row: str) -> str:
        """:meth:`condition` of a versioned table's version read as ``row``.

        :param row: the alias the version is read by
        :ptype row: str
        :return: the condition
        :rtype: str
        """
        return self.condition(
            f"CAST({row}.{quote_identifier(self.column)} AS text)", f"{row}.{quote_identifier(self.version)}"
        )

    def of_marker(self, marker: str) -> str:
        """:meth:`condition` of a run marker read as ``marker``: its ``scope`` is the scope column's text, and its
        :data:`RUN_MARKER_VERSION` the write that wrote it (the same rule as a row's: a dead write's clear of a run
        hides nothing).

        :param marker: the alias the marker is read by
        :ptype marker: str
        :return: the condition
        :rtype: str
        """
        return self.condition(f"{marker}.scope", f"{marker}.{quote_identifier(RUN_MARKER_VERSION)}")

    # -----------------------------------------------------------------------------------------------------------------
    # a clear no write version names: judged by what the scope's committed rows say, or refused
    # -----------------------------------------------------------------------------------------------------------------
    #
    # An older writer's run marker or table reset carries no write version (NULL: the expand step), so the rule above
    # counts it for every scope, a dead write's clear included. Its ``epoch`` is no write version: it is its writing
    # process's row stamp (``threetears.core.ddl.row_epoch.next_epoch``, ``wall_ms << 15 | logical``), on another axis
    # from the versions a scope epochs table issues. So the cut cannot judge it as it judges a stamped marker. What it
    # can judge by is order on that same stamp axis: a write's begin moves its process's clock past every stamp each
    # earlier commit recorded (``ScopeEpochs.begin``: ``last_epoch``, folded into the version row at each commit), and
    # one writer's lanes share one clock. So every stamp of a write that began after a scope's last commit is above
    # every row any committed write of the scope stamped. Hence :meth:`doubts`.
    #
    # An operator's table reset is stamped :data:`OPERATOR_RESET_VERSION`, so it is never such a clear, and an unstamped
    # clear older than it is not one either: the reset counts for every scope, so every read hides each version older
    # than it, and the rows a clear older still could have hidden are older still. What a scope holds after the reset
    # is what was written after it; a dead write's unstamped clear newer than it is judged as before.

    def committed_bound(self, scope: str) -> int:
        """the committed bound of ``scope``: :attr:`bounds`'s entry, else :attr:`floor`.

        :param scope: the scope column's text (its name without its prefix)
        :ptype scope: str
        :return: the bound
        :rtype: int
        """
        return dict(self.bounds).get(scope, self.floor)

    @staticmethod
    def doubts(unstamped: int | None, committed_since: int | None, *, moved_past: bool) -> bool:
        """whether a clear no write version names may have hidden a scope's committed rows for a write that never
        committed the scope: the newest such marker of the scope (its run markers' and the table's resets',
        ``unstamped``) is newer than every row of the scope a committed write stamped (``committed_since``), or the
        scope's epoch moved past its bound (``moved_past``) and any such marker applies. A reader under the cut
        then never publishes the scope's part as counted: it stays unvouched, and the refusal is loud.

        WHY it never vouches a scope a dead write's unstamped clear could have emptied. A write ``x`` that did not
        commit the scope has a version above its bound ``b`` (one still open counts as open and leaves its scope
        unvouched anyway). A row counted by its stamped version ``v <= b`` is a write that committed the scope at an
        epoch ``c``, and ``c`` is at most the scope's epoch. With the epoch at most ``b`` (not ``moved_past``),
        ``c <= b < x``: a commit's epoch is its own version only when no write began since, else the next number past
        every one issued, so a version above a commit's epoch was issued after that commit, and ``x`` began after it.
        Its begin moved its clock past the commit's recorded stamps (the section above), so ``x``'s clear is newer than
        every row any counted write stamped: ``committed_since`` finds none at or past it, and the scope is doubted.
        With the epoch past ``b`` a commit of the scope may have ended after ``x`` began (another lane's, writing while
        ``x`` cleared), so no row's stamp proves the order: any unstamped marker doubts it.

        WHY it does not refuse every scope with a history. A clear that counted (a committed write's, from before the
        scope's last commit) is older than every row that last commit stamped, so a counted row at or past it clears
        the doubt: a scope rewritten after an older writer's clear re-reads as before. A scope whose last commit wrote
        no row after the clear stays doubted: refused, never guessed.

        :param unstamped: the newest unstamped marker's epoch that applies to the scope; None when none
        :ptype unstamped: int | None
        :param committed_since: the epoch of a row of the scope at or past ``unstamped`` whose stamped version is at
            most the scope's bound (any one); None when none
        :ptype committed_since: int | None
        :param moved_past: the scope's epoch is above its committed bound (:meth:`committed_bound`)
        :ptype moved_past: bool
        :return: whether the scope is doubted
        :rtype: bool
        """
        if unstamped is None:
            return False
        return moved_past or committed_since is None or committed_since < unstamped


#: the count cut each versioned table is read under in this context, by its declared name (:func:`counting`): empty
#: but inside a writer's rebuild or recovery from L3
_COUNTING: ContextVar[Mapping[str, CountCut]] = ContextVar("threetears_counting", default=MappingProxyType({}))


@contextmanager
def counting(cuts: Mapping[str, CountCut]) -> Iterator[None]:
    """read each versioned table ``cuts`` names under its cut, in this context and the tasks it starts: every newest
    read of it (:func:`versioned_table` hands the declaration with :attr:`VersionedTable.counts` set) reads each key's
    newest version that counts (:class:`CountCut`). A writer's rebuild and recovery of a full from L3 read so
    (``threetears.core.collections.delta_fold``); no other read does.

    WHY a context and not a parameter of every keyed helper: the rebuild and recovery read through five helpers (a
    keyed batch, a state's keyset pages, a prefix's pages, a declared whole read, a kept run's prefix read), each of
    which looks up the table's declaration as it reads. The cut rides that one lookup, and the declaration it hands is
    part of every rendered statement's shape, so no statement written under one cut is reused under another.

    :param cuts: each versioned table's declared name -> its cut
    :ptype cuts: Mapping[str, CountCut]
    :return: a context
    :rtype: Iterator[None]
    """
    token = _COUNTING.set(MappingProxyType({**_COUNTING.get(), **cuts}))
    try:
        yield
    finally:
        _COUNTING.reset(token)


@dataclass(frozen=True)
class VersionedTable:
    """a versioned L3 table (``TableSchema(row_epoch=row_versions(...))``): what a read needs to see only the newest
    live version of each of its keys.

    The table keeps a version of a key a write, each with its epoch, the stored key the key and then the epoch newest
    first; a delete appends a "gone" marker (the key at its epoch, :attr:`gone` true); a whole run deleted is one row
    of the run-marker table, "this prefix of the key gone at epoch E" (``threetears.core.ddl.run_markers``).

    :ivar name: the table's name as declared, the name a run marker's ``table_name`` holds
    :ivar key: the logical key's columns, in order (the stored key without the epoch)
    :ivar epoch: the epoch column
    :ivar gone: the "gone" marker's column
    :ivar markers: the run-marker table's bare name, in the table's own schema; None for a table no run marker can name
        (its scope column is not in its key, so no prefix of the key holds it)
    :ivar scope_at: the scope column's place in :attr:`key`: a marker's prefix names it, so it is at least that long
    :ivar texts: the declared type of each leading key column a marker's prefix can name (:func:`prefix_text`), as the
        marker's write casts it
    :ivar resets: the run-marker table's bare name, in the table's own schema, where the table's reset markers are
        (``threetears.core.ddl.run_markers.TABLE_RESET_SCOPE``, an empty prefix): every read hides each version older
        than the newest (:func:`reset_cut`). None for a table read with no reset cut. Apart from :attr:`markers`: a
        table whose key names no scope takes no run marker, and is reset all the same
    :ivar fixed: the columns past the key that every version of a key holds alike, so a read's condition on them (and
        the key) is judged inside the relation's ``DISTINCT ON`` as a condition on the key is (:meth:`judged_within`):
        the table's declared scope when its key does not name it (``row_versions(scope=...)``) and no write may move a
        key's row by it (``TableSchema.moveable``; a versioned table declares none). WHY the scope holds of a key: a
        delete's "gone" marker of such a table carries the scope of every key it deletes (decision 27), and a restore
        finds a key's versions and its marker by that scope, so a key whose versions held two scopes would already be
        restored wrong. A pin on it judged inside reads only the scope's versions, by its scope index, where judged
        after it read every scope's (measured 2026-11-26: reports' race-keyed live tables, a state's count and a
        state's geographies read every state's versions)
    :ivar counts: the versions that count for this read (:class:`CountCut`), judged inside the ``DISTINCT ON`` and on
        each run marker; None, every version counts (every read but a writer's rebuild or recovery, :func:`counting`).
        Never registered: :func:`versioned_table` sets it from the read's context
    """

    name: str
    key: tuple[str, ...]
    epoch: str
    gone: str
    markers: str | None = None
    scope_at: int = 0
    texts: tuple[str, ...] = ()
    resets: str | None = None
    fixed: tuple[str, ...] = ()
    counts: CountCut | None = None

    def __post_init__(self) -> None:
        """refuse a declaration naming anything but plain columns, or a marker prefix it cannot spell.

        :raises ValueError: for such a declaration
        """
        if not self.key:
            raise ValueError(f"versioned table {self.name!r} names its key")
        for column in (*self.key, self.epoch, self.gone, *self.fixed):
            if _COLUMN.fullmatch(column) is None:
                raise ValueError(f"a versioned table names plain columns only, not {column!r}")
        if set(self.fixed) & {*self.key, self.epoch, self.gone}:
            raise ValueError(f"versioned table {self.name!r}: a fixed column is past the key, its epoch and gone flag")
        if self.resets is not None and _COLUMN.fullmatch(self.resets) is None:
            raise ValueError(f"the reset markers' table is a plain name, not {self.resets!r}")
        if self.markers is not None:
            if _COLUMN.fullmatch(self.markers) is None:
                raise ValueError(f"the run-marker table is a plain name, not {self.markers!r}")
            if not 0 <= self.scope_at < len(self.texts) <= len(self.key):
                raise ValueError(
                    f"versioned table {self.name!r}: a marker's prefix names the scope (key column {self.scope_at}) "
                    f"and is spelled by the types of at most the key's {len(self.key)} columns, got {len(self.texts)}"
                )

    def judged_within(self, condition: str, *, alias: str | None = None) -> bool:
        """whether a read's condition holds of every version of a key alike, so it is judged inside the newest
        relation's ``DISTINCT ON`` (:func:`newest_relation`'s ``within``) without changing which version is a key's
        newest: it names the key's columns and the :attr:`fixed` ones alone (:func:`_key_only`).

        :param condition: the condition's SQL
        :ptype condition: str
        :param alias: the alias the condition may name a column by (``t``); none when None
        :ptype alias: str | None
        :return: whether it is judged inside
        :rtype: bool
        """
        return _key_only(condition, (*self.key, *self.fixed), alias=alias)


#: every ``(relation, table)`` a versioned declaration registered, a tuple replaced whole (as the keys are)
_VERSIONED: tuple[tuple[Relation, VersionedTable], ...] = ()

#: how many times a versioned or stamped registration changed (:func:`registered_generation`): an int replaced whole,
#: raised AFTER the registration's tuple is, so a reader that saw a generation never saw an older registration
_GENERATION: int = 0


def registered_generation() -> int:
    """the generation of the versioned and stamped registrations: it rises with every :func:`register_versioned_table`
    and :func:`register_stamped_table`, so an answer computed from them (a statement shape's checks,
    ``threetears.core.keyed._filters.append_only_checks``) is held only for the generation it was computed at.

    Raised after the registration it counts, so an answer stored under a generation was computed from a registration
    at least that new: a check that ran beside a registration is stored under the generation before it, and the next
    call, seeing the new one, checks again.

    :return: the generation
    :rtype: int
    """
    return _GENERATION


def register_versioned_table(table: VersionedTable) -> None:
    """record that the L3 table ``table.name`` names keeps a version of a key a write: every keyed read of it then sees
    only each key's newest live version (:func:`versioned_table`, :func:`newest_relation`).

    :param table: the declaration
    :ptype table: VersionedTable
    :return: nothing
    :rtype: None
    :raises ValueError: when the name is no relation's name
    """
    global _VERSIONED
    relation = _relation(table.name)
    if relation is None:
        raise ValueError(f"{table.name!r} names no table (schema.table, or a bare table)")
    # one declaration a relation: a schema built again (``dataclasses.replace``) registers the same one, and a
    # relation declared again otherwise (a test's own table of the same name) takes the later declaration
    _VERSIONED = (*((named, known) for named, known in _VERSIONED if named != relation), (relation, table))
    _bump_generation()


def _bump_generation() -> None:
    """raise :data:`_GENERATION`, after a registration changed (:func:`registered_generation`).

    :return: nothing
    :rtype: None
    """
    global _GENERATION
    _GENERATION += 1


def versioned_table(table: Any, *, l3: bool) -> VersionedTable | None:
    """the versioned declaration of the L3 table a read names; None for a read that does not go to L3 (a local copy
    holds one row a key), a derived relation, or a table no versioned declaration registers.

    :param table: the relation read
    :ptype table: Any
    :param l3: whether the read goes to L3 (``threetears.core.keyed._filters.reads_l3``)
    :ptype l3: bool
    :return: the declaration, or None
    :rtype: VersionedTable | None
    """
    if not l3 or not isinstance(table, str) or not _VERSIONED:
        return None
    relation = _relation(table)
    if relation is None:
        return None
    found = next((known for named, known in _VERSIONED if named == relation), None)
    cut = None if found is None else _COUNTING.get().get(found.name)
    # a read under a count cut (counting): the declaration it is read by carries the cut, so the cut is part of every
    # statement shape rendered from it
    return found if cut is None or found is None else replace(found, counts=cut)


#: the ``work_mem`` each newest read sets for its own transaction (:func:`newest_settings`). WHY 64 MB (measured
#: 2026-11-25, scripts/measure-newest-reads.py, 2M rows, 50 versions a key): a keyed batch's ``DISTINCT ON`` sorts every
#: version of its keys (YugabyteDB's batched nested loop answers them in no key order); 5,000 keys' 250,000 versions
#: passed the default 4 MB and spilled on both engines (external merge, 20 MB on disk), and 64 MB held them in memory
#: (quicksort). Pods have no scratch volume (no disk spill, by design): the work a read asks is bounded by
#: :data:`_NEWEST_ROWS_A_READ`, and this is the memory that bound is sized against. In kB, the setting's base unit
#: (``SET LOCAL work_mem = 65536``): the hub's broker bounds a rail read's settings by comparing numbers, never units.
_NEWEST_WORK_MEM: Final = 64 * 1024

#: the ``yb_fetch_row_limit`` a newest read sets on YugabyteDB for its own transaction (:func:`newest_settings`). WHY
#: 10,000 (measured 2026-11-25, 5,000-key batch): the default 1,024 rows a storage request made a batch of 50 versions a
#: key 246 requests; 10,000 made it 30 (5 versions: 26 -> 6), each request a round trip to the tablets.
_NEWEST_FETCH_ROW_LIMIT: Final = 10_000

#: the most versions one newest read's statement reads: a fill page or a keyed batch asks for as many keys as hold
#: this many versions at the versions a key its last statement read (:func:`next_newest_keys`), so no sort outgrows
#: :data:`_NEWEST_WORK_MEM`. WHY 100,000: 250,000 versions of the measured table's rows (about 70 bytes each) sorted in
#: 64 MB; 100,000 leaves room for rows two and a half times as wide. A fill page streams its range in key order (no
#: sort but its own page's), so for it the bound is the work one statement does, never memory alone.
_NEWEST_ROWS_A_READ: Final = 100_000

#: the keys a read's first statement asks for when it knows nothing yet of its versions: as many as fill
#: :data:`_NEWEST_ROWS_A_READ` at 50 versions a key, the measured worst (a key rewritten 50 times in a burst, cleanup
#: never relied on); each later statement asks by the versions the one before read
_NEWEST_FIRST_KEYS: Final = _NEWEST_ROWS_A_READ // 50

#: the column a fill page's statement answers beside each key's newest version: whether a read keeps it (not a gone
#: marker, no newer run or reset marker, the read's own filters past the key). The page keeps every key it read to step
#: past the last, so it learns its cursor and whether more follows from them all
NEWEST_LIVE: Final = "_newest_live"

#: the column a newest read answers beside each key's newest version when it sizes its next statement: how many
#: versions of the key it read (:func:`next_newest_keys`)
NEWEST_VERSIONS: Final = "_newest_versions"

#: the column a fill page's statement answers beside each key's newest version: how many versions the statement read
#: up to and including that one, a running count in the page's own order (:func:`newest_relation`'s ``running``). The
#: page's last key read holds the versions it read but that key's older ones, which is what sizes its next statement.
#: WHY a running count and not :data:`NEWEST_VERSIONS`: a key's whole count is known only once the next key's first
#: row is read, and that one row past the page's ``LIMIT`` made YugabyteDB fetch a storage request more (up to
#: ``yb_fetch_row_limit`` rows) past the page; a running count needs no row past the page (measured 2026-12-13, one
#: state's 1,800 decisions, keep_record.read_decisions: page one read 1,800 rows for 1,000 keys, running 1,000)
NEWEST_READ: Final = "_newest_read"


@dataclass(frozen=True, slots=True)
class KnownFloor:
    """a versioned table's reset floor read once before a paged read's first statement (:func:`reset_floor_read`):
    the epoch of its newest reset marker, None when it has none. Every page then names it as a number.

    WHY read before and not inside each statement (measured 2026-12-13, PostgreSQL 16, one state's 1,800 decisions
    paged 999 keys a statement): inside, the floor is a value the planner cannot know (an InitPlan's), so it judges
    ``epoch >= <floor>`` to keep a third of the prefix; 600 rows under the page's ``LIMIT 1000`` leave the limit
    nothing to stop, and it read and sorted the whole prefix every page (1,800 + 801 rows for 1,800 keys). Named as a
    number (or left out with no reset), the planner sees the prefix's own rows and walks the key in order, stopping at
    the page (1,025 + 801). The floor a read began with holds for all its pages: a reset landing mid-read no longer
    hides the older rows of the pages still to come. A paged read is no snapshot either way (rows written between its
    statements land in the pages after them), and rows written after the reset are newer, so read all the same.

    :ivar epoch: the newest reset marker's epoch, None for none
    """

    epoch: int | None


def newest_settings(*, yugabyte: bool, batch: bool = True) -> tuple[tuple[str, int], ...]:
    """the settings each newest read sets for its own transaction (``SET LOCAL``): :data:`_NEWEST_WORK_MEM`, and for a
    keyed batch on YugabyteDB :data:`_NEWEST_FETCH_ROW_LIMIT`. WHY not a fill page's: a page stops at its ``LIMIT``, and
    YugabyteDB fetches a storage request's rows whole, so 10,000 a request read up to 10,000 rows past a page's last
    key (4 pages of 501 keys at 10 versions: 65,581 rows read for 20,000, test_newest_reads_cost_live, 2026-11-25); at
    the default 1,024 a page reads at most a request past it (the measured fills: 105 requests for 101,880 rows).

    :param yugabyte: whether the read runs on YugabyteDB
    :ptype yugabyte: bool
    :param batch: whether the read is a keyed batch (else a fill page)
    :ptype batch: bool
    :return: each setting's name and its value in the setting's base unit (``work_mem`` in kB, rows)
    :rtype: tuple[tuple[str, int], ...]
    """
    settings: tuple[tuple[str, int], ...] = (("work_mem", _NEWEST_WORK_MEM),)
    if yugabyte and batch:
        settings += (("yb_fetch_row_limit", _NEWEST_FETCH_ROW_LIMIT),)
    return settings


def next_newest_keys(keys: int, versions: int, asked: int) -> int:
    """how many keys a newest read's next statement asks for: as many as hold :data:`_NEWEST_ROWS_A_READ` versions at the
    versions a key the last statement read, at most ``asked``; at least one.

    :param keys: the keys the last statement read
    :ptype keys: int
    :param versions: the versions it read of them
    :ptype versions: int
    :param asked: the most the caller asks a statement for (its page or batch)
    :ptype asked: int
    :return: the next statement's keys
    :rtype: int
    """
    if keys <= 0 or versions <= 0:
        return max(1, min(asked, _NEWEST_FIRST_KEYS))
    return max(1, min(asked, _NEWEST_ROWS_A_READ * keys // versions))


#: the words a condition may hold beside the key's own columns and still be judged by the key alone (:func:`_key_only`)
_KEY_ONLY_WORDS: Final = frozenset(
    {"and", "or", "not", "is", "null", "in", "any", "between", "true", "false", "select", "unnest", "as"}
)

#: a SQL condition's tokens: a string literal, a quoted identifier, a cast's type, a placeholder, a word, the rest
_CONDITION_TOKEN: Final = re.compile(
    r"'(?:[^']|'')*'|\"(?:[^\"]|\"\")+\"|::\s*[A-Za-z_][A-Za-z0-9_ ]*(?:\[\])?|\$\d+|[A-Za-z_][A-Za-z0-9_$]*|\S"
)


def _key_only(condition: str, key: Sequence[str], *, alias: str | None = None) -> bool:
    """whether a read's condition names the key's columns and nothing past them, so it holds of every version of a key
    alike and may be judged before each key's newest version is chosen (inside :func:`newest_relation`'s ``within``).

    Conservative: any column past the key, any function but ``unnest``, any word it does not know, and it is judged
    after (outside), which is always right and at worst reads more versions.

    :param condition: the condition's SQL
    :ptype condition: str
    :param key: the key's columns
    :ptype key: Sequence[str]
    :param alias: the alias the condition may name a column by (``t``); none when None
    :ptype alias: str | None
    :return: whether it names the key alone
    :rtype: bool
    """
    columns = {column.lower() for column in key}
    named = False
    tokens = _CONDITION_TOKEN.findall(condition)
    for index, token in enumerate(tokens):
        if token.startswith("'") or token.startswith("::") or token.startswith("$"):
            continue
        if token.startswith('"'):
            if token[1:-1].replace('""', '"').lower() not in columns:
                return False
            named = True
            continue
        if _COLUMN.fullmatch(token) is None:
            if token not in "=<>!(),.":
                return False
            continue
        lowered = token.lower()
        if alias is not None and lowered == alias.lower() and index + 1 < len(tokens) and tokens[index + 1] == ".":
            continue
        if lowered in columns:
            named = True
            continue
        if lowered not in _KEY_ONLY_WORDS:
            return False
    return named


def _marker_parts(table: VersionedTable, row: str, read_as: str) -> tuple[str, str, str, str, str]:
    """what names the run markers of the key of ``table``'s row read as ``row``: the markers' table (quoted, in
    ``read_as``'s schema), the table's name as a literal, the scope's text, each prefix's text (a list), and the row's
    epoch, for :func:`_marker_join` and :func:`marker_seek` to write the markers' keyed condition with."""

    def column(name: str) -> str:
        return f"{row}.{quote_identifier(name)}"

    assert table.markers is not None
    schema = read_as.rsplit(".", 1)[0] + "." if "." in read_as else ""
    texts = [prefix_text(column(name), kind) for name, kind in zip(table.key, table.texts, strict=False)]
    prefixes = ", ".join(_prefix_texts(table, row))
    literal = "'" + table.name.replace("'", "''") + "'"
    return quoted_table(schema + table.markers), literal, texts[table.scope_at], prefixes, column(table.epoch)


def _prefix_texts(table: VersionedTable, row: str) -> list[str]:
    """each prefix of the key of ``table``'s row read as ``row`` that a run marker may name, as the marker's
    ``prefix`` spells it: the key's leading columns' texts joined by the separator, from the scope's width to the
    widest :attr:`VersionedTable.texts` names, shortest first."""
    texts = [
        prefix_text(f"{row}.{quote_identifier(name)}", kind) for name, kind in zip(table.key, table.texts, strict=False)
    ]
    return [
        f"array_to_string(ARRAY[{', '.join(texts[:length])}], chr({_PREFIX_SEPARATOR_CODE}))"
        for length in range(table.scope_at + 1, len(texts) + 1)
    ]


def _marker_join(table: VersionedTable, row: str, read_as: str) -> str:
    """the run markers' ``LEFT JOIN`` naming a row of ``table`` read as ``row``: ``gone_run.table_name IS NULL`` when no
    run marker of a prefix of its key is newer than it. WHY a join on the one row kept and never ``NOT EXISTS`` in the
    select list: there it is a SubPlan, a storage request a row on YugabyteDB (19,821 requests for a 20,000-key fill,
    31.8 s, measured 2026-11-25); joined, the table's markers are read once (one request, a hash join)."""
    markers, literal, scope, prefixes, epoch = _marker_parts(table, row, read_as)
    return (
        f"LEFT JOIN {markers} AS gone_run ON gone_run.table_name = {literal} AND gone_run.scope = {scope} "
        f"AND gone_run.prefix IN ({prefixes}) AND gone_run.epoch > {epoch}{_marker_counts(table, 'gone_run')}"
    )


def _marker_counts(table: VersionedTable, marker: str) -> str:
    """the run markers' share of a read's count cut (:attr:`VersionedTable.counts`): `` AND`` the condition a marker
    read as ``marker`` passes when its write counts, so a dead write's clear of a run hides nothing; empty with no cut.
    """
    return "" if table.counts is None else f" AND {table.counts.of_marker(marker)}"


#: the name a flagged newest relation reads its table's run markers by, each prefix's newest epoch (:func:`_marker_newest`)
_NEWEST_MARKERS: Final = "gone_newest"


def _marker_newest(table: VersionedTable, row: str, read_as: str) -> tuple[str, str, str]:
    """the run markers judged on a row of ``table`` read as ``row`` so that the row is answered ONCE however many
    markers are newer than it, for a read answering every key with whether it is live (:func:`_kept`'s ``flagged``):
    the ``WITH`` naming the table's markers as their newest epoch a ``(scope, prefix)`` (:data:`_NEWEST_MARKERS`), one
    ``LEFT JOIN`` of it a width of prefix (each matches at most once: ``(scope, prefix)`` is its key), and the condition
    a row passes when no join matched (no marker of a prefix of its key newer than it).

    WHY not :func:`_marker_join` here: it joins every marker newer than the row, so a key two clears hid came back
    twice in a read that keeps hidden keys. With two clears and no reload between, a fold recovery's page of a
    national table answered 1,242 rows for 621 keys and 2,000 for 1,000, over the rail's 1,000-row cap, cut on every
    try until quiet cleanup removed the hidden versions (local replay, 2026-12). Its ``WHERE gone_run.table_name IS
    NULL`` makes the unflagged read right (a hidden key's rows all go), so that one keeps it. WHY still a join of the
    markers read once and not a ``NOT EXISTS`` or a ``LATERAL ... LIMIT 1`` a row: either is a storage request a row on
    YugabyteDB (:func:`_marker_join`'s measure); the ``WITH`` reads the table's markers once, the same rows the hash
    join read (its key's leading ``table_name`` bound), and each width hash-joins the few rows it groups to.

    :param table: the declaration
    :ptype table: VersionedTable
    :param row: the alias the row is read by
    :ptype row: str
    :param read_as: the table as the read names it: its run markers are in its schema
    :ptype read_as: str
    :return: the ``WITH`` clause's one query (``name AS (...)``), the joins, and the condition
    :rtype: tuple[str, str, str]
    """
    markers, literal, scope, _, epoch = _marker_parts(table, row, read_as)
    newest = (
        f"{_NEWEST_MARKERS} AS (SELECT gone_run.scope, gone_run.prefix, max(gone_run.epoch) AS epoch "
        f"FROM {markers} AS gone_run WHERE gone_run.table_name = {literal}{_marker_counts(table, 'gone_run')} "
        "GROUP BY gone_run.scope, gone_run.prefix)"
    )
    joins: list[str] = []
    clear: list[str] = []
    for width, prefix in enumerate(_prefix_texts(table, row)):
        joined = f"gone_{width}"
        joins.append(
            f"LEFT JOIN {_NEWEST_MARKERS} AS {joined} ON {joined}.scope = {scope} AND {joined}.prefix = {prefix} "
            f"AND {joined}.epoch > {epoch}"
        )
        clear.append(f"{joined}.prefix IS NULL")
    return newest, " ".join(joins), " AND ".join(clear)


def marker_seek(table: VersionedTable, row: str, read_as: str) -> str:
    """the run markers' ``LEFT JOIN LATERAL`` naming a row of ``table`` read as ``row``: ``gone_hit.hit IS NULL`` when
    no run marker of a prefix of its key is newer than it, found by one seek of the markers' key ``(table_name, scope,
    prefix, epoch)``, ``LIMIT 1``. For a read judging one key or a few (``threetears.core.keyed.counts.newest_exists``),
    where :func:`_marker_join`'s join let YugabyteDB hash the table's markers (2026-12-02)."""
    markers, literal, scope, prefixes, epoch = _marker_parts(table, row, read_as)
    return (
        f"LEFT JOIN LATERAL (SELECT 1 AS hit FROM {markers} AS gone_run WHERE gone_run.table_name = {literal} "
        f"AND gone_run.scope = {scope} AND gone_run.prefix IN ({prefixes}) AND gone_run.epoch > {epoch}"
        f"{_marker_counts(table, 'gone_run')} LIMIT 1) "
        f"AS gone_hit ON true"
    )


def _reset_markers_relation(resets: str, read_as: str) -> str:
    """the run-marker table ``resets`` (:attr:`VersionedTable.resets`) in ``read_as``'s schema, quoted: where the
    table's reset markers are. Named at run time, it only ever names a run-marker table, so the no-whole-reads rule
    judges each read of it by that table's declared key ``(table_name, scope, prefix, epoch)``
    (``threetears.core.collections.run_markers.RUN_MARKERS_SCHEMA``; the gate's ``relation_producers``).

    :param resets: the run-marker table's bare name
    :ptype resets: str
    :param read_as: the table as the read names it (``schema.table`` or bare)
    :ptype read_as: str
    :return: the quoted relation
    :rtype: str
    """
    schema = read_as.rsplit(".", 1)[0] + "." if "." in read_as else ""
    return quoted_table(schema + resets)


def _newest_reset(resets: str, read_as: str, named: str, counted: str) -> str:
    """the newest reset marker's epoch of the table ``named`` (SQL: a literal or a placeholder) passing ``counted`` (SQL
    after an ``AND``, or empty), as a parenthesised scalar ``SELECT``: ONE keyed read of the run-marker table
    ``resets`` in ``read_as``'s schema (:func:`reset_cut`)."""
    return (
        f"(SELECT reset_mark.epoch FROM {_reset_markers_relation(resets, read_as)} AS reset_mark "
        f"WHERE reset_mark.table_name = {named} AND reset_mark.scope = chr({_TABLE_RESET_SCOPE_CODE}) "
        f"AND reset_mark.prefix = ''{counted} ORDER BY reset_mark.epoch DESC LIMIT 1)"
    )


def reset_floor_read(table: VersionedTable, read_as: str) -> str | None:
    """the statement reading ``table``'s reset floor once, before a paged read's first statement (:class:`KnownFloor`):
    its column ``floor`` the newest reset marker's epoch, one row, or no row for a table never reset, the table's name
    bound as ``$1`` (:attr:`VersionedTable.name`). ONE keyed read of the run-marker table, its key's leading
    ``(table_name, scope, prefix)`` all bound, the newest epoch first (:func:`_newest_reset`'s read, as a statement of
    its own so the whole-read rule sees its key). None when the read has no one floor to know before: a table with no reset markers,
    or one read under a count cut, whose floor is each row's state's (:meth:`CountCut.reset_epoch`), judged in each
    statement as before.

    :param table: the declaration
    :ptype table: VersionedTable
    :param read_as: the table as the read names it (``schema.table`` or bare): its reset markers are in its schema
    :ptype read_as: str
    :return: the statement, or None
    :rtype: str | None
    """
    if table.resets is None or table.counts is not None:
        return None
    return (
        f"SELECT reset_mark.epoch AS floor FROM {_reset_markers_relation(table.resets, read_as)} AS reset_mark "
        f"WHERE reset_mark.table_name = $1 AND reset_mark.scope = chr({_TABLE_RESET_SCOPE_CODE}) "
        f"AND reset_mark.prefix = '' ORDER BY reset_mark.epoch DESC LIMIT 1"
    )


def reset_cut(table: VersionedTable, row: str, read_as: str, *, floor: KnownFloor | None = None) -> str | None:
    """the condition a version of ``table`` read as ``row`` passes when no reset marker of the table is newer than it:
    its epoch at or above the newest reset marker's (a marker hides only what is older than itself, as a run marker
    does, so rows a transaction appends after its reset, stamped newer, stay). None for a table read with no reset cut
    (:attr:`VersionedTable.resets`), or read past a known floor of no reset.

    The newest marker is ONE keyed read of the run-marker table, its key's leading ``(table_name, scope, prefix)`` all
    bound, the newest epoch first (``ORDER BY epoch DESC LIMIT 1``, a backward seek of the primary key that stops at
    its first entry), uncorrelated, so read once a statement (PostgreSQL's and YugabyteDB's InitPlan), never a row at a
    time and never a scan. WHY a scalar and not a join as :func:`_marker_join`: the marker is the table's, not a row's
    prefix's, so one value cuts every row; a table never reset reads no row and cuts nothing (:data:`_NO_RESET`).
    A paged read knows it before its first statement (``floor``, :func:`reset_floor_read`) and names it as a number:
    the planner then sees the rows it keeps (:class:`KnownFloor`'s why).

    :param table: the declaration
    :ptype table: VersionedTable
    :param row: the alias the version is read by
    :ptype row: str
    :param read_as: the table as the read names it (``schema.table`` or bare): its reset markers are in its schema
    :ptype read_as: str
    :param floor: the floor the read already knows; read in the statement when None
    :ptype floor: KnownFloor | None
    :return: the condition, or None
    :rtype: str | None
    """
    resets = table.resets
    if resets is None:
        return None
    if floor is not None and table.counts is None:
        if floor.epoch is None:
            return None
        return f"{row}.{quote_identifier(table.epoch)} >= {int(floor.epoch)}"
    literal = "'" + table.name.replace("'", "''") + "'"

    def newest_of(counted: str) -> str:
        return _newest_reset(resets, read_as, literal, counted)

    if table.counts is None:
        newest = newest_of("")
    else:
        # under a count cut a reset counts for a row's state only once that state committed at the reset's write, as
        # a run marker does (CountCut.reset_epoch): a dead write's reset hides no state it did not commit
        scope = f"CAST({row}.{quote_identifier(table.counts.column)} AS text)"
        newest = table.counts.reset_epoch(scope, "reset_mark", lambda counted: newest_of(f" AND {counted}"))
    return f"{row}.{quote_identifier(table.epoch)} >= coalesce({newest}, {_NO_RESET})"


def _live(table: VersionedTable, row: str, read_as: str) -> str:
    """the condition a kept newest version passes: not a gone marker and no newer run marker joined. The table's reset
    floor (:func:`reset_cut`) is judged inside, before each key's newest version is chosen (:func:`newest_relation`,
    :func:`newest_lateral`): a version it hides never reaches here, and judged once a statement the marker is read once.
    """
    del read_as  # the reset floor's: judged inside the chosen relation
    conditions = [f"NOT {row}.{quote_identifier(table.gone)}"]
    if table.markers is not None:
        conditions.append("gone_run.table_name IS NULL")
    return " AND ".join(conditions)


def _kept(table: VersionedTable, read_as: str, chosen: str, *, flagged: bool) -> str:
    """each key's chosen version (``chosen``, a relation answering one row a key) judged live: the live ones alone, or,
    ``flagged``, every one with :data:`NEWEST_LIVE` saying which, still one row a key (:func:`_marker_newest`)."""
    flag = quote_identifier(NEWEST_LIVE)
    if flagged and table.markers is not None:
        newest, joins, clear = _marker_newest(table, "n", read_as)
        gone = f"NOT n.{quote_identifier(table.gone)}"
        kept = f"WITH {newest} SELECT n.*, ({gone} AND {clear}) AS {flag} FROM {chosen} {joins}"
    elif flagged:
        kept = f"SELECT n.*, ({_live(table, 'n', read_as)}) AS {flag} FROM {chosen}"
    else:
        joined = "" if table.markers is None else " " + _marker_join(table, "n", read_as)
        kept = f"SELECT n.* FROM {chosen}{joined} WHERE {_live(table, 'n', read_as)}"
    return kept


def newest_relation(
    table: VersionedTable,
    read_as: str,
    *,
    within: Sequence[str] = (),
    alias: str = "t",
    limit: str | None = None,
    counted: bool = False,
    running: bool = False,
    flagged: bool = False,
    order: Sequence[str] | None = None,
    floor: KnownFloor | None = None,
) -> str:
    """the ``SELECT`` answering each key's newest live version of a versioned table, read in its place:
    ``DISTINCT ON (key...) ... ORDER BY key..., epoch DESC`` over the rows ``within`` names, then the gone flag and the
    run markers (a ``LEFT JOIN``) judged on the one row each key keeps.

    The read's conditions on the key's columns alone go ``within`` (:func:`_key_only`): they hold of every version of a
    key, so they narrow what is read. Its other conditions are judged on the newest version, after (a status an older
    version held never makes a key read). A plain condition on a ``DISTINCT ON`` column the read puts outside the
    relation, the planner pushes inside itself (PostgreSQL's and YugabyteDB's qual pushdown); a join's keys and a
    ``LIMIT`` it never pushes, so a keyed batch and a fill page name theirs ``within``.

    WHY this and not a probe beside each row read (the former ``newest_guard``, measured 2026-11-25 at 2M rows): the
    probe read every version and sought each one's newer version, and on YugabyteDB a batch's probe planned as a scan
    of the whole table (5,000 keys: 2,005,020 rows read at 1 version a key); a fill page here reads each version once
    (20,000 keys at 5 versions: 101,880 rows, 105 requests, against the probe's 504,272 and 514).

    :param table: the declaration
    :ptype table: VersionedTable
    :param read_as: the table as the read names it (``schema.table`` or bare)
    :ptype read_as: str
    :param within: conditions on the key's columns, written on ``alias`` (or unqualified), binding the read's own
        placeholders: they may name the same ``$n`` as the statement around them
    :ptype within: Sequence[str]
    :param alias: the alias the table is read by inside, the one ``within`` names
    :ptype alias: str
    :param limit: the most keys read (a fill page's ``LIMIT``, SQL text: a number or a placeholder); every key when None
    :ptype limit: str | None
    :param counted: also answer :data:`NEWEST_VERSIONS`, the versions read of each key
    :ptype counted: bool
    :param running: also answer :data:`NEWEST_READ`, the versions read up to and including each key's newest, in the
        read's order: a fill page's count, which reads no row past its ``LIMIT`` (:data:`NEWEST_READ`'s why)
    :ptype running: bool
    :param flagged: answer every key read, its :data:`NEWEST_LIVE` saying whether it is kept, never dropping one (a
        fill page steps past every key it read)
    :ptype flagged: bool
    :param order: the order a ``limit`` cuts the keys by: a read paging the table in its own order (a keyset page,
        its cursor ``within``), every key column and any :attr:`VersionedTable.fixed` ones; the key's when None. WHY:
        the ``LIMIT`` keeps the first keys in the ``DISTINCT ON`` order, and a page stepping its cursor in another
        order skipped every key past the page's last one in its own order but not in the key's (a copy's whole read of
        a state ordered by its index then the key held 1,550 of 2,400 rows, 2026-11-26). The fixed columns hold alike
        of every version of a key, so naming them in ``DISTINCT ON`` keeps one row a key all the same
    :ptype order: Sequence[str] | None
    :param floor: the reset floor the read knows already (a paged read's, :func:`reset_floor_read`), named as a
        number; read in the statement when None
    :ptype floor: KnownFloor | None
    :return: the ``SELECT``, its columns the table's (and those asked)
    :rtype: str
    :raises ValueError: when ``order`` names a column past the key and the fixed ones, or not every key column, or
        both counts are asked
    """
    if counted and running:
        raise ValueError(f"a newest read of {table.name!r} answers one count, a key's versions or the running one")
    if order is not None:
        unknown = set(order) - {*table.key, *table.fixed}
        if unknown or not set(table.key) <= set(order) or len(set(order)) != len(order):
            raise ValueError(
                f"a newest read of {table.name!r} orders by its key {table.key} and fixed columns {table.fixed} "
                f"alone, each once, not {tuple(order)}"
            )
    key = ", ".join(f"{alias}.{quote_identifier(column)}" for column in table.key)
    distinct = key if order is None else ", ".join(f"{alias}.{quote_identifier(column)}" for column in order)
    epoch = f"{alias}.{quote_identifier(table.epoch)}"
    versions = (
        f", count(*) OVER (PARTITION BY {key} ORDER BY {epoch} DESC ROWS BETWEEN UNBOUNDED PRECEDING AND UNBOUNDED "
        f"FOLLOWING) AS {quote_identifier(NEWEST_VERSIONS)}"
        if counted
        else ""
    )
    if running:
        # each row's place in the read's own order, its frame ending at the row (ROWS: no peer read past it), known
        # once that row is read, so the page's LIMIT stops the read at its last key's newest version (NEWEST_READ's
        # why). WHY spelled so: the default frame (RANGE) and a running count(*) each read one row past the page on
        # YugabyteDB 2026.1 (1,001 rows for a LIMIT of 1,000 keys, and the storage request that row cost)
        versions = (
            f", row_number() OVER (ORDER BY {distinct}, {epoch} DESC ROWS BETWEEN UNBOUNDED PRECEDING AND CURRENT ROW) "
            f"AS {quote_identifier(NEWEST_READ)}"
        )
    # the reset floor judged inside as well as after: a version older than the table's newest reset marker is hidden
    # whatever its key's newer ones, so leaving it out of DISTINCT ON changes no answer (a key whose newest version is
    # older reads as hidden either way; one with a newer version keeps that one). WHY: judged only after, every version
    # from before a reset was read and sorted to be dropped, so a rebuild of a reset table read the whole hidden table
    # page by page (replay of 2026-11-03, run 2026-11-27: latest_results_candidates_by_id, pages of 4.5 s on YugabyteDB)
    cut_at = reset_cut(table, alias, read_as, floor=floor)
    inside = [*within, cut_at] if cut_at is not None else list(within)
    if table.counts is not None:
        # judged before each key's newest is chosen: a version that does not count never stands for its key, so the key
        # reads the newest version that does (CountCut)
        inside.append(table.counts.of_row(alias))
    where = f" WHERE {' AND '.join(inside)}" if inside else ""
    cut = f" LIMIT {limit}" if limit is not None else ""
    chosen = (
        f"(SELECT DISTINCT ON ({distinct}) {alias}.*{versions} FROM {quoted_table(read_as)} AS {alias}{where} "
        f"ORDER BY {distinct}, {epoch} DESC{cut}) AS n"
    )
    return _kept(table, read_as, chosen, flagged=flagged)


def newest_lateral(
    table: VersionedTable,
    read_as: str,
    *,
    keys: str,
    joined: Sequence[tuple[str, str]],
    within: Sequence[str] = (),
    alias: str = "t",
) -> str:
    """the ``SELECT`` answering the newest live version of each key a batch names, on PostgreSQL: the batch's keys
    (``keys``, a relation such as ``(SELECT unnest($1::text[]) AS k0, unnest($2::bigint[]) AS k1) AS k``), each joined ``LATERAL`` to its own
    newest version, ``ORDER BY epoch DESC LIMIT 1`` (a backward seek of the key that stops at its first entry); a
    batch of a prefix of the key takes each of its keys' newest by ``DISTINCT ON`` the rest of the key. The gone flag
    and the run markers are judged on the one row kept, as :func:`newest_relation` judges them.

    WHY on PostgreSQL alone (measured 2026-11-25, 5,000 keys, 2M rows): PostgreSQL seeks each key once whatever its
    versions (5,000 rows read at 1, 5 and 50 versions, 98-129 ms), where a batched ``DISTINCT ON`` read and sorted
    every version (250,000 rows at 50, 647-929 ms). On YugabyteDB each seek is a storage request (5,005 requests,
    0.9-9.6 s), so it reads the batch by :func:`newest_relation` instead (6 to 246 requests).

    :param table: the declaration
    :ptype table: VersionedTable
    :param read_as: the table as the read names it
    :ptype read_as: str
    :param keys: the batch's keys as a relation, TRUSTED SQL binding the read's placeholders
    :ptype keys: str
    :param joined: each key column the batch names and the batch relation's column holding it (``("state",
        "k.k0")``), a leading part of the key, in order
    :ptype joined: Sequence[tuple[str, str]]
    :param within: further conditions on the key's columns, written on ``alias``
    :ptype within: Sequence[str]
    :param alias: the alias the table is read by inside the lateral read
    :ptype alias: str
    :return: the ``SELECT``, its columns the table's
    :rtype: str
    :raises ValueError: when ``joined`` names no leading part of the key
    """
    named = tuple(column for column, _ in joined)
    if not named or table.key[: len(named)] != named:
        raise ValueError(f"a batch of {table.name!r} names a leading part of its key {table.key}, not {named}")
    conditions = [f"{alias}.{quote_identifier(column)} = {source}" for column, source in joined]
    # the reset floor inside the seek too, as newest_relation judges it (the same answer, no hidden version read)
    floor = reset_cut(table, alias, read_as)
    counted = [table.counts.of_row(alias)] if table.counts is not None else []
    where = " AND ".join([*conditions, *within, *([floor] if floor is not None else []), *counted])
    epoch = f"{alias}.{quote_identifier(table.epoch)}"
    rest = ", ".join(f"{alias}.{quote_identifier(column)}" for column in table.key[len(named) :])
    head = f"SELECT DISTINCT ON ({rest}) {alias}.*" if rest else f"SELECT {alias}.*"
    order = f"{rest}, {epoch} DESC" if rest else f"{epoch} DESC LIMIT 1"
    chosen = (
        f"{keys} CROSS JOIN LATERAL ({head} FROM {quoted_table(read_as)} AS {alias} WHERE {where} ORDER BY {order}) "
        "AS n"
    )
    return _kept(table, read_as, chosen, flagged=False)


@dataclass(frozen=True, slots=True)
class StampedTable:
    """a stamped L3 table (``ROW_STAMPED``: one row a key, updated in place) as a read of it sees it: only its live
    rows, never one its delete marked gone, and only its declared columns.

    A delete of a stamped row updates it in place, its ``gone`` flag set and its epoch risen, so a restore of a lost
    change log reads it back by its ``(bucket, epoch)`` index (append-only L3, decision 2: "deletes become markers
    everywhere, because a real delete leaves nothing for a restore to find"). Every shared keyed read then skips it
    (:func:`live_guard`), and a read of every column names the declared ones (:func:`default_projection`), never the
    L3 table's own restore bucket or the flag.

    The stamped twin of the versioned declaration (:class:`VersionedTable`, read through :func:`newest_relation`): a
    table registers one or the other, never both, and a shared read asks both in one place
    (``threetears.core.keyed.live_read``): a versioned table's newest relation in its place, a stamped one's live guard
    beside its filters.

    :ivar name: the table's name as declared
    :ivar gone: the column its delete sets (``gone``)
    :ivar columns: its declared columns but the flag, in order: what a read of every column reads
    """

    name: str
    gone: str
    columns: tuple[str, ...]


#: every ``(relation, stamped table)`` a declaration registered, once each, a tuple replaced whole (as the keys are)
_STAMPED: tuple[tuple[Relation, StampedTable], ...] = ()


def register_stamped_table(declared: StampedTable) -> None:
    """record that the L3 table ``declared.name`` names is a stamped one (:class:`StampedTable`), replacing any earlier
    registration of that same relation (a schema built again names the same columns).

    :param declared: the table
    :ptype declared: StampedTable
    :return: nothing
    :rtype: None
    :raises ValueError: when its name is no relation's name, or a column is no plain column name
    """
    relation = _relation(declared.name)
    if relation is None:
        raise ValueError(f"{declared.name!r} names no table (schema.table, or a bare table): it cannot be registered")
    for column in (declared.gone, *declared.columns):
        if _COLUMN.fullmatch(column) is None:
            raise ValueError(f"{declared.name}: {column!r} is not a plain column name")
    global _STAMPED
    _STAMPED = (*((named, held) for named, held in _STAMPED if named != relation), (relation, declared))
    _bump_generation()


def _stamped(table: Any) -> StampedTable | None:
    """the stamped declaration of the relation ``table`` names, wherever it is read; None for any other.

    :param table: the relation a read names
    :ptype table: Any
    :return: the declaration, or None
    :rtype: StampedTable | None
    """
    relation = _relation(table) if isinstance(table, str) else None
    if relation is None:
        return None
    return next((declared for named, declared in _STAMPED if named == relation), None)


def stamped_table(table: Any, *, l3: bool) -> StampedTable | None:
    """the stamped declaration of the L3 table a read names: None for a read that does not go to L3 (a local copy
    holds only live rows: it is filled from reads that skip the gone ones), a derived relation, or a table no stamped
    declaration names.

    :param table: the relation read
    :ptype table: Any
    :param l3: whether the read goes to L3
    :ptype l3: bool
    :return: the declaration, or None
    :rtype: StampedTable | None
    """
    return _stamped(table) if l3 else None


@dataclass(frozen=True)
class Declarations:
    """every registration the process's table declarations made here, as one value: what
    :func:`restore_declarations` puts back.

    A test harness holds a test module's own declarations to that module's tests (``threetears.core.testing.declaration_isolation``):
    the registrations are per process, so a table one test module declares at import (``TableSchema(name="results",
    ...)``) is judged in every other module the same process collects, where a table of the same name is another
    one (CI's integration step, one process over whole packages, 2026-11-30).

    :ivar keys: the tables' keys (:func:`register_table_keys`)
    :ivar stated: the texts their partial indexes state (:func:`register_partial_predicates`)
    :ivar indexes: their B-tree indexes (:func:`register_table_indexes`)
    :ivar versioned: the versioned tables (:func:`register_versioned_table`)
    :ivar stamped: the stamped tables (:func:`register_stamped_table`)
    :ivar settings: the tables' declared settings (:func:`register_table_setting`)
    """

    keys: tuple[tuple[Relation, TableKey], ...]
    stated: tuple[tuple[Relation, str, str], ...]
    indexes: tuple[tuple[Relation, DeclaredIndex], ...]
    versioned: tuple[tuple[Relation, VersionedTable], ...]
    stamped: tuple[tuple[Relation, StampedTable], ...]
    settings: tuple[tuple[Relation, str, object], ...] = ()


def declarations() -> Declarations:
    """every registration made so far, as one value.

    :return: the registrations
    :rtype: Declarations
    """
    return Declarations(_KEYS, _STATED, _INDEXES, _VERSIONED, _STAMPED, _SETTINGS)


def restore_declarations(saved: Declarations) -> None:
    """put back the registrations :func:`declarations` returned, dropping every one made since, and raise
    :func:`registered_generation`, so no answer computed from the dropped ones is held.

    :param saved: the registrations to put back
    :ptype saved: Declarations
    :return: nothing
    :rtype: None
    """
    global _KEYS, _STATED, _INDEXES, _VERSIONED, _STAMPED, _SETTINGS
    with _SETTINGS_LOCK:
        _KEYS, _STATED, _INDEXES, _VERSIONED, _STAMPED, _SETTINGS = (
            saved.keys,
            saved.stated,
            saved.indexes,
            saved.versioned,
            saved.stamped,
            saved.settings,
        )
    _bump_generation()


def live_guard(declared: StampedTable, row: str | None = "t") -> str:
    """the condition a read of a stamped table adds so it answers only live rows: ``NOT <row>."gone"``.

    :param declared: the table
    :ptype declared: StampedTable
    :param row: how the statement names the row read (its alias, or the quoted relation); None for a read naming its
        columns unqualified (one relation, no alias)
    :ptype row: str | None
    :return: the condition
    :rtype: str
    """
    column = f'"{declared.gone}"'
    return f"NOT {column}" if row is None else f"NOT {row}.{column}"


def live_relation(declared: StampedTable, table: str) -> str:
    """a stamped table's live rows as a relation of their own: its declared columns (never its gone flag nor its L3
    restore bucket) of the rows no delete marked gone. What a generic step reads a stamped L3 table through
    (``threetears.core.keyed.newest_read``), as it reads a versioned one through :func:`newest_relation`: a step's
    relations are written before it knows where it runs, and a local copy holds no gone flag to guard by.

    :param declared: the table's declaration
    :ptype declared: StampedTable
    :param table: the table as the read names it, a TRUSTED identifier (``schema.table`` or bare)
    :ptype table: str
    :return: the relation's ``SELECT``
    :rtype: str
    """
    columns = ", ".join(f'"{column}"' for column in declared.columns)
    # quoted as every keyed read quotes the table it is handed (filters.relation, newest_relation's read_as)
    return f'SELECT {columns} FROM {quoted_table(table)} WHERE NOT "{declared.gone}"'


def declared_columns(table: Any) -> tuple[str, ...] | None:
    """the columns a read of every column of ``table`` names: a stamped table's declared ones but its gone flag
    (:class:`StampedTable`), never the L3 table's restore bucket; None for any other relation, read as ``t.*``.

    :param table: the relation read
    :ptype table: Any
    :return: the columns, or None
    :rtype: tuple[str, ...] | None
    """
    declared = _stamped(table)
    return None if declared is None else declared.columns


def default_projection(table: Any, alias: str = "t") -> str:
    """what a read of every column of ``table`` selects: ``<alias>.*``, or a stamped table's declared columns one by
    one, so neither the L3 table's restore bucket (``epoch_bucket``, a stored generated column no cache, entity or
    write names) nor its gone flag is ever answered. The same wherever the relation is read: a local copy holds the
    declared columns too.

    :param table: the relation read
    :ptype table: Any
    :param alias: the alias the statement reads it by
    :ptype alias: str
    :return: the select list
    :rtype: str
    """
    columns = declared_columns(table)
    if columns is None:
        return f"{alias}.*"
    return ", ".join(f'{alias}."{column}"' for column in columns)


#: the column a key-ordered newest page answers beside each key it read: whether the page keeps it (its newest
#: version live, and every one of the read's conditions past the key holding of it), so the page steps past every
#: key it read, kept or not (:func:`newest_page_statement`)
NEWEST_KEPT: Final = "_newest_kept"


def key_pins_within(table: VersionedTable, by: Mapping[str, Any]) -> tuple[list[str], list[Any]]:
    """the pins of ``by`` on the key's columns alone, written on ``t`` from ``$1`` (:func:`_key_only`), and their
    values: what a newest read names inside its relation's ``DISTINCT ON`` itself (``within``), never left to the
    planner to push there, so the relation reads only the pinned scope's versions whatever the statement around it.

    :param table: the declaration
    :ptype table: VersionedTable
    :param by: the read's pins, as :func:`~threetears.interfaces.keyed.filters.by_conditions` takes them
    :ptype by: Mapping[str, Any]
    :return: the conditions, and their values in placeholder order
    :rtype: tuple[list[str], list[Any]]
    """
    inside: list[str] = []
    values: list[Any] = []
    for column, value in by.items():
        conditions, params = by_conditions({column: value}, first=len(values) + 1, alias="t")
        if all(table.judged_within(condition, alias="t") for condition in conditions):
            inside += conditions
            values += params
    return inside, values


def newest_page_statement(
    table: VersionedTable,
    read_as: str,
    *,
    columns: Sequence[str | Selected] | None,
    by: Mapping[str, Any],
    order: Sequence[Sort],
    keys: int,
    past: Sequence[Any] | None,
    by_row: bool,
    visible: Sequence[Fragment] = (),
    where: Sequence[Fragment] = (),
) -> tuple[str, list[Any]] | None:
    """the statement of a listing's page of a versioned table read in its key's order: ``DISTINCT ON (key...) ...
    ORDER BY key..., epoch DESC LIMIT <keys>`` over the page's key range (the pins and filters on the key alone and
    the cursor inside), so it reads only its range's versions, each once, and stops at its ``keys``-th key, as a fill
    page does (``threetears.core.keyset``). Every key read is answered, :data:`NEWEST_KEPT` saying whether the page
    keeps it (its newest version live, the conditions past the key holding of it) and :data:`NEWEST_VERSIONS` how many
    versions of it were read, so the reader steps past the last key read, kept or not, and sizes its next statement
    (:func:`next_newest_keys`). None for a page in any other order (a listing by a column past the key), which no
    ``LIMIT`` inside the relation can bound: it reads its keys' newest versions first.

    WHY (2026-11-25): written as a plain page over the newest relation, its ``LIMIT`` and cursor stood outside the
    ``DISTINCT ON``, and only the planner's push of the plain conditions bounded it: a page of a big scope could read
    and sort the scope's every version, a page at a time.

    :param table: the declaration
    :ptype table: VersionedTable
    :param read_as: the table as the read names it
    :ptype read_as: str
    :param columns: the columns read (each sort column among them); every column (``t.*``) when None
    :ptype columns: Sequence[str | Selected] | None
    :param by: the bound prefix
    :ptype by: Mapping[str, Any]
    :param order: the sort: past the columns ``by`` pins, the key's other columns in its order, ascending
    :ptype order: Sequence[Sort]
    :param keys: the keys the statement reads
    :ptype keys: int
    :param past: the place the statement starts after, the whole sort's values (``cursor_values``, ``next_past``);
        the first statement when None
    :ptype past: Sequence[Any] | None
    :param by_row: step past ``past`` by the row comparison (PostgreSQL; never YugabyteDB)
    :ptype by_row: bool
    :param visible: visibility clauses, judged on each key's newest version
    :ptype visible: Sequence[Fragment]
    :param where: filters beside the prefix: inside where they name the key alone, else judged on the newest
    :ptype where: Sequence[Fragment]
    :return: the statement and its parameters; None for a page in another order
    :rtype: tuple[str, list[Any]] | None
    """
    pinned = {column for column, value in by.items() if isinstance(column, str) and not isinstance(value, AnyOf)}
    places = [place for place, sort in enumerate(order) if sort.expression is not None or sort.column not in pinned]
    walked = [order[place] for place in places]
    rest = [column for column in table.key if column not in pinned]
    if not rest or [sort.column for sort in walked] != rest:
        return None
    if any(sort.expression is not None or sort.descending or sort.nullable for sort in walked):
        return None
    conditions, params = by_conditions(by, alias="t")
    for fragment in where:
        conditions.append(narrowing(fragment, len(params)))
        params += list(fragment.params)
    inside = [condition for condition in conditions if table.judged_within(condition, alias="t")]
    outside = [condition for condition in conditions if condition not in inside]
    if past is not None:
        condition, values = past_condition(walked, [past[place] for place in places], len(params) + 1, by_row=by_row)
        inside.append(condition)
        params += values
    for fragment in visible:
        outside.append(narrowing(fragment, len(params)))
        params += list(fragment.params)
    relation = newest_relation(table, read_as, within=inside, limit=str(keys), counted=True, flagged=True)
    selected = "t.*" if columns is None else ", ".join(selected_column(column) for column in columns)
    kept = " AND ".join([f"t.{quote_identifier(NEWEST_LIVE)}", *outside])
    ordered = ", ".join(f"t.{quote_identifier(column)}" for column in rest)
    return (
        f"SELECT {selected}, ({kept}) AS {quote_identifier(NEWEST_KEPT)}, t.{quote_identifier(NEWEST_VERSIONS)} "
        f"FROM ({relation}) AS t ORDER BY {ordered}",
        params,
    )
