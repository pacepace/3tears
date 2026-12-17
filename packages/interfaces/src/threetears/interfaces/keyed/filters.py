"""the one spelling of a keyed statement's filters and names, shared by every keyed builder.

A keyed builder is handed the rows it names as ``by``: column -> a value (``"col" = $n``) or an :class:`AnyOf`
(``"col" = ANY($n::<type>[])``, every value bound at once as one array). The builder renders them here, numbering its
placeholders from where the statement's own leave off, so every builder spells a filter alike and PostgreSQL,
YugabyteDB, DuckDB and SQLite each read it the same way. Pure: text and binds, no connection.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Collection, Mapping, Sequence
from dataclasses import dataclass
from enum import StrEnum
from typing import Any, Final

__all__ = [
    "IN_SUBQUERY",
    "SQL_TOKEN",
    "SQL_TYPE",
    "AnyOf",
    "Const",
    "Derived",
    "Fragment",
    "Lock",
    "Pin",
    "Selected",
    "assigned",
    "batched_join_hint",
    "by_conditions",
    "clause_guards",
    "each_placeholder",
    "narrowing",
    "one_use_each",
    "prefix_conditions",
    "quote_identifier",
    "quoted_table",
    "relation",
    "renumbered",
    "selected_column",
    "sqlite_numbered",
]


def quote_identifier(identifier: str) -> str:
    """an identifier quoted for SQL, so a name with spaces, capitals or a keyword survives.

    Every L1 backend quotes every table and column name it interpolates through this one
    function: SQLite and DuckDB quote alike, and a backend that quoted some statements and not
    others would create a table it could then not read. A converted extract's column names
    (``% of Exp. In``) are the case that needs it. Postgres, Yugabyte and Redshift accept the same
    spelling.

    :param identifier: a table or column name
    :ptype identifier: str
    :return: the quoted identifier, any double quote in it doubled
    :rtype: str
    """
    return '"' + identifier.replace('"', '""') + '"'


#: a statement read as SQL reads it, a token at a time: a quoted literal (``'...'`` with ``''`` inside it, an
#: ``E'...'`` with its backslash escapes, a dollar-quoted ``$$...$$`` or ``$tag$...$tag$``), a quoted name
#: (``"..."``), a comment (``--`` to the line's end, ``/* ... */``), each holding no placeholder however much it
#: looks like one; or a placeholder, its number the ``n`` group. A ``$1`` in a race's name (``'Proposition: 40 -
#: Impose one-time wealth tax over $1 billion'``) read as a placeholder refused the statement as binding too few
#: parameters (reports' Contest Details, 2026-11-18)
SQL_TOKEN: Final[re.Pattern[str]] = re.compile(
    r"(?<![\w$])[Ee]'(?:[^'\\]|\\.|'')*'"
    r"|'(?:[^']|'')*'"
    r'|"(?:[^"]|"")*"'
    r"|(?<![\w$])\$(?P<tag>(?:[A-Za-z_][A-Za-z0-9_]*)?)\$.*?\$(?P=tag)\$"
    r"|--[^\n]*"
    r"|/\*.*?\*/"
    r"|\$(?P<n>\d+)",
    re.DOTALL,
)


#: a placeholder alone: what a statement is read by when nothing in it could hide one (:func:`_plain`)
_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"\$(\d+)")

#: what could hide a ``$n`` from a plain read, a quoted name aside: a quoted literal, a comment, a dollar quote (a
#: ``$`` before no digit)
_HIDING: Final[re.Pattern[str]] = re.compile(r"'|--|/\*|\$(?!\d)")

#: a quoted name, whose ``$`` would hide a ``$n`` too
_QUOTED_NAME: Final[re.Pattern[str]] = re.compile(r'"(?:[^"]|"")*"')


def _plain(sql: str) -> bool:
    """whether ``sql`` holds nothing a ``$n`` could hide in, so a plain read of its placeholders reads them all: a
    keyed builder's own statements, quoted names and placeholders alone. The token reading (:data:`SQL_TOKEN`) costs
    each quoted name a Python call: on a builder's statement of 12 quoted names, renumbered took 37 us read so, 6.5 us
    read plainly (2026-11-18).

    :param sql: the statement or fragment
    :ptype sql: str
    :return: whether the plain read is exact
    :rtype: bool
    """
    return _HIDING.search(sql) is None and not any("$" in name for name in _QUOTED_NAME.findall(sql))


def _placeholder_numbers(sql: str) -> list[int]:
    """the number of each placeholder ``sql`` names, in order, a use each: never a ``$n`` inside a literal, a quoted
    name or a comment (:data:`SQL_TOKEN`).

    :param sql: the statement or fragment
    :ptype sql: str
    :return: the numbers
    :rtype: list[int]
    """
    if _plain(sql):
        return [int(found) for found in _PLACEHOLDER.findall(sql)]
    return [int(match.group("n")) for match in SQL_TOKEN.finditer(sql) if match.group("n") is not None]


def each_placeholder(sql: str, replace: Callable[[int], str]) -> str:
    """``sql`` with each placeholder (and nothing that only looks like one: :data:`SQL_TOKEN`) replaced by what
    ``replace`` answers for its number, in one pass.

    :param sql: the statement or fragment
    :ptype sql: str
    :param replace: the text a placeholder of a number becomes
    :ptype replace: Callable[[int], str]
    :return: the text
    :rtype: str
    """

    if _plain(sql):
        return _PLACEHOLDER.sub(lambda match: replace(int(match.group(1))), sql)

    def placed(match: re.Match[str]) -> str:
        number = match.group("n")
        return match.group() if number is None else replace(int(number))

    return SQL_TOKEN.sub(placed, sql)


#: a SQL type a set filter's array is cast to: a name, optionally with a precision, never anything else
SQL_TYPE: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_ ]*(\(\d+(,\s*\d+)?\))?$")


@dataclass(frozen=True)
class AnyOf:
    """a set filter: the column is one of ``values``.

    Bound as one array (``"col" = ANY($n::<cast>[])``), a statement's text the same however many values; or, for a
    database with no arrays (Redshift, SQLite), as a list of placeholders (``"col" IN ($n, $n+1, ...)``), each value
    bound on its own. With no cast (``cast=None``) the array is bound untyped (``"col" = ANY($n)``): the database types
    it by the column, for a caller that holds the values but not the column's type (a table it knows only by its key
    columns' names).

    :param values: the values the column may hold; none keeps no row
    :ptype values: Sequence[Any]
    :param cast: the column's SQL type, which the array is cast to (``text``, ``uuid``, ``bigint``); None binds it
        untyped, typed by the column; unused in a list
    :ptype cast: str | None
    :param as_list: bind the values as a list of placeholders, for a database with no arrays
    :ptype as_list: bool
    """

    values: Sequence[Any]
    cast: str | None = "text"
    as_list: bool = False

    def __post_init__(self) -> None:
        if self.cast is not None and not SQL_TYPE.match(self.cast):
            raise ValueError(f"AnyOf: {self.cast!r} is not a SQL type name")


@dataclass(frozen=True)
class Derived:
    """a derived relation a keyed helper reads from: a TRUSTED ``SELECT`` written by its caller, read as
    ``FROM (<sql>) AS <alias>`` (a warehouse's per-family long relation). The no-whole-reads rule judges its text on
    its own, where it is written; a ``sql`` made at run time is judged only as the rendering of a declared template
    (:func:`threetears.core.declared.sentinel_templates`' ``renderer=``), else it stays unseen.

    Its parameters are numbered from ``$1`` as written, and renumbered into the statement that reads it exactly as a
    :class:`Fragment`'s are (:func:`relation`): bound after every parameter the statement binds before the relation is
    named. A helper that cannot place them refuses the relation (:func:`relation` with no parameter list).

    WHY (hub use-the-helper, 2026-11-15): the broker's knowledge readiness counts read THROUGH its anchored shadow, a
    template the broker renders with the customer and the agent's anchors bound (``... WHERE (customer_id IS NULL OR
    customer_id = $1) AND datasource_id = ANY($2)``). Restating that clamp as the count's own ``where=`` was ruled out
    (it restates the rule the shadow is); the shadow itself, its binds carried here, is the relation counted.

    :param sql: the ``SELECT``, its placeholders numbered from ``$1``
    :ptype sql: str
    :param params: its parameters, ``$1`` first; none for a select with no placeholder
    :ptype params: tuple[Any, ...]
    """

    sql: str
    params: tuple[Any, ...] = ()


def relation(table: str | Derived, alias: str, params: list[Any] | None = None) -> str:
    """how a helper names the relation it reads: a table quoted segment by segment (``schema.table`` as
    ``"schema"."table"``), or a derived relation in parentheses, either under ``alias``.

    A derived relation's parameters are bound after those already in ``params`` (appended to it, its placeholders
    renumbered past them, as :func:`renumbered` moves a fragment's), so a helper names the relation once it has bound
    every parameter its own text numbers, and binds nothing after it but by ``len(params)``.

    :param table: a TRUSTED table name, or a :class:`Derived` relation
    :ptype table: str | Derived
    :param alias: the alias the statement reads it by
    :ptype alias: str
    :param params: the statement's parameters so far, which a derived relation's are appended to; None for a helper
        that binds none of a relation's (a derived relation with parameters is then refused)
    :ptype params: list[Any] | None
    :return: ``<relation> AS <alias>``
    :rtype: str
    :raises ValueError: when a derived relation binds parameters and the helper hands no list to bind them in, or
        names a placeholder it binds no parameter for
    """
    if isinstance(table, Derived):
        if not table.params:
            return f"({table.sql}) AS {alias}"
        if params is None:
            raise ValueError("a derived relation binding parameters is read only by a helper that binds them")
        text = renumbered(Fragment(table.sql, table.params), len(params))
        params.extend(table.params)
        return f"({text}) AS {alias}"
    return f"{quoted_table(table)} AS {alias}"


#: the name PostgreSQL (and so pg_hint_plan) gives the relation of an ``IN (SELECT ...)`` it joins as a semi-join
IN_SUBQUERY: Final = "ANY_subquery"


def batched_join_hint(outer: str, inner: str, *also: str) -> str:
    """the hint every keyed join carries, as the statement's first words: YugabyteDB joins ``outer`` (the keys) to
    ``inner`` (the table) by a batched nested loop, one storage request for up to ``yb_bnl_batch_size`` keys, where
    its planner would otherwise pick a plain nested loop (one request a key: 600 keys, 600 requests). PostgreSQL reads
    it as a comment; its own planner already nests a loop over the key's index.

    :param outer: the alias of the keys' relation (:data:`IN_SUBQUERY` for an ``IN (SELECT ...)``)
    :ptype outer: str
    :param inner: the alias of the table read by the keys
    :ptype inner: str
    :param also: more hints in the same comment (pg_hint_plan reads a statement's first hint comment alone): the index
        ``inner`` is read by (:func:`~threetears.interfaces.keyed.keys.index_scan_hint`)
    :ptype also: str
    :return: the hint and a space
    :rtype: str
    """
    return f"/*+ {' '.join((f'YbBatchedNL({outer} {inner})', *also))} */ "


def quoted_table(table: str) -> str:
    """a TRUSTED table name quoted a segment at a time: ``schema.table`` as ``"schema"."table"``.

    :param table: the name
    :ptype table: str
    :return: the quoted name
    :rtype: str
    """
    return ".".join(quote_identifier(part) for part in table.split("."))


class Lock(StrEnum):
    """the row lock a keyed read takes on the rows it answers, in the caller's transaction: a closed set, so no
    caller text reaches the statement."""

    UPDATE = "FOR UPDATE"
    UPDATE_SKIP_LOCKED = "FOR UPDATE SKIP LOCKED"
    #: refused at once (``LockNotAvailableError``) when another transaction holds a row, never waited on
    UPDATE_NOWAIT = "FOR UPDATE NOWAIT"
    NO_KEY_UPDATE = "FOR NO KEY UPDATE"
    SHARE = "FOR SHARE"

    def of(self, alias: str) -> str:
        """the clause locking only the rows of ``alias``.

        :param alias: the read table's alias
        :ptype alias: str
        :return: the clause, with its leading space
        :rtype: str
        """
        for wait in (" SKIP LOCKED", " NOWAIT"):
            if self.value.endswith(wait):
                return f" {self.value.removesuffix(wait)} OF {alias}{wait}"
        return f" {self.value} OF {alias}"


@dataclass(frozen=True)
class Fragment:
    """a boolean SQL fragment and its parameters, its placeholders numbered from ``$1`` as written.

    The shape a visibility clause takes (:func:`threetears.core.keyed.exists_keyed`, an ACL's caller clause): a
    helper renumbers its placeholders into the statement it joins (:func:`renumbered`), so the fragment is written
    once, on its own.

    :param sql: the fragment, one boolean expression
    :ptype sql: str
    :param params: its parameters, ``$1`` first
    :ptype params: tuple[Any, ...]
    """

    sql: str
    params: tuple[Any, ...] = ()

    @classmethod
    def of(cls, clause: tuple[str, Sequence[Any]]) -> Fragment:
        """the fragment a ``(sql, params)`` clause builder answered, built with its first placeholder ``$1``
        (``threetears.agent.acl.caller_visible_customer_clause(..., param_offset=1)`` and its siblings).

        :param clause: the builder's answer
        :ptype clause: tuple[str, Sequence[Any]]
        :return: the fragment
        :rtype: Fragment
        """
        sql, params = clause
        return cls(sql=sql, params=tuple(params))


def clause_guards(build: Callable[..., str], *leading: Any) -> tuple[Fragment, ...]:
    """a hand-written statement's clause builder, as a keyed helper's ``where=`` guards.

    A clause builder answers `` AND (<boolean>)`` (or ``""`` when nothing restricts the read), binding its values onto
    the end of the statement's parameter list it is handed last: ``build(*leading, args)``. Built here over an empty
    list, its placeholders are numbered from ``$1``, so the answer is a :class:`Fragment` the helper renumbers past its
    pins; the clause is written once, by the builder the statements use.

    :param build: the builder, called as ``build(*leading, args)``
    :ptype build: Callable[..., str]
    :param leading: its arguments before the parameter list (the clause's subject, the row it is written over as
        ``t``)
    :ptype leading: Any
    :return: the one guard, or none when the builder answered ``""``
    :rtype: tuple[Fragment, ...]
    :raises ValueError: when the builder answers a clause that is not `` AND (...)``
    """
    args: list[Any] = []
    clause = build(*leading, args)
    if not clause:
        return ()
    if not clause.startswith(" AND "):
        raise ValueError(f"a clause builder answered {clause[:40]!r}, not ' AND (...)'")
    return (Fragment(clause.removeprefix(" AND "), tuple(args)),)


def renumbered(fragment: Fragment, before: int) -> str:
    """``fragment``'s text with each ``$n`` moved past the ``before`` parameters a statement already binds.

    :param fragment: the fragment
    :ptype fragment: Fragment
    :param before: the parameters bound ahead of it
    :ptype before: int
    :return: the text, renumbered
    :rtype: str
    :raises ValueError: when the fragment names a placeholder it binds no parameter for
    """
    numbers = _placeholder_numbers(fragment.sql)
    if numbers and max(numbers) > len(fragment.params):
        raise ValueError(f"a fragment names ${max(numbers)} but binds {len(fragment.params)} parameters")
    return each_placeholder(fragment.sql, lambda number: f"${number + before}")


def one_use_each(sql: str, params: Sequence[Any]) -> tuple[str, list[Any]]:
    """``sql`` with every use of a placeholder its own number, and the parameters each binds, in that order: a
    statement naming ``$2`` three times names ``$2``, ``$3`` and ``$4``, each bound to the old ``$2``'s value. A
    placeholder inside a quoted literal, a quoted name or a comment is text, and stays (:data:`SQL_TOKEN`).

    Some drivers bind each placeholder once (Redshift through a datasource reader refuses a statement naming one
    twice, where PostgreSQL takes it); a statement sent through such a reader is sent this way, whatever builder
    wrote it.

    :param sql: the statement, its placeholders ``$1``..``$n``
    :ptype sql: str
    :param params: the parameters, ``$1`` first
    :ptype params: Sequence[Any]
    :return: the statement and its parameters, one placeholder a use
    :rtype: tuple[str, list[Any]]
    :raises ValueError: when the statement names a placeholder it binds no parameter for
    """
    sent: list[Any] = []

    def placed(number: int) -> str:
        if not 1 <= number <= len(params):
            raise ValueError(f"the statement names ${number} but binds {len(params)} parameters")
        sent.append(params[number - 1])
        return f"${len(sent)}"

    return each_placeholder(sql, placed), sent


def narrowing(fragment: Fragment, before: int) -> str:
    """``fragment`` as a condition a helper ANDs after its pins: renumbered (:func:`renumbered`) and wrapped in its own
    parentheses, so whatever it holds (a top-level ``OR`` among them) only narrows the rows the pins name, never widens
    past them. Every helper writes a ``where`` (and a ``visible``) fragment through this one function: a run-time
    fragment is judged by the pins alone (the no-whole-reads rule), which holds only because of it.

    :param fragment: the fragment
    :ptype fragment: Fragment
    :param before: the parameters bound ahead of it
    :ptype before: int
    :return: ``(<the text, renumbered>)``
    :rtype: str
    :raises ValueError: when the fragment names a placeholder it binds no parameter for
    """
    return f"({renumbered(fragment, before)})"


#: the text a :class:`Const` holds: a plain identifier-like word (``user``, ``group``, ``proposed``), nothing a
#: statement could read as more than one literal
_CONST_TEXT: Final[re.Pattern[str]] = re.compile(r"[A-Za-z_][A-Za-z0-9_]{0,62}")


def _text_literal(text: str) -> str:
    """``text`` as a SQL text literal, each quote in it doubled: the one spelling every literal pin is written in.

    :param text: the text
    :ptype text: str
    :return: ``'<text>'``
    :rtype: str
    """
    return "'" + text.replace("'", "''") + "'"


class Const(str):
    """a ``by`` (or ``start``, ``follow``) value that is fixed text from our own code, written into the statement as
    its literal (``"member_type" = 'user'``) where any other value is bound (``= $n``).

    WHY (Pace's ruling 2026-11-16, extending the 2026-11-14 one that wrote a declared partial index's text as its
    literal): a bound discriminator makes PostgreSQL's generic plan estimate costlier than the custom one, so it is
    never cached and the read is re-planned on every call. The visible-customer walk bound ``member_type = $1``
    (``'user'``) and ``= $3`` (``'group'``): generic 510 against custom 391, 0 generic / 800 custom plans, ~75-100 us
    of planning a call (2.3x the hand-written statement it replaced). With the two written as literals the generic
    plan is cached and the walk costs what the old statement did (2026-11-16, the plan read with and without the literals).

    Only text the code itself fixes, never anything a caller or an end user supplies: the text must be a plain
    identifier-like word (:data:`_CONST_TEXT`), and the enforcement test
    ``tests/enforcement/test_const_pins_are_code_constants.py`` holds every ``Const(...)`` in the workspace to a
    string literal or a module-level constant bound to one. A ``str`` so every reader, comparison and bind that takes
    the text takes it unchanged.
    """

    __slots__ = ()

    def __new__(cls, text: str) -> Const:
        if type(text) is not str or _CONST_TEXT.fullmatch(text) is None:
            raise ValueError(f"a Const is a plain identifier-like word from the code, not {text!r}")
        return super().__new__(cls, text)

    @property
    def sql(self) -> str:
        """the text as its SQL literal.

        :return: ``'<text>'``
        :rtype: str
        """
        return _text_literal(str(self))


class Pin(str):
    """a ``by`` key pinning a TRUSTED expression of the row rather than a column: ``by={Pin.expr("metadata->>'pod'"):
    pod}`` binds ``metadata->>'pod' = $n``, the expression rendered once, as written, with no alias or quoting added.

    A ``str`` so every ``by: Mapping[str, Any]`` takes it as it takes a column; an index on the same expression keys
    the read (``CREATE INDEX ... (namespace_type, (metadata->>'pod'))``), as a :class:`Sort` expression orders one.
    The expression names the table's columns as written (``t.`` when it must), with no parameters of its own.
    """

    __slots__ = ()

    @classmethod
    def expr(cls, expression: str) -> Pin:
        """the pin of ``expression``.

        :param expression: the expression, TRUSTED SQL of the row's columns
        :ptype expression: str
        :return: the pin
        :rtype: Pin
        :raises ValueError: when the expression is empty or names a placeholder
        """
        if not expression.strip():
            raise ValueError("a pinned expression names its expression")
        if _placeholder_numbers(expression):
            raise ValueError(f"a pinned expression takes no parameters, got {expression!r}")
        return cls(expression)


def assigned(column: str, value: Any, params: list[Any]) -> str:
    """one ``SET`` assignment of a plain value: ``"col" = $n``, the value appended to ``params``; ``"col" = NULL`` for
    None, binding nothing.

    A NULL needs no type, and a bind does: the driver prepares the statement and must encode every parameter by its
    column's type, refusing one it has no codec for (asyncpg on YugabyteDB, whose ``vector`` is a built-in type), even
    when the value is None. Only an assignment takes the literal: in a filter a NULL compares as unknown, so ``by``
    keeps ``IS NULL`` (:func:`by_conditions`).

    :param column: the column, a TRUSTED identifier
    :ptype column: str
    :param value: its new value
    :ptype value: Any
    :param params: the statement's binds so far, appended to
    :ptype params: list[Any]
    :return: the assignment
    :rtype: str
    """
    if value is None:
        return f"{quote_identifier(column)} = NULL"
    params.append(value)
    return f"{quote_identifier(column)} = ${len(params)}"


def by_conditions(
    by: Mapping[str, Any],
    *,
    first: int = 1,
    alias: str | None = None,
    quote: Callable[[str], str] = quote_identifier,
    stated: Collection[tuple[str, str]] = (),
) -> tuple[list[str], list[Any]]:
    """the conditions keeping only ``by``'s rows, placeholders numbered from ``first``, and their values.

    :param by: column -> its value (``None`` as ``IS NULL``, ``True`` / ``False`` and a :class:`Const` as their
        literal), or an :class:`AnyOf` of its values; columns are TRUSTED identifiers, or a :class:`Pin` of a
        TRUSTED expression
    :ptype by: Mapping[str, Any]
    :param first: the first placeholder's number
    :ptype first: int
    :param alias: the table's alias, prefixed to each column; none when None
    :ptype alias: str | None
    :param quote: how each column is spelled
    :ptype quote: Callable[[str], str]
    :param stated: ``(column, text)`` pairs a declared partial index's predicate names as ``column = 'text'``
        (:func:`threetears.interfaces.keyed.keys.stated_literals`): a pin of exactly that text is written as the
        literal, as a boolean pin is, so a generic plan can prove the predicate; every other text stays ``$n``
    :ptype stated: Collection[tuple[str, str]]
    :return: one condition a column, and the values in placeholder order
    :rtype: tuple[list[str], list[Any]]
    """
    conditions: list[str] = []
    values: list[Any] = []
    prefix = f"{alias}." if alias else ""
    for column, value in by.items():
        place = first + len(values)
        # a pinned expression is rendered as written; a column is the alias's, quoted
        spelled = f"{column}" if isinstance(column, Pin) else f"{prefix}{quote(column)}"
        if isinstance(value, AnyOf) and value.as_list:
            listed = list(value.values)
            if not listed:
                conditions.append("1 = 0")
                continue
            conditions.append(f"{spelled} IN ({', '.join(f'${place + index}' for index in range(len(listed)))})")
            values.extend(listed)
        elif isinstance(value, AnyOf):
            typed = "" if value.cast is None else f"::{value.cast}[]"
            conditions.append(f"{spelled} = ANY(${place}{typed})")
            values.append(list(value.values))
        elif value is None:
            conditions.append(f"{spelled} IS NULL")
        elif value is True or value is False:
            # the literal, as the hand-written statements wrote it: ``flag = $2`` cannot prove a partial index's
            # ``WHERE flag = false`` under a generic plan (PostgreSQL's after five runs of a prepared statement), so
            # the planner would pass over the index the read pins; ``flag = false`` states the predicate every time
            conditions.append(f"{spelled} = {'TRUE' if value else 'FALSE'}")
        elif isinstance(value, Const):
            # Pace's ruling 2026-11-16 (extends 2026-11-14's below): fixed text from our own code is written as its
            # literal, so a generic plan is costed with it and cached; bound, the visible-customer walk was re-planned
            # every call (generic 510 vs custom 391, 0 generic / 800 custom, ~75-100 us a call; more at Const)
            conditions.append(f"{spelled} = {value.sql}")
        elif isinstance(value, str) and not isinstance(column, Pin) and (column, value) in stated:
            # coordinator ruling 2026-11-14 (as Pace's boolean ruling): a text a declared partial index's predicate
            # names (``WHERE status = 'proposed'``) is written as that literal, for the same reason; it comes from
            # the declaration, so only a value the code itself declared is ever written into the statement
            conditions.append(f"{spelled} = {_text_literal(value)}")
        else:
            conditions.append(f"{spelled} = ${place}")
            values.append(value)
    return conditions, values


#: the highest code point; a prefix's successor steps past any trailing run of it
_MAX_CHAR: Final = 0x10FFFF
#: UTF-16 surrogates are no characters of a text value: a successor stepping into them steps past them
_SURROGATES: Final = range(0xD800, 0xE000)


def _successor(prefix: str) -> str | None:
    """the least text above every text starting with ``prefix``, in code-point (``COLLATE "C"``) order; None when
    there is none (``prefix`` is all U+10FFFF).

    :param prefix: the prefix
    :ptype prefix: str
    :return: the successor, or None
    :rtype: str | None
    """
    stem = prefix.rstrip(chr(_MAX_CHAR))
    if not stem:
        return None
    following = ord(stem[-1]) + 1
    if following in _SURROGATES:
        following = _SURROGATES.stop
    return stem[:-1] + chr(following)


def prefix_conditions(
    prefix: Mapping[str, str],
    *,
    first: int = 1,
    alias: str | None = None,
) -> tuple[list[str], list[Any]]:
    """the conditions keeping only the rows whose text column starts with its prefix, as a range an index reads.

    ``{"signal": "name/"}`` is ``"signal" COLLATE "C" >= $n AND "signal" COLLATE "C" < $n+1`` with ``"name/"`` and
    ``"name0"`` bound: code-point order, where every text starting with the prefix sits in that range and no other
    does. A linguistic collation does not keep that promise (``en_US`` reads ``name/zzz`` past ``name0``), so the
    range is always the C collation's: it reads by an index on the column in C order (a ``COLLATE "C"`` column, or a
    ``(col COLLATE "C")`` index), a range (ASC) one on YugabyteDB.

    :param prefix: column -> the prefix its rows start with; columns are TRUSTED identifiers, prefixes text
    :ptype prefix: Mapping[str, str]
    :param first: the first placeholder's number
    :ptype first: int
    :param alias: the table's alias, prefixed to each column; none when None
    :ptype alias: str | None
    :return: the conditions, and the values in placeholder order
    :rtype: tuple[list[str], list[Any]]
    :raises ValueError: when a prefix is not text, or is empty (it would name every row)
    """
    conditions: list[str] = []
    values: list[Any] = []
    named = f"{alias}." if alias else ""
    for column, start in prefix.items():
        if not isinstance(start, str):
            raise ValueError(f"a prefix of {column} is text, got {type(start).__name__}")
        if not start:
            raise ValueError(f"an empty prefix of {column} names every row; name the rows")
        spelled = f'{named}{quote_identifier(column)} COLLATE "C"'
        place = first + len(values)
        conditions.append(f"{spelled} >= ${place}")
        values.append(start)
        above = _successor(start)
        if above is not None:
            conditions.append(f"{spelled} < ${place + 1}")
            values.append(above)
    return conditions, values


@dataclass(frozen=True)
class Selected:
    """a column a read selects as a TRUSTED expression under its own name, as :class:`Fragment` is a trusted SET value.

    ``Selected("CAST(copied_at AS VARCHAR)", "copied_at")`` reads the warehouse's own text of a timestamp where the
    column would arrive as a typed value: ``CAST(copied_at AS VARCHAR) AS "copied_at"``. The expression names the
    table's columns as written (``t.`` when it must), with no parameters of its own.

    :param expression: the expression, TRUSTED SQL
    :ptype expression: str
    :param alias: the name the row carries it under, a TRUSTED identifier
    :ptype alias: str
    """

    expression: str
    alias: str

    def __post_init__(self) -> None:
        if not self.expression.strip():
            raise ValueError(f"a selected column {self.alias!r} names its expression")
        if _placeholder_numbers(self.expression):
            raise ValueError(f"a selected column takes no parameters, got {self.expression!r}")


def selected_column(column: str | Selected, alias: str = "t") -> str:
    """one select-list item: a column of ``alias`` (``t."col"``), or a :class:`Selected` expression under its name.

    :param column: the column, or the expression
    :ptype column: str | Selected
    :param alias: the table's alias
    :ptype alias: str
    :return: the item
    :rtype: str
    """
    if isinstance(column, Selected):
        return f"{column.expression} AS {quote_identifier(column.alias)}"
    return f"{alias}.{quote_identifier(column)}"


def sqlite_numbered(query: str) -> str:
    """``query`` with each ``$n`` written as SQLite's ``?n``: a keyed statement, every placeholder numbered as every
    builder numbers it, run by SQLite's own driver (``sqlite3``), which binds ``?n`` from the same parameters.

    :param query: the statement, ``$n`` placeholders
    :ptype query: str
    :return: the statement, ``?n`` placeholders
    :rtype: str
    """
    return each_placeholder(query, lambda number: f"?{number}")
