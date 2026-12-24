"""The relations an ``UPDATE ... FROM`` or a ``DELETE ... USING`` names beside its target are read, and judged as a
``SELECT``'s relations are (Pace 2026-12-23, for 0.101.0): one read by no key of its own and no join to a keyed
relation is reported, whether the target is keyed or not; bound rows (``unnest($1::uuid[])``) read no table; a whole
read of one takes the same exemption a read takes."""

from __future__ import annotations

import textwrap
from dataclasses import replace
from pathlib import Path

import pytest

from threetears.enforcement.no_whole_reads import NoWholeReadsConfig, no_whole_reads_findings
from threetears.enforcement.no_whole_reads.sql import is_sql

_SCHEMA = """
    DDL = (
        "CREATE TABLE IF NOT EXISTS t (id UUID PRIMARY KEY, v TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, owner TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS role_assignments (id UUID PRIMARY KEY, role TEXT NOT NULL, subject TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS tickets (id UUID PRIMARY KEY, tid TEXT, v TEXT);"
        "CREATE TABLE IF NOT EXISTS agents (aid TEXT PRIMARY KEY, owner TEXT)"
    )
"""

#: each statement onto whether it passes
_STATEMENTS: dict[str, bool] = {
    # a source read by no key, the target keyed or not
    "DELETE FROM t USING accounts a WHERE t.v = a.owner": False,
    "UPDATE t SET v = a.owner FROM accounts a WHERE t.v = a.owner": False,
    "DELETE FROM t USING accounts a WHERE t.id = $1 AND a.owner = t.v": False,
    "UPDATE t SET v = a.owner FROM accounts a WHERE t.id = $1 AND a.owner = t.v": False,
    # a source with no predicate at all
    "DELETE FROM t USING accounts a": False,
    # a source read by its key, joined to the keyed target
    "DELETE FROM t USING accounts a WHERE t.id = $1 AND a.id = t.v": True,
    "UPDATE t SET v = a.owner FROM accounts a WHERE a.id = t.v AND t.id = $1": True,
    # a source keyed through another source's ON
    "UPDATE t SET v = b.owner FROM accounts a JOIN accounts b ON b.id = a.owner WHERE t.id = $1 AND a.id = t.v": True,
    # bound arrays read no table
    "UPDATE t SET v = u.v FROM unnest($1::uuid[]) AS u(id) WHERE t.id = u.id": True,
    "UPDATE t SET v = u.v FROM unnest($1::uuid[], $2::text[]) AS u(id, v) WHERE t.id = u.id": True,
    # the FROM of a SET's IS DISTINCT FROM names no relation
    "UPDATE t SET v = CASE WHEN v IS DISTINCT FROM id THEN $1 ELSE v END WHERE id = $2": True,
}


def _config(tmp_path: Path, body: str, ledger: str = "") -> NoWholeReadsConfig:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "writes.py").write_text(textwrap.dedent(body), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text(ledger, encoding="utf-8")
    return NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)


def _write(statement: str) -> str:
    return f"""
    def write(conn):
        conn.execute({statement!r})
    """


@pytest.mark.parametrize(("statement", "passes"), list(_STATEMENTS.items()))
def test_a_write_s_using_or_from_relations_are_judged_as_reads(tmp_path: Path, statement: str, passes: bool) -> None:
    """Flips if a relation an ``UPDATE ... FROM`` or a ``DELETE ... USING`` reads by no key is not reported (with its
    target keyed or not, with no ``WHERE``), or if one read by its key through a join to a keyed relation, or bound
    arrays (``unnest``), or a ``SET``'s ``IS DISTINCT FROM``, is."""
    findings = no_whole_reads_findings(_config(tmp_path, _write(statement)))
    if passes:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if " accounts -- " in finding], findings


def test_a_source_beside_a_bare_interpolation_is_reported(tmp_path: Path) -> None:
    """Flips if, in a write whose predicates an interpolation written bare unbinds, the relation its ``USING`` names
    is not reported: nothing the walk sees keys it there."""
    body = """
    def write(conn, extra):
        conn.execute(f"DELETE FROM t USING accounts a WHERE t.id = $1 AND a.id = t.v AND {extra}")
    """
    findings = no_whole_reads_findings(_config(tmp_path, body))
    assert [finding for finding in findings if "in write: unknown-predicate accounts" in finding], findings


#: a dedup before a unique index: the table joined to itself, every pair of rows compared; and a keyed write reading
#: another table whole through its USING, its one finding that table's
_DEDUPES = {
    "unbound-where role_assignments": (
        "DELETE FROM role_assignments newer USING role_assignments older "
        "WHERE newer.role = older.role AND newer.subject = older.subject AND newer.id < older.id"
    ),
    "non-key-where role_assignments": (
        "DELETE FROM t USING role_assignments r WHERE t.id = $1 AND r.subject = t.v AND r.role = $2"
    ),
}

_DEDUPE_PROOF = """
    async def test_dedupe_runs_only_in_its_schema_change():
        assert dedupe

    async def test_dedupe_is_within_its_calibrated_budget():
        baseline = await plain_read_seconds(conn, "SELECT * FROM t")
        took = await best_seconds(dedupe)
        assert not budget_problem("dedupe", took, baseline)
"""

_DEDUPE_LEDGER = (
    "src/writes.py :: dedupe :: 1 :: schema-change :: tests/test_dedupe.py::test_dedupe_runs_only_in_its_schema_change"
    " :: tests/test_dedupe.py::test_dedupe_is_within_its_calibrated_budget :: "
    "a dedup before its unique index is built, run once by the schema change\n"
)


@pytest.mark.parametrize(("symbol", "statement"), list(_DEDUPES.items()))
def test_a_whole_read_through_using_is_reported_and_takes_a_schema_change_exemption(
    tmp_path: Path, symbol: str, statement: str
) -> None:
    """Flips if a write's ``USING`` read of a table whole (its own table in a dedup before a unique index, or another
    beside a keyed target) is not reported, or if the exemption a schema change's whole read takes does not let it
    through."""
    body = f"""
    def dedupe(conn):
        conn.execute({statement!r})
    """
    findings = no_whole_reads_findings(_config(tmp_path, body))
    assert [finding.split(" -- ")[0] for finding in findings] == [f"src/writes.py:3 in dedupe: {symbol}"], findings
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_dedupe.py").write_text(textwrap.dedent(_DEDUPE_PROOF), encoding="utf-8")
    assert no_whole_reads_findings(_config(tmp_path, body, ledger=_DEDUPE_LEDGER)) == []


#: unqualified column-to-column conditions, each onto the finding it gives (None: it passes). Only a subquery with an
#: outer row may compare a column with the outer row's; anywhere else the condition joins the level's own relations
_UNQUALIFIED: dict[str, str | None] = {
    # no outer row: a join of the two tables, neither keyed, both read whole
    "DELETE FROM tickets USING agents WHERE tid = aid": "unbound-where agents",
    "UPDATE tickets SET v = owner FROM agents WHERE tid = aid": "unbound-where agents",
    "SELECT v FROM tickets, agents WHERE tid = aid": "unbound-where tickets",
    "SELECT d.v FROM (SELECT tickets.v FROM tickets, agents WHERE id = aid) d": "unbound-where tickets",
    "WITH x AS (SELECT tickets.v FROM tickets, agents WHERE id = aid) SELECT v FROM x": "unbound-where tickets",
    "DELETE FROM tickets WHERE id = tid": "unbound-where tickets",
    # a lone relation's columns compared, in a derived table or a CTE's body: no outer row, a filter of its own rows
    "SELECT d.v FROM (SELECT v FROM tickets WHERE id = tid) d": "unbound-where tickets",
    "WITH x AS (SELECT v FROM tickets WHERE id = tid) SELECT v FROM x": "unbound-where tickets",
    # two relations in a subquery: the condition joins them (SQL resolves each column to the nearer relation)
    "SELECT tickets.v FROM tickets WHERE tickets.id = $1 AND EXISTS (SELECT 1 FROM agents, tickets t2 WHERE aid = id)": (
        "unbound-where agents"
    ),
    # a derived table is a FROM item, after JOIN or the clause FROM or a FROM list's comma, in a read or a write: no
    # outer row, its lone relation's columns compared a filter of its own rows
    "SELECT tickets.v FROM tickets, (SELECT owner FROM agents WHERE aid = owner) d WHERE tickets.id = $1": (
        "unbound-where agents"
    ),
    "SELECT tickets.v FROM tickets JOIN (SELECT owner FROM agents WHERE aid = owner) d ON true WHERE tickets.id = $1": (
        "unbound-where agents"
    ),
    "UPDATE tickets SET v = d.owner FROM (SELECT owner, aid FROM agents WHERE aid = owner) d "
    "WHERE tickets.id = $1 AND d.aid = tickets.tid": "unbound-where agents",
    "SELECT u.v FROM ((SELECT v FROM tickets WHERE id = tid) UNION (SELECT owner FROM agents WHERE aid = owner)) u": (
        "unbound-where tickets"
    ),
    # an expression's FROM (IS DISTINCT FROM, EXTRACT) opens no derived table: its subquery keeps the outer row
    "SELECT tickets.v FROM tickets WHERE tickets.id = $1 "
    "AND tickets.v IS DISTINCT FROM (SELECT owner FROM agents WHERE aid = tid)": None,
    "SELECT tickets.v IS DISTINCT FROM (SELECT owner FROM agents WHERE aid = tid) FROM tickets WHERE tickets.id = $1": (
        None
    ),
    "SELECT EXTRACT(epoch FROM (SELECT max(owner) FROM agents WHERE aid = tid)) FROM tickets WHERE tickets.id = $1": (
        None
    ),
    # a LATERAL item, a set operation grouped inside a predicate, and a write's predicate all have an outer row
    "SELECT tickets.v FROM tickets, LATERAL (SELECT owner FROM agents WHERE aid = tid) d WHERE tickets.id = $1": None,
    "SELECT tickets.v FROM tickets WHERE tickets.id = $1 AND tickets.tid IN "
    "((SELECT aid FROM agents WHERE aid = tid) UNION (SELECT aid FROM agents WHERE aid = v))": None,
    "DELETE FROM tickets WHERE tickets.id = $1 AND EXISTS (SELECT 1 FROM agents WHERE aid = tid)": None,
    # a join on the other table's key, from the keyed target
    "DELETE FROM tickets USING agents WHERE tickets.id = $1 AND tid = aid": None,
    "UPDATE tickets SET v = owner FROM agents WHERE tickets.id = $1 AND tid = aid": None,
    # a subquery with an outer row read by key: one value per outer row
    "SELECT tickets.v FROM tickets WHERE tickets.id = $1 AND EXISTS (SELECT 1 FROM agents a WHERE a.aid = tickets.tid)": (
        None
    ),
    "SELECT tickets.v FROM tickets WHERE tickets.id = $1 AND EXISTS (SELECT 1 FROM agents WHERE aid = tid)": None,
    "SELECT tickets.v, (SELECT owner FROM agents WHERE aid = tid) FROM tickets WHERE tickets.id = $1": None,
}


@pytest.mark.parametrize(("statement", "symbol"), list(_UNQUALIFIED.items()))
def test_an_unqualified_column_condition_binds_an_outer_row_only_in_a_subquery_that_has_one(
    tmp_path: Path, statement: str, symbol: str | None
) -> None:
    """Flips if an unqualified column-to-column condition is read as narrowed by an outer row's key where there is
    none (a write's ``USING`` / ``FROM``, a statement's top level, a derived table, a CTE's body), so both tables pass
    though each is read whole; or if, in a subquery with an outer row read by key, it stops binding; or if a join on
    the other table's key from a keyed target is reported."""
    findings = no_whole_reads_findings(_config(tmp_path, _write(statement)))
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if f"in write: {symbol} -- " in finding], findings


#: a staged delete as a broker writes one: the stage (a declared transient producer's relation) emptied into a CTE, and
#: the target's declared key matched to the staged keys', each key list qualified inside its own interpolation
_STAGED_DELETE = """
    from collections.abc import Sequence

    from threetears.core.keyed import KeyColumn, KeyColumns

    _STAGED = '"L3Rows"'
    _KEYS = '"L3Keys"'


    def _stage_name(columns):
        return '"L3Stage_x"'


    def _key_row(relation: str, key: Sequence[str]) -> KeyColumn:
        return ", ".join(f"{relation}.{column}" for column in key)


    async def write(conn, table, columns, key: KeyColumns, read):
        stage = _stage_name(columns)
        merge = (
            f"WITH {_STAGED} AS (DELETE FROM {stage} RETURNING {columns})"
            f" DELETE FROM TARGET USING SOURCE AS {_KEYS}"
            f" WHERE ({_key_row(TARGET_ROW, key)}) = ({_key_row(_KEYS, key)})"
        )
        return await conn.execute(merge)
"""


@pytest.mark.parametrize(
    ("target", "source", "transient", "symbol"),
    [
        ("{table}", "(SELECT DISTINCT {read} FROM {_STAGED})", True, None),
        ("{table}", "(SELECT DISTINCT {read} FROM {stage})", True, None),
        ("tickets", "(SELECT DISTINCT {read} FROM {_STAGED})", True, None),
        # the keys drawn from a table read whole: that read is reported
        ("tickets", "(SELECT DISTINCT {read} FROM agents)", True, "whole-aggregate agents"),
        # a stage the repo does not declare transient is a table: emptying it is a whole delete
        ("tickets", "(SELECT DISTINCT {read} FROM {stage})", False, "whole-delete"),
    ],
)
def test_a_declared_key_matched_to_another_relation_s_declared_key_joins_them(
    tmp_path: Path, target: str, source: str, transient: bool, symbol: str | None
) -> None:
    """Flips if a write whose target's declared key is matched to a staged change set's declared key
    (``({_key_row(t, key)}) = ({_key_row(k, key)})``, each side read as ``{pk}``) is reported as reading its target
    whole: the two sides are two relations' keys, so the stage's rows key the target. A source read by no key, or a
    stage the repo does not declare transient, is still reported."""
    row = "table" if target == "{table}" else repr(target)
    body = _STAGED_DELETE.replace("TARGET_ROW", row).replace("TARGET", target).replace("SOURCE", source)
    config = _config(tmp_path, body)
    if transient:
        config = replace(config, transient_producers=frozenset({"_stage_name"}))
    findings = no_whole_reads_findings(config)
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if f"in write: {symbol}" in finding.split(" -- ")[0]], findings


def test_a_declared_key_matched_to_another_over_three_relations_keys_none_of_them(tmp_path: Path) -> None:
    """Flips if, over three relations, a declared key matched to another's (``({pk}) = ({pk})``, which cannot say
    which two it joins) keys a third relation joined to the stage's rows only by a column that is not its key: that
    relation is read whole, and is reported. Nor does it key the target, which it may not name."""
    body = (
        _STAGED_DELETE.replace("TARGET_ROW", repr("tickets"))
        .replace("TARGET", "tickets")
        .replace("SOURCE", "(SELECT DISTINCT {read} FROM {_STAGED})")
        .replace('AS {_KEYS}"', 'AS {_KEYS}, agents o"')
        .replace('({_key_row(_KEYS, key)})"', '({_key_row(_KEYS, key)}) AND o.owner = {_KEYS}.v"')
    )
    assert "agents o" in body and "o.owner" in body, body
    config = replace(_config(tmp_path, body), transient_producers=frozenset({"_stage_name"}))
    findings = no_whole_reads_findings(config)
    kinds = {finding.split(" -- ")[0].split(" in write: ")[-1] for finding in findings}
    assert kinds == {"non-key-where agents", "non-key-where tickets"}, findings


#: each data-modifying ``WITH`` that reads nothing at its top level onto the finding it gives (None: it passes)
_WRITING_WITH: dict[str, str | None] = {
    "WITH gone AS (DELETE FROM tickets WHERE id = $1 RETURNING tid) UPDATE agents SET owner = NULL WHERE aid = $2": None,
    "WITH gone AS (DELETE FROM tickets WHERE id = $1 RETURNING tid) INSERT INTO agents (aid, owner) VALUES ($2, $3)": (
        None
    ),
    "WITH gone AS (DELETE FROM tickets WHERE id = $1 RETURNING tid) DELETE FROM agents WHERE owner = $2": (
        "non-key-where agents"
    ),
    "WITH gone AS (DELETE FROM tickets WHERE v = $1 RETURNING tid) DELETE FROM agents WHERE aid = $2": (
        "non-key-where tickets"
    ),
    "WITH gone AS (DELETE FROM tickets RETURNING tid) INSERT INTO agents (aid, owner) VALUES ($1, $2)": (
        "whole-delete tickets"
    ),
    # a plain WITH ... SELECT, judged as before
    "WITH k AS (SELECT id FROM tickets WHERE v = $1) SELECT id FROM k": "non-key-where tickets",
    "WITH k AS (SELECT id FROM tickets WHERE id = $1) SELECT id FROM k": None,
}


@pytest.mark.parametrize(("statement", "symbol"), list(_WRITING_WITH.items()))
def test_a_with_ending_in_a_write_is_judged_as_a_write(tmp_path: Path, statement: str, symbol: str | None) -> None:
    """Flips if a ``WITH`` whose CTEs are followed by an ``INSERT``, ``UPDATE`` or ``DELETE`` and no ``SELECT`` is not
    taken for SQL (so neither its CTE's write nor its own is judged), if a keyed one is reported, or if a plain ``WITH
    ... SELECT`` is judged otherwise than before."""
    findings = no_whole_reads_findings(_config(tmp_path, _write(statement)))
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if f"in write: {symbol} -- " in finding], findings


@pytest.mark.parametrize(
    ("text", "sql"),
    [
        ("WITH gone AS (DELETE FROM t WHERE id = $1 RETURNING id) DELETE FROM u USING gone WHERE u.id = gone.id", True),
        ("WITH x AS (DELETE FROM t WHERE id = $1 RETURNING id) UPDATE u SET v = 1 WHERE id = $2", True),
        ("WITH x AS (DELETE FROM t WHERE id = $1 RETURNING id) INSERT INTO u (id) VALUES ($2)", True),
        ("with x AS (DELETE FROM t WHERE id = $1 RETURNING id) DELETE FROM u WHERE id = $2", True),
        # the CTE list alone, a write in lower case, and prose
        ("WITH x AS (DELETE FROM t WHERE id = $1 RETURNING id)", False),
        ("with x as (delete from t returning id) delete from u", False),
        ("with care (a lot) delete from the list", False),
        ("With the list (once read) DELETE FROM it", False),
    ],
)
def test_a_with_is_sql_when_a_write_follows_its_ctes(text: str, sql: bool) -> None:
    """Flips if a ``WITH`` followed by an upper-case ``INSERT INTO``, ``UPDATE ... SET`` or ``DELETE FROM`` after its
    CTE list is not SQL, or if a CTE list alone, a lower-case write or prose is."""
    assert is_sql(text) is sql
