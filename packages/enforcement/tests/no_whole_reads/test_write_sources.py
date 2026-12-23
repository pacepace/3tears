"""The relations an ``UPDATE ... FROM`` or a ``DELETE ... USING`` names beside its target are read, and judged as a
``SELECT``'s relations are (Pace 2026-12-23, for 0.101.0): one read by no key of its own and no join to a keyed
relation is reported, whether the target is keyed or not; bound rows (``unnest($1::uuid[])``) read no table; a whole
read of one takes the same exemption a read takes."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from threetears.enforcement.no_whole_reads import NoWholeReadsConfig, no_whole_reads_findings

_SCHEMA = """
    DDL = (
        "CREATE TABLE IF NOT EXISTS t (id UUID PRIMARY KEY, v TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, owner TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS role_assignments (id UUID PRIMARY KEY, role TEXT NOT NULL, subject TEXT NOT NULL)"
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
