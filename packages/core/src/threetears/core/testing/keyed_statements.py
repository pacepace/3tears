"""read back the statement a keyed helper sent, so an in-memory store can answer it as the database would.

A unit test that stands an in-memory store in for a pool (``fetch`` / ``execute``) used to match the hand-written
SQL of the code under test. Once that code calls the :mod:`threetears.core.keyed` helpers, the store answers the
statements the helpers render instead: :func:`decode` reads one back into its table, the columns it pins, the values
it sets and its order, and the :class:`KeyedStatement` it returns answers over plain row dicts the way PostgreSQL
would (:meth:`KeyedStatement.select`, :meth:`KeyedStatement.count`, :meth:`KeyedStatement.update`,
:meth:`KeyedStatement.delete`).

It reads only what the helpers write. A statement or condition it cannot read raises :class:`ValueError`, so a store
built on it fails loudly rather than matching rows it should not.

.. code-block:: python

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        statement = decode(sql, args)
        if statement.kind == "update":
            return statement.update(self.rows)
        return statement.select(self.rows)

A ranked read (:func:`~threetears.core.keyed.read_nearest`'s, by a vector's distance or a text query's rank) is
read back by :func:`decode_nearest`, and its :class:`NearestStatement` answers the rows a test ranks for it as the
database answers the statement: its limits, and the repeat guard of its one-statement joined form.

.. code-block:: python

    async def fetch(self, sql: str, *args: Any) -> list[dict[str, Any]]:
        return decode_nearest(sql, args).answer(self.ranked_rows)

A route test that stubs one row per read on a mock pool answers the helpers' reads by key with :func:`keyed_fetch`
instead: each read by key of a table it names gets the next queued row, every other statement the test's own double.
"""

from __future__ import annotations

import functools
import re
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Literal
from unittest.mock import AsyncMock

__all__ = [
    "KeyedStatement",
    "NearestStatement",
    "as_lists",
    "bound_values",
    "decode",
    "decode_nearest",
    "keyed_fetch",
]

_IDENT: Final = r'(?:\w+\.)?"?(\w+)"?'
_PLACE: Final = r"\$(\d+)(?:::[\w\[\]]+)*"
_LITERAL: Final = r"'((?:[^']|'')*)'"
_STATEMENT: Final = re.compile(
    r"^\s*(?:"
    r"(?P<select>SELECT\s+(?P<columns>.+?)\s+FROM\s+"
    + _IDENT.replace("(\\w+)", "(?P<stable>\\w+)")
    + r"(?:\s+AS\s+\w+)?)"
    r"|(?P<update>UPDATE\s+" + _IDENT.replace("(\\w+)", "(?P<utable>\\w+)") + r"(?:\s+AS\s+\w+)?\s+SET\s+(?P<sets>.+?))"
    r"|(?P<delete>DELETE\s+FROM\s+" + _IDENT.replace("(\\w+)", "(?P<dtable>\\w+)") + r"(?:\s+AS\s+\w+)?)"
    r")"
    r"(?:\s+WHERE\s+(?P<where>.+?))?"
    r"(?:\s+GROUP\s+BY\s+(?P<group>.+?))?"
    r"(?:\s+ORDER\s+BY\s+(?P<order>.+?))?"
    r"(?:\s+LIMIT\s+(?P<limit>\$?\d+))?"
    r"(?:\s+RETURNING\s+(?P<returning>.+?))?"
    r"\s*$",
    re.IGNORECASE | re.DOTALL,
)
_COUNTED: Final = re.compile(
    r'^\s*\d+\s+AS\s+relation\s*,\s*"?(\w+)"?\s+AS\s+counted\s*,\s*count\(\*\)\s+AS\s+held\s*$', re.I
)
#: a count that seeks each value apart (PostgreSQL L3: ``counts_by``'s ``unnest`` and ``LATERAL`` count of one relation)
_SEEKING: Final = re.compile(
    r"^\s*SELECT\s+0\s+AS\s+relation\s*,\s*counted_keys\.counted_key\s+AS\s+counted\s*,\s*c\.held\s+FROM\s+unnest\("
    + _PLACE
    + r"\)\s+AS\s+counted_keys\(counted_key\)\s+CROSS\s+JOIN\s+LATERAL\s+\(SELECT\s+count\(\*\)\s+AS\s+held\s+FROM\s+"
    + _IDENT.replace("(\\w+)", "(?P<table>\\w+)")
    + r"\s+AS\s+r\s+WHERE\s+(?P<where>.+)\s+AND\s+r\.\"?(?P<group>\w+)\"?\s*=\s*counted_keys\.counted_key\)\s+AS\s+c"
    r"\s+WHERE\s+c\.held\s*>\s*0\s*$",
    re.IGNORECASE | re.DOTALL,
)
_ORDER_ITEM: Final = re.compile(_IDENT + r"(?:\s+(ASC|DESC))?(?:\s+NULLS\s+(FIRST|LAST))?$", re.IGNORECASE)
_TUPLE_IN: Final = re.compile(r"^\(([^)]*)\)\s+IN\s+\(SELECT\s+(.+)\)$", re.IGNORECASE)
_UNNEST: Final = re.compile(r"unnest\(" + _PLACE + r"\)", re.IGNORECASE)
_OPERATORS: Final = ("<=", ">=", "!=", "<>", "=", "<", ">")
#: a ranked read's bound limits: the first its ranked read's, the last the rows the statement answers
_NEAREST_LIMIT: Final = re.compile(r"\bLIMIT\s+\$(\d+)\b", re.IGNORECASE)
#: what a ranked read orders by: a vector distance (pgvector's operator) or a text query's rank
_NEAREST_RANK: Final = re.compile(r"<=>|\bts_rank(?:_cd)?\(", re.IGNORECASE)
#: the one-statement joined ranked read's repeat guard: one row a key, the ranked rows counted before it drops any
_NEAREST_DISTINCT: Final = re.compile(
    r"\bSELECT\s+DISTINCT\s+ON\s+\((?P<on>[^)]*)\)\s+d\.\*\s*,\s*count\(\*\)\s+OVER\s+\(\)\s+AS\s+"
    r'"?(?P<counted>\w+)"?\s+FROM\s+\(',
    re.IGNORECASE,
)


@dataclass(frozen=True)
class _Condition:
    """one condition of a ``WHERE``: ``test(row)`` is whether the row passes it."""

    text: str
    test: Callable[[dict[str, Any]], bool]
    #: the column pinned to one value by ``=``, and that value; None for any other condition
    pinned: tuple[str, Any] | None = None


@dataclass(frozen=True)
class KeyedStatement:
    """one statement a keyed helper rendered, read back.

    :ivar kind: ``select``, ``count`` (a :func:`~threetears.core.keyed.counts_by` group count), ``update`` or
        ``delete``
    :ivar table: the table it names
    :ivar columns: the columns a select reads
    :ivar values: column -> the value an update sets (the bound value, or the SQL text of a fragment like ``now()``)
    :ivar pinned: column -> the value an ``=`` condition binds it to
    :ivar order: (column, descending, nulls first) for each ORDER BY item
    :ivar limit: the LIMIT, or None
    :ivar returning: the columns an update or delete returns
    :ivar group: the column a count groups by
    """

    kind: Literal["select", "count", "update", "delete"]
    table: str
    columns: tuple[str, ...] = ()
    values: dict[str, Any] = field(default_factory=dict)
    pinned: dict[str, Any] = field(default_factory=dict)
    order: tuple[tuple[str, bool, bool], ...] = ()
    limit: int | None = None
    returning: tuple[str, ...] = ()
    group: str | None = None
    conditions: tuple[_Condition, ...] = ()

    def matches(self, row: dict[str, Any]) -> bool:
        """whether ``row`` passes every condition of the ``WHERE``.

        :param row: one row
        :ptype row: dict[str, Any]
        :return: True when it does
        :rtype: bool
        """
        return all(condition.test(row) for condition in self.conditions)

    def select(self, rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """the rows a select answers over ``rows``: matched, ordered, limited, cut to its columns (copies).

        :param rows: the table's rows
        :ptype rows: Iterable[dict[str, Any]]
        :return: what the database would answer
        :rtype: list[dict[str, Any]]
        """
        found = [row for row in rows if self.matches(row)]
        for column, descending, nulls_first in reversed(self.order):
            present = sorted((row for row in found if row.get(column) is not None), key=lambda r: r[column])
            if descending:
                present.reverse()
            absent = [row for row in found if row.get(column) is None]
            found = absent + present if nulls_first else present + absent
        if self.limit is not None:
            found = found[: self.limit]
        return [{column: row.get(column) for column in self.columns} if self.columns else dict(row) for row in found]

    def count(self, rows: Iterable[dict[str, Any]]) -> list[dict[str, Any]]:
        """the rows a :func:`~threetears.core.keyed.counts_by` group count answers over ``rows``.

        :param rows: the table's rows
        :ptype rows: Iterable[dict[str, Any]]
        :return: one ``{"relation", "counted", "held"}`` row per value held
        :rtype: list[dict[str, Any]]
        """
        assert self.group is not None, "not a group count"
        held: dict[Any, int] = {}
        for row in rows:
            if self.matches(row):
                held[row.get(self.group)] = held.get(row.get(self.group), 0) + 1
        return [{"relation": 0, "counted": value, "held": n} for value, n in held.items()]

    def update(self, rows: Iterable[dict[str, Any]], *, now: Any = None) -> list[dict[str, Any]]:
        """apply an update to the matching rows in place; the rows it changed (copies, cut to ``returning``).

        :param rows: the table's rows (changed in place)
        :ptype rows: Iterable[dict[str, Any]]
        :param now: what a ``now()`` SET value writes; the text ``now()`` is refused when None (a ``NULL`` SET value
            writes None)
        :ptype now: Any
        :return: the updated rows; its length is the statement's row count
        :rtype: list[dict[str, Any]]
        """
        changed: list[dict[str, Any]] = []
        for row in rows:
            if not self.matches(row):
                continue
            for column, value in self.values.items():
                if isinstance(value, _Sql) and value.text.lower() == "null":
                    # a None assignment is written as the literal (it binds nothing)
                    value = None
                elif isinstance(value, _Sql):
                    if value.text.lower() != "now()" or now is None:
                        raise ValueError(f"a SET value the decoder cannot write: {column} = {value.text}")
                    value = now
                row[column] = value
            changed.append({column: row.get(column) for column in self.returning} if self.returning else dict(row))
        return changed

    def delete(self, rows: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """remove the matching rows from ``rows`` in place; the rows removed.

        :param rows: the table's rows (changed in place)
        :ptype rows: list[dict[str, Any]]
        :return: the removed rows; its length is the statement's row count
        :rtype: list[dict[str, Any]]
        """
        gone = [row for row in rows if self.matches(row)]
        rows[:] = [row for row in rows if not self.matches(row)]
        return gone


@dataclass(frozen=True)
class _Sql:
    """a SET value written as SQL (a fragment), not bound."""

    text: str


@dataclass(frozen=True)
class NearestStatement:
    """one ranked read :func:`~threetears.core.keyed.read_nearest` sent (by a vector's distance or a text query's
    rank), read back: how many ranked rows it asks the store for, how many rows it answers, and, for the one-statement
    joined read, the key it keeps a repeated ranked row once by and the column it counts the ranked rows under.

    :ivar ask: the ranked rows its ranked read asks for (the statement's first ``LIMIT``)
    :ivar kept: the rows it answers at most (its last ``LIMIT``; the same as ``ask`` when it has one)
    :ivar distinct: the columns a ranked row the store answered twice is kept once by (``DISTINCT ON``); none when it
        keeps every ranked row
    :ivar counted: the column each row it answers carries the count of ranked rows under, taken before a repeat is
        dropped; None when it counts none
    """

    ask: int
    kept: int
    distinct: tuple[str, ...] = ()
    counted: str | None = None

    def answer(self, ranked: Iterable[Mapping[str, Any]]) -> list[dict[str, Any]]:
        """the rows the database answers the statement with when its ranked read finds ``ranked``: the first ``ask``,
        each copy of a row after its first dropped (told by ``distinct``), each carrying the count of the ranked rows
        under ``counted``, the first ``kept`` of them (copies).

        The ranking is the caller's: ``ranked`` comes in the order the store ranks the rows (nearest, or best, first),
        each row with every column the statement answers, a joined read's parent columns beside its own (one parent
        a row).

        :param ranked: the rows the ranked read finds, ranked
        :ptype ranked: Iterable[Mapping[str, Any]]
        :return: what the database would answer
        :rtype: list[dict[str, Any]]
        """
        asked = [dict(row) for row in ranked][: self.ask]
        rows = asked
        if self.distinct:
            seen: set[tuple[Any, ...]] = set()
            rows = []
            for row in asked:
                told = tuple(row[column] for column in self.distinct)
                if told not in seen:
                    seen.add(told)
                    rows.append(row)
        if self.counted is not None:
            for row in rows:
                row[self.counted] = len(asked)
        return rows[: self.kept]


def decode_nearest(sql: str, args: Sequence[Any]) -> NearestStatement:
    """read back one ranked read :func:`~threetears.core.keyed.read_nearest` rendered, by a vector's distance or a
    text query's rank, with the values it was bound to; :meth:`NearestStatement.answer` then answers it over the rows
    a test's store ranks.

    :param sql: the statement
    :ptype sql: str
    :param args: its bound values, in placeholder order
    :ptype args: Sequence[Any]
    :return: the statement, read back
    :rtype: NearestStatement
    :raises ValueError: when the statement is no ranked read by a distance or a text rank under a bound ``LIMIT``
    """
    limits = _NEAREST_LIMIT.findall(sql)
    if not limits or _NEAREST_RANK.search(sql) is None:
        raise ValueError(f"not a ranked read the keyed helpers write: {sql}")
    ask, kept = (int(args[int(place) - 1]) for place in (limits[0], limits[-1]))
    repeat = _NEAREST_DISTINCT.search(sql)
    if repeat is None:
        return NearestStatement(ask=ask, kept=kept)
    on = tuple(_column(item) for item in _split(repeat.group("on"), ","))
    return NearestStatement(ask=ask, kept=kept, distinct=on, counted=repeat.group("counted"))


def decode(sql: str, args: Sequence[Any]) -> KeyedStatement:
    """read back one statement a keyed helper rendered, with the values it was bound to.

    :param sql: the statement
    :ptype sql: str
    :param args: its bound values, in placeholder order
    :ptype args: Sequence[Any]
    :return: the statement, read back
    :rtype: KeyedStatement
    :raises ValueError: when the statement, or one of its conditions, is not one the helpers write
    """
    sql, args = _arrays(sql, args)
    seeking = _SEEKING.match(sql)
    if seeking is not None:
        return _seeking_count(seeking, args)
    matched = _STATEMENT.match(sql)
    if matched is None:
        raise ValueError(f"not a statement the keyed helpers write: {sql}")
    parts = matched.groupdict()
    conditions = tuple(_condition(text, args) for text in _conjuncts(parts["where"] or ""))
    pinned = dict(condition.pinned for condition in conditions if condition.pinned is not None)
    returning = tuple(_column(item) for item in _split(parts["returning"] or "", ","))
    common: dict[str, Any] = {"conditions": conditions, "pinned": pinned, "returning": returning}
    if parts["update"]:
        values: dict[str, Any] = {}
        for item in _split(parts["sets"], ","):
            column, _, value = item.partition("=")
            place = re.fullmatch(r"\s*" + _PLACE + r"\s*", value)
            values[_column(column)] = args[int(place.group(1)) - 1] if place else _Sql(value.strip())
        return KeyedStatement(kind="update", table=parts["utable"], values=values, **common)
    if parts["delete"]:
        return KeyedStatement(kind="delete", table=parts["dtable"], **common)
    table = parts["stable"]
    counted = _COUNTED.match(parts["columns"])
    if counted is not None:
        return KeyedStatement(kind="count", table=table, group=counted.group(1), **common)
    if parts["group"]:
        raise ValueError(f"a grouped select the decoder cannot read: {sql}")
    order = tuple(_order(item) for item in _split(parts["order"] or "", ","))
    limit = parts["limit"]
    if limit is not None:
        limit = int(args[int(limit[1:]) - 1]) if limit.startswith("$") else int(limit)
    columns = tuple(_column(item) for item in _split(parts["columns"], ","))
    return KeyedStatement(kind="select", table=table, columns=columns, order=order, limit=limit, **common)


def _seeking_count(seeking: re.Match[str], args: Sequence[Any]) -> KeyedStatement:
    """a count that seeks each value apart, read back as the group count of the same rows: its pins, and its group
    column held to the values it unnests.

    :param seeking: the statement, matched
    :ptype seeking: re.Match[str]
    :param args: its bound values, in placeholder order
    :ptype args: Sequence[Any]
    :return: the count
    :rtype: KeyedStatement
    """
    group = seeking.group("group")
    values = list(args[int(seeking.group(1)) - 1])
    conditions = tuple(_condition(text, args) for text in _conjuncts(seeking.group("where")))
    counted = _Condition(
        f"{group} = counted_keys.counted_key",
        lambda row: any(_same(row.get(group), value) for value in values),
    )
    pinned = dict(condition.pinned for condition in conditions if condition.pinned is not None)
    return KeyedStatement(
        kind="count", table=seeking.group("table"), group=group, pinned=pinned, conditions=(*conditions, counted)
    )


def _conjuncts(text: str) -> list[str]:
    """the conditions ``text`` ANDs, each fragment a helper wrapped in its own parentheses
    (:func:`~threetears.core.keyed._filters.narrowing`) opened into the conditions it ANDs.

    :param text: a ``WHERE`` clause, or a part of one
    :ptype text: str
    :return: its conditions, none parenthesized whole
    :rtype: list[str]
    """
    found: list[str] = []
    for piece in _split(text, " AND "):
        found += _conjuncts(piece[1:-1]) if _wrapped(piece) else [piece]
    return found


def _wrapped(text: str) -> bool:
    """whether ``text`` is one parenthesized expression: its first ``(`` closes at its last character.

    :param text: a condition
    :ptype text: str
    :return: True when it is
    :rtype: bool
    """
    if not (text.startswith("(") and text.endswith(")")):
        return False
    depth, quoted = 0, False
    for index, char in enumerate(text):
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
            if depth == 0:
                return index == len(text) - 1
    return False


def _split(text: str, separator: str) -> list[str]:
    """``text`` split on ``separator`` outside parentheses and quotes."""
    pieces: list[str] = []
    depth, quoted, start, index = 0, False, 0, 0
    upper = text.upper()
    while index < len(text):
        char = text[index]
        if char == "'":
            quoted = not quoted
        elif not quoted and char == "(":
            depth += 1
        elif not quoted and char == ")":
            depth -= 1
        elif not quoted and depth == 0 and upper.startswith(separator, index):
            pieces.append(text[start:index])
            index += len(separator)
            start = index
            continue
        index += 1
    pieces.append(text[start:])
    return [piece.strip() for piece in pieces if piece.strip()]


def _column(text: str) -> str:
    matched = re.fullmatch(r"\s*" + _IDENT + r"\s*", text)
    if matched is None:
        raise ValueError(f"not a column the decoder can read: {text}")
    return matched.group(1)


def _order(text: str) -> tuple[str, bool, bool]:
    matched = _ORDER_ITEM.match(text.strip())
    if matched is None:
        raise ValueError(f"an ORDER BY item the decoder cannot read: {text}")
    descending = (matched.group(2) or "ASC").upper() == "DESC"
    # PostgreSQL's default: NULLS LAST ascending, NULLS FIRST descending
    nulls_first = (matched.group(3) or ("FIRST" if descending else "LAST")).upper() == "FIRST"
    return matched.group(1), descending, nulls_first


def _same(held: Any, bound: Any) -> bool:
    """a row's value against a bound one; a key bound as text (``$1::text[]::uuid[]``) compares as its text."""
    return bool(held == bound) or (isinstance(bound, str) and not isinstance(held, str) and str(held) == bound)


#: one element of an array literal: a quoted text (``\\`` escaping), or a bare one (``NULL`` a null)
_ELEMENT: Final = re.compile(r'"((?:[^"\\]|\\.)*)"|([^,{}"]*)')

#: a key column's array made once a statement (``(SELECT <array>)::<type>[]``, an InitPlan): read as the array itself
_ONCE: Final = re.compile(
    r"\(SELECT (string_to_array\(\$\d+::text, chr\(\d+\)(?:, chr\(\d+\))?\)(?:::[\w\[\]]+)?|\$\d+::text::[\w\[\]]+)\)"
    r"::[\w\[\]]+"
)

#: a key column bound as one text split back in SQL (threetears.interfaces.keyed.rows.SplitText)
_SPLIT: Final = re.compile(r"string_to_array\(\$(\d+)::text, chr\((\d+)\)(?:, chr\((\d+)\))?\)((?:::[\w\[\]]+)?)")

#: a key column bound as one text, the array's literal (``$1::text::uuid[]``)
_LITERAL_ARRAY: Final = re.compile(r"\$(\d+)::text::\w+\[\]")


def _literal_values(bound: str) -> list[Any]:
    """an array literal (``{"a",NULL,b}``) read back into its texts, a null as None."""
    if not (bound.startswith("{") and bound.endswith("}")):
        raise ValueError(f"an array literal the decoder cannot read: {bound[:80]}")
    body = bound[1:-1]
    values: list[Any] = []
    at = 0
    while at < len(body):
        element = _ELEMENT.match(body, at)
        if element is None:
            raise ValueError(f"an array literal the decoder cannot read: {bound[:80]}")
        quoted, bare = element.group(1), element.group(2)
        if quoted is not None:
            values.append(re.sub(r"\\(.)", r"\1", quoted))
        else:
            values.append(None if bare.strip() == "NULL" else bare.strip())
        at = element.end() + 1
    return values


def _arrays(sql: str, args: Sequence[Any]) -> tuple[str, list[Any]]:
    """the statement with each key column's array spelled as its placeholder, and the arguments with each such
    column's bind read back into its values: a list as it is (no-Arrow mode), one text split back as the SQL splits it,
    or an array literal."""
    sql = _ONCE.sub(lambda matched: matched.group(1), sql)
    values = list(args)
    for split in _SPLIT.finditer(sql):
        place, delimiter, null = int(split.group(1)), chr(int(split.group(2))), split.group(3)
        text = values[place - 1]
        if isinstance(text, str):
            parts = text.split(delimiter) if text else []
            values[place - 1] = [None if null is not None and part == chr(int(null)) else part for part in parts]
    for literal in _LITERAL_ARRAY.finditer(sql):
        place = int(literal.group(1))
        if isinstance(values[place - 1], str):
            values[place - 1] = _literal_values(values[place - 1])
    return _SPLIT.sub(lambda matched: f"${matched.group(1)}", sql), values


def as_lists(sql: str, args: Sequence[Any]) -> tuple[str, list[Any]]:
    """the statement and its arguments with each key column bound as a list again (``$1::text[]::uuid[]``), however
    the helper bound it: for a fake running a PostgreSQL statement on DuckDB, which binds a list.

    :param sql: the statement
    :ptype sql: str
    :param args: its bound values, in placeholder order
    :ptype args: Sequence[Any]
    :return: the statement and its arguments, each key column a list
    :rtype: tuple[str, list[Any]]
    """
    _, values = _arrays(sql, args)
    listed = _ONCE.sub(lambda matched: matched.group(1), sql)
    listed = _SPLIT.sub(lambda matched: f"${matched.group(1)}::text[]{matched.group(4)}", listed)
    return _LITERAL_ARRAY.sub(lambda matched: matched.group(0).replace("::text::", "::text[]::"), listed), values


def bound_values(sql: str, args: Sequence[Any], place: int) -> list[Any]:
    """placeholder ``place``'s key column as its values, however the helper bound it: a list (no-Arrow mode), the
    one text Arrow mode binds (:mod:`threetears.core.keyed.binding`), read back as ``sql`` splits or parses it, or
    the Arrow array an in-process DuckDB is handed, as its Python values. For a fake reader standing in for
    PostgreSQL, or a test reading what a DuckDB reader was bound.

    :param sql: the statement
    :ptype sql: str
    :param args: its bound values, in placeholder order
    :ptype args: Sequence[Any]
    :param place: the placeholder's number, from 1
    :ptype place: int
    :return: the column's values
    :rtype: list[Any]
    """
    bound = _arrays(sql, args)[1][place - 1]
    # an Arrow array (an in-process DuckDB's bind): its values, read once here in a test, never by a helper
    to_pylist = getattr(bound, "to_pylist", None)
    return list(to_pylist() if callable(to_pylist) else bound)


def _value(text: str, args: Sequence[Any]) -> Any:
    place = re.fullmatch(_PLACE, text.strip())
    if place is not None:
        return args[int(place.group(1)) - 1]
    literal = re.fullmatch(_LITERAL, text.strip())
    if literal is not None:
        return literal.group(1).replace("''", "'")
    raise ValueError(f"a value the decoder cannot read: {text}")


def _compare(operator: str, held: Any, bound: Any) -> bool:
    if operator == "=":
        return _same(held, bound)
    if operator in ("!=", "<>"):
        return held is not None and bound is not None and not _same(held, bound)
    if held is None or bound is None:
        return False
    return bool({"<": held < bound, "<=": held <= bound, ">": held > bound, ">=": held >= bound}[operator])


def _compared(operator: str, column: str, bound: Any, row: dict[str, Any]) -> bool:
    return _compare(operator, row.get(column), bound)


def _condition(text: str, args: Sequence[Any]) -> _Condition:
    """one condition the helpers write, as a test over a row."""
    if text == "1 = 0":
        return _Condition(text, lambda row: False)
    tupled = _TUPLE_IN.match(text)
    if tupled is not None:
        columns = [_column(item) for item in tupled.group(1).split(",")]
        arrays = [list(args[int(place) - 1]) for place in _UNNEST.findall(tupled.group(2))]
        if len(arrays) != len(columns):
            raise ValueError(f"a key batch the decoder cannot read: {text}")
        keys = list(zip(*arrays, strict=True))
        return _Condition(
            text,
            lambda row: any(all(_same(row.get(c), v) for c, v in zip(columns, key, strict=True)) for key in keys),
        )
    negated_flag = re.fullmatch(r"NOT\s+" + _IDENT, text, re.IGNORECASE)
    if negated_flag is not None:
        # a stamped table's live guard (``NOT "gone"``, keyed.live_read): a row that holds no flag is live
        flag = negated_flag.group(1)
        return _Condition(text, lambda row: not row.get(flag))
    null = re.fullmatch(_IDENT + r"\s+IS\s+(NOT\s+)?NULL", text, re.IGNORECASE)
    if null is not None:
        column, negated = null.group(1), bool(null.group(2))
        return _Condition(text, lambda row: (row.get(column) is not None) == negated)
    any_of = re.fullmatch(_IDENT + r"\s*=\s*ANY\(" + _PLACE + r"\)", text, re.IGNORECASE)
    if any_of is not None:
        column, listed = any_of.group(1), list(args[int(any_of.group(2)) - 1])
        return _Condition(text, lambda row: any(_same(row.get(column), value) for value in listed))
    listed_in = re.fullmatch(_IDENT + r"\s+IN\s+\((.+)\)", text, re.IGNORECASE)
    if listed_in is not None:
        column = listed_in.group(1)
        values = [_value(item, args) for item in _split(listed_in.group(2), ",")]
        return _Condition(text, lambda row: any(_same(row.get(column), value) for value in values))
    for operator in _OPERATORS:
        compared = re.fullmatch(_IDENT + r"\s*" + re.escape(operator) + r"\s*(.+)", text)
        if compared is not None:
            column, bound = compared.group(1), _value(compared.group(2), args)
            pinned = (column, bound) if operator == "=" else None
            return _Condition(text, functools.partial(_compared, operator, column, bound), pinned)
    raise ValueError(f"a condition the decoder cannot read: {text}")


#: how a keyed helper names the table it reads: quoted, aliased ``t`` (a hand-written statement seldom is)
_HELPER_RELATION: Final = re.compile(r'\bFROM\s+"(\w+)"\s+AS\s+t\b', re.IGNORECASE)


def _read_by_key(sql: str, args: Sequence[Any], tables: Collection[str]) -> bool:
    """whether ``sql`` is a keyed helper's read by key (a select with no ORDER BY, the table named as the helpers
    name it) of one of ``tables``; a hand-written select of the same table is not."""
    named = _HELPER_RELATION.search(sql)
    if named is None or named.group(1) not in tables:
        return False
    try:
        statement = decode(sql, args)
    except ValueError:
        return False
    return statement.kind == "select" and statement.table in tables and not statement.order


def keyed_fetch(
    *answers: dict[str, Any] | None,
    tables: Collection[str],
    rest: Callable[..., Awaitable[Any]] | None = None,
) -> AsyncMock:
    """a pool ``fetch`` double: each read by key of ``tables`` answers the next of ``answers``, all else ``rest``.

    For a unit test whose mock pool stubbed one row per read (``pool.fetchrow`` with ordered answers) once the code
    under test reads through :func:`~threetears.core.keyed.read_keyed`, which issues ``pool.fetch``: the reads by key
    (a select of one of ``tables`` with no ORDER BY, the table named as the helpers name it, as :func:`decode`
    reads it back) take the queued answers in the order the code makes them, one row each or none; a keyed page
    (ordered), a hand-written select and any other statement go to ``rest``. A read by key past the last answer fails
    the test.

    :param answers: the row each read by key finds, in order (None: it finds none)
    :ptype answers: dict[str, Any] | None
    :param tables: the tables whose reads by key the answers are for
    :ptype tables: Collection[str]
    :param rest: what answers every other statement (``rest(sql, *args)``); None: no rows
    :ptype rest: Callable[..., Awaitable[Any]] | None
    :return: the double, recording its calls
    :rtype: AsyncMock
    """
    queued = list(answers)

    async def _fetch(sql: str, *args: Any) -> Any:
        if _read_by_key(sql, args, tables):
            if not queued:
                raise AssertionError(f"a read by key past the queued answers: {sql}")
            row = queued.pop(0)
            return [] if row is None else [row]
        return [] if rest is None else await rest(sql, *args)

    return AsyncMock(side_effect=_fetch)
