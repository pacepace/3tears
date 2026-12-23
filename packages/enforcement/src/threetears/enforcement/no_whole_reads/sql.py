"""what one SQL statement reads or writes whole: the text half of the no-whole-reads rule.

A statement is judged from its text alone, each placeholder of an f-string read as ``{}`` (``{pk}`` when the code
names it the key: ``{pk}``, ``{key_column}``, ``{primary_key}``). Every ``SELECT`` in it (a subquery, a part of a
``UNION``, the read of an ``INSERT ... SELECT``) is judged on its own level, and so is every ``UPDATE`` and
``DELETE``: the relations its ``FROM`` and ``JOIN`` name, the predicates its ``WHERE`` and ``ON`` hold, and whether
it aggregates. A relation is a data table unless it is a catalog, a CTE of the statement, a function
(``unnest($1)``, ``read_parquet(...)``) or a subquery.

**Keyed means keyed.** A read of a data table is keyed only when one of these holds, judged against the table's
declared key and indexes (:mod:`threetears.enforcement.no_whole_reads.schema`):

- **(a) its key:** its bound equality, ``IN`` or ``= ANY`` predicates cover a leading prefix of the table's primary
  key (or of a declared ``UNIQUE``) that reaches past its tenant and partition columns (``row_scope``,
  ``customer_id``, a ``partition=True`` column, a collection's ``tenant_column``), or all of it; a tenant alone is
  every row of the tenant, keyed only as a keyset page (c). A bound value is a placeholder (``$1``, ``%s``, ``%(name)s``, ``?``, ``:name``), an interpolation, a literal,
  a subquery (judged on its own level), a column of an outer row (a correlated subquery), or a column of a relation
  that is itself keyed or bound (``JOIN unnest($1) k ON t.id = k.id``, a join to a CTE seeded by a bound key);
- **(b) an index declared for it** (where ``col @> $1`` and ``col IS NULL`` count as equalities too, through the
  index only): those predicates cover the leading column of an index whose ``purpose`` names
  the function (or SQL constant) the statement is written in;
- **(c) a keyset page:** ordered by the next key column after a bound key prefix, its only other predicate a range
  on that column, and a ``LIMIT``.

A filter on anything else (a status, a kind, a flag, a type, a timestamp without the key) is a whole read with a
filter: ``non-key-where``. A table whose schema is declared nowhere has no known key, so a predicate on it proves
nothing: ``unknown-schema``. A ``LIMIT 1`` with no predicate and no order reads one row and passes.

Kinds, each the start of a finding's symbol:

- ``whole-select``: a read of a data table with no predicate, or ordered by no key under its ``LIMIT``;
- ``whole-aggregate``: ``count``, ``GROUP BY``, ``DISTINCT``, a sum or a fingerprint over a data table it does not
  read by key;
- ``unbound-where``: a ``WHERE`` that holds no bound value;
- ``non-key-where``: a ``WHERE`` with bound values, none of them a key (a), purposed index (b) or keyset page (c);
- ``unknown-schema``: a predicate on a table whose key the walk cannot find;
- ``unknown-predicate``: a predicate interpolated at run time (``FROM t {where}``, ``WHERE {}``) the walk cannot
  see, on a read nothing it can see keys; or a FROM item or CTE body that is only an interpolation the walk did not
  resolve (``FROM ({sub}) AS d``, ``x AS ({helper()})``), whose rows no level sees: a read the rule cannot judge is
  never a pass;
- ``truncate``, ``whole-delete``, ``whole-update``: a write to every row;
- ``whole-maintenance``: ``ANALYZE`` / ``VACUUM`` of a table, which reads it whole;
- ``whole-copy-out``: ``COPY <table> TO``.

A ``SELECT ... FROM <table>`` with nothing after the table is a *head* (:data:`HEAD`): the caller adds the
predicate (a keyset pager does), so a head is judged where it is run, not where it is written. A FROM item or CTE body
that is only an interpolation (``FROM ({sub}) AS d``) is ``unknown-predicate`` unless the walk wrote
:data:`JUDGED_STATEMENT` (a builder's statement, judged where it is written) or :data:`CALLER_JUDGED` (a parameter's
text, judged where the caller writes it, a lone fragment where it is handed to the call) for it. Text interpolated
between a table and its clauses (``FROM t {where}``), or a whole predicate that is one interpolation, may or may not
hold the key: unless what the walk can see keys the read, it is ``unknown-predicate``. An interpolated conjunct beside
what the walk sees counts only as a whole conjunct in its own parentheses (``k = $1 AND ({extra})``, ``NOT
({extra})``): written bare (``AND {extra}``, ``NOT {extra}``), inside parentheses it shares (``(a = $2 AND
{extra})``), in one branch of an ``OR`` (``({extra}) OR x``), or fused into a predicate rather than all of one side
of its comparison (``k = $1 {extra}``, ``{extra} IS TRUE``, ``NOT NOT {extra}``, ``{a}{b}``), its text may hold a
top-level ``OR`` that unbinds the rest, so nothing beside it keys the read and it is ``unknown-predicate`` (Pace's
ruling 2026-11-21). An interpolated column, value or name (``{col} = $1``, ``k = {value}``, ``t.{col}``) is no
predicate. A static input read whole by its ``source_change_read(unit=...)`` mark stays admitted: no ``OR`` widens a
read already whole. For the same reason a visible top-level ``OR`` makes its level one disjunction (SQL binds ``AND``
first): ``k = $1 AND x = $2 OR flag = $3`` is keyed only when every branch is. An interpolation
the code names as the key (``{pk_predicate}``) binds the key; the walk resolves a placeholder to a string the function
binds once (``where = "WHERE id = $1"``), so a predicate built that way is judged as written.
"""

from __future__ import annotations

import re
from collections.abc import Callable, Iterable, Sequence
from dataclasses import dataclass, field, replace
from typing import Final

from threetears.enforcement.no_whole_reads.partitioned import bounded_table
from threetears.enforcement.no_whole_reads.placeholders import without_hidden_dollars
from threetears.enforcement.no_whole_reads.schema import (
    COPY_PREFIX,
    MIN_REASON,
    NEAREST_METHODS,
    SPATIAL_METHODS,
    TENANT_COLUMNS,
    _DeclaredTable,
    SchemaCatalog,
    bare_table,
    collated,
    expression_key,
    purposes,
)

__all__ = [
    "CALLER_JUDGED",
    "HEAD",
    "JUDGED_STATEMENT",
    "condition_shape",
    "KEYED_COUNT",
    "Reader",
    "data_relations",
    "holds_bare_interpolation",
    "is_sql",
    "judge_sql",
    "statement_shape",
]

#: the kind a bare ``SELECT ... FROM <table>`` is given: judged where it runs
HEAD: Final[str] = "head"

#: the kind a count or fingerprint narrowed by a key is given: a verification scan of the key's rows, judged only in
#: the code a repo names as load code (``verify-aggregate``)
KEYED_COUNT: Final[str] = "keyed-count"

#: a SQLite table's implicit key: the rowid its b-tree is stored by (an L1 cache's tables)
ROWID: Final[str] = "rowid"

#: the column an interpolation the code names as the key stands for (``{pk}``, ``{key_column}``)
PK_TOKEN: Final[str] = "{pk}"

#: a count or a fingerprint: the shapes of re-verifying data by scanning it
_VERIFY: Final[re.Pattern[str]] = re.compile(
    r"\b(?:count|md5|sha256|hashtext|bit_xor|string_agg|checksum|fingerprint\w*)\s*\(", re.IGNORECASE
)

_BLOCK_COMMENT: Final[re.Pattern[str]] = re.compile(r"/\*.*?\*/", re.DOTALL)
_LINE_COMMENT: Final[re.Pattern[str]] = re.compile(r"--[^\n]*")
_QUOTED: Final[re.Pattern[str]] = re.compile(r"'(?:[^']|'')*'")
_BRACED: Final[re.Pattern[str]] = re.compile(r"\{([^{}]*)\}")
_DOLLAR_BRACED: Final[re.Pattern[str]] = re.compile(r"\$\{[^{}]*\}")

#: the start of a statement: a verb, then the shape that verb has in SQL (so English prose is not SQL)
_STATEMENT: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?:"
    r"(?:WITH\b.*\bSELECT\b.*\bFROM\b)|(?:SELECT\b.+\bFROM\s)|(?:INSERT\s+(?:OR\s+\w+\s+)?INTO\s)|"
    r"(?:UPDATE\s+[\w.\"{}]+(?:\s+(?:AS\s+)?\w+)?\s+SET\s)|(?:DELETE\s+FROM\s)|(?:TRUNCATE\b)|(?:MERGE\s+INTO\s)|"
    r"(?:COPY\s)|(?:CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP\w*\s+)?(?:TABLE|VIEW)\b.*\bAS\b)|"
    r"(?:ANALYZE\b)|(?:VACUUM\b)"
    r")",
    re.IGNORECASE | re.DOTALL,
)

#: a data-modifying ``WITH`` that ends in a write and reads nothing at its top level (``WITH x AS (DELETE FROM t
#: RETURNING id) DELETE FROM u USING x ...``): read on the masked text, so the CTE bodies' own verbs are blanked, its
#: CTE list then an ``INSERT``, ``UPDATE`` or ``DELETE`` in the shape :data:`_STATEMENT` gives each. The write's
#: words are upper case, as a statement's verb is (``with care (some) delete from the list`` is prose). A ``WITH``
#: ending in a ``SELECT`` is :data:`_STATEMENT`'s
_WITH_WRITE: Final[re.Pattern[str]] = re.compile(
    r"^\s*(?i:WITH)\b.*\)\s*(?:"
    r"(?:INSERT\s+(?:OR\s+\w+\s+)?INTO\s)|(?:UPDATE\s+[\w.\"{}]+(?:\s+(?:AS\s+)?\w+)?\s+SET\s)|(?:DELETE\s+FROM\s)"
    r")",
    re.DOTALL,
)

_NAME: Final[str] = r"((?:\"[^\"]+\"|[\w{}]+)(?:\.(?:\"[^\"]+\"|[\w{}]+))*)"
_SELECT: Final[re.Pattern[str]] = re.compile(r"\bSELECT\b", re.IGNORECASE)
_SET_OPERATOR: Final[re.Pattern[str]] = re.compile(r"\b(UNION|INTERSECT|EXCEPT)\b", re.IGNORECASE)
#: a clause's ``FROM``, never the comparison ``IS [NOT] DISTINCT FROM`` (an expression's ``EXTRACT(x FROM y)`` sits in
#: parentheses, which a level's masked text blanks)
_FROM: Final[re.Pattern[str]] = re.compile(r"(?<!DISTINCT )\bFROM\b", re.IGNORECASE)
_WHERE: Final[re.Pattern[str]] = re.compile(r"\bWHERE\b", re.IGNORECASE)
_AFTER_WHERE: Final[re.Pattern[str]] = re.compile(
    r"\b(GROUP\s+BY|ORDER\s+BY|LIMIT|OFFSET|HAVING|WINDOW|RETURNING|FOR\s+(?:UPDATE|SHARE|NO\s+KEY)|ON\s+CONFLICT|"
    r"QUALIFY|FETCH\s+(?:FIRST|NEXT))\b",
    re.IGNORECASE,
)
#: where a ``FROM`` list ends
_FROM_END: Final[re.Pattern[str]] = re.compile(rf"\bWHERE\b|{_AFTER_WHERE.pattern}", re.IGNORECASE)
_LIMITED: Final[re.Pattern[str]] = re.compile(r"\b(LIMIT|FETCH\s+FIRST|FETCH\s+NEXT|TOP)\b", re.IGNORECASE)
#: a bounded probe's limit: one row, or a bound count (``LIMIT 1``, ``LIMIT $2``)
_LIMIT_ONE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:LIMIT\s+(?:1\b|\$\d+|%s|\?|:[A-Za-z_]\w*|\{\})|FETCH\s+(?:FIRST|NEXT)\s+1?\s*ROWS?\s+ONLY\b)", re.I
)
_ORDER_BY: Final[re.Pattern[str]] = re.compile(r"\bORDER\s+BY\b", re.IGNORECASE)
#: ``DISTINCT`` is the aggregate keyword, never the comparison ``IS [NOT] DISTINCT FROM`` (a null-safe pin)
_AGGREGATE: Final[re.Pattern[str]] = re.compile(
    r"\b(?:GROUP\s+BY|DISTINCT(?!\s+FROM\b))\b|\b(?:count|sum|avg|min|max|string_agg|array_agg|bit_xor|bit_or|md5|sha256|"
    r"hashtext|listagg|median|bool_and|bool_or|checksum|fingerprint\w*|approx_count_distinct)\s*\(",
    re.IGNORECASE,
)
_PLACEHOLDER: Final[re.Pattern[str]] = re.compile(r"\$\d+|%s|%\(\w+\)s|\?|(?<![:\w]):[A-Za-z_]\w*")
_INTERPOLATION: Final[re.Pattern[str]] = re.compile(r"\{(?:pk)?\}")

#: an interpolation the walk cannot see written as a whole conjunct with nothing around it (``{}``, ``NOT {}``)
_BARE_INTERPOLATION: Final[re.Pattern[str]] = re.compile(r"(?:NOT\s+)?\{\}", re.IGNORECASE)

#: the same in its own parentheses (``({})``, ``NOT ({})``): whatever text it holds stays inside them
_OWN_INTERPOLATION: Final[re.Pattern[str]] = re.compile(r"(?:NOT\s*)?\(\s*\{\}\s*\)", re.IGNORECASE)

#: what the walk writes for a placeholder it resolved to a statement judged where that statement is written (a
#: builder returning ``SELECT ...``, spliced as ``FROM ({helper()}) AS d`` or ``x AS ({helper()})``). Cleaned, it is an
#: interpolation like any other; only :func:`_unseen_bodies` tells it apart, so such a body is never unseen
JUDGED_STATEMENT: Final[str] = "{judged}"

#: what the walk writes for a whole parenthesised body whose text is its caller's (a parameter of the function, an
#: attribute of one, a ``str.join`` of pieces): a statement judged where the caller writes it, and a lone fragment
#: judged where it is handed to the call. Cleaned, an interpolation like any other; never unseen
CALLER_JUDGED: Final[str] = "{caller}"

#: every token the walk writes into a statement's text to mark how it read a placeholder. Source text arrives on the
#: same channel, so the walk escapes each one the code spells (``walker._unspelled_tokens``): a template's field name
#: never decides how its read is judged
WALK_TOKENS: Final[tuple[str, ...]] = (PK_TOKEN, JUDGED_STATEMENT, CALLER_JUDGED)

#: a parenthesised body holding only an interpolation, cleaned: a FROM item's or a CTE's whose text the walk never saw
_ONLY_INTERPOLATED: Final[re.Pattern[str]] = re.compile(r"\(\s*\{(?:pk)?\}\s*\)")
#: what opens a FROM item that is a parenthesised body besides ``FROM`` and a comma of a FROM list (``_LISTED``):
#: ``JOIN`` or ``LATERAL``
_ITEM_OPENED: Final[re.Pattern[str]] = re.compile(r"\b(?:JOIN|LATERAL)\s*$", re.IGNORECASE)
#: an operand compared in an explicit collation: ``<operand> COLLATE "C"``
_COLLATE: Final[re.Pattern[str]] = re.compile(r"(.+?)\s+COLLATE\s+(\"[^\"]+\"|\w+)", re.IGNORECASE | re.DOTALL)
#: a predicate no row passes: a part that only types a ``UNION``'s columns
_NO_ROWS: Final[re.Pattern[str]] = re.compile(r"WHERE\s+(?:1\s*=\s*0|FALSE)", re.IGNORECASE)
#: a shape probe: no row is read
_LIMIT_ZERO: Final[re.Pattern[str]] = re.compile(r"\bLIMIT\s+0\b", re.IGNORECASE)
#: a database's own catalog, never a table of rows: ``dbstat`` is SQLite's virtual table of a database's pages
#: (``threetears.core.cache.l1_sizes`` measures an L1's tables from it), bounded by the database as ``pg_class`` is
_CATALOG: Final[re.Pattern[str]] = re.compile(
    r"(?i)^\"?(pg_|information_schema|sqlite_|duckdb_|sys\.|svv_|stl_|stv_|svl_|pg_catalog|dual$|dbstat$|"
    r"generate_series|unnest|values$)"
)
_VIEW: Final[re.Pattern[str]] = re.compile(r"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP\w*\s+)?VIEW\b", re.I)
_CTE: Final[re.Pattern[str]] = re.compile(
    r"(?:\bWITH(?:\s+RECURSIVE)?|,)\s*(\"?[\w{}]+\"?)\s*(?:\([^()]*\)\s*)?AS\s*(?:NOT\s+)?(?:MATERIALIZED\s+)?\(",
    re.IGNORECASE,
)
_TRUNCATE: Final[re.Pattern[str]] = re.compile(rf"^\s*TRUNCATE\s+(?:TABLE\s+)?(?:ONLY\s+)?{_NAME}", re.I)
_DELETE: Final[re.Pattern[str]] = re.compile(rf"\bDELETE\s+FROM\s+(?:ONLY\s+)?{_NAME}", re.I)
_UPDATE: Final[re.Pattern[str]] = re.compile(
    rf"(?<!FOR )(?<!DO )\bUPDATE\s+(?:ONLY\s+)?{_NAME}(?:\s+(?:AS\s+)?(\w+))?\s+SET\b", re.I
)
_MAINTENANCE: Final[re.Pattern[str]] = re.compile(rf"^\s*(ANALYZE|VACUUM)(?:\s+\(?[A-Z, ]*\)?)?\s+{_NAME}", re.I)
#: the relation list a ``DELETE``'s ``USING`` or an ``UPDATE``'s ``FROM`` names, up to its ``WHERE`` or later clause
_WRITE_SOURCES: Final[re.Pattern[str]] = re.compile(
    r"\b(?:USING|(?<!DISTINCT )FROM)\b(.*?)(?=\bWHERE\b|\b(?:RETURNING|ORDER\s+BY|LIMIT)\b|$)", re.IGNORECASE
)
_COPY_OUT: Final[re.Pattern[str]] = re.compile(rf"^\s*COPY\s+{_NAME}(?:\s*\([^)]*\))?\s+TO\b", re.I)

#: a join keyword or a comma: where one item of a ``FROM`` list ends
_JOIN_SPLIT: Final[re.Pattern[str]] = re.compile(
    r"\b(?:NATURAL\s+)?(?:(?:LEFT|RIGHT|FULL)(?:\s+OUTER)?\s+|INNER\s+|CROSS\s+)?JOIN\b|,", re.IGNORECASE
)
#: words that end a relation, never its alias
_NOT_ALIAS: Final[frozenset[str]] = frozenset(
    {
        "ON", "USING", "WHERE", "JOIN", "LEFT", "RIGHT", "INNER", "CROSS", "FULL", "NATURAL", "OUTER", "GROUP",
        "ORDER", "LIMIT", "OFFSET", "HAVING", "WINDOW", "UNION", "INTERSECT", "EXCEPT", "RETURNING", "FOR", "SET",
        "TABLESAMPLE", "FETCH", "QUALIFY", "LATERAL", "WITH",
    }
)  # fmt: skip
#: the first comparison of a predicate: what it compares its column with
_COMPARISON: Final[re.Pattern[str]] = re.compile(
    r"->>?|#>>?|@>|<@|&&|<>|!=|>=|<=|=|>|<|\bNOT\s+IN\b|\bIN\b|\bNOT\s+BETWEEN\b|\bBETWEEN\b|\bIS\b|\bNOT\s+I?LIKE\b|"
    r"\bI?LIKE\b|\bSIMILAR\b|~",
    re.IGNORECASE,
)
#: the json operators that read a field of a column: an operand of a comparison, never the comparison
_JSON_FIELD_OPERATORS: Final[frozenset[str]] = frozenset({"->", "->>", "#>", "#>>"})
_COLUMN: Final[re.Pattern[str]] = re.compile(r"^(?:(\"[^\"]+\"|\w+)\s*\.\s*)?(\"[^\"]+\"|[A-Za-z_]\w*|\{pk\}|\{\})$")
_CAST: Final[re.Pattern[str]] = re.compile(r"::\s*[\w ]+(?:\(\d+(?:,\s*\d+)?\))?(?:\[\])*\s*$")
_VALUE_WORDS: Final[frozenset[str]] = frozenset({"TRUE", "FALSE", "NULL", "CURRENT_DATE", "CURRENT_TIMESTAMP"})


@dataclass(frozen=True)
class _SqlFinding:
    """one way a statement reads or writes whole.

    :ivar kind: the kind (module docstring), or :data:`HEAD`
    :ivar table: the relation, as written (``{}`` for an interpolated name)
    """

    kind: str
    table: str


def _never(_: str) -> bool:
    return False


@dataclass(frozen=True)
class Reader:
    """what a statement is judged against: the declared schema, and the names of the code it is written in.

    :ivar schema: every table's key and indexes
    :ivar names: ``<path>::<qualified name>`` of the function (or SQL constant) the statement is written in: an
        index whose ``purpose`` names one of them keys the read (b)
    :ivar transient: whether a relation is a change set being applied (a stage, rows registered from memory): it
        holds only the rows a change named, so a join on it is keyed
    :ivar stamps: the change-record stamps a ``source_change_read`` mark names: a read of a relation no declaration
        names, whose ``WHERE`` is exactly those stamps past bound marks, reads the source's own change record
    :ivar template: the template table (``TableSchema(name=<parameter>)``) of the module the statement is written in:
        a generic read there (``FROM {table}``) is judged against its keys and purposed indexes
    :ivar source_ids: the id columns a ``source_change_read`` mark names: such a read binding one of them to a bound
        set reads the ids the source's runs record named
    :ivar source_unit: whether the mark says ``unit="table"``: such a relation is a small static input read whole
        when the source's inputs record moved
    :ivar local: whether the statement runs on a local backend (``execute_query`` / ``execute_arrow``: DuckDB, SQLite),
        which hashes no index: no ``index-hashed-range`` is asked of what it reads
    :ivar view_keys: the keys every view the code the statement is written in builds declares, when that code is a
        declared view producer (``NoWholeReadsConfig.view_producers``): a ``CREATE VIEW`` there is judged by them
    :ivar ctes: the CTE names the code the statement is written in defines in its other statements (a fragment
        ``FROM stage0{}`` reads a CTE the function writes as ``WITH stage0 AS``), never a table the catalog knows
    :ivar stated: the statement judged, its literals kept (:func:`_stated`): what a partial index's literal predicate
        (``WHERE status = 'open'``) is matched against, the judged text holding every literal as ``'_'``
    :ivar partitioned: the tables a sound partition bound declares (``NoWholeReadsConfig.partition_bounds``,
        lower-case and bare, :mod:`~threetears.enforcement.no_whole_reads.partitioned`): each holds one partition's rows,
        so a read of one counts as keyed and keys what joins it by key, as bound rows do; the judge still reports the
        read the bound let through, naming that one table, and goes on to the statement's other relations
    """

    schema: SchemaCatalog = field(default_factory=SchemaCatalog)
    names: frozenset[str] = frozenset()
    transient: Callable[[str], bool] = _never
    ctes: frozenset[str] = frozenset()
    stamps: frozenset[str] = frozenset()
    template: _DeclaredTable | None = None
    source_ids: frozenset[str] = frozenset()
    source_unit: bool = False
    view_keys: tuple[tuple[str, ...], ...] = ()
    local: bool = False
    stated: str = ""
    partitioned: frozenset[str] = frozenset()


def _partition_bounded(relation: _Relation, reader: Reader) -> bool:
    """whether a relation is a data table a sound partition bound declares (:attr:`Reader.partitioned`).

    :param relation: the relation
    :ptype relation: _Relation
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: whether it is
    :rtype: bool
    """
    return relation.kind == "data" and bounded_table(relation.name, reader.partitioned) is not None


def _unbounded(level: _Level, reader: Reader, judged: tuple[list[bool], list[bool]]) -> tuple[list[bool], list[bool]]:
    """a level's relations judged as if no partition bound held: which are read by key on their own. The same as
    ``judged`` when the level reads no bounded table.

    :param level: the level
    :ptype level: _Level
    :param reader: the judgement's context
    :ptype reader: Reader
    :param judged: :func:`_keyed` of the level under the bounds
    :ptype judged: tuple[list[bool], list[bool]]
    :return: ``(keyed, known)``, one flag each per relation
    :rtype: tuple[list[bool], list[bool]]
    """
    if not any(_partition_bounded(relation, reader) for relation in level.relations):
        return judged
    return _keyed(level, replace(reader, partitioned=frozenset()))


def _interpolation(match: re.Match[str]) -> str:
    """an interpolation as the rule reads it: the walk's own key token (written only for a column that flows from a
    declared key source, :mod:`.keys`) stays the key; any other, whatever it is named, is ``{}``."""
    return PK_TOKEN if match.group(0) == PK_TOKEN else "{}"


def _clean(sql: str) -> str:
    """the statement without comments, each quoted literal as ``'_'``, each interpolation as ``{}`` (or ``{pk}``
    when it names the key), on one line.

    :param sql: the text
    :ptype sql: str
    :return: the cleaned text
    :rtype: str
    """
    text = _LINE_COMMENT.sub(" ", _BLOCK_COMMENT.sub(" ", sql))
    # ``${len(params)}`` renders a bind placeholder ``$N``: a bound parameter, not interpolated text
    text = _DOLLAR_BRACED.sub("$9", _QUOTED.sub("'_'", text))
    return " ".join(_BRACED.sub(_interpolation, text).split())


def is_sql(text: str, *, run: bool = False) -> bool:
    """whether ``text`` starts as a SQL statement this rule judges: its verb upper case (``select`` and ``with`` may be
    lower case; ``Select ...`` and ``delete from ...`` are prose) and the shape that verb has in SQL. A query written
    in parentheses is a statement when more follows its parentheses (``(SELECT ...) UNION (SELECT ...)``, ``(SELECT
    ...) ORDER BY k LIMIT 9``), or when ``run`` says the text is run as written (``conn.execute("((SELECT ...))")``);
    one group alone, or with an alias, is otherwise a fragment another statement splices in (a scalar subquery, a
    derived table's body), judged where that statement is.

    :param text: the text
    :ptype text: str
    :param run: whether the text is run as written, by the call it is handed to
    :ptype run: bool
    :return: whether it does
    :rtype: bool
    """
    cleaned = _clean(text)
    opened = _first_query(cleaned)
    verb = opened.split(" ", 1)[0] if opened else ""
    cased = verb.isupper() or (verb.islower() and verb in {"select", "with"})
    # only a query may be written in parentheses
    query = opened is cleaned or (verb.upper() in {"SELECT", "WITH"} and (run or not _one_group(cleaned)))
    return cased and query and (_STATEMENT.match(opened) is not None or _WITH_WRITE.match(_mask(opened)) is not None)


def _one_group(text: str) -> bool:
    """whether text opening with a parenthesis is that one group alone, or with an alias: an expression (a scalar
    subquery, a derived table's body), not a statement.

    :param text: cleaned SQL opening with ``(``
    :ptype text: str
    :return: whether it is
    :rtype: bool
    """
    body = text.lstrip()
    depth = 0
    close = len(body)
    for index, char in enumerate(body):
        depth += {"(": 1, ")": -1}.get(char, 0)
        if depth == 0:
            close = index
            break
    return re.fullmatch(r"(?:(?:AS\s+)?(?:\"[^\"]+\"|\w+))?\s*;?", body[close + 1 :].strip(), re.IGNORECASE) is not None


def _first_query(text: str) -> str:
    """the statement's first query with every parenthesis wrapping it taken off: ``(SELECT a FROM t) UNION (...)`` is
    judged as ``SELECT a FROM t`` is classified, ``((SELECT ...))`` as its ``SELECT``. The text itself when it opens
    with no parenthesis.

    :param text: cleaned SQL
    :ptype text: str
    :return: the first query, or ``text``
    :rtype: str
    """
    opened = text
    while opened.lstrip().startswith("("):
        body = opened.lstrip()
        depth = 0
        close = len(body)
        for index, char in enumerate(body):
            depth += {"(": 1, ")": -1}.get(char, 0)
            if depth == 0:
                close = index
                break
        opened = body[1:close].strip()
    return opened


def _statement_start(text: str) -> int:
    """where a statement that is a bare read starts its ``SELECT``: 0 when it starts ``SELECT``, else -1 (a write's
    read, or a ``WITH``'s, is never a head).

    :param text: cleaned SQL
    :ptype text: str
    :return: the index
    :rtype: int
    """
    return 0 if re.match(r"SELECT\b", text, re.IGNORECASE) is not None else -1


def _depths(text: str) -> list[int]:
    """each character's parenthesis depth (an opening parenthesis is at its outer depth).

    :param text: cleaned SQL
    :ptype text: str
    :return: one depth per character
    :rtype: list[int]
    """
    depths: list[int] = []
    depth = 0
    for char in text:
        if char == ")":
            depth = max(0, depth - 1)
        depths.append(depth)
        if char == "(":
            depth += 1
    return depths


def _own_level(text: str, depths: list[int], start: int, depth: int) -> tuple[int, str]:
    """the end of the clause starting at ``start``, and its text with every deeper level blanked.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param start: where the clause starts
    :ptype start: int
    :param depth: its depth
    :ptype depth: int
    :return: ``(end, masked)``: the clause is ``text[start:end]``; ``masked`` is it with deeper text as spaces
    :rtype: tuple[int, str]
    """
    end = len(text)
    for index in range(start + 1, len(text)):
        if depths[index] < depth:
            end = index
            break
    masked = "".join(char if depths[start + offset] <= depth else " " for offset, char in enumerate(text[start:end]))
    operator = _SET_OPERATOR.search(masked)
    if operator is not None:
        end = start + operator.start()
        masked = masked[: operator.start()]
    return end, masked


def _mask(text: str) -> str:
    """``text`` with everything inside parentheses blanked (the parentheses kept), so a split sees one level.

    :param text: a piece of cleaned SQL
    :ptype text: str
    :return: the masked text, the same length
    :rtype: str
    """
    out: list[str] = []
    depth = 0
    for char in text:
        if char == ")":
            depth = max(0, depth - 1)
        out.append(char if depth == 0 else " ")
        if char == "(":
            depth += 1
    return "".join(out)


def _unwrap(text: str) -> str:
    """``text`` without parentheses that enclose all of it.

    :param text: a predicate
    :ptype text: str
    :return: it unwrapped
    :rtype: str
    """
    stripped = text.strip()
    while stripped.startswith("(") and stripped.endswith(")") and _mask(stripped).count("(") == 1:
        stripped = stripped[1:-1].strip()
    return stripped


def _split(text: str, pattern: re.Pattern[str]) -> list[str]:
    """split ``text`` where ``pattern`` matches outside parentheses.

    :param text: a piece of cleaned SQL
    :ptype text: str
    :param pattern: the separator
    :ptype pattern: re.Pattern[str]
    :return: the parts
    :rtype: list[str]
    """
    masked = _mask(text)
    parts: list[str] = []
    last = 0
    for match in pattern.finditer(masked):
        parts.append(text[last : match.start()])
        last = match.end()
    parts.append(text[last:])
    return [part.strip() for part in parts if part.strip()]


_AND: Final[re.Pattern[str]] = re.compile(r"\bAND\b", re.IGNORECASE)
_OR: Final[re.Pattern[str]] = re.compile(r"\bOR\b", re.IGNORECASE)
_BETWEEN_AND: Final[re.Pattern[str]] = re.compile(r"(\bBETWEEN\s+\S+\s+)AND\b", re.IGNORECASE)


def _conjuncts(text: str) -> list[str]:
    """the predicates ``text`` ANDs together, nested parentheses of ANDs opened.

    SQL binds ``AND`` before ``OR``, so a level holding an ``OR`` of its own (``k = $1 AND x = $2 OR flag = $3``,
    read ``(k = $1 AND x = $2) OR flag = $3``) is one predicate, a disjunction: no single branch's key keys it.

    :param text: a ``WHERE`` or ``ON`` condition
    :ptype text: str
    :return: the predicates
    :rtype: list[str]
    """
    if len(_split(text, _OR)) > 1:
        return [text.strip()]
    found: list[str] = []
    for part in _split(_BETWEEN_AND.sub(r"\1_BETWEEN_AND_", text), _AND):
        part = part.replace("_BETWEEN_AND_", "AND")
        inner = _unwrap(part)
        if inner != part.strip() and len(_split(inner, _AND)) > 1 and len(_split(inner, _OR)) == 1:
            found.extend(_conjuncts(inner))
        elif inner != part.strip() and _BARE_INTERPOLATION.fullmatch(inner):
            # a whole conjunct in its own parentheses keeps them (``({})``): what tells it from a bare one
            found.append(f"({inner})")
        else:
            found.append(inner)
    return found


def _strip_cast(text: str) -> str:
    stripped = _unwrap(text)
    previous = None
    while previous != stripped:
        previous = stripped
        stripped = _unwrap(_CAST.sub("", stripped))
        cast = re.fullmatch(r"CAST\s*\((.*)\s+AS\s+[\w ]+(?:\[\])*\)", stripped, re.IGNORECASE)
        if cast is not None:
            stripped = cast.group(1).strip()
    return stripped


def _column(text: str) -> tuple[str, str] | None:
    """the column an operand is: ``(qualifier, column)``, the qualifier empty when there is none. A column compared in
    an explicit collation (``name COLLATE "C"``) is ``name collate "c"``: only an index on the column in that same
    collation serves it (:func:`~threetears.enforcement.no_whole_reads.schema.collated`).

    :param text: an operand
    :ptype text: str
    :return: it, or None when it is a value or an expression
    :rtype: tuple[str, str] | None
    """
    stripped = _strip_cast(text)
    collation = _COLLATE.fullmatch(stripped)
    if collation is not None:
        inner = _column(collation.group(1))
        if inner is None and _row_expression(collation.group(1)):
            # an expression of the row in that collation (``lower(name) COLLATE "C"``): keyed as the expression,
            # collated, as the index item holding it is (schema._column_of)
            return "", collated(expression_key(_unwrap(collation.group(1).strip())), collation.group(2))
        return None if inner is None else (inner[0], collated(inner[1], collation.group(2)))
    match = _COLUMN.match(stripped)
    if match is None:
        return None
    column = match.group(2).strip('"')
    if column.upper() in _VALUE_WORDS or (column == "{}" and match.group(1) is None):
        return None
    return (match.group(1) or "").strip('"').lower(), column.lower()


def _row(text: str) -> list[tuple[str, str]] | None:
    """the columns a row operand ``(a, b)`` is.

    :param text: an operand
    :ptype text: str
    :return: them, or None when it is no row of columns
    :rtype: list[tuple[str, str]] | None
    """
    stripped = text.strip()
    if not (stripped.startswith("(") and stripped.endswith(")")):
        return None
    parts = _split(stripped[1:-1], re.compile(","))
    columns = [_column(part) for part in parts]
    return [column for column in columns if column is not None] if len(parts) > 1 and all(columns) else None


def _bound_value(text: str) -> bool:
    """whether an operand is a bound value: placeholders, interpolations, literals and functions of them, or a
    subquery (judged on its own level).

    :param text: an operand
    :ptype text: str
    :return: whether it is
    :rtype: bool
    """
    stripped = text.strip()
    if _SELECT.search(stripped) is not None:
        return True
    if not (
        _PLACEHOLDER.search(without_hidden_dollars(stripped))
        or _INTERPOLATION.search(stripped)
        or "'_'" in stripped
        or re.search(r"(?<![\w.])-?\d", stripped)
        or re.search(r"\b(?:TRUE|FALSE)\b", stripped, re.IGNORECASE)
    ):
        return False
    rest = _PLACEHOLDER.sub(" ", _INTERPOLATION.sub(" ", without_hidden_dollars(stripped).replace("'_'", " ")))
    # a cast to any type, a schema's own included (``$1::text::public.vector``)
    rest = re.sub(r"::\s*(?:\w+\.)?[\w ]+(?:\[\])*", " ", rest)
    rest = re.sub(r"\bAS\s+\w+(?:\[\])*", " ", rest, flags=re.IGNORECASE)
    rest = re.sub(r"\b\w+\s*\(", "(", rest)
    rest = re.sub(r"\b(?:ARRAY|ANY|TRUE|FALSE|NULL|INTERVAL)\b", " ", rest, flags=re.IGNORECASE)
    rest = re.sub(r"(?<![\w.])-?\d+(?:\.\d+)?(?:e-?\d+)?", " ", rest)
    return re.search(r"[A-Za-z_]", rest) is None


def _side(operand: str, lower: bool) -> str:
    """the side of a range a bound operand closes, when a placeholder or interpolation binds it: ``lo`` or ``hi``;
    empty for a literal (``name >= ''`` closes nothing a caller chose).

    :param operand: the bound operand
    :ptype operand: str
    :param lower: whether it is the range's lower bound
    :ptype lower: bool
    :return: the side, or empty
    :rtype: str
    """
    placed = (
        _PLACEHOLDER.search(without_hidden_dollars(operand)) is not None or _INTERPOLATION.search(operand) is not None
    )
    return ("lo" if lower else "hi") if placed else ""


def _bounded(atoms: Iterable[_Atom]) -> set[str]:
    """the columns a set of range atoms closes on both sides by bound values.

    :param atoms: the atoms
    :ptype atoms: Iterable[_Atom]
    :return: the columns
    :rtype: set[str]
    """
    sides: dict[str, set[str]] = {}
    for atom in atoms:
        if atom.kind == "range" and atom.side:
            sides.setdefault(atom.column[1], set()).update({"lo", "hi"} if atom.side == "both" else {atom.side})
    return {column for column, closed in sides.items() if closed == {"lo", "hi"}}


def _literal_list(parts: list[str]) -> bool:
    """whether an ``IN`` list is two or more literals and nothing bound: a fixed set of categories, not keys.

    :param parts: the list's items
    :ptype parts: list[str]
    :return: whether it is
    :rtype: bool
    """
    return len(parts) > 1 and all(re.fullmatch(r"'_'|-?\d+(?:\.\d+)?", _strip_cast(part)) for part in parts)


def _literal_array(operand: str) -> bool:
    """whether ``= ANY(ARRAY['a', 'b'])`` lists literals only.

    :param operand: the right side of an equality
    :ptype operand: str
    :return: whether it is
    :rtype: bool
    """
    match = re.fullmatch(r"ANY\s*\(\s*ARRAY\s*\[(.*)\]\s*(?:::[\w\[\] ]+)?\)", operand.strip(), re.IGNORECASE)
    return match is not None and _literal_list(_split(match.group(1), re.compile(",")))


@dataclass(frozen=True)
class _Atom:
    """one predicate, as the key judgement reads it.

    :ivar kind: ``eq`` (a column equals a bound value), ``range`` (a column against a bound bound), ``join`` (a
        column equals another column), ``either`` (an ``OR`` of branches each binding columns: ``branches``),
        ``filter`` (anything else), ``unseen`` (an interpolation the walk cannot see)
    :ivar column: the column, ``(qualifier, name)``
    :ivar other: the other column of a join
    :ivar bound: whether the predicate holds a bound value at all
    :ivar branches: an ``either``'s branches, each the atoms it binds
    :ivar side: a range's side bound by a placeholder or interpolation
    :ivar bare: an ``unseen`` interpolation not written as a whole conjunct in its own parentheses (``AND {}``,
        ``NOT {}``, ``(a = 1 AND {})``, ``({}) OR x``): its text may hold a top-level ``OR`` that unbinds every
        other predicate, so nothing beside it keys the read
    """

    kind: str
    column: tuple[str, str] = ("", "")
    other: tuple[str, str] = ("", "")
    bound: bool = False
    branches: tuple[tuple[_Atom, ...], ...] = ()
    #: a range's bound side by a placeholder or interpolation: ``lo``, ``hi``, ``both`` (``BETWEEN``); empty for a
    #: literal bound or any other kind
    side: str = ""
    bare: bool = False


def _is_null(atom: _Atom) -> bool:
    """whether ``atom`` is a column's ``IS NULL`` (read as an equality to NULL, never a bound value).

    :param atom: the atom
    :ptype atom: _Atom
    :return: whether it is
    :rtype: bool
    """
    return atom.kind == "contains" and not atom.bound


def _row_expression(text: str) -> bool:
    """whether ``text`` is an expression of the row's columns an expression index can hold: a function of them
    (``lower(name)``) or a json field of one (``metadata->>'pod'``), with no bound value of its own.

    :param text: one side of a comparison
    :ptype text: str
    :return: whether it is
    :rtype: bool
    """
    shaped = (
        re.search(r"[A-Za-z_]\w*\s*\(", text) is not None or re.search(r"[A-Za-z_\"]\s*(?:->>?|#>>?)", text) is not None
    )
    return shaped and not _bound_value(text)


#: an interpolation that is part of a name (``{}.id``, ``t.{}``, ``"{}"``, ``x_{}``): a relation or a column, never
#: a predicate
_NAMED_INTERPOLATION: Final[re.Pattern[str]] = re.compile(r"(?<=[\w.\"])\{\}|\{\}(?=[\w.\"])")
#: an interpolation that is all of one side of a comparison, cast or not (``{} = $1``, ``k = {}::uuid``)
_OPERAND_INTERPOLATION: Final[re.Pattern[str]] = re.compile(r"\{\}(?:\s*::\s*[\w ]+(?:\[\])*)*")
#: a truth test (``IS TRUE``, ``IS NOT UNKNOWN``): its operand is itself a predicate
_TRUTH_TEST: Final[re.Pattern[str]] = re.compile(r"(?:NOT\s+)?(?:TRUE|FALSE|UNKNOWN)", re.IGNORECASE)


def _fused_interpolation(text: str) -> bool:
    """whether one predicate (holding no ``OR`` of its own) has an interpolation at its own level that is neither a
    name nor all of one side of its comparison: fused into it (``k = $1 {}``, ``{} IS TRUE``, ``NOT NOT {}``,
    ``{}{}``), so its text may hold a top-level ``OR`` that unbinds every other predicate (Pace 2026-11-21).

    :param text: the predicate, unwrapped
    :ptype text: str
    :return: whether it does
    :rtype: bool
    """
    # a name's interpolation as a same-length name, so the operator and the sides keep their places
    masked = _NAMED_INTERPOLATION.sub("_n", _mask(text))
    if "{}" not in masked:
        return False
    operator = next(
        (found for found in _COMPARISON.finditer(masked) if found.group(0) not in _JSON_FIELD_OPERATORS), None
    )
    if operator is None:
        return True
    op = " ".join(operator.group(0).upper().split())
    left, right = masked[: operator.start()].strip(), masked[operator.end() :].strip()
    if op == "IS" and _TRUTH_TEST.fullmatch(right) is not None:
        # ``{} IS TRUE``: the interpolation is the predicate tested
        return "{}" in left
    sides = [left, *re.split(r"\bAND\b", right, flags=re.IGNORECASE)] if op.endswith("BETWEEN") else [left, right]
    return any("{}" in side and _OPERAND_INTERPOLATION.fullmatch(side.strip()) is None for side in sides)


def _atoms(predicate: str) -> list[_Atom]:
    """what one predicate binds.

    :param predicate: one conjunct
    :ptype predicate: str
    :return: its atoms
    :rtype: list[_Atom]
    """
    written = predicate.strip()
    text = _unwrap(predicate)
    if _OWN_INTERPOLATION.fullmatch(written) or _OWN_INTERPOLATION.fullmatch(text):
        # an interpolation that is a whole conjunct in its own parentheses (``({})``, ``NOT ({})``): whatever its
        # text, it stays inside them, a narrowing the walk cannot see
        return [_Atom("unseen")]
    bound = (
        _PLACEHOLDER.search(without_hidden_dollars(text)) is not None
        or _INTERPOLATION.search(text) is not None
        or "'_'" in text
    )
    bound = bound or re.search(r"=\s*-?\d|\b(?:TRUE|FALSE)\b", text, re.IGNORECASE) is not None
    if text == PK_TOKEN:
        # a predicate the code names as the key (``WHERE {pk_predicate}``): the read is by the table's key
        return [_Atom("eq", ("", PK_TOKEN), bound=True)]
    if _INTERPOLATION.fullmatch(text) or re.fullmatch(r"(?:NOT\s+)?\{(?:pk)?\}", text, re.IGNORECASE):
        # written bare (``AND {}``, ``NOT {}``): its text may hold a top-level OR (Pace 2026-11-21)
        return [_Atom("unseen", bare=_BARE_INTERPOLATION.fullmatch(text) is not None)]
    masked = _mask(text)
    branches = _split(text, _OR)
    if len(branches) > 1:
        # ``k = $1 OR k = $2``: every branch binds the same column, so the read is by those keys
        each = [[atom for part in _conjuncts(branch) for atom in _atoms(part)] for branch in branches]
        if any(atom.kind == "unseen" for atoms in each for atom in atoms):
            # an interpolation in one branch of an OR (``({}) OR x``) is not a whole conjunct in its own parentheses
            return [_Atom("unseen", bare=True)]
        columns = {atoms[0].column for atoms in each if len(atoms) == 1 and atoms[0].kind == "eq"}
        if len(columns) == 1 and all(len(atoms) == 1 and atoms[0].kind == "eq" for atoms in each):
            return [_Atom("eq", columns.pop(), bound=True)]
        clamp = all(len(atoms) == 1 and (atoms[0].kind == "eq" or _is_null(atoms[0])) for atoms in each)
        if clamp and len(columns) == 1 and {atoms[0].column for atoms in each} == columns:
            # ``col IS NULL OR col = $1`` (a tenant clamp: the platform's rows and one customer's): the column pinned
            # to two values, two seeks of an index it leads
            return [_Atom("eq", columns.pop(), bound=True)]
        if all(atoms and all(atom.kind in {"eq", "range", "join"} for atom in atoms) for atoms in each):
            # ``a = ANY($1) OR b = ANY($1)``: keyed when every branch keys the read by its own index or key; a branch
            # equal to an outer row's column (``t.x = d.y``) binds as an equality where that row is read by key
            return [_Atom("either", bound=True, branches=tuple(tuple(atoms) for atoms in each))]
        return [_Atom("filter", bound=bound)]
    if _fused_interpolation(text):
        # an interpolation fused into the predicate (``k = $1 {}``, ``{} IS TRUE``, ``NOT NOT {}``): bare as a
        # conjunct of its own is (Pace 2026-11-21)
        return [_Atom("unseen", bare=True)]
    if re.match(r"\s*(?:NOT\b|EXISTS\b)", masked, re.IGNORECASE):
        return [_Atom("filter", bound=bound)]
    # a json field of a column (``metadata->>'pod'``) is an operand, not the comparison: the comparison is the first
    # operator after it
    operator = next(
        (found for found in _COMPARISON.finditer(masked) if found.group(0) not in _JSON_FIELD_OPERATORS), None
    )
    if operator is None:
        return [_Atom("filter", bound=bound)]
    left, right = text[: operator.start()].strip(), text[operator.end() :].strip()
    op = " ".join(operator.group(0).upper().split())
    atoms: list[_Atom] = []
    if op == "=":
        lcol, rcol = _column(left), _column(right)
        lrow = _row(left)
        if lcol and rcol:
            atoms.append(_Atom("join", lcol, rcol, bound))
        elif lcol and _literal_array(right):
            atoms.append(_Atom("filter", bound=True))
        elif lcol and _bound_value(right):
            atoms.append(_Atom("eq", lcol, bound=True))
        elif rcol and _bound_value(left):
            atoms.append(_Atom("eq", rcol, bound=True))
        elif lrow and _bound_value(right):
            atoms.extend(_Atom("eq", column, bound=True) for column in lrow)
        elif _bound_value(right) and _row_expression(left):
            # an expression of the row (``replace(name, '.', '-') = ANY($1)``, ``metadata->>'pod' = $1``): an index on
            # that expression keys it
            atoms.append(_Atom("eq", ("", expression_key(left)), bound=True))
        elif lrow and _row(right):
            atoms.extend(_Atom("join", a, b, bound) for a, b in zip(lrow, _row(right) or [], strict=False))
    elif op == "IN":
        lcol, lrow = _column(left), _row(left)
        inner = _unwrap(right)
        parts = _split(inner, re.compile(","))
        if right.strip().startswith("(") and _literal_list(parts):
            # ``row_scope IN ('platform', 'customer')``: every value of a low-cardinality column, so every row
            atoms.append(_Atom("filter", bound=True))
        elif right.strip().startswith("(") and (_SELECT.match(inner) or all(_bound_value(part) for part in parts)):
            atoms.extend(_Atom("eq", column, bound=True) for column in ([lcol] if lcol else lrow or []))
    elif op == "@>":
        lcol = _column(left)
        if lcol and _bound_value(right):
            # containment keys a read only through an index whose purpose names it (b), never as a key (a)
            atoms.append(_Atom("contains", lcol, bound=True))
    elif op == "IS":
        lcol = _column(left)
        if lcol and lcol[1] == PK_TOKEN and re.fullmatch(r"NULL", right.strip(), re.IGNORECASE):
            # the declared key generic code names (``{pk}``, from a declared key source) pinned NULL: that key's null
            # bucket, keyed as a local copy's declared key IS NULL is (DuckDBBackend's null scope, coordinator
            # 2026-11-14); a btree index of the key serves IS NULL as an equality
            atoms.append(_Atom("eq", lcol, bound=True))
        elif lcol and re.fullmatch(r"NULL", right.strip(), re.IGNORECASE):
            # an index serves ``IS NULL`` as an equality: through a purposed index (b) only, never as a key (a)
            atoms.append(_Atom("contains", lcol, bound=False))
    elif op in {">", ">=", "<", "<="}:
        lcol, rcol, lrow = _column(left), _column(right), _row(left)
        lower = op.startswith(">")
        if lcol and _bound_value(right):
            atoms.append(_Atom("range", lcol, bound=True, side=_side(right, lower)))
        elif rcol and _bound_value(left):
            atoms.append(_Atom("range", rcol, bound=True, side=_side(left, not lower)))
        elif lrow and _bound_value(right):
            atoms.append(_Atom("range", lrow[0], bound=True))
        elif _bound_value(right) and _row_expression(left):
            # a page past a sort expression's value (``lower(name) > $1``): an index on that expression ranges it
            atoms.append(_Atom("range", ("", expression_key(left)), bound=True))
    elif op == "BETWEEN":
        lcol = _column(left)
        ends = re.split(r"\bAND\b", right, flags=re.IGNORECASE)
        if lcol and all(_bound_value(part) for part in ends):
            placed = len(ends) == 2 and all(_side(part, True) for part in ends)
            atoms.append(_Atom("range", lcol, bound=True, side="both" if placed else ""))
    return atoms or [_Atom("filter", bound=bound)]


def condition_shape(predicate: str) -> tuple[str, str] | None:
    """what one condition of a keyset listing binds: ``("eq", column)``, ``("range", column)``, or None for anything
    else (a filter, an interpolation the walk cannot see, several predicates).

    :param predicate: one condition, as written (placeholders as ``$n``)
    :ptype predicate: str
    :return: the shape
    :rtype: tuple[str, str] | None
    """
    parts = _conjuncts(_clean(predicate))
    atoms = _atoms(parts[0]) if len(parts) == 1 else []
    found: tuple[str, str] | None = None
    if len(atoms) == 1 and atoms[0].kind in {"eq", "range"}:
        found = (atoms[0].kind, atoms[0].column[1])
    return found


@dataclass
class _Relation:
    """one item of a ``FROM`` list.

    :ivar name: the relation as written
    :ivar alias: what the statement calls it (its name when it has no alias), lower-cased
    :ivar kind: ``data`` (a table), ``source`` (bound rows: a function of bound values, a bound CTE, a stage, a
        derived table), ``other`` (a catalog, an unbound CTE, a function of nothing bound)
    :ivar on: its ``ON`` condition
    :ivar using: its ``USING`` columns
    """

    name: str
    alias: str
    kind: str
    on: str = ""
    using: tuple[str, ...] = ()


def _relations(text: str, masked: str, ctes: set[str], bound_ctes: frozenset[str], reader: Reader) -> list[_Relation]:
    """the relations one ``FROM`` list (or ``USING`` list) names.

    :param text: the list, cleaned SQL
    :ptype text: str
    :param masked: the same span with deeper levels blanked
    :ptype masked: str
    :param ctes: the statement's CTE names
    :ptype ctes: set[str]
    :param bound_ctes: those seeded by a bound key
    :ptype bound_ctes: frozenset[str]
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: the relations, in order
    :rtype: list[_Relation]
    """
    relations: list[_Relation] = []
    last = 0
    pieces: list[tuple[int, int]] = []
    for match in _JOIN_SPLIT.finditer(masked):
        pieces.append((last, match.start()))
        last = match.end()
    pieces.append((last, len(masked)))
    for begin, end in pieces:
        item, shown = text[begin:end], masked[begin:end]
        head = re.match(rf"\s*(?:LATERAL\s+|ONLY\s+)?(\(|{_NAME})", shown, re.IGNORECASE)
        if head is None:
            continue
        after = head.end()
        if head.group(1) == "(":
            close = shown.find(")", after)
            close = len(shown) if close < 0 else close + 1
            body = item[head.start(1) : close]
            name, kind, after = body, "source", close
        else:
            name = head.group(2)
            bare = name.strip('"')
            if shown[after:].lstrip().startswith("("):
                opening = after + (len(shown[after:]) - len(shown[after:].lstrip()))
                close = shown.find(")", opening)
                close = len(shown) if close < 0 else close + 1
                args = item[opening:close]
                bound = (
                    _PLACEHOLDER.search(without_hidden_dollars(args)) is not None
                    or _INTERPOLATION.search(args) is not None
                )
                kind, after = ("source" if bound else "other"), close
            elif bare in bound_ctes or bare.lower() in bound_ctes:
                kind = "source"
            elif bare in ctes or bare.lower() in ctes or _CATALOG.match(name) is not None:
                kind = "other"
            elif bare.removesuffix("{}").lower() in reader.ctes and reader.schema.table(bare) is None:
                # a CTE another statement of the same function defines: its body is judged where it is written
                kind = "other"
            elif reader.transient(bare):
                kind = "source"
            elif reader.schema.outside(bare, reader.template):
                # a relation 3tears declares nothing of, when only those are data tables (a side database's)
                kind = "other"
            else:
                kind = "data"
        alias_match = re.match(r"\s*(?:AS\s+)?(\w+)", shown[after:], re.IGNORECASE)
        alias = name
        if alias_match is not None and alias_match.group(1).upper() not in _NOT_ALIAS:
            alias = alias_match.group(1)
        on_match = re.search(r"\bON\b", shown[after:], re.IGNORECASE)
        using_match = re.search(r"\bUSING\s*\(", shown[after:], re.IGNORECASE)
        on = item[after + on_match.end() :] if on_match is not None else ""
        using: tuple[str, ...] = ()
        if using_match is not None:
            opening = after + using_match.end() - 1
            close = item.find(")", opening)
            using = tuple(part.strip().strip('"').lower() for part in item[opening + 1 : close].split(","))
        relations.append(_Relation(name, alias.strip('"').lower(), kind, on, using))
    return relations


@dataclass
class _Level:
    """what one statement level reads, as the key judgement needs it.

    :ivar relations: its ``FROM`` / ``JOIN`` relations (or a write's target first)
    :ivar atoms: the atoms of its ``WHERE`` and every ``ON``
    :ivar where: its ``WHERE`` text, None when it has none
    :ivar order: the column it orders by first, ``(qualifier, name)``
    :ivar limited: whether a ``LIMIT`` bounds it
    :ivar outer: columns an outer ``WHERE`` binds, pushed into a derived table
    :ivar correlated: whether it is a subquery with an outer row (:func:`_has_outer_row`): in a predicate, a lone
        relation's column compared with an unqualified column it may not hold may be compared with the outer row's.
        Never a statement's top level, a derived table (``FROM (SELECT ...)``), a CTE's body, or a write: none has an
        outer row, so an unqualified column-to-column condition there is a join of its own relations, as an ``ON`` is
    :ivar nearest: the column it orders by a distance from first (``ORDER BY embedding <=> $1``), ``(qualifier,
        name)``: with a LIMIT, the k nearest rows, which an approximate-nearest-neighbour index of that column serves
    :ivar enclosing: for a subquery, whether the relation an outer row's qualifier names is read by key at the level
        enclosing it (None when no enclosing ``SELECT`` names it, as an ``UPDATE``'s target)
    :ivar orders: every column it orders by, in order, by name (an expression's place empty)
    """

    relations: list[_Relation]
    atoms: list[_Atom]
    where: str | None
    order: tuple[str, str] | None
    limited: bool
    outer: set[str] = field(default_factory=set)
    correlated: bool = False
    nearest: tuple[str, str] | None = None
    enclosing: Callable[[str], bool | None] | None = None
    orders: tuple[str, ...] = ()


def _owner(level: _Level, qualifier: str) -> list[int]:
    """the relations of a level a column's qualifier names (every data relation, for no qualifier).

    :param level: the level
    :ptype level: _Level
    :param qualifier: the qualifier, lower-cased, empty for none
    :ptype qualifier: str
    :return: the indexes of the relations it may belong to
    :rtype: list[int]
    """
    if qualifier:
        return [i for i, rel in enumerate(level.relations) if _answers(rel, qualifier)]
    data = [i for i, rel in enumerate(level.relations) if rel.kind == "data"]
    return data if data else list(range(len(level.relations)))


def _answers(relation: _Relation, qualifier: str) -> bool:
    """whether a column qualifier names a relation: an aliased relation answers only to its alias (``FROM memories g``:
    ``memories.x`` there is the outer row's), an unaliased one to its name, bare or schema-qualified.

    :param relation: the relation
    :ptype relation: _Relation
    :param qualifier: the qualifier, lower-cased
    :ptype qualifier: str
    :return: whether it does
    :rtype: bool
    """
    written = relation.name.lower().replace('"', "")
    if relation.alias != written:
        return qualifier == relation.alias
    return qualifier in {written, written.rsplit(".", 1)[-1]}


def _known(level: _Level, qualifier: str) -> bool:
    return not qualifier or bool(_owner(level, qualifier))


def _keys(
    table: str, reader: Reader
) -> tuple[list[tuple[str, ...]], list[tuple[str, tuple[str, ...]]], frozenset[str]]:
    """the keys a read of ``table`` may use: its primary keys, and its indexes whose purpose names the reader.

    :param table: the relation as written
    :ptype table: str
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: ``(keys, [(index name, columns)], tenant columns)``: the primary and unique keys; a table interpolated
        in generic code has the key the code names (``{pk}``)
    :rtype: tuple[list[tuple[str, ...]], list[tuple[str, tuple[str, ...]]], frozenset[str]]
    """
    declared = reader.schema.table(table) if bare_table(table) is not None else reader.template
    if declared is None and bare_table(table) is None:
        return [(PK_TOKEN,)], [], TENANT_COLUMNS
    if declared is None:
        return [], [], TENANT_COLUMNS
    purposed = [
        (index.name, index.columns)
        for index in declared.indexes.values()
        if index.columns and (reader.schema.discovering or set(purposes(index.purpose)) & reader.names)
    ]
    keys = [*declared.primary_keys, *declared.unique_keys]
    # a SQLite table's rowid is its own key (the b-tree it is stored in): a cap's trim ordered by it is a keyed range
    return (
        [*keys, *([(PK_TOKEN,), (ROWID,)] if keys else [])],
        purposed,
        TENANT_COLUMNS | declared.tenant_columns,
    )


def _outer_keyed(level: _Level, qualifier: str) -> bool:
    """whether an outer row a subquery's column names (``d.id`` in ``(SELECT count(*) FROM t WHERE t.d_id = d.id)``)
    is read by key where it is read: then the subquery reads by that row's key, one value per outer row. An outer row
    read whole binds nothing (each of every row's values is read). An outer row no enclosing ``SELECT`` reads (an
    ``UPDATE``'s target), or one of a table whose key the walk cannot find, is judged at its own statement.

    :param level: the subquery's level
    :ptype level: _Level
    :param qualifier: the outer row's qualifier, lower-cased
    :ptype qualifier: str
    :return: whether it binds
    :rtype: bool
    """
    if level.enclosing is None:
        return True
    keyed = level.enclosing(qualifier)
    return keyed is None or keyed


def _correlated_branches(level: _Level, atom: _Atom) -> _Atom:
    """an ``OR``'s branches with each correlated equality (``t.x = outer.y``, the outer row read by key) as an
    equality of this level's column; any other equality of two columns leaves the ``OR`` a filter.

    :param level: the level
    :ptype level: _Level
    :param atom: the ``either`` atom
    :ptype atom: _Atom
    :return: the atom, its branches binding only this level's columns, or a ``filter`` atom
    :rtype: _Atom
    """
    if not any(part.kind == "join" for branch in atom.branches for part in branch):
        return atom
    branches: list[tuple[_Atom, ...]] = []
    for branch in atom.branches:
        parts: list[_Atom] = []
        for part in branch:
            if part.kind != "join":
                parts.append(part)
                continue
            q, oq = part.column[0], part.other[0]
            mine, theirs = _owner(level, q), _owner(level, oq)
            if q and oq and mine and not theirs and _outer_keyed(level, oq):
                parts.append(_Atom("eq", part.column, bound=True))
            elif q and oq and theirs and not mine and _outer_keyed(level, q):
                parts.append(_Atom("eq", part.other, bound=True))
            else:
                return _Atom("filter", bound=atom.bound)
        branches.append(tuple(parts))
    return _Atom("either", bound=True, branches=tuple(branches))


def _enclosing_keyed(
    text: str,
    depths: list[int],
    start: int,
    ctes: set[str],
    bound_ctes: frozenset[str],
    reader: Reader,
    qualifier: str,
) -> bool | None:
    """whether the relation a subquery's outer qualifier names is read by key at the nearest enclosing ``SELECT``
    that names it.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param start: where the subquery's ``SELECT`` starts
    :ptype start: int
    :param ctes: the statement's CTE names
    :ptype ctes: set[str]
    :param bound_ctes: those seeded by a bound key
    :ptype bound_ctes: frozenset[str]
    :param reader: the judgement's context
    :ptype reader: Reader
    :param qualifier: the outer qualifier, lower-cased
    :ptype qualifier: str
    :return: whether it is keyed there; None when no enclosing ``SELECT`` names it, or names a table of no known key
    :rtype: bool | None
    """
    depth = depths[start]
    for match in reversed([found for found in _SELECT.finditer(text) if found.start() < start]):
        at = depths[match.start()]
        if at >= depth:
            continue
        end, masked = _own_level(text, depths, match.start(), at)
        if end <= start:
            continue
        level = _level(text, depths, match.start(), end, masked, ctes, bound_ctes, reader)
        if level is None:
            continue
        owners = [i for i, relation in enumerate(level.relations) if _answers(relation, qualifier)]
        if not owners:
            depth = at
            continue
        keyed, known = _keyed(level, reader)
        if not all(known[i] for i in owners):
            # an outer table whose key the walk cannot find is its own finding (``unknown-schema``): judged there
            return None
        return all(keyed[i] for i in owners)
    return None


def _known_schema(relation: _Relation, reader: Reader) -> bool:
    """whether a relation's schema is known: declared with a key. Generic code over an interpolated table knows the
    key it names (``{pk}``), and nothing else about it, unless its module builds the table from a template.

    :param relation: the relation
    :ptype relation: _Relation
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: whether it is
    :rtype: bool
    """
    primary, _, _ = _keys(relation.name, reader)
    return bool(primary) and (bare_table(relation.name) is not None or reader.template is not None)


def _keyed(level: _Level, reader: Reader) -> tuple[list[bool], list[bool]]:
    """which data relations of a level are read by key, and which have a known schema.

    :param level: the level
    :ptype level: _Level
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: ``(keyed, known)``, one flag each per relation
    :rtype: tuple[list[bool], list[bool]]
    """
    count = len(level.relations)
    eq: list[set[str]] = [set() for _ in range(count)]
    ranged: list[set[str]] = [set() for _ in range(count)]
    ranges: list[list[_Atom]] = [[] for _ in range(count)]
    contained: list[set[str]] = [set() for _ in range(count)]
    other: list[int] = [0] * count
    joins: list[tuple[int, str, int, str]] = []
    #: per relation, the OR predicates whose every branch binds only its columns
    eithers: list[list[_Atom]] = [[] for _ in range(count)]
    for column in level.outer:
        for i in _owner(level, ""):
            eq[i].add(column)
    for atom in level.atoms:
        qualifier, name = atom.column
        if atom.kind == "join":
            oq, oname = atom.other
            mine, theirs = _owner(level, qualifier), _owner(level, oq)
            if qualifier and not mine and theirs:
                # ``outer.x = t.y``: the outer row's column binds this level's, when that row is itself read by key
                for i in theirs:
                    if _outer_keyed(level, qualifier):
                        eq[i].add(oname)
                    else:
                        other[i] += 1
            elif oq and not theirs and mine:
                for i in mine:
                    if _outer_keyed(level, oq):
                        eq[i].add(name)
                    else:
                        other[i] += 1
            elif not qualifier and not oq and level.correlated and len(level.relations) == 1:
                # a lone relation's column compared with an unqualified one it may not hold: the outer row's, by which
                # the subquery reads one value per outer row. Anywhere else (two relations, or no outer row) the
                # condition joins the level's own relations, judged as an ``ON`` is
                for i in mine:
                    eq[i].add(name)
                    eq[i].add(oname)
            elif not qualifier and not oq and name == oname == PK_TOKEN and count > 1:
                # one declared key compared with another (``({_key_row(t, key)}) = ({_key_row(k, key)})``): each side
                # is a key list the code qualifies inside its own interpolation, which the walk reads as ``{pk}``, so
                # it cannot tell which relation each names. A relation's key equal to itself is no condition anyone
                # writes, so over exactly two relations the sides are those two's keys, and a bound or keyed one (a
                # stage's rows, bound keys) keys the other. Over three or more it cannot say which two it joins, so it
                # joins none: it filters the data relations, and keys none of them
                if count == 2:
                    joins.append((0, name, 1, oname))
                else:
                    for i in _owner(level, ""):
                        other[i] += 1
            else:
                joins.extend((a, name, b, oname) for a in mine for b in theirs if a != b)
        elif atom.kind in {"eq", "range"} and _known(level, qualifier):
            for i in _owner(level, qualifier):
                (eq if atom.kind == "eq" else ranged)[i].add(name)
                if atom.kind == "range":
                    ranges[i].append(atom)
        elif atom.kind == "contains" and _known(level, qualifier):
            for i in _owner(level, qualifier):
                contained[i].add(name)
                other[i] += 1
        elif atom.kind == "either":
            atom = _correlated_branches(level, atom)
            owners = {tuple(_owner(level, part.column[0])) for branch in atom.branches for part in branch}
            known_branches = all(_known(level, part.column[0]) for branch in atom.branches for part in branch)
            if len(owners) == 1 and known_branches:
                for i in owners.pop():
                    eithers[i].append(atom)
                    other[i] += 1
            else:
                for i in _owner(level, ""):
                    other[i] += 1
        elif atom.kind in {"filter", "unseen"}:
            for i in _owner(level, ""):
                other[i] += 1
    for index, relation in enumerate(level.relations):
        for column in relation.using:
            joins.extend((index, column, earlier, column) for earlier in range(index))
    # bound rows key what joins them; a catalog, an unbound CTE or a function of nothing bound keys nothing. A table
    # bounded by one partition holds that partition's rows alone, and keys what joins it as bound rows do
    keyed = [relation.kind == "source" or _partition_bounded(relation, reader) for relation in level.relations]
    known = [True] * count
    grew = True
    while grew:
        grew = False
        for a, column, b, other_column in joins:
            for x, cx, y, cy in ((a, column, b, other_column), (b, other_column, a, column)):
                if keyed[y] and cx not in eq[x]:
                    eq[x].add(cx)
                    grew = True
        for index, relation in enumerate(level.relations):
            if keyed[index]:
                continue
            primary, purposed, tenants = _keys(relation.name, reader)
            known[index] = _known_schema(relation, reader)
            hit = _key_hit(
                primary,
                purposed,
                (eq[index], ranged[index], contained[index], tenants, _bounded(ranges[index])),
                other[index],
                level,
                index,
                reader,
                relation,
            )
            if not hit:
                hit = any(
                    _either_keys(
                        atom,
                        primary,
                        purposed,
                        (eq[index], ranged[index], contained[index], tenants, _bounded(ranges[index])),
                        other[index],
                        level,
                        index,
                        reader,
                        relation,
                    )
                    for atom in eithers[index]
                )
            if hit:
                keyed[index] = True
                grew = True
    return keyed, known


def _either_keys(
    atom: _Atom,
    primary: list[tuple[str, ...]],
    purposed: list[tuple[str, tuple[str, ...]]],
    bound: tuple[set[str], set[str], set[str], frozenset[str], set[str]],
    filters: int,
    level: _Level,
    index: int,
    reader: Reader,
    relation: _Relation,
) -> bool:
    """whether an ``OR`` keys a relation: every branch, with the rest of the read's bound columns, keys it by its own
    index or key (each branch's index is credited as used). One branch that keys nothing leaves the read whole.

    :param atom: the ``either`` atom
    :ptype atom: _Atom
    :param primary: the relation's primary keys
    :ptype primary: list[tuple[str, ...]]
    :param purposed: its indexes whose purpose names the reader
    :ptype purposed: list[tuple[str, tuple[str, ...]]]
    :param bound: its columns bound outside the ``OR`` (equality, range, containment) and its tenant columns
    :ptype bound: tuple[set[str], set[str], set[str], frozenset[str], set[str]]
    :param filters: how many other predicates may filter it
    :ptype filters: int
    :param level: the level
    :ptype level: _Level
    :param index: its position in the level
    :ptype index: int
    :param reader: the judgement's context
    :ptype reader: Reader
    :param relation: the relation
    :ptype relation: _Relation
    :return: whether every branch keys it
    :rtype: bool
    """
    eq, ranged, contained, tenants, bounded = bound
    hits = []
    for branch in atom.branches:
        branch_eq = eq | {part.column[1] for part in branch if part.kind == "eq"}
        branch_ranged = ranged | {part.column[1] for part in branch if part.kind == "range"}
        branch_bounded = bounded | _bounded(branch)
        hits.append(
            _key_hit(
                primary,
                purposed,
                (branch_eq, branch_ranged, contained, tenants, branch_bounded),
                filters,
                level,
                index,
                reader,
                relation,
            )
        )
    return all(hits)


def _covers(key: tuple[str, ...], bound: set[str], tenants: frozenset[str]) -> bool:
    """whether bound columns cover a leading prefix of ``key`` that is a key: all of it, or a prefix reaching past
    its tenant and partition columns (a tenant alone is every row of the tenant).

    :param key: the key's columns
    :ptype key: tuple[str, ...]
    :param bound: the columns bound by equality
    :ptype bound: set[str]
    :param tenants: the table's tenant and partition columns
    :ptype tenants: frozenset[str]
    :return: whether it does
    :rtype: bool
    """
    prefix = 0
    while prefix < len(key) and key[prefix] in bound:
        prefix += 1
    return prefix > 0 and (prefix == len(key) or any(column not in tenants for column in key[:prefix]))


def _key_hit(
    primary: list[tuple[str, ...]],
    purposed: list[tuple[str, tuple[str, ...]]],
    bound: tuple[set[str], set[str], set[str], frozenset[str], set[str]],
    filters: int,
    level: _Level,
    index: int,
    reader: Reader,
    relation: _Relation,
) -> bool:
    """whether a relation's bound columns make its read keyed: (a) a key prefix, (b) a purposed index's leading
    column, (c) a keyset page, (d) the k nearest rows through a purposed approximate-nearest-neighbour index
    (:func:`_nearest_hit`, credited as used whichever of these keys it).

    :param primary: its primary keys
    :ptype primary: list[tuple[str, ...]]
    :param purposed: its indexes whose purpose names the reader, ``(name, columns)``
    :ptype purposed: list[tuple[str, tuple[str, ...]]]
    :param bound: its columns bound by equality, by a range and by containment (``@>``), and its tenant columns
    :ptype bound: tuple[set[str], set[str], set[str], frozenset[str], set[str]]
    :param filters: how many other predicates may filter it
    :ptype filters: int
    :param level: the level
    :ptype level: _Level
    :param index: its position in the level
    :ptype index: int
    :param reader: the judgement's context
    :ptype reader: Reader
    :param relation: the relation
    :ptype relation: _Relation
    :return: whether it is keyed
    :rtype: bool
    """
    eq, ranged, contained, tenants, bounded = bound
    table = bare_table(relation.name)
    declared = None if table is None or table.startswith(COPY_PREFIX) else reader.schema.table(relation.name)
    if table is not None and (
        table.startswith(COPY_PREFIX) or (declared is not None and declared.name.startswith(COPY_PREFIX))
    ):
        # on a local copy (``copy.<name>``, or the local database's own ``main.<name>`` judged by the copy's declared
        # keys), a declared key column IS NULL is that key's NULL bucket: keyed
        eq = eq | {column for key in primary for column in key if column in contained}
    # a partial index holds only the rows its predicate admits: a read whose WHERE does not state that predicate may
    # ask rows it does not hold, so the planner never reads it for that read and it keys nothing there (the
    # discovering walk credited idx_intentions_open_ranked, WHERE status = 'open', to a read of every status, 3tears
    # #86)
    fits = {
        name: _partial_fit(reader, relation, name, level.where, eq | ranged | contained | bounded)
        for name, _ in purposed
    }
    purposed = [(name, columns) for name, columns in purposed if fits[name] is not False]
    # an R*Tree is no btree: no leading prefix of its coordinates keys it, and a read bounding every one walks it
    # (:func:`_spatial_hit`); it takes no part in the prefix rules below
    spatial = _spatial_indexes(purposed, reader, relation)
    if spatial:
        purposed = [(name, columns) for name, columns in purposed if name not in spatial]
        if _spatial_hit(spatial, eq | ranged | bounded, reader, relation):
            return True
    nearest = _nearest_hit(purposed, level, index, reader, relation)
    covering = [key for key in primary if _covers(key, eq, tenants)]
    if covering:
        # the key keys the read; a purposed index serving it still records its use: a unique index that is the key,
        # or one whose leading columns are the bound prefix then the column the read orders or ranges by
        for name, columns in purposed:
            prefix = 0
            while prefix < len(columns) and columns[prefix] in eq | contained:
                prefix += 1
            following = columns[prefix] if prefix < len(columns) else None
            serves = (
                columns in covering
                or (prefix > 0 and following is None)
                or (prefix > 0 and following in ranged)
                or (level.order is not None and following == level.order[1])
            )
            if serves and table is not None:
                reader.schema.use(table, name, reader.names)
        return True
    # every purposed index the bound columns key, the one the read uses credited: the longest bound prefix, then of
    # those the index whose bound prefix is followed by the column the read orders or ranges by (of several
    # ``(kind, <sort>, id)`` pages, each its own sort's), then the first declared
    serving: list[tuple[tuple[bool, int, bool], str, tuple[str, ...], int, bool]] = []
    # a partial index whose predicate the read states (``WHERE key_text IS NULL AND table_name = ANY(...)`` over one
    # ``WHERE key_text IS NULL``) holds only the rows asked for: of the indexes serving the read it is the one read,
    # before one the bound columns cover longer (``(key_text, table_name)``, holding every note)
    for name, columns in purposed:
        prefix = 0
        while prefix < len(columns) and columns[prefix] in eq | contained:
            prefix += 1
        # a range on the index's next column pages it only when the read orders by that column
        ranged_next = (
            prefix < len(columns)
            and columns[prefix] in ranged
            and level.limited
            and (level.order is None or level.order[1] == columns[prefix])
        )
        # a range closed on both sides by bound values on the index's next column reads only the rows between them:
        # the index's key, as an equality on a column it leads with is
        bounded_next = prefix < len(columns) and columns[prefix] in bounded
        # an index whose purpose names the read, its whole first column bound by equality and no LIMIT: the rows read
        # are that lead value's, every one answered, as an index on the column alone reads them, though the column is
        # a tenant's (hub #71 spec B: one customer's groups through (customer_id, <sort>, group_id)). Under a LIMIT
        # the order must still come from the index (a page sorting the tenant's every row stays whole).
        if (
            (prefix > 0 and not level.limited)
            or _covers(columns, eq | contained, tenants)
            or ranged_next
            or bounded_next
        ):
            following = columns[prefix] if prefix < len(columns) else None
            # the order past its columns bound by equality or a set (``ORDER BY kind, date_created, id`` with ``kind
            # = ANY``): of two indexes tied on the bound ``kind``, the one followed by ``date_created`` is read
            unbound = next((column for column in level.orders if column not in eq | contained), None)
            ordered_next = following is not None and (
                following in ranged
                or following in bounded
                or (level.order is not None and following == level.order[1])
                or following == unbound
            )
            serving.append(((fits.get(name) is True, prefix, ordered_next), name, columns, prefix, ranged_next))
    if serving:
        best = max(rank for rank, *_ in serving)
        chosen = next(entry for entry in serving if entry[0] == best)
        _, name, columns, prefix, ranged_next = chosen
        if table is not None and ranged_next and prefix == 0 and not _local(reader, table):
            # a range on the index's first column, nothing bound before it: a hashed first column cannot seek it
            reader.schema.use_from_lead(table, name, reader.names)
        elif table is not None:
            reader.schema.use(table, name, reader.names)
        elif reader.template is not None:
            # a table its module builds from a template (``FROM {table}``): the template's index is used
            reader.schema.use(reader.template.name, name, reader.names)
        # every other purposed index the read's bound columns serve whole, or whose next column the read ranges or
        # orders by, is credited too: which of them the planner routes the read through is its own (an owner's
        # memories by the owner triple, or by the user and a date range), each index's plan test showing it used;
        # one whose next column the read neither binds, ranges nor orders by serves it no better than its lead
        for entry in serving:
            (fitted, _, ordered), other, other_columns, other_prefix, _ = entry
            tied_partial = fitted and other_prefix == prefix
            if entry is chosen or not (other_prefix == len(other_columns) or ordered or tied_partial):
                continue
            if table is not None:
                reader.schema.use(table, other, reader.names)
            elif reader.template is not None:
                reader.schema.use(reader.template.name, other, reader.names)
        return True
    # a purposed partial index whose predicate the read states, nothing of its columns bound (``SELECT table_name,
    # count(*) ... WHERE ring_read GROUP BY 1`` over one ``WHERE ring_read``): the read reads that index's rows and no
    # other -- but a predicate is no key: ``deleted_at IS NULL`` holds nearly every row. Keyed only when the index
    # proves the read bounded: its purpose, plan test, written reason and a speed test at real size calling
    # ``budget_problem`` (coordinator ruling, 3tears #80); without that proof the read stays a finding
    for name, _ in purposed:
        if fits.get(name) is True and _partial_proven(reader, relation, name):
            if table is not None:
                reader.schema.use(table, name, reader.names)
            elif reader.template is not None:
                reader.schema.use(reader.template.name, name, reader.names)
            return True
    order = level.order
    if level.limited and order is not None and index in _owner(level, order[0]):
        for key, name in [*((key, "") for key in primary), *((columns, name) for name, columns in purposed)]:
            # a filter drops rows the walk meets, so a page may read past its limit -- unless it is a purposed partial
            # index's own predicate, which every row of that index holds (scrape list_walled, 3tears #92)
            if filters and not (
                name
                and fits.get(name) is True
                and _only_its_predicate(reader, relation, name, level.where, eq, order[1])
            ):
                continue
            prefix = 0
            while prefix < len(key) and key[prefix] in eq:
                prefix += 1
            if prefix < len(key) and key[prefix] == order[1] and not (eq - set(key[:prefix])) and ranged <= {order[1]}:
                if name and table is not None and prefix == 0 and not _local(reader, table):
                    # an order from the index's first column, nothing bound before it: a hashed column has no order
                    reader.schema.use_from_lead(table, name, reader.names)
                elif name and table is not None:
                    reader.schema.use(table, name, reader.names)
                return True
    # (d) the k nearest rows through an approximate-nearest-neighbour index of the column it orders by a distance from
    return nearest


def _only_its_predicate(
    reader: Reader, relation: _Relation, name: str, where: str | None, eq: set[str], lead: str
) -> bool:
    """whether a read's ``WHERE`` says nothing a partial index's predicate does not, beyond its pins and its page's
    cursor on the order's lead: each of its ANDed predicates is one of the index's, a pinned column's equality, or a
    comparison of ``lead``. A row the index's walk meets is then a row the read answers.

    :param reader: the judgement's context
    :ptype reader: Reader
    :param relation: the relation read
    :ptype relation: _Relation
    :param name: the partial index, whose predicate the read states (:func:`_partial_fit`)
    :ptype name: str
    :param where: the read's ``WHERE``
    :ptype where: str | None
    :param eq: the columns it binds by equality
    :ptype eq: set[str]
    :param lead: the column it orders by first
    :ptype lead: str
    :return: whether it does
    :rtype: bool
    """
    declared = reader.schema.table(relation.name) if bare_table(relation.name) is not None else reader.template
    index = declared.indexes.get(name) if declared is not None else None
    if index is None or not index.where or where is None:
        return False
    own = {_QUOTED.sub("'_'", term) for term in _predicate_terms(index.where)}
    pinned = "|".join(re.escape(column) for column in sorted(eq))
    allowed = re.compile(rf"(?:{re.escape(lead)} (?:<|<=|>|>=) .+)" + (rf"|(?:(?:{pinned}) = .+)" if pinned else ""))
    return all(term in own or allowed.fullmatch(term) is not None for term in _predicate_terms(where))


def _predicate_terms(text: str) -> set[str]:
    """a condition's ANDed predicates, each as compared: lower-cased, spaces collapsed, outer parentheses and column
    qualifiers dropped.

    :param text: the condition
    :ptype text: str
    :return: the predicates
    :rtype: set[str]
    """
    return {
        _unquoted(
            re.sub(r"\s+", " ", re.sub(r"\b[a-z_]\w*\.(?=[a-z_\"])", "", term.strip().strip("()").strip().lower()))
        )
        for term in _conjuncts(text)
    }


def _unquoted(text: str) -> str:
    """``text`` with each quoted identifier bare (``"kind"`` as ``kind``): a helper quotes every column it writes, a
    partial index's DDL seldom does.

    :param text: a predicate or statement
    :ptype text: str
    :return: it with its identifiers bare
    :rtype: str
    """
    return re.sub(r'"([a-z_]\w*)"', r"\1", text)


def _stated(sql: str) -> str:
    """a statement as a partial index's predicate terms are compared with it, its literals kept: comments dropped,
    lower-cased, spaces collapsed, column qualifiers dropped (:func:`_predicate_terms`' spelling).

    :param sql: the statement
    :ptype sql: str
    :return: the text
    :rtype: str
    """
    text = _LINE_COMMENT.sub(" ", _BLOCK_COMMENT.sub(" ", sql)).lower()
    return _unquoted(" ".join(re.sub(r"\b[a-z_]\w*\.(?=[a-z_\"])", "", text).split()))


def _partial_fit(
    reader: Reader, relation: _Relation, name: str, where: str | None, held: set[str] | frozenset[str] = frozenset()
) -> bool | None:
    """whether a read's ``WHERE`` states every predicate of a partial index's (so the index holds every row it asks
    for); None for an index that is not partial. A predicate that a column is not NULL (``WHERE parent_id IS NOT
    NULL``) is stated by any comparison of the column to a value (``parent_id = $1``), which no NULL satisfies.

    :param reader: the judgement's context
    :ptype reader: Reader
    :param relation: the relation read
    :ptype relation: _Relation
    :param name: the index
    :ptype name: str
    :param where: the read's ``WHERE``, None when it has none
    :ptype where: str | None
    :param held: the columns the read compares to a value (by equality, a range or containment)
    :ptype held: set[str] | frozenset[str]
    :return: whether it states them, or None
    :rtype: bool | None
    """
    declared = reader.schema.table(relation.name) if bare_table(relation.name) is not None else reader.template
    index = declared.indexes.get(name) if declared is not None else None
    if index is None or not index.partial or not index.where:
        return None
    stated = _predicate_terms(where) if where is not None else set()
    return all(_predicate_held(term, stated, held, reader.stated) for term in _predicate_terms(index.where))


#: a boolean column compared to TRUE (``hot = TRUE``, ``hot IS TRUE``): the column alone, as a predicate spells it
_TRUE_COLUMN: Final[re.Pattern[str]] = re.compile(r"([a-z_]\w*)(?: = true| is true)?")


def _predicate_held(term: str, stated: set[str], held: set[str] | frozenset[str], written: str) -> bool:
    """whether a read states one ANDed predicate of a partial index's (:func:`_partial_fit`): the same predicate, a
    column's ``IS NOT NULL`` by a comparison of it to a value, a boolean column by ``= TRUE`` (or the other way), or
    an ``OR`` by any of its arms. A predicate naming a literal (``status = 'open'``) is stated only where the
    statement as written says it, that literal and no other: the judged ``WHERE`` holds every literal as ``'_'``.

    :param term: the index's predicate, as :func:`_predicate_terms` spells it, its literals kept
    :ptype term: str
    :param stated: the read's predicates, likewise, its literals ``'_'``
    :ptype stated: set[str]
    :param held: the columns the read compares to a value
    :ptype held: set[str] | frozenset[str]
    :param written: the statement as written (:func:`_stated`)
    :ptype written: str
    :return: whether it is stated
    :rtype: bool
    """
    arms = _OR_SPLIT.split(term)
    masked = _QUOTED.sub("'_'", term)
    # an ``OR`` the read states whole (``WHERE (a IS NOT NULL OR b IS NOT NULL) AND ...``) is stated as it is; else
    # by any arm
    if len(arms) > 1 and masked not in stated:
        return any(_predicate_held(arm.strip().strip("()").strip(), stated, held, written) for arm in arms)
    not_null = re.fullmatch(r"([a-z_]\w*) is not null", masked)
    boolean = _TRUE_COLUMN.fullmatch(masked)
    found = (
        masked in stated
        or (not_null is not None and not_null.group(1) in held)
        or (boolean is not None and bool({boolean.group(1), f"{boolean.group(1)} = true"} & stated))
    )
    return found and (
        _QUOTED.search(term) is None
        or re.search(r"(?<![\w.])" + r"\s*".join(map(re.escape, term.replace(" ", ""))) + r"(?!\w)", written)
        is not None
    )


#: a predicate's top-level ``OR``
_OR_SPLIT: Final[re.Pattern[str]] = re.compile(r"\s+or\s+")


def _partial_proven(reader: Reader, relation: _Relation, name: str) -> bool:
    """whether a partial index declares the proof that a read keyed by its predicate alone is bounded: a purpose, a plan
    test, a written reason and a speed test (whose soundness the index-declaration findings judge).

    :param reader: the judgement's context
    :ptype reader: Reader
    :param relation: the relation read
    :ptype relation: _Relation
    :param name: the index
    :ptype name: str
    :return: whether it does
    :rtype: bool
    """
    declared = reader.schema.table(relation.name) if bare_table(relation.name) is not None else reader.template
    index = declared.indexes.get(name) if declared is not None else None
    return (
        index is not None
        and bool(index.purpose and index.plan_test and index.speed)
        and len(index.reason) >= MIN_REASON
    )


def _local(reader: Reader, table: str) -> bool:
    """whether a read of ``table`` is local, so no index of it is hashed: run on a local backend, or of a local copy's
    relation, or of a change set being applied.

    :param reader: the judgement's context
    :ptype reader: Reader
    :param table: the bare table
    :ptype table: str
    :return: whether it is
    :rtype: bool
    """
    return reader.local or table.startswith(COPY_PREFIX) or reader.transient(table)


def _order(masked: str, text: str) -> tuple[str, str] | None:
    """the column a level orders by first.

    :param masked: the level, deeper levels blanked
    :ptype masked: str
    :param text: the same span, cleaned SQL
    :ptype text: str
    :return: ``(qualifier, column)``, or None
    :rtype: tuple[str, str] | None
    """
    match = _ORDER_BY.search(masked)
    if match is None:
        return None
    closing = re.compile(r"\b(LIMIT|OFFSET|FOR|FETCH)\b", re.IGNORECASE).search(masked, match.end())
    items = _split(text[match.end() : closing.start() if closing else len(text)], re.compile(","))
    if not items:
        return None
    first = re.sub(r"\s+(ASC|DESC|NULLS\s+(FIRST|LAST)).*$", "", items[0], flags=re.IGNORECASE).strip()
    row = _row(first)
    return row[0] if row else _column(first)


def _orders(masked: str, text: str) -> tuple[str, ...]:
    """every column a level orders by, in order, by name; an item naming no column (an expression) is empty.

    :param masked: the level, deeper levels blanked
    :ptype masked: str
    :param text: the same span, cleaned SQL
    :ptype text: str
    :return: the columns' names
    :rtype: tuple[str, ...]
    """
    match = _ORDER_BY.search(masked)
    if match is None:
        return ()
    closing = re.compile(r"\b(LIMIT|OFFSET|FOR|FETCH)\b", re.IGNORECASE).search(masked, match.end())
    names: list[str] = []
    for item in _split(text[match.end() : closing.start() if closing else len(text)], re.compile(",")):
        bare = re.sub(r"\s+(ASC|DESC|NULLS\s+(FIRST|LAST)).*$", "", item, flags=re.IGNORECASE).strip()
        column = _column(bare)
        names.append(column[1] if column else "")
    return tuple(names)


#: a distance operator of pgvector (L2, inner product, cosine, L1), bare or as ``OPERATOR(<schema>.<op>)``
_DISTANCE: Final[re.Pattern[str]] = re.compile(
    r"^(?P<column>.+?)\s*(?:OPERATOR\s*\(\s*(?:\w+\.)?(?:<=>|<->|<#>|<\+>)\s*\)|<=>|<->|<#>|<\+>)\s*(?P<value>.+)$",
    re.IGNORECASE | re.DOTALL,
)


def _nearest_order(masked: str, text: str) -> tuple[str, str] | None:
    """the column a level orders by a distance from first: ``ORDER BY <column> <distance operator> <bound value>``.

    :param masked: the level, deeper levels blanked
    :ptype masked: str
    :param text: the same span, cleaned SQL
    :ptype text: str
    :return: ``(qualifier, column)``, or None when its first order is no distance from a bound value
    :rtype: tuple[str, str] | None
    """
    match = _ORDER_BY.search(masked)
    if match is None:
        return None
    closing = re.compile(r"\b(LIMIT|OFFSET|FOR|FETCH)\b", re.IGNORECASE).search(masked, match.end())
    items = _split(text[match.end() : closing.start() if closing else len(text)], re.compile(","))
    first = re.sub(r"\s+(ASC|NULLS\s+(FIRST|LAST)).*$", "", items[0], flags=re.IGNORECASE).strip() if items else ""
    distance = _DISTANCE.match(first)
    if distance is None or not _bound_value(distance.group("value").strip()):
        return None
    return _column(distance.group("column").strip())


def _nearest_hit(
    purposed: list[tuple[str, tuple[str, ...]]], level: _Level, index: int, reader: Reader, relation: _Relation
) -> bool:
    """whether a relation's read is the k nearest rows through an approximate-nearest-neighbour index whose purpose
    names the reader: the level orders by a distance from the index's column and a LIMIT bounds it (the index is
    credited as used). Ordered so without such an index, the read sorts every row it reads.

    :param purposed: the relation's indexes whose purpose names the reader, ``(name, columns)``
    :ptype purposed: list[tuple[str, tuple[str, ...]]]
    :param level: the level
    :ptype level: _Level
    :param index: the relation's position in the level
    :ptype index: int
    :param reader: the judgement's context
    :ptype reader: Reader
    :param relation: the relation
    :ptype relation: _Relation
    :return: whether it is
    :rtype: bool
    """
    if level.nearest is None or not level.limited or index not in _owner(level, level.nearest[0]):
        return False
    table = bare_table(relation.name)
    declared = reader.schema.table(relation.name) if table is not None else reader.template
    for name, columns in purposed:
        found = declared.indexes.get(name) if declared is not None else None
        if columns[:1] == (level.nearest[1],) and found is not None and found.method in NEAREST_METHODS:
            reader.schema.use(table if table is not None else declared.name, name, reader.names)  # type: ignore[union-attr]
            return True
    return False


def _spatial_indexes(
    purposed: list[tuple[str, tuple[str, ...]]], reader: Reader, relation: _Relation
) -> dict[str, tuple[str, ...]]:
    """the relation's purposed R*Trees (:data:`~.schema.SPATIAL_METHODS`), by name onto their coordinate columns.

    :param purposed: the relation's indexes whose purpose names the reader, ``(name, columns)``
    :ptype purposed: list[tuple[str, tuple[str, ...]]]
    :param reader: the judgement's context
    :ptype reader: Reader
    :param relation: the relation
    :ptype relation: _Relation
    :return: the R*Trees among them
    :rtype: dict[str, tuple[str, ...]]
    """
    table = bare_table(relation.name)
    declared = reader.schema.table(relation.name) if table is not None else reader.template
    if declared is None:
        return {}
    found = {}
    for name, columns in purposed:
        index = declared.indexes.get(name)
        if index is not None and index.method in SPATIAL_METHODS:
            found[name] = columns
    return found


def _spatial_hit(spatial: dict[str, tuple[str, ...]], bound: set[str], reader: Reader, relation: _Relation) -> bool:
    """whether a read walks a purposed R*Tree: it bounds every coordinate column of the tree by a bound value (each
    ``>=`` / ``<=`` / ``=`` of a placeholder: a box's overlap or containment), so SQLite's ``xBestIndex`` answers it
    from the tree and reads only the entries the box can reach (the tree is credited as used). A read leaving one
    coordinate unbounded (one axis of two) may reach every entry along it: not keyed by the tree.

    :param spatial: the relation's purposed R*Trees, by name onto their coordinates (:func:`_spatial_indexes`)
    :ptype spatial: dict[str, tuple[str, ...]]
    :param bound: the relation's columns bound by equality or a range
    :ptype bound: set[str]
    :param reader: the judgement's context
    :ptype reader: Reader
    :param relation: the relation
    :ptype relation: _Relation
    :return: whether it does
    :rtype: bool
    """
    table = bare_table(relation.name)
    for name, columns in spatial.items():
        if columns and set(columns) <= bound:
            if table is not None:
                reader.schema.use(table, name, reader.names)
            elif reader.template is not None:
                reader.schema.use(reader.template.name, name, reader.names)
            return True
    return False


def _bound_ctes(text: str, depths: list[int], ctes: set[str], reader: Reader) -> set[str]:
    """the statement's CTEs whose seed carries a key: the first ``SELECT`` of the body (before any ``UNION``) holds a
    bound value and reads no data table whole.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param ctes: the statement's CTE names
    :ptype ctes: set[str]
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: the bound CTEs' names, as written and lower-cased
    :rtype: set[str]
    """
    bound: set[str] = set()
    for match in _CTE.finditer(text):
        if depths[match.start()] != 0:
            continue
        seed = _SELECT.search(text, match.end())
        if seed is None or depths[seed.start()] != 1:
            continue
        end, masked = _own_level(text, depths, seed.start(), 1)
        level = _level(text, depths, seed.start(), end, masked, ctes, frozenset(bound), reader)
        reads = any(relation.kind == "data" for relation in level.relations) if level is not None else False
        where = _WHERE.search(masked)
        # a seed reading no table binds the key in what it selects; one reading a table binds it in its WHERE, so a
        # placeholder in a whole read's select list binds nothing
        placeholder = _PLACEHOLDER.search(
            without_hidden_dollars(
                text[seed.start() + where.end() : end] if reads and where else text[seed.start() : end]
            )
        )
        keyed = placeholder is not None and (not reads or where is not None)
        judged = _judge_select(text, depths, seed.start(), ctes, frozenset(bound), reader) if keyed else []
        if keyed and all(bounded for _, bounded in judged):
            name = match.group(1).strip('"')
            bound |= {name, name.lower()}
    return bound


def _level(
    text: str,
    depths: list[int],
    start: int,
    end: int,
    masked: str,
    ctes: set[str],
    bound_ctes: frozenset[str],
    reader: Reader,
) -> _Level | None:
    """read one ``SELECT`` level: its relations, predicates, order and limit.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param start: where the ``SELECT`` starts
    :ptype start: int
    :param end: where its level ends
    :ptype end: int
    :param masked: the level with deeper text blanked
    :ptype masked: str
    :param ctes: the statement's CTE names
    :ptype ctes: set[str]
    :param bound_ctes: those seeded by a bound key
    :ptype bound_ctes: frozenset[str]
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: the level, or None when it reads from nothing
    :rtype: _Level | None
    """
    span = _from_span(masked)
    if span is None:
        return None
    list_start, list_end = span
    relations = _relations(
        text[start + list_start : start + list_end], masked[list_start:list_end], ctes, bound_ctes, reader
    )
    where_match = _WHERE.search(masked, list_start)
    where: str | None = None
    if where_match is not None:
        after = _AFTER_WHERE.search(masked, where_match.end())
        where = text[start + where_match.end() : start + (after.start() if after else len(masked))]
    atoms = [atom for predicate in _conjuncts(where or "") for atom in _atoms(predicate)]
    for relation in relations:
        atoms.extend(atom for predicate in _conjuncts(relation.on) for atom in _atoms(predicate))
    depth = depths[start]
    level = _Level(
        relations,
        atoms,
        where,
        _order(masked, text[start : start + len(masked)]),
        _LIMITED.search(masked) is not None,
        correlated=_has_outer_row(text, depths, start),
    )
    level.outer = _outer_columns(text, depths, start, depth)
    level.nearest = _nearest_order(masked, text[start : start + len(masked)])
    level.orders = _orders(masked, text[start : start + len(masked)])
    if depth > 0:
        level.enclosing = lambda qualifier: _enclosing_keyed(text, depths, start, ctes, bound_ctes, reader, qualifier)
    return level


#: what a parenthesised ``SELECT`` follows when its parentheses only group it: a part of a set operation, another
#: parenthesis, or the statement's start
_GROUPED: Final[re.Pattern[str]] = re.compile(r"(?:^|\(|\b(?:UNION(?:\s+ALL)?|INTERSECT|EXCEPT))\s*$", re.IGNORECASE)
#: what a CTE's body (``AS (``, ``AS [NOT] MATERIALIZED (``) or a ``CREATE ... AS (`` follows: never an expression
_DEFINED_AS: Final[re.Pattern[str]] = re.compile(r"\bAS(?:\s+NOT)?(?:\s+MATERIALIZED)?\s*$", re.IGNORECASE)
#: what a parenthesised FROM item follows: ``JOIN``, or, inside a FROM list, ``FROM`` or a comma (never ``LATERAL``)
_JOIN_ITEM: Final[re.Pattern[str]] = re.compile(r"\bJOIN\s*$", re.IGNORECASE)
_LISTED: Final[re.Pattern[str]] = re.compile(r"(?:\bFROM|,)\s*$", re.IGNORECASE)
#: the statements whose level may hold a FROM list: a ``SELECT``, a ``DELETE``'s ``USING``, an ``UPDATE``'s ``FROM``
_LEVEL_HEAD: Final[re.Pattern[str]] = re.compile(r"\bSELECT\b|\bDELETE\s+FROM\b|\bUPDATE\b", re.IGNORECASE)


def _from_span(masked: str) -> tuple[int, int] | None:
    """where a level's FROM list runs, from after its clause ``FROM`` to its ``WHERE``, later clause or end.

    :param masked: the level with deeper text blanked
    :ptype masked: str
    :return: ``(start, end)`` in ``masked``; None when it has no ``FROM``
    :rtype: tuple[int, int] | None
    """
    opening = _FROM.search(masked)
    if opening is None:
        return None
    closing = _FROM_END.search(masked, opening.end())
    return opening.end(), closing.start() if closing else len(masked)


def _in_from_list(text: str, depths: list[int], at: int) -> bool:
    """whether a position is in the FROM list of the statement level holding it: a ``SELECT``'s (:func:`_from_span`,
    as :func:`_level` reads it), a ``DELETE``'s ``USING`` or an ``UPDATE``'s ``FROM`` (:data:`_WRITE_SOURCES`, as
    :func:`_judge_write` reads it). A ``FROM`` anywhere else (``IS DISTINCT FROM``, ``EXTRACT(x FROM ...)``) is an
    expression's.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param at: the position
    :ptype at: int
    :return: whether it is
    :rtype: bool
    """
    depth = depths[at]
    for head in reversed([found for found in _LEVEL_HEAD.finditer(text, 0, at) if depths[found.start()] == depth]):
        end, masked = _own_level(text, depths, head.start(), depth)
        if end <= at:
            continue
        if head.group(0).upper() == "SELECT":
            span = _from_span(masked)
        else:
            sources = _WRITE_SOURCES.search(masked, head.end() - head.start())
            span = sources.span(1) if sources is not None else None
        return span is not None and span[0] <= at - head.start() < span[1]
    return False


def _has_outer_row(text: str, depths: list[int], start: int) -> bool:
    """whether a ``SELECT`` is a subquery with an outer row: one in a predicate, a select list, an expression
    (``IS DISTINCT FROM (SELECT ...)``, ``EXTRACT(x FROM (SELECT ...))``) or a ``LATERAL`` item. Never a statement's top
    level, a derived table (a FROM item: after ``JOIN``, or after the clause ``FROM`` or a comma of a FROM list), a
    CTE's body, or a part of a set operation where the group has none.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param start: where the ``SELECT`` (or a parenthesised group of it) starts
    :ptype start: int
    :return: whether it has
    :rtype: bool
    """
    depth = depths[start]
    opening = next((i for i in range(start - 1, -1, -1) if text[i] == "(" and depths[i] == depth - 1), None)
    if depth == 0 or opening is None:
        return False
    before = text[:opening]
    if _GROUPED.search(before):
        # only grouped (a set operation's part, a doubled parenthesis): as the group is placed
        return _has_outer_row(text, depths, opening)
    if _DEFINED_AS.search(before) or _JOIN_ITEM.search(before):
        return False
    return not (_LISTED.search(before) and _in_from_list(text, depths, opening))


def _outer_columns(text: str, depths: list[int], start: int, depth: int) -> set[str]:
    """the columns a derived table's outer ``WHERE`` binds (``FROM (SELECT ...) d WHERE d.k = $1``), which the
    planner pushes into it.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param start: where the inner ``SELECT`` starts
    :ptype start: int
    :param depth: its depth
    :ptype depth: int
    :return: the bound column names
    :rtype: set[str]
    """
    if not (depth > 0 and re.search(r"\b(FROM|JOIN)\s*\(\s*$", text[:start], re.IGNORECASE)):
        return set()
    close = next((i for i in range(start, len(text)) if depths[i] < depth), len(text))
    _, outer = _own_level(text, depths, close, depth - 1)
    where_match = _WHERE.search(outer)
    if where_match is None:
        return set()
    closing = _AFTER_WHERE.search(outer, where_match.end())
    where = text[close + where_match.end() : close + (closing.start() if closing else len(outer))]
    return {atom.column[1] for p in _conjuncts(where) for atom in _atoms(p) if atom.kind == "eq"}


def _keyless(relation: _Relation, reader: Reader) -> bool:
    """whether a relation is declared with no key (a declared producer's run-time relation, ``relation_producers``
    ``()``): judged by a ``source_change_read`` mark's terms, as an undeclared one is.

    :param relation: the relation
    :ptype relation: _Relation
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: whether it is
    :rtype: bool
    """
    declared = reader.schema.table(relation.name)
    return declared is not None and not declared.primary_keys and not declared.unique_keys


def _source_read(level: _Level, reader: Reader) -> bool:
    """whether a read of a relation no declaration names reads the source by its own change record, as the
    function's ``source_change_read`` mark says: past its stamps, by the ids its runs record named, or a whole static
    input.

    :param level: the read's level
    :ptype level: _Level
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: whether it does
    :rtype: bool
    """
    by_ids = any(atom.kind == "eq" and atom.column[1] in reader.source_ids for atom in level.atoms)
    stamped = bool(reader.stamps) and _past_stamps(level.where, reader.stamps)
    # an id the source's runs record named keys the read; a predicate the walk sees beside it, or an interpolation in
    # its own parentheses, only narrows (one written bare unbinds it: _judge_select admits only a unit read then)
    return reader.source_unit or stamped or by_ids


def _past_stamps(where: str | None, stamps: frozenset[str]) -> bool:
    """whether a ``WHERE`` is exactly the source's change-record stamps past bound marks: one predicate, an ``OR`` of
    ``<stamp> > <bound>`` (``CAST(upload_timestamp AS TIMESTAMP) > CAST($1 AS TIMESTAMP)``), each on a named stamp.

    :param where: the ``WHERE`` text
    :ptype where: str | None
    :param stamps: the stamps the mark names, lower-cased
    :ptype stamps: frozenset[str]
    :return: whether it is
    :rtype: bool
    """
    predicates = _conjuncts(where) if where is not None else []
    if len(predicates) != 1:
        return False
    for branch in _split(_unwrap(predicates[0]), _OR):
        operator = _COMPARISON.search(_mask(branch))
        column = _column(branch[: operator.start()]) if operator is not None else None
        if (
            operator is None
            or operator.group(0) not in {">", ">="}
            or column is None
            or column[1] not in stamps
            or not _bound_value(branch[operator.end() :])
        ):
            return False
    return True


def _unkeyed_kind(level: _Level, known: bool, aggregate: bool) -> str:
    """the kind of an unkeyed read.

    :param level: its level
    :ptype level: _Level
    :param known: whether its table's schema is declared
    :ptype known: bool
    :param aggregate: whether the level aggregates
    :ptype aggregate: bool
    :return: the kind
    :rtype: str
    """
    bound = any(atom.bound for atom in level.atoms)
    if bound and not known:
        kind = "unknown-schema"
    elif aggregate:
        kind = "whole-aggregate"
    elif level.where is None and not any(atom.kind != "join" for atom in level.atoms):
        kind = "whole-select"
    elif not bound:
        kind = "unbound-where"
    else:
        kind = "non-key-where"
    return kind


def _suffixed(name: str) -> bool:
    """whether text is interpolated straight after a relation's name (``FROM t{filters}``), where it may be the
    predicate; a whole interpolated segment (``{schema}.{table}``, ``copy.{}``) is the relation's name.

    :param name: the relation as written
    :ptype name: str
    :return: whether it is
    :rtype: bool
    """
    return re.search(r"[\w\"]\{\}$", name) is not None


def _judge_select(
    text: str,
    depths: list[int],
    start: int,
    ctes: set[str],
    bound_ctes: frozenset[str],
    reader: Reader,
) -> list[tuple[_SqlFinding, bool]]:
    """judge one ``SELECT`` at its own level.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param start: where the ``SELECT`` keyword starts
    :ptype start: int
    :param ctes: the statement's CTE names
    :ptype ctes: set[str]
    :param bound_ctes: the statement's CTEs whose seed carries a key (:func:`_bound_ctes`)
    :ptype bound_ctes: frozenset[str]
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: its findings, each with whether a partition bound is what lets it through (:attr:`Reader.partitioned`):
        at most one not so, the first table read neither by key nor by a bound; empty when every table it reads is
        read by key, or it reads none
    :rtype: list[tuple[_SqlFinding, bool]]
    """
    depth = depths[start]
    end, masked = _own_level(text, depths, start, depth)
    level = _level(text, depths, start, end, masked, ctes, bound_ctes, reader)
    if level is None or not any(relation.kind == "data" for relation in level.relations):
        return []
    first = next(relation for relation in level.relations if relation.kind == "data")
    opening = _FROM.search(masked)
    table_end = masked.find(first.name, opening.end() if opening else 0) + len(first.name)
    clauses = _FROM_END.search(masked, table_end)
    between = masked[table_end : clauses.start() if clauses else len(masked)]
    # text interpolated between the table and its clauses (``FROM t {where}``, ``FROM t{filters}``), or a predicate
    # that is one interpolation, may or may not be the key: the walk cannot see it, so unless what it sees keys the
    # read, the read is unknown (``unknown-predicate``), never a pass
    unseen = (
        _INTERPOLATION.search(between) is not None
        or (_suffixed(first.name) and reader.schema.table(first.name) is None)
        or any(atom.kind == "unseen" for atom in level.atoms)
    )
    aggregate = _AGGREGATE.search(masked[: opening.start() if opening else 0]) is not None or bool(
        re.search(r"\bGROUP\s+BY\b", masked, re.IGNORECASE)
    )
    table = first.name
    if (level.where is not None and _NO_ROWS.fullmatch(f"WHERE {level.where.strip()}")) or _LIMIT_ZERO.search(masked):
        return []
    if (
        not unseen
        and not masked[table_end:].strip()
        and len(level.relations) == 1
        and start == _statement_start(text)
        and not aggregate
    ):
        return [(_SqlFinding(HEAD, table), False)]
    bare = any(atom.kind == "unseen" and atom.bare for atom in level.atoms)
    if bare:
        # an interpolation written bare beside the predicates the walk sees: its text may hold a top-level OR that
        # unbinds them, so they key nothing (Pace 2026-11-21: one counts only in its own parentheses), and no index
        # is read for them
        known = [_known_schema(relation, reader) for relation in level.relations]
        judged = (
            [relation.kind == "source" or _partition_bounded(relation, reader) for relation in level.relations],
            known,
        )
        alone = ([relation.kind == "source" for relation in level.relations], known)
    else:
        judged = _keyed(level, reader)
        alone = _unbounded(level, reader, judged)
    keyed, known = alone
    found: list[tuple[_SqlFinding, bool]] = []
    unbounded_found = False
    for index, relation in enumerate(level.relations):
        if relation.kind != "data" or keyed[index]:
            continue
        probe = (
            level.where is None
            and not aggregate
            and level.order is None
            and _LIMIT_ONE.search(masked) is not None
            and not any(atom.kind != "join" for atom in level.atoms)
        )
        if probe and len(level.relations) == 1 and not unseen:
            return []
        # a static input read whole by its mark (``source_change_read(unit="table")``) cannot be widened by an OR in
        # its text; one by the ids its runs record is, so beside a bare interpolation those ids key nothing
        admitted = reader.source_unit if bare else _source_read(level, reader)
        if (not known[index] or _keyless(relation, reader)) and admitted:
            continue
        kind = "unknown-predicate" if unseen else _unkeyed_kind(level, known[index], aggregate)
        shown = table if relation is first else relation.name
        finding = _SqlFinding(kind, (shown.removesuffix("{}") or shown) if unseen else shown)
        if judged[0][index]:
            # read by key only through a partition bound: the bounded table's own read is reported as the bound's,
            # and a table joined to it by its key reads one row per partition row (its bound reported with it)
            if _partition_bounded(relation, reader):
                found.append((finding, True))
        elif not unbounded_found:
            # the level's first table read neither by key nor by a bound; each other is reported once this one is keyed
            found.append((finding, False))
            unbounded_found = True
    if not found and _VERIFY.search(masked[: opening.start() if opening else 0]) is not None:
        found.append((_SqlFinding(KEYED_COUNT, table), False))
    return found


def _judge_write(
    text: str, depths: list[int], ctes: set[str], bound_ctes: frozenset[str], reader: Reader
) -> list[_SqlFinding]:
    """the whole-table writes and maintenance in one statement, and each ``UPDATE`` / ``DELETE`` not by key.

    :param text: cleaned SQL
    :ptype text: str
    :param depths: :func:`_depths` of it
    :ptype depths: list[int]
    :param ctes: the statement's CTE names
    :ptype ctes: set[str]
    :param bound_ctes: those seeded by a bound key
    :ptype bound_ctes: frozenset[str]
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: the findings
    :rtype: list[_SqlFinding]
    """
    findings: list[_SqlFinding] = []

    def outside(table: str) -> bool:
        return reader.schema.outside(table.strip('"'), reader.template)

    truncate = _TRUNCATE.match(text)
    if truncate is not None and not outside(truncate.group(1)):
        findings.append(_SqlFinding("truncate", truncate.group(1)))
    maintenance = _MAINTENANCE.match(text)
    if maintenance is not None and _CATALOG.match(maintenance.group(2)) is None and not outside(maintenance.group(2)):
        findings.append(_SqlFinding("whole-maintenance", maintenance.group(2)))
    copy_out = _COPY_OUT.match(text)
    if copy_out is not None and not outside(copy_out.group(1)):
        findings.append(_SqlFinding("whole-copy-out", copy_out.group(1)))
    for pattern, kind in ((_DELETE, "whole-delete"), (_UPDATE, "whole-update")):
        for match in pattern.finditer(text):
            depth = depths[match.start()]
            _, masked = _own_level(text, depths, match.start(), depth)
            relative = match.end() - match.start()
            where_match = _WHERE.search(masked, relative)
            where: str | None = None
            if where_match is not None:
                closing = _AFTER_WHERE.search(masked, where_match.end())
                where = text[
                    match.start() + where_match.end() : match.start() + (closing.start() if closing else len(masked))
                ]
            clauses = _AFTER_WHERE.search(masked, relative)
            table = match.group(1)
            if outside(table):
                # no data table: only tables 3tears declares are (NoWholeReadsConfig.threetears_tables_only)
                continue
            unseen = (
                _suffixed(table)
                and reader.schema.table(table) is None
                or (
                    _INTERPOLATION.search(masked[relative : clauses.start() if clauses else len(masked)]) is not None
                    and kind == "whole-delete"
                    and where is None
                )
            )
            if where is not None and _NO_ROWS.fullmatch(f"WHERE {where.strip()}"):
                # a predicate no row passes: the statement touches no row, as a read of it reads none
                continue
            alias_text = masked[relative:] if kind == "whole-delete" else ""
            alias_match = re.match(r"\s*(?:AS\s+)?(\w+)", alias_text, re.IGNORECASE)
            alias = match.group(2) if kind == "whole-update" and match.group(2) else table
            if alias_match is not None and alias_match.group(1).upper() not in _NOT_ALIAS:
                alias = alias_match.group(1)
            target = _Relation(table, alias.strip('"').lower(), "data")
            # the relations a DELETE's USING or an UPDATE's FROM names: each is read, and judged as a read is (never
            # the FROM of a SET's ``IS DISTINCT FROM``)
            sources = _WRITE_SOURCES.search(masked[relative:])
            others: list[_Relation] = []
            if sources is not None:
                offset = match.start() + relative + sources.start(1)
                others = _relations(
                    text[offset : offset + len(sources.group(1))], sources.group(1), ctes, bound_ctes, reader
                )
            atoms = [atom for predicate in _conjuncts(where or "") for atom in _atoms(predicate)]
            for relation in others:
                atoms.extend(atom for predicate in _conjuncts(relation.on) for atom in _atoms(predicate))
            unseen = unseen or any(atom.kind == "unseen" for atom in atoms)
            bare = any(atom.kind == "unseen" and atom.bare for atom in atoms)
            written = table.removesuffix("{}") or table if unseen else table
            # a write has no outer row: an unqualified column-to-column condition joins its target and its sources (a
            # qualified column of a relation it does not name is judged by :func:`_outer_keyed`)
            level = _Level([target, *others], atoms, where, None, False)
            if where is None or bare:
                # no predicate: the target is written whole; an interpolation written bare beside the predicates the
                # walk sees: they key nothing (as a read's), so only bound rows key a relation, and nothing joins it to
                # a bounded one (a bounded relation's own read is reported, and let through as the bound's)
                findings.append(_SqlFinding("unknown-predicate" if unseen else kind, written))
                known = [_known_schema(relation, reader) for relation in level.relations]
                judged = alone = ([relation.kind == "source" for relation in level.relations], known)
            else:
                judged = _keyed(level, reader)
                alone = _unbounded(level, reader, judged)
                if not alone[0][0] and (not judged[0][0] or _partition_bounded(target, reader)):
                    # the target's own whole write, or the bounded table's (reported as the bound's); one keyed only
                    # through a bounded relation it names is reported by that relation's read below
                    findings.append(
                        _SqlFinding(
                            "unknown-predicate" if unseen else _unkeyed_kind(level, alone[1][0], False), written
                        )
                    )
            findings.extend(_source_reads(level, judged, alone, reader, unseen=unseen))
    return findings


def _source_reads(
    level: _Level,
    judged: tuple[list[bool], list[bool]],
    alone: tuple[list[bool], list[bool]],
    reader: Reader,
    *,
    unseen: bool,
) -> list[_SqlFinding]:
    """the reads of the relations an ``UPDATE ... FROM`` or a ``DELETE ... USING`` names beside its target, each judged
    as a ``SELECT``'s relation is (Pace 2026-12-23): one read by no key of its own, no join to a keyed relation and no
    partition bound is reported; a bounded one keyed by nothing else is reported as the bound's; bound rows
    (``unnest($1::uuid[]) AS u(id)``) read no table.

    :param level: the write's level, its target first
    :ptype level: _Level
    :param judged: :func:`_keyed` of it under the partition bounds
    :ptype judged: tuple[list[bool], list[bool]]
    :param alone: the same with no bound held (:func:`_unbounded`)
    :ptype alone: tuple[list[bool], list[bool]]
    :param reader: the judgement's context
    :ptype reader: Reader
    :param unseen: whether a predicate of the statement is interpolated where the walk cannot see it
    :ptype unseen: bool
    :return: the findings, in the order the relations are named
    :rtype: list[_SqlFinding]
    """
    found: list[_SqlFinding] = []
    keyed, known = alone
    for index, relation in enumerate(level.relations):
        if not index or relation.kind != "data" or keyed[index]:
            continue
        finding = _SqlFinding(
            "unknown-predicate" if unseen else _unkeyed_kind(level, known[index], False), relation.name
        )
        if not judged[0][index] or _partition_bounded(relation, reader):
            found.append(finding)
    return found


def holds_bare_interpolation(predicate: str) -> bool:
    """whether a predicate holds an interpolation the walk cannot see written bare (``a = $1 AND {}``,
    ``NOT {}``, ``({}) OR x``): one whose text may hold a top-level ``OR`` unbinding the rest of the predicate.

    :param predicate: a ``WHERE`` condition, as written or each interpolation as ``{}``
    :ptype predicate: str
    :return: whether it does
    :rtype: bool
    """
    # judged as judge_sql judges it: a parenthesis in a literal or a comment is no parenthesis
    cleaned = _clean(predicate)
    return any(atom.kind == "unseen" and atom.bare for part in _conjuncts(cleaned) for atom in _atoms(part))


def judge_sql(sql: str, reader: Reader | None = None) -> list[_SqlFinding]:
    """every way one statement reads or writes whole.

    :param sql: the statement, each interpolation as ``{}``
    :ptype sql: str
    :param reader: the schema it is judged against and the names of the code it is written in; None judges it
        against no schema at all, so every predicate on a table is ``unknown-schema``
    :ptype reader: Reader | None
    :return: the findings in text order; a lone :data:`HEAD` for a bare ``SELECT ... FROM <table>``; empty when
        every read and write carries a key
    :rtype: list[_SqlFinding]
    """
    reader = reader if reader is not None else Reader()
    outer, reader.schema.statement = reader.schema.statement, sql
    try:
        return _judged(sql, reader)
    finally:
        reader.schema.statement = outer


def _judged(sql: str, reader: Reader) -> list[_SqlFinding]:
    """:func:`judge_sql`'s judgement, the statement recorded on the schema for each index use it credits.

    :param sql: the statement, each interpolation as ``{}``
    :ptype sql: str
    :param reader: the schema and the code it is written in
    :ptype reader: Reader
    :return: the findings in text order
    :rtype: list[_SqlFinding]
    """
    reader = replace(reader, stated=_stated(sql))
    text = _clean(sql)
    depths = _depths(text)
    ctes = {match.group(1).strip('"') for match in _CTE.finditer(text) if depths[match.start()] == 0}
    ctes |= {name.lower() for name in ctes}
    bound_ctes = frozenset(_bound_ctes(text, depths, ctes, reader))
    findings = _judge_write(text, depths, ctes, bound_ctes, reader)
    if reader.view_keys and not findings and _VIEW.match(text) is None and _BARE_SELECT.match(text) is not None:
        # a declared view producer's SELECT written apart from its CREATE VIEW (parts joined into the view later): a
        # part of the view it builds, which reads nothing; judged by whether it passes one of the producer's keys
        findings.extend(_judge_view_part(text, reader))
    elif _VIEW.match(text) is None:
        for match in _SELECT.finditer(text):
            findings.extend(
                finding for finding, _ in _judge_select(text, depths, match.start(), ctes, bound_ctes, reader)
            )
    else:
        findings.extend(_judge_view(text, reader))
    findings.extend(_unseen_bodies(sql))
    return findings


def _unseen_bodies(sql: str) -> list[_SqlFinding]:
    """each FROM item and CTE body that is only an interpolation the walk did not resolve (``FROM ({sub}) AS d``,
    ``JOIN LATERAL ({}) l ON true``, ``x AS ({helper()})``): no level of the judgement sees the rows it reads, so each
    is ``unknown-predicate``, never a pass. A placeholder the walk resolved to a statement judged where it is written
    (:data:`JUDGED_STATEMENT`), or one whose text is its caller's (:data:`CALLER_JUDGED`), is no such body.

    :param sql: the statement, each interpolation as ``{}``
    :ptype sql: str
    :return: one finding per body, named by its CTE or alias (``({})`` when it has none), in text order
    :rtype: list[_SqlFinding]
    """
    text = _clean(sql.replace(JUDGED_STATEMENT, "judged").replace(CALLER_JUDGED, "caller"))
    depths = _depths(text)
    bodies = {match.end() - 1: match.group(1).strip('"') for match in _CTE.finditer(text)}
    found: list[_SqlFinding] = []
    for match in _ONLY_INTERPOLATED.finditer(text):
        before = text[: match.start()]
        if match.start() in bodies:
            found.append(_SqlFinding("unknown-predicate", bodies[match.start()]))
        elif _ITEM_OPENED.search(before) or (_LISTED.search(before) and _in_from_list(text, depths, match.start())):
            # its alias, as written: ``AS d`` or ``d``; an interpolated one (``AS {}``) names nothing
            alias = re.match(r"\s*(?:AS\s+(\w+)|(?!AS\b)(\w+))", text[match.end() :], re.IGNORECASE)
            written = (alias.group(1) or alias.group(2)) if alias is not None else None
            named = written if written is not None and written.upper() not in _NOT_ALIAS else "({})"
            found.append(_SqlFinding("unknown-predicate", named))
    return found


_VIEW_NAME: Final[re.Pattern[str]] = re.compile(
    rf"^\s*CREATE\s+(?:OR\s+REPLACE\s+)?(?:TEMP\w*\s+)?VIEW\s+(?:IF\s+NOT\s+EXISTS\s+)?{_NAME}\s*(?:\([^)]*\)\s*)?AS\s+",
    re.IGNORECASE,
)


def _passed_through(body: str) -> set[str] | None:
    """the columns a view's body passes through unchanged: each select-list item that is a plain column, under its
    own name or another (``x``, ``t.x``, ``x AS x``, ``p.race AS office_key``: a read binding ``office_key`` on the
    view binds ``p.race`` beneath it); never one it computes (a ``CASE``, ``||``, a function); None when it passes
    every column (``*``). An interpolation in the select list is columns the walk cannot see, a list of them
    (``SELECT {before}l.join_state_code{after}``: the columns before the key and after it, each list joined by commas
    with its own), so the literal text between interpolations is read as items of its own.

    :param body: the view's ``SELECT``, cleaned
    :ptype body: str
    :return: the columns, lower-cased, or None for all
    :rtype: set[str] | None
    """
    masked = _mask(body)
    start = _SELECT.search(masked)
    opening = _FROM.search(masked, start.end()) if start is not None else None
    if start is None or opening is None:
        return set()
    passed: set[str] = set()
    for item in _split(body[start.end() : opening.start()].replace("{}", ","), re.compile(",")):
        bare = re.sub(r"^DISTINCT\s+", "", item.strip(), flags=re.IGNORECASE)
        if bare == "*" or bare.endswith(".*"):
            return None
        aliased = re.fullmatch(r"(.+?)\s+(?:AS\s+)?(\"?\w+\"?)", bare, re.IGNORECASE)
        column = _column(aliased.group(1) if aliased else bare)
        name = aliased.group(2).strip('"').lower() if aliased else (column[1] if column else "")
        if column is not None and name:
            passed.add(name)
    return passed


def _judge_view(text: str, reader: Reader) -> list[_SqlFinding]:
    """a view reads nothing when it is created; it is declared instead (a copy relation, or a table of the L3
    catalog), with keys its body passes through unchanged, so a read of it is judged by them and the database pushes
    the predicate into the body. A temporary view over only rows being written is those rows.

    :param text: the ``CREATE VIEW`` statement, cleaned
    :ptype text: str
    :param reader: the judgement's context
    :ptype reader: Reader
    :return: ``undeclared-view`` for a view declared nowhere, ``view-key-not-passed`` for a key column its body does
        not pass through. A declared producer's keys win over a declaration its run-time name happens to match (a
        name ``{}`` is every copy relation's default key): its views are the ones it declares, a keyless one too; a
        view a producer builds passes when it passes any one of the producer's keys (each of its tables keyed its own
        way), a declared view every one of its own
    :rtype: list[_SqlFinding]
    """
    match = _VIEW_NAME.match(text)
    if match is None:
        return []
    name = match.group(1)
    if reader.transient(name.strip('"')):
        return []
    declared = (
        None
        if reader.view_keys
        else reader.schema.table(name) or reader.schema.table(f"{COPY_PREFIX}{name.strip('"')}")
    )
    keys = (
        [*declared.primary_keys, *declared.unique_keys]
        if declared is not None
        else [tuple(column.lower() for column in key) for key in reader.view_keys]
    )
    if declared is None and not reader.view_keys:
        return [_SqlFinding("undeclared-view", name)]
    body = text[match.end() :]
    if declared is None and body.strip() == "{}":
        # a producer's body joined from parts it writes apart: each part is judged where it is written
        # (:func:`_judge_view_part`)
        return []
    passed = _passed_through(body)
    if passed is None:
        return []
    if declared is None:
        missing = _producer_key_missing(passed, keys)
    else:
        missing = sorted(column for key in keys for column in key if column not in passed)
    return [_SqlFinding("view-key-not-passed", f"{name}.{missing[0]}")] if missing else []


def _producer_key_missing(passed: set[str], keys: Sequence[tuple[str, ...]]) -> list[str]:
    """the columns of a producer's shortest key a view's body does not pass through; none when it passes any one: a
    producer's views are of tables keyed each its own way.

    :param passed: the columns the body passes through
    :ptype passed: set[str]
    :param keys: the producer's keys
    :ptype keys: Sequence[tuple[str, ...]]
    :return: the missing columns
    :rtype: list[str]
    """
    short = [sorted(column for column in key if column not in passed) for key in keys]
    return [] if not short or any(not columns for columns in short) else min(short, key=len)


#: a statement that is a plain ``SELECT`` (no ``WITH``, no write)
_BARE_SELECT: Final[re.Pattern[str]] = re.compile(r"^\s*\(?\s*SELECT\b", re.IGNORECASE)


def _judge_view_part(text: str, reader: Reader) -> list[_SqlFinding]:
    """a part of the view a declared producer builds, written apart from its ``CREATE VIEW``: it reads nothing (the
    view is judged where it is queried, by the producer's keys), and passes one of those keys through, or it is
    ``view-key-not-passed`` on the relation it selects from.

    :param text: the ``SELECT``, cleaned
    :ptype text: str
    :param reader: the judgement's context, its ``view_keys`` the producer's
    :ptype reader: Reader
    :return: the finding, if any
    :rtype: list[_SqlFinding]
    """
    passed = _passed_through(text)
    if passed is None:
        return []
    keys = [tuple(column.lower() for column in key) for key in reader.view_keys]
    missing = _producer_key_missing(passed, keys)
    if not missing:
        return []
    relations = data_relations(text, reader)
    return [_SqlFinding("view-key-not-passed", f"{relations[0] if relations else '{}'}.{missing[0]}")]


#: a relation a statement names: after ``FROM``, ``JOIN``, ``UPDATE`` or ``INTO``
_NAMED_RELATION: Final[re.Pattern[str]] = re.compile(
    rf"\b(?:FROM|JOIN|UPDATE|INTO)\s+(?:ONLY\s+|LATERAL\s+)?{_NAME}(\s*\()?", re.IGNORECASE
)
#: a statement's verb, after any ``WITH`` list
_WRITE_VERB: Final[re.Pattern[str]] = re.compile(r"^\s*(UPDATE|DELETE|MERGE)\b", re.IGNORECASE)
_INSERT_SELECT: Final[re.Pattern[str]] = re.compile(r"^\s*INSERT\b.*\bSELECT\b", re.IGNORECASE | re.DOTALL)
_DATA_WRITE: Final[re.Pattern[str]] = re.compile(r"\)\s*(UPDATE|DELETE|INSERT)\b", re.IGNORECASE)
_JOINED: Final[re.Pattern[str]] = re.compile(r"\bJOIN\b", re.IGNORECASE)
_COUNTED: Final[re.Pattern[str]] = re.compile(r"\b(?:count|exists|bool_or|bool_and|sum)\s*\(", re.IGNORECASE)
_LIMIT_ONE_ROW: Final[re.Pattern[str]] = re.compile(r"\bLIMIT\s+1\b", re.IGNORECASE)


def data_relations(sql: str, reader: Reader | None = None) -> list[str]:
    """the relations a statement reads or writes, as written: every name after ``FROM``, ``JOIN``, ``UPDATE`` or
    ``INTO`` that is not a CTE of the statement (or of the statement its code assembles, the reader's ``ctes``), a
    catalog, a function (``unnest($1)``), a subquery or a transient relation the reader names.

    :param sql: the statement, each interpolation as ``{}``
    :ptype sql: str
    :param reader: what decides a relation is transient; None for none
    :ptype reader: Reader | None
    :return: the names, in text order, each once
    :rtype: list[str]
    """
    reader = reader if reader is not None else Reader()
    text = _clean(sql)
    ctes = {match.group(1).strip('"').lower() for match in _CTE.finditer(text)}
    found: list[str] = []
    for match in _NAMED_RELATION.finditer(text):
        name, call = match.group(1), match.group(2)
        bare = name.strip('"')
        if (
            call is not None
            or bare.lower() in ctes
            or _CATALOG.match(name) is not None
            or reader.transient(bare)
            or reader.schema.outside(bare, reader.template)
        ):
            continue
        if bare.removesuffix("{}").lower() in reader.ctes and reader.schema.table(bare) is None:
            # a CTE of the statement the code assembles (a fragment its caller's ``WITH`` defines): judged there
            continue
        if bare not in found:
            found.append(bare)
    return found


def change_relations(sql: str, reader: Reader) -> list[str]:
    """the change relations a statement reads or writes, as written: every name after ``FROM``, ``JOIN``, ``UPDATE``
    or ``INTO`` the reader says is transient (rows registered from memory, a stage, a declared change relation).

    :param sql: the statement, each interpolation as ``{}``
    :ptype sql: str
    :param reader: what decides a relation is transient
    :ptype reader: Reader
    :return: the names, in text order, each once
    :rtype: list[str]
    """
    text = _clean(sql)
    ctes = {match.group(1).strip('"').lower() for match in _CTE.finditer(text)}
    found: list[str] = []
    for match in _NAMED_RELATION.finditer(text):
        name, call = match.group(1), match.group(2)
        bare = name.strip('"')
        if call is None and bare.lower() not in ctes and reader.transient(bare) and bare not in found:
            found.append(bare)
    return found


def statement_shape(sql: str) -> str | None:
    """the shape of a statement written as text: ``write`` (an ``UPDATE``, a ``DELETE``, a ``MERGE``, an ``INSERT ...
    SELECT``), ``join`` (a read joining relations), ``count`` (a count, an existence or a sum), ``list`` (a read of
    many rows: ordered, limited past one row, or with no ``WHERE``) or ``point`` (a read of the rows a ``WHERE``
    names); None for any other statement (a plain ``INSERT ... VALUES``, DDL, a view).

    :param sql: the statement, each interpolation as ``{}``
    :ptype sql: str
    :return: the shape, or None
    :rtype: str | None
    """
    # a parenthesised query (``(SELECT ...) UNION (SELECT ...)``) is shaped as its first query is
    text = _first_query(_clean(sql))
    masked = _mask(text)
    head = text.lstrip()[:16].upper()
    shape: str | None = None
    if (
        _WRITE_VERB.match(text)
        or _INSERT_SELECT.match(text)
        or (head.startswith("WITH") and _DATA_WRITE.search(masked))
    ):
        shape = "write"
    elif not (head.startswith("SELECT") or head.startswith("WITH")):
        shape = None
    elif _JOINED.search(masked) or "," in _from_list(masked):
        shape = "join"
    elif _COUNTED.search(masked) or _AGGREGATE.search(masked):
        shape = "count"
    elif _ORDER_BY.search(masked) or (_LIMITED.search(masked) and not _LIMIT_ONE_ROW.search(masked)):
        shape = "list"
    elif _WHERE.search(masked) is None:
        shape = "list"
    else:
        shape = "point"
    return shape


def _from_list(masked: str) -> str:
    """the outer ``FROM`` list: from its ``FROM`` to its ``WHERE``, ``GROUP BY``, ``ORDER BY``, ``LIMIT``, or the end.

    :param masked: the statement with deeper levels blanked
    :ptype masked: str
    :return: the list, empty when the statement has no outer ``FROM``
    :rtype: str
    """
    span = _from_span(masked)
    return masked[span[0] : span[1]] if span is not None else ""
