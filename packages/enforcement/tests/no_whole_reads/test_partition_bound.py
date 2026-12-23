"""A table bounded by one partition of derived data (``NoWholeReadsConfig.partition_bounds``, owner ruling for 0.101.0):
a table holding one partition's rows (one story's index, rebuilt from that story's source) is read whole by design, so
a whole read of it passes and is printed naming its bound. A read of any table not declared fails as it always did; a
declaration with no reason, or naming a table no declaration the gate reads creates, is refused and lets nothing
through."""

from __future__ import annotations

import textwrap
from pathlib import Path

import pytest

from threetears.enforcement.no_whole_reads import NoWholeReadsConfig, PartitionBound, no_whole_reads_findings

#: one story's derived index (keyless, deleted by path, as scriob's engine keeps it) beside an ordinary keyed table
_SCHEMA = """
    DDL = (
        "CREATE TABLE IF NOT EXISTS entities (id TEXT NOT NULL, name TEXT NOT NULL, path TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS accounts (id TEXT PRIMARY KEY, owner TEXT NOT NULL)"
    )
"""

_INDEX = """
    class Index:
        def __init__(self, conn):
            self._conn = conn

        def entity_ids(self):
            return {row[0] for row in self._conn.execute("SELECT id FROM entities")}

        def entity_count(self):
            return self._conn.execute("SELECT count(*) FROM entities").fetchone()[0]

        def rebuild(self, rows):
            self._conn.execute("DELETE FROM entities")
            self._conn.executemany("INSERT INTO entities VALUES (?, ?, ?)", rows)

        def every_account(self):
            return self._conn.execute("SELECT id, owner FROM accounts").fetchall()


    def known(index: Index):
        return index.entity_ids()


    def refresh(index: Index, rows):
        index.rebuild(rows)
"""

_REASON = "one story's derived index, rebuilt whole from that story's markdown (CM-9)"

_STORY = PartitionBound(partition="story", reason=_REASON)


def _config(tmp_path: Path, bounds: dict[str, PartitionBound]) -> NoWholeReadsConfig:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "index.py").write_text(textwrap.dedent(_INDEX), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    return NoWholeReadsConfig(
        repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False, partition_bounds=bounds
    )


def _about(findings: list[str], needle: str) -> list[str]:
    return [finding for finding in findings if needle in finding]


def test_a_whole_read_of_a_declared_table_passes_and_is_printed_naming_its_bound(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flips if a whole select, count or delete of a table declared bounded by one story is still reported, if a call
    into the function holding one (or a rebuild reaching it) is, or if a read let through is not printed with its
    partition and reason."""
    findings = no_whole_reads_findings(_config(tmp_path, {"entities": _STORY}))
    assert _about(findings, "entities") == [], findings
    assert _about(findings, "in known:") == [], findings
    assert _about(findings, "in refresh:") == [], findings
    printed = capsys.readouterr().err
    for symbol in (
        "in Index.entity_ids: whole-select entities",
        "in Index.entity_count: whole-aggregate entities",
        "in Index.rebuild: whole-delete entities",
    ):
        assert "partition-bound story src/index.py:" in printed, printed
        assert any(symbol in line and _REASON in line for line in printed.splitlines()), (symbol, printed)


def test_a_whole_read_of_an_undeclared_table_fails_as_before(tmp_path: Path) -> None:
    """Flips if declaring one table bounded lets a whole read of another table through, or changes how it is
    reported; the reads of the declared table, and the call and rebuild reaching them, are reported with no bound."""
    before = no_whole_reads_findings(_config(tmp_path, {}))
    assert _about(before, "in Index.entity_ids: whole-select entities"), before
    assert _about(before, "in known: calls-whole-read Index.entity_ids"), before
    assert _about(before, "in refresh: whole-call rebuild"), before
    after = no_whole_reads_findings(_config(tmp_path, {"entities": _STORY}))
    accounts = _about(before, "in Index.every_account: whole-select accounts")
    assert accounts, before
    assert _about(after, "accounts") == accounts, after


@pytest.mark.parametrize("reason", ["", "   ", "derived, rebuilt"])
def test_a_declaration_with_no_reason_is_refused(tmp_path: Path, reason: str) -> None:
    """Flips if a bound with no reason (or one under 30 characters) is accepted, or lets its table's reads through."""
    findings = no_whole_reads_findings(
        _config(tmp_path, {"entities": PartitionBound(partition="story", reason=reason)})
    )
    assert _about(findings, "partition_bounds entities: partition-bound-no-reason"), findings
    assert _about(findings, "in Index.entity_ids: whole-select entities"), findings


def test_a_declaration_naming_no_partition_is_refused(tmp_path: Path) -> None:
    """Flips if a bound that names no partition is accepted: the bound is what the printed line names."""
    findings = no_whole_reads_findings(_config(tmp_path, {"entities": PartitionBound(partition="", reason=_REASON)}))
    assert _about(findings, "partition_bounds entities: partition-bound-no-partition"), findings
    assert _about(findings, "in Index.entity_ids: whole-select entities"), findings


def test_a_declaration_naming_a_table_no_declaration_creates_is_refused(tmp_path: Path) -> None:
    """Flips if a bound on a table the gate's declarations do not hold (a typo, a dropped table) is accepted: a stale
    declaration must fail, never sit silently."""
    findings = no_whole_reads_findings(_config(tmp_path, {"entitys": _STORY}))
    assert _about(findings, "partition_bounds entitys: partition-bound-unknown-table"), findings
    assert _about(findings, "in Index.entity_ids: whole-select entities"), findings


def test_a_declaration_no_whole_read_goes_through_is_refused(tmp_path: Path) -> None:
    """Flips if a bound on a declared table no whole read of the walk names is kept: a dead allowance would let the
    next whole read of it through unjudged."""
    findings = no_whole_reads_findings(_config(tmp_path, {"entities": _STORY, "accounts": _STORY}))
    assert _about(findings, "partition_bounds accounts") == [], findings
    keyed = no_whole_reads_findings(
        NoWholeReadsConfig(
            repo_root=tmp_path,
            src_roots=(tmp_path / "src",),
            ledger_dir=tmp_path,
            dependency_schema=False,
            partition_bounds={"entities": _STORY},
            excluded_prefixes=("src/index.py",),
        )
    )
    assert _about(keyed, "partition_bounds entities: partition-bound-unused"), keyed


#: a sqlite-vec ANN table as scriob's engine creates it: its width interpolated, its key the ``PRIMARY KEY`` column
_VEC = """
    def create_vector_index(conn, dim):
        conn.execute(
            "CREATE VIRTUAL TABLE IF NOT EXISTS vchunks USING vec0("
            f"chunk_key TEXT PRIMARY KEY, embedding float[{int(dim)}] distance_metric=cosine, "
            "entity_id TEXT, path TEXT)"
        )


    class Vectors:
        def __init__(self, conn):
            self._conn = conn

        def nearest(self, vector, k):
            return self._conn.execute(
                "SELECT entity_id, distance FROM vchunks WHERE embedding MATCH ? AND k = ? ORDER BY distance",
                (vector, k),
            ).fetchall()

        def one(self, chunk_key):
            return self._conn.execute("SELECT entity_id FROM vchunks WHERE chunk_key = ?", (chunk_key,)).fetchone()
"""


def _vec_config(tmp_path: Path, bounds: dict[str, PartitionBound]) -> NoWholeReadsConfig:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "vectors.py").write_text(textwrap.dedent(_VEC), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    return NoWholeReadsConfig(
        repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False, partition_bounds=bounds
    )


def test_a_sqlite_vec_table_is_declared_keyed_by_its_primary_key_and_may_be_bounded(tmp_path: Path) -> None:
    """Flips if a ``CREATE VIRTUAL TABLE ... USING vec0(...)`` declares no table (its reads unknown-schema, a bound on
    it refused as unknown), if its ``PRIMARY KEY`` column does not key a read, or if a bound on it does not let its
    nearest-neighbour read through."""
    unbounded = no_whole_reads_findings(_vec_config(tmp_path, {}))
    assert _about(unbounded, "unknown-schema vchunks") == [], unbounded
    assert _about(unbounded, "in Vectors.one:") == [], unbounded
    assert _about(unbounded, "in Vectors.nearest:"), unbounded
    bounded = no_whole_reads_findings(_vec_config(tmp_path, {"vchunks": _STORY}))
    assert bounded == [], bounded


#: tables named in a loop over a fixed tuple, as scriob's engine deletes one file's rows from each of its tables
_LOOPED = """
    DDL = (
        "CREATE TABLE IF NOT EXISTS entities (id TEXT NOT NULL, path TEXT NOT NULL);"
        "CREATE TABLE IF NOT EXISTS pages (path TEXT PRIMARY KEY, body TEXT NOT NULL)"
    )

    _TABLES = ("entities", "pages")


    class Store:
        def __init__(self, conn):
            self._conn = conn

        @property
        def _maintained(self):
            return _TABLES

        def delete_path(self, rel_path):
            for table in self._maintained:
                self._conn.execute(f"DELETE FROM {table} WHERE path = ?", (rel_path,))

        def clear(self):
            for table in self._maintained:
                self._conn.execute(f"DELETE FROM {table}")
"""


def test_a_declared_loop_name_judges_a_raw_statement_once_per_table(tmp_path: Path) -> None:
    """Flips if a raw statement interpolating a loop name ``declared_parameters`` declares is judged as written (its
    relation unknown, ``{}``) rather than once per declared table: each table's own key keys its delete by path, and a
    bound on the keyless one lets its whole delete through."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "store.py").write_text(textwrap.dedent(_LOOPED), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    declared = {"Store.delete_path.table": ("entities", "pages"), "Store.clear.table": ("entities", "pages")}
    findings = no_whole_reads_findings(
        NoWholeReadsConfig(
            repo_root=tmp_path,
            src_roots=(src,),
            ledger_dir=tmp_path,
            dependency_schema=False,
            declared_parameters=declared,
            partition_bounds={"entities": _STORY},
        )
    )
    assert _about(findings, "{}") == [], findings
    assert _about(findings, "in Store.clear: whole-delete pages"), findings
    assert [finding.split(" -- ")[0] for finding in findings] == ["src/store.py:24 in Store.clear: whole-delete pages"]
