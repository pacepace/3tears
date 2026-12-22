"""a statement written for Postgres, as BigQuery reads it.

Every SQL store takes its raw statements (``fetch``, ``execute`` ...) in the Postgres spelling, so a caller writes one
statement for all of them. BigQuery's GoogleSQL spells five things differently, and :func:`googlesql` rewrites those
five, reading the statement a token at a time (:data:`~threetears.interfaces.keyed.filters.SQL_TOKEN`), so nothing
inside a literal, a quoted name or a comment is touched:

* a placeholder ``$n`` becomes the named parameter ``@pn``;
* a quoted name ``"col"`` becomes ```col```: GoogleSQL reads double quotes as a string;
* a string literal is written with GoogleSQL's escapes: a standard Postgres string holds a backslash as itself and a
  quote doubled, where GoogleSQL reads a backslash as an escape and takes no doubled quote;
* a cast ``x::type`` becomes ``CAST(x AS TYPE)``, the type in its GoogleSQL form (``_googlesql_type``). A cast
  written on a placeholder (``$1::jsonb``) types the parameter instead: BigQuery needs every parameter's type, and
  the cast is where a Postgres statement says it;
* a comparison with every element of an array or a query's rows, ``x = ANY(...)`` and ``x <> ALL(...)``, becomes
  ``x IN UNNEST(...)`` and ``x NOT IN UNNEST(...)`` (``IN (...)`` and ``NOT IN (...)`` over a query).

A construct with no GoogleSQL form is refused here, naming it, before any job is sent: ``ON CONFLICT``,
``RETURNING``, ``DISTINCT ON``, a row lock (``FOR UPDATE``, ``FOR SHARE`` and their ``KEY`` forms), ``ANY`` or
``ALL`` under any other comparison, a cast to a type with no BigQuery form, and a ``#`` outside a literal, which
GoogleSQL reads as a comment to the line's end (so a ``#>>`` would silently drop the rest of its line). A Postgres
function BigQuery does not have is not read here: BigQuery refuses it by its name.

:func:`named_columns` reads the same tokens for what the statement says of its placeholders: the column each is
compared with, assigned to or inserted into, which is how a raw statement's parameter is typed by its column.
"""

from __future__ import annotations

import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final

from threetears.interfaces.keyed.filters import SQL_TOKEN

__all__ = ["googlesql", "named_columns", "parameter_name", "quoted_name", "string_literal"]

#: a statement a token at a time: what :data:`SQL_TOKEN` reads whole (literals, quoted names, comments, placeholders),
#: then the pieces a cast is found by
_TOKEN: Final = re.compile(
    SQL_TOKEN.pattern
    + r"|(?P<cast>::)"
    + r"|(?P<word>[A-Za-z_][A-Za-z0-9_]*)"
    + r"|(?P<number>\d+(?:\.\d+)?)"
    + r"|(?P<space>\s+)"
    + r"|(?P<other>.)",
    re.DOTALL,
)

#: the Postgres type names with a GoogleSQL form, by their lower-cased name without a schema, a precision or ``[]``
_TYPES: Final[Mapping[str, str]] = MappingProxyType(
    {
        "text": "STRING",
        "varchar": "STRING",
        "character varying": "STRING",
        "char": "STRING",
        "character": "STRING",
        "bpchar": "STRING",
        "uuid": "STRING",
        "smallint": "INT64",
        "int": "INT64",
        "integer": "INT64",
        "bigint": "INT64",
        "int2": "INT64",
        "int4": "INT64",
        "int8": "INT64",
        "bool": "BOOL",
        "boolean": "BOOL",
        "numeric": "NUMERIC",
        "decimal": "NUMERIC",
        "real": "FLOAT64",
        "float4": "FLOAT64",
        "float8": "FLOAT64",
        "double precision": "FLOAT64",
        "timestamptz": "TIMESTAMP",
        "timestamp with time zone": "TIMESTAMP",
        "timestamp": "DATETIME",
        "timestamp without time zone": "DATETIME",
        "date": "DATE",
        "time": "TIME",
        "time without time zone": "TIME",
        "bytea": "BYTES",
        "json": "JSON",
        "jsonb": "JSON",
    }
)

#: the words that may follow a type's first word and belong to it (``double precision``, ``timestamp with time zone``)
_TYPE_TAILS: Final[Mapping[str, tuple[tuple[str, ...], ...]]] = MappingProxyType(
    {
        "double": (("precision",),),
        "character": (("varying",),),
        "timestamp": (("with", "time", "zone"), ("without", "time", "zone")),
        "time": (("with", "time", "zone"), ("without", "time", "zone")),
    }
)

#: the GoogleSQL types that keep a precision (``NUMERIC(12, 2)``, ``STRING(8)``)
_SIZED: Final = frozenset({"NUMERIC", "STRING"})

_TYPE_SHAPE: Final = re.compile(
    r"^\s*(?:pg_catalog\s*\.\s*)?(?P<name>[a-z_][a-z0-9_. ]*?)\s*(?:\((?P<size>\s*\d+\s*(?:,\s*\d+\s*)?)\))?\s*"
    r"(?P<array>\[\s*\])?\s*$"
)

#: the kinds of piece a cast's operand may end with
_OPERAND_ENDS: Final = frozenset({"word", "name", "literal", "number", "param", "typed_param", "null", "expr"})

#: the kinds of piece a dotted name is made of (``t."col"``)
_NAME_PARTS: Final = frozenset({"word", "name"})

#: the constructs Postgres alone has: the words (and the bracket) that spell each, and the name it is refused under.
#: ``conflict`` alone is a name a column may have (``JOIN u ON conflict = u.id``), so the clause is read by what follows
_POSTGRES_ONLY: Final[tuple[tuple[tuple[str, ...], str], ...]] = (
    (("on", "conflict", "("), "ON CONFLICT"),
    (("on", "conflict", "do"), "ON CONFLICT"),
    (("on", "conflict", "on", "constraint"), "ON CONFLICT"),
    (("returning",), "RETURNING"),
    (("distinct", "on"), "DISTINCT ON"),
    (("for", "update"), "the row lock FOR UPDATE"),
    (("for", "no", "key", "update"), "the row lock FOR NO KEY UPDATE"),
    (("for", "share"), "the row lock FOR SHARE"),
    (("for", "key", "share"), "the row lock FOR KEY SHARE"),
)

#: the characters a comparison operator is written with
_COMPARISON: Final = frozenset("=<>!")

#: a comparison with every element (``= ANY``, ``<> ALL``), as GoogleSQL spells it
_QUANTIFIED: Final[Mapping[tuple[str, str], str]] = MappingProxyType(
    {("=", "any"): "IN", ("<>", "all"): "NOT IN", ("!=", "all"): "NOT IN"}
)

#: the words a query begins with
_QUERY_STARTS: Final = frozenset({"select", "with"})


@dataclass(frozen=True)
class _Translated:
    """a statement in GoogleSQL, and the parameter types its casts named.

    :param sql: the statement, placeholders as ``@pn``
    :ptype sql: str
    :param cast_types: for each placeholder number a cast was written on, the bare GoogleSQL type it named
    :ptype cast_types: Mapping[int, str]
    """

    sql: str
    cast_types: Mapping[int, str]


def parameter_name(number: int) -> str:
    """the name placeholder ``$number`` is bound under.

    :param number: the placeholder's number
    :ptype number: int
    :return: the parameter's name, without its ``@``
    :rtype: str
    """
    return f"p{number}"


def quoted_name(name: str) -> str:
    """a table or column name quoted for GoogleSQL.

    :param name: the name, as it is
    :ptype name: str
    :return: the name in backticks, a backslash or a backtick in it escaped
    :rtype: str
    """
    return "`" + name.replace("\\", "\\\\").replace("`", "\\`") + "`"


def string_literal(text: str) -> str:
    """``text`` as a GoogleSQL string literal.

    :param text: the string's own characters
    :ptype text: str
    :return: the quoted literal
    :rtype: str
    """
    escaped = text.replace("\\", "\\\\").replace("'", "\\'").replace("\n", "\\n").replace("\r", "\\r")
    return f"'{escaped}'"


def _googlesql_type(postgres: str, *, bare: bool = False) -> str:
    """the GoogleSQL type a Postgres type name is written as.

    :param postgres: the type as a Postgres cast names it (``text``, ``numeric(12,2)``, ``text[]``, ``pg_catalog.int8``)
    :ptype postgres: str
    :param bare: leave out a precision: the form a query parameter is typed by
    :ptype bare: bool
    :return: the GoogleSQL type
    :rtype: str
    :raises ValueError: when the type has no BigQuery form
    """
    shape = _TYPE_SHAPE.match(postgres.lower())
    name = " ".join(shape.group("name").split()) if shape is not None else ""
    base = _TYPES.get(name)
    if shape is None or base is None:
        raise ValueError(f"the Postgres type {postgres.strip()!r} has no BigQuery form")
    size = shape.group("size")
    if size is not None and base in _SIZED and not bare:
        base = f"{base}({', '.join(part.strip() for part in size.split(','))})"
    return f"ARRAY<{base}>" if shape.group("array") is not None else base


def _read(sql: str) -> list[tuple[str, str]]:
    """the statement's tokens that say something, each with its kind; space and comments are left out.

    :param sql: the statement
    :ptype sql: str
    :return: ``(kind, text)`` for each token: ``param`` (its number), ``word`` (lower-cased), ``name`` (a quoted
        name, unquoted), ``literal``, ``number``, ``cast`` or ``other`` (one character)
    :rtype: list[tuple[str, str]]
    """
    read: list[tuple[str, str]] = []
    for token in _TOKEN.finditer(sql):
        text = token.group()
        group = token.lastgroup
        if group == "n":
            read.append(("param", token.group("n")))
        elif group == "word":
            read.append(("word", text.lower()))
        elif group in ("cast", "number", "other"):
            read.append((group, text))
        elif group == "space" or text.startswith(("--", "/*")):
            continue
        elif text.startswith('"'):
            read.append(("name", text[1:-1].replace('""', '"')))
        else:
            read.append(("literal", text))
    return read


def _refuse_postgres_only(read: Sequence[tuple[str, str]], sql: str) -> None:
    """refuse a statement that holds a construct Postgres alone has (``_POSTGRES_ONLY``).

    :param read: the statement's tokens (``_read``)
    :ptype read: Sequence[tuple[str, str]]
    :param sql: the statement, for the error
    :ptype sql: str
    :return: nothing
    :rtype: None
    :raises ValueError: naming the construct
    """
    words = [text if kind == "word" or (kind, text) == ("other", "(") else "" for kind, text in read]
    for spelled, named in _POSTGRES_ONLY:
        for at in range(len(words) - len(spelled) + 1):
            if tuple(words[at : at + len(spelled)]) == spelled:
                raise ValueError(
                    f"{named} has no BigQuery form, so the BigQuery store runs no statement with it: {sql!r}"
                )


def _column_before(read: Sequence[tuple[str, str]], at: int) -> tuple[str, bool] | None:
    """the column the placeholder at ``at`` is compared with or assigned to, when it is written before it.

    Read: ``col = $1`` (any comparison), ``col IS [NOT] DISTINCT FROM $1``, ``col = ANY($1)`` and
    ``col <> ALL($1)`` (the placeholder an array of the column's values), ``col [NOT] IN ($1, $2)``.

    :param read: the statement's tokens (``_read``)
    :ptype read: Sequence[tuple[str, str]]
    :param at: the placeholder's index
    :ptype at: int
    :return: the column's name and whether the placeholder holds an array of its values, or ``None``
    :rtype: tuple[str, bool] | None
    """

    def holds(index: int, kind: str, *texts: str) -> bool:
        return index >= 0 and read[index][0] == kind and (not texts or read[index][1] in texts)

    def column(index: int, array: bool) -> tuple[str, bool] | None:
        return (read[index][1], array) if index >= 0 and read[index][0] in _NAME_PARTS else None

    index = at - 1
    array = False
    if holds(index, "other", "(") and holds(index - 1, "word", "any", "all"):
        array = True
        index -= 2
    else:
        # a list: col IN ($1, $2, 'x')
        inside = index
        while (
            holds(inside, "param") or holds(inside, "literal") or holds(inside, "number") or holds(inside, "other", ",")
        ):
            inside -= 1
        if holds(inside, "other", "(") and holds(inside - 1, "word", "in"):
            inside -= 2
            return column(inside - 1 if holds(inside, "word", "not") else inside, False)
    compared = index
    while holds(compared, "other", *_COMPARISON):
        compared -= 1
    if compared != index:
        return column(compared, array)
    if not array and holds(index, "word", "from") and holds(index - 1, "word", "distinct"):
        index -= 2
        if holds(index, "word", "not"):
            index -= 1
        if holds(index, "word", "is"):
            return column(index - 1, False)
    return None


def _column_after(read: Sequence[tuple[str, str]], at: int) -> tuple[str, bool] | None:
    """the column the placeholder at ``at`` is compared with, when it is written after it (``$1 = col``).

    :param read: the statement's tokens (``_read``)
    :ptype read: Sequence[tuple[str, str]]
    :param at: the placeholder's index
    :ptype at: int
    :return: the column's name and ``False`` (the placeholder holds one value), or ``None``
    :rtype: tuple[str, bool] | None
    """

    def kind(index: int) -> str | None:
        return read[index][0] if index < len(read) else None

    index = at + 1
    while kind(index) == "other" and read[index][1] in _COMPARISON:
        index += 1
    if index == at + 1 or kind(index) not in _NAME_PARTS:
        return None
    # the last part of a dotted name is the column
    while kind(index + 1) == "other" and read[index + 1][1] == "." and kind(index + 2) in _NAME_PARTS:
        index += 2
    return read[index][1], False


def _inserted_columns(read: Sequence[tuple[str, str]]) -> dict[int, str]:
    """for an ``INSERT INTO t (a, b) VALUES ($1, $2), ...``, the column each placeholder is inserted into.

    :param read: the statement's tokens (``_read``)
    :ptype read: Sequence[tuple[str, str]]
    :return: each placeholder's index among the tokens, and its column; empty when the statement is no such insert
    :rtype: dict[int, str]
    """
    found: dict[int, str] = {}
    start = next(
        (i for i in range(len(read) - 1) if read[i] == ("word", "insert") and read[i + 1] == ("word", "into")), None
    )
    if start is None:
        return found
    at = start + 2
    while at < len(read) and (read[at][0] in _NAME_PARTS or read[at] == ("other", ".")):
        at += 1
    if at >= len(read) or read[at] != ("other", "("):
        return found
    columns: list[str] = []
    at += 1
    while at < len(read) and read[at] != ("other", ")"):
        if read[at][0] in _NAME_PARTS:
            columns.append(read[at][1])
        at += 1
    at += 1
    if at >= len(read) or read[at] != ("word", "values"):
        return found
    at += 1
    while at < len(read) and read[at] == ("other", "("):
        depth, place, first = 1, 0, True
        at += 1
        while at < len(read) and depth > 0:
            token = read[at]
            if token == ("other", "("):
                depth += 1
            elif token == ("other", ")"):
                depth -= 1
            elif token == ("other", ",") and depth == 1:
                place, first = place + 1, True
                at += 1
                continue
            if depth == 1 and first and token[0] == "param" and place < len(columns):
                # the value is the placeholder alone, or the placeholder under a cast
                closes = at + 1 < len(read) and (
                    read[at + 1][0] == "cast" or read[at + 1] in (("other", ","), ("other", ")"))
                )
                if closes:
                    found[at] = columns[place]
            first = False
            at += 1
        if at < len(read) and read[at] == ("other", ","):
            at += 1
    return found


def named_columns(sql: str) -> tuple[frozenset[str], Mapping[int, frozenset[tuple[str, bool]]]]:
    """what ``sql`` names, and the columns it sets its placeholders against.

    A placeholder is read against a column where the statement compares the two (``col = $1``, ``$1 = col``,
    ``col IS NOT DISTINCT FROM $1``), assigns one to the other (``SET col = $1``), inserts it
    (``INSERT INTO t (col) VALUES ($1)``), or compares the column with its elements (``col = ANY($1)``,
    ``col IN ($1, $2)``). Which table a column is of is the caller's to say: the names are every unquoted word,
    lower-cased as Postgres folds it, and every quoted name.

    :param sql: the statement, ``$n`` placeholders
    :ptype sql: str
    :return: every name the statement holds, and for each placeholder number the columns it is set against, each
        with whether the placeholder holds an array of the column's values
    :rtype: tuple[frozenset[str], Mapping[int, frozenset[tuple[str, bool]]]]
    """
    read = _read(sql)
    inserted = _inserted_columns(read)
    against: dict[int, frozenset[tuple[str, bool]]] = {}
    for at, (kind, text) in enumerate(read):
        if kind != "param":
            continue
        found = [(inserted[at], False)] if at in inserted else []
        found.extend(column for column in (_column_before(read, at), _column_after(read, at)) if column is not None)
        if found:
            against[int(text)] = against.get(int(text), frozenset()) | frozenset(found)
    names = frozenset(text for kind, text in read if kind in _NAME_PARTS)
    return names, MappingProxyType(against)


def _literal(token: str) -> str:
    """a Postgres string token as a GoogleSQL literal.

    :param token: a standard string, an ``E''`` string or a dollar-quoted string, quotes included
    :ptype token: str
    :return: the GoogleSQL literal
    :rtype: str
    """
    if token[0] in "Ee":
        # an escape string's backslash escapes are GoogleSQL's too; only the doubled quote and a raw line end differ
        body = token[2:-1].replace("''", "\\'").replace("\n", "\\n").replace("\r", "\\r")
        return f"'{body}'"
    if token[0] == "$":
        opener = token.index("$", 1) + 1
        return string_literal(token[opener:-opener])
    return string_literal(token[1:-1].replace("''", "'"))


def _type_text(tokens: list[re.Match[str]], at: int, sql: str) -> tuple[str, int]:
    """the type a cast names, read from the tokens after its ``::``.

    :param tokens: the statement's tokens
    :ptype tokens: list[re.Match[str]]
    :param at: the index of the first token after the ``::``
    :ptype at: int
    :param sql: the statement, for the error
    :ptype sql: str
    :return: the type's text, and the index of the first token after it
    :rtype: tuple[str, int]
    :raises ValueError: when no type follows
    """

    def kind(index: int) -> str | None:
        return tokens[index].lastgroup if index < len(tokens) else None

    def text(index: int) -> str:
        return tokens[index].group()

    def past_space(index: int) -> int:
        return index + 1 if kind(index) == "space" else index

    at = past_space(at)
    if kind(at) != "word":
        raise ValueError(f"a cast names no type in {sql!r}")
    parts = [text(at)]
    at += 1
    # a schema before the type (pg_catalog.int8, public.vector)
    while kind(at) == "other" and text(at) == "." and kind(at + 1) == "word":
        parts[-1] = f"{parts[-1]}.{text(at + 1)}"
        at += 2
    for tail in _TYPE_TAILS.get(parts[0].lower(), ()):
        probe, words = at, []
        for wanted in tail:
            probe = past_space(probe)
            if kind(probe) != "word" or text(probe).lower() != wanted:
                break
            words.append(text(probe))
            probe += 1
        else:
            parts.extend(words)
            at = probe
            break
    written = " ".join(parts)
    probe = past_space(at)
    if kind(probe) == "other" and text(probe) == "(":
        close = next((i for i in range(probe, len(tokens)) if text(i) == ")"), None)
        if close is None:
            raise ValueError(f"a cast's type is not closed in {sql!r}")
        written += "".join(text(i) for i in range(probe, close + 1))
        at = close + 1
    probe = past_space(at)
    if kind(probe) == "other" and text(probe) == "[" and text(past_space(probe + 1)) == "]":
        written += "[]"
        at = past_space(probe + 1) + 1
    return written, at


def _operand_start(kinds: list[str], pieces: list[str], sql: str) -> int:
    """where the operand of a cast begins, among the pieces written so far.

    :param kinds: each piece's kind
    :ptype kinds: list[str]
    :param pieces: the pieces
    :ptype pieces: list[str]
    :param sql: the statement, for the error
    :ptype sql: str
    :return: the index of the operand's first piece
    :rtype: int
    :raises ValueError: when nothing a cast can apply to stands before it
    """
    end = len(pieces) - 1
    if end < 0:
        raise ValueError(f"a cast has nothing to cast in {sql!r}")
    start = end
    if kinds[end] == "other" and pieces[end] == ")":
        depth = 0
        for index in range(end, -1, -1):
            if kinds[index] != "other":
                continue
            depth += {")": 1, "(": -1}.get(pieces[index], 0)
            if depth == 0:
                start = index
                break
        else:
            raise ValueError(f"a cast follows an unopened bracket in {sql!r}")
        # a call's name stands against its bracket
        if start > 0 and kinds[start - 1] in _NAME_PARTS:
            start -= 1
    elif kinds[end] not in _OPERAND_ENDS:
        raise ValueError(f"a cast has nothing to cast in {sql!r}")
    # a dotted name (t."col", pg_catalog.lower(...)) is one operand
    while (
        kinds[start] in _NAME_PARTS
        and start >= 2
        and kinds[start - 1] == "other"
        and pieces[start - 1] == "."
        and kinds[start - 2] in _NAME_PARTS
    ):
        start -= 2
    return start


def _quantified(tokens: list[re.Match[str]], at: int, pieces: list[str], kinds: list[str], sql: str) -> bool:
    """write the comparison an ``ANY`` or ``ALL`` ends as GoogleSQL spells it, when the word is one.

    :param tokens: the statement's tokens
    :ptype tokens: list[re.Match[str]]
    :param at: the index of the first token after the word
    :ptype at: int
    :param pieces: the pieces written so far; the comparison operator is taken off and its GoogleSQL form put on
    :ptype pieces: list[str]
    :param kinds: each piece's kind
    :ptype kinds: list[str]
    :param sql: the statement, for the error
    :ptype sql: str
    :return: whether the word was such a comparison's, and is written
    :rtype: bool
    :raises ValueError: when the comparison is one GoogleSQL has no form of (``< ANY``, ``= ALL``)
    """

    def past_space(index: int) -> int:
        while index < len(tokens) and (
            tokens[index].lastgroup == "space" or tokens[index].group().startswith(("--", "/*"))
        ):
            index += 1
        return index

    opens = past_space(at)
    if opens >= len(tokens) or tokens[opens].group() != "(":
        return False
    last = len(pieces) - 1
    while last >= 0 and kinds[last] == "space":
        last -= 1
    first = last
    while first >= 0 and kinds[first] == "other" and pieces[first] in _COMPARISON:
        first -= 1
    operator = "".join(pieces[first + 1 : last + 1])
    if not operator:
        return False
    quantifier = tokens[at - 1].group().lower()
    spelled = _QUANTIFIED.get((operator, quantifier))
    if spelled is None:
        raise ValueError(
            f"{operator} {quantifier.upper()} has no BigQuery form (= ANY and <> ALL have), so the BigQuery store "
            f"runs no statement with it: {sql!r}"
        )
    inner = past_space(opens + 1)
    query = inner < len(tokens) and tokens[inner].group().lower() in _QUERY_STARTS
    del pieces[first + 1 :], kinds[first + 1 :]
    spaced = "" if first >= 0 and kinds[first] == "space" else " "
    pieces.append(f"{spaced}{spelled}" if query else f"{spaced}{spelled} UNNEST")
    kinds.append("word")
    return True


def googlesql(sql: str, *, untyped_nulls: Collection[int] = ()) -> _Translated:
    """``sql``, written for Postgres, as BigQuery reads it (the module docstring).

    :param sql: the statement, ``$n`` placeholders
    :ptype sql: str
    :param untyped_nulls: the numbers of the placeholders bound to ``None`` whose type the caller does not know: each
        is written as ``NULL`` (or ``CAST(NULL AS <type>)`` under a cast), since BigQuery binds no parameter without a
        type
    :ptype untyped_nulls: Collection[int]
    :return: the statement, and the types its casts gave its parameters
    :rtype: _Translated
    :raises ValueError: when the statement holds a construct with no GoogleSQL form (the module docstring names
        each), a ``#`` outside a literal, or a cast with nothing before it
    """
    _refuse_postgres_only(_read(sql), sql)
    tokens = list(_TOKEN.finditer(sql))
    pieces: list[str] = []
    kinds: list[str] = []
    cast_types: dict[int, str] = {}
    param_of: dict[int, int] = {}
    at = 0
    while at < len(tokens):
        token = tokens[at]
        text = token.group()
        group = token.lastgroup
        at += 1
        if group == "cast":
            written, at = _type_text(tokens, at, sql)
            while kinds and kinds[-1] == "space":
                kinds.pop()
                pieces.pop()
            start = _operand_start(kinds, pieces, sql)
            target = _googlesql_type(written)
            if kinds[start] == "param" and start == len(pieces) - 1:
                number = param_of.pop(start)
                bare = _googlesql_type(written, bare=True)
                cast_types.setdefault(number, bare)
                if target == bare:
                    kinds[start] = "typed_param"
                    continue
            operand = "".join(pieces[start:])
            del pieces[start:], kinds[start:]
            pieces.append(f"CAST({operand} AS {target})")
            kinds.append("expr")
        elif group == "n":
            number = int(token.group("n"))
            if number in untyped_nulls:
                pieces.append("NULL")
                kinds.append("null")
            else:
                param_of[len(pieces)] = number
                pieces.append(f"@{parameter_name(number)}")
                kinds.append("param")
        elif group == "word" and text.lower() in ("any", "all") and _quantified(tokens, at, pieces, kinds, sql):
            continue
        elif group in ("word", "number", "space"):
            pieces.append(text)
            kinds.append(group)
        elif group == "other":
            if text == "#":
                raise ValueError(
                    f"a # outside a literal is a comment to BigQuery, which would drop the rest of its line: {sql!r}"
                )
            pieces.append(text)
            kinds.append("other")
        elif text.startswith(("--", "/*")):
            pieces.append(text)
            kinds.append("space")
        elif text.startswith('"'):
            pieces.append(quoted_name(text[1:-1].replace('""', '"')))
            kinds.append("name")
        else:
            pieces.append(_literal(text))
            kinds.append("literal")
    return _Translated("".join(pieces), MappingProxyType(cast_types))
