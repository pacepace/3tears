"""A query written in parentheses (``(SELECT ...) UNION (SELECT ...)``, or ``((SELECT ...))`` handed to a call running
it) is a statement the gate judges and the use-the-helper rule shapes, as the same query written bare is: the
parentheses only group it. One parenthesised group alone, not run as written, is a fragment another statement splices
in (a scalar subquery, a derived table's body), never judged on its own."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from threetears.enforcement.no_whole_reads import NoWholeReadsConfig, no_whole_reads_findings
from threetears.enforcement.no_whole_reads.sql import is_sql, statement_shape
from threetears.enforcement.no_whole_reads.schema import collect_schema
from threetears.enforcement.no_whole_reads.walker import scan_whole_reads

_SCHEMA = """
    DDL = (
        "CREATE TABLE IF NOT EXISTS tickets (id UUID PRIMARY KEY, v TEXT);"
        "CREATE TABLE IF NOT EXISTS agents (aid TEXT PRIMARY KEY, owner TEXT)"
    )
"""

#: each parenthesised query onto the finding it gives (None: it passes)
_QUERIES: dict[str, str | None] = {
    "(SELECT v FROM tickets WHERE v = $1) UNION (SELECT owner FROM agents WHERE aid = $2)": "non-key-where tickets",
    "(SELECT v FROM tickets WHERE id = $1) UNION (SELECT owner FROM agents WHERE owner = $2)": "non-key-where agents",
    "(SELECT v FROM tickets WHERE id = $1) UNION (SELECT owner FROM agents WHERE aid = $2)": None,
    "((SELECT v FROM tickets))": "whole-select tickets",
    "((SELECT v FROM tickets WHERE id = $1))": None,
}


@pytest.mark.parametrize(("statement", "symbol"), list(_QUERIES.items()))
def test_a_parenthesised_query_is_judged(tmp_path: Path, statement: str, symbol: str | None) -> None:
    """Flips if a statement opening with a parenthesis is not taken for SQL (so never judged), or if one keyed in
    every part is reported."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "reads.py").write_text(
        f"def read(conn):\n    return conn.execute({statement!r}).fetchall()\n", encoding="utf-8"
    )
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    findings = no_whole_reads_findings(
        NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)
    )
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if f"in read: {symbol} -- " in finding], findings


@pytest.mark.parametrize(
    ("statement", "shape"),
    [
        ("(SELECT v FROM tickets WHERE id = $1) UNION (SELECT owner FROM agents WHERE aid = $2)", "point"),
        ("((SELECT v FROM tickets))", "list"),
        ("( SELECT count(*) FROM tickets WHERE id = $1 )", "count"),
    ],
)
def test_a_parenthesised_query_is_shaped_as_its_first_query(statement: str, shape: str) -> None:
    """Flips if the use-the-helper rule gives a statement opening with a parenthesis no shape (so never counts it), or
    another shape than its first query's."""
    assert statement_shape(statement) == shape


@pytest.mark.parametrize(
    "text",
    [
        "(DELETE FROM the list once it is read)",
        "(UPDATE notes SET aside)",
        "(UPDATE notes SET aside) and say why",
        "(see SELECT x FROM y)",
    ],
)
def test_parenthesised_prose_is_not_sql(text: str) -> None:
    """Flips if text opening with a parenthesis is taken for SQL when what follows is not a query: only a query may be
    written in parentheses, so a parenthesised write verb is prose."""
    assert not is_sql(text)


@pytest.mark.parametrize(
    ("text", "run", "sql"),
    [
        ("(SELECT count(*) FROM l0)", False, False),
        ("(SELECT 1 AS matched FROM t WHERE k = $1 LIMIT 9) AS capped", False, False),
        ("(SELECT count(*) FROM l0)", True, True),
        ("((SELECT v FROM t))", True, True),
        ("(SELECT v FROM t) ORDER BY v LIMIT 9", False, True),
        ("(SELECT v FROM t) UNION ALL (SELECT v FROM u)", False, True),
    ],
)
def test_one_parenthesised_group_is_a_fragment_unless_it_is_run(text: str, run: bool, sql: bool) -> None:
    """Flips if one parenthesised group (alone or aliased) not run as written is taken for a statement (so a scalar
    subquery a builder returns is judged out of the statement it is spliced into), or if one run as written, or a
    group with more after it, is not."""
    assert is_sql(text, run=run) is sql


def test_a_fragment_a_function_returns_is_not_judged(tmp_path: Path) -> None:
    """Flips if a parenthesised scalar subquery a builder returns, run by no call where it is written, is judged on
    its own (``whole-aggregate tickets``) rather than in the statement that splices it in."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "parts.py").write_text('def counted():\n    return "(SELECT count(*) FROM tickets)"\n', encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    findings = no_whole_reads_findings(
        NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)
    )
    assert findings == [], findings


def _gate(tmp_path: Path, module: str) -> NoWholeReadsConfig:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "reads.py").write_text(textwrap.dedent(module), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    return NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)


@pytest.mark.parametrize(
    ("statement", "symbol"),
    [
        ("((SELECT v FROM tickets))", "whole-select tickets"),
        ("((SELECT v FROM tickets WHERE v = $1))", "non-key-where tickets"),
        ("((SELECT v FROM tickets WHERE id = $1))", None),
    ],
)
def test_a_parenthesised_query_bound_to_a_name_and_run_is_judged(
    tmp_path: Path, statement: str, symbol: str | None
) -> None:
    """Flips if one parenthesised group bound to a name and run through it (``sql = "((SELECT ...))";
    conn.execute(sql)``) is not judged where it is run, or is reported when keyed."""
    module = f"""
    def read(conn):
        sql = {statement!r}
        return conn.execute(sql).fetchall()
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    if symbol is None:
        assert findings == [], findings
    else:
        assert [finding for finding in findings if f"in read: {symbol} -- " in finding], findings


def test_a_parenthesised_query_run_as_written_is_a_written_statement_and_a_returned_one_is_not(tmp_path: Path) -> None:
    """Flips if one parenthesised group handed straight to a call running it is not recorded among the statements
    the use-the-helper rule shapes (with its first query's shape), or if the same group a builder returns is."""
    module = """
    def read(conn):
        return conn.execute("((SELECT v FROM tickets WHERE id = $1))").fetchall()


    def counted():
        return "((SELECT v FROM tickets WHERE id = $1))"
    """
    config = _gate(tmp_path, module)
    scan = scan_whole_reads(
        config.repo_root, config.src_roots, schema=collect_schema(config.repo_root, config.src_roots)
    )
    written = {(statement.function, statement_shape(statement.text)) for statement in scan.statements}
    assert ("read", "point") in written, written
    assert not [function for function, _ in written if function == "counted"], written


def test_a_statement_bound_to_a_name_and_run_is_reported_once(tmp_path: Path) -> None:
    """Flips if a bare statement bound to a name and run through it is reported again at the call, beside where it is
    written: only a parenthesised query, a fragment where written, is judged at the call in full."""
    module = """
    def read(conn):
        sql = "SELECT v FROM tickets WHERE v = $1"
        return conn.execute(sql).fetchall()
    """
    findings = no_whole_reads_findings(_gate(tmp_path, module))
    assert [finding.split(" -- ")[0] for finding in findings] == ["src/reads.py:3 in read: non-key-where tickets"], (
        findings
    )
