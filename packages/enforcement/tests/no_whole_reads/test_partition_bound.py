"""A table bounded by one partition of derived data (``NoWholeReadsConfig.partition_bounds``, owner ruling 2026-12-23
for 0.101.0): a table holding one partition's rows (one story's index, rebuilt from that story's source) is read whole
by design, so a whole read of it passes and is printed naming its bound. A read of any table not declared fails as it
always did, joined to a bounded one or not; a declaration with no reason, or naming a table no declaration the gate
reads creates, is refused and lets nothing through."""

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

        def forget(self, path):
            self._conn.execute("DELETE FROM entities WHERE path = ?", (path,))


    def known(index: Index):
        return index.entity_ids()


    def refresh(index: Index, rows):
        index.rebuild(rows)
"""

_REASON = "one story's derived index, rebuilt whole from that story's markdown (CM-9)"

_STORY = PartitionBound(partition="story", reason=_REASON)


def _config(tmp_path: Path, bounds: dict[str, PartitionBound], ledger: str = "") -> NoWholeReadsConfig:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "index.py").write_text(textwrap.dedent(_INDEX), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text(ledger, encoding="utf-8")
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
        "in Index.forget: unknown-schema entities",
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


#: a cold-start exemption of ``Index.entity_ids``, with its proving and speed tests
_COLD_LEDGER = (
    "src/index.py :: Index.entity_ids :: 1 :: cold-start :: "
    "tests/test_cold.py::test_entity_ids_runs_only_on_an_empty_copy :: "
    "tests/test_cold.py::test_entity_ids_is_within_its_calibrated_budget :: "
    "the first start of an empty copy, with no checkpoint in L2 to load\n"
)

_COLD_PROOF = """
    async def test_entity_ids_runs_only_on_an_empty_copy():
        index = Index()
        assert index.entity_ids

    async def test_entity_ids_is_within_its_calibrated_budget():
        baseline = await plain_read_seconds(conn, "SELECT * FROM t")
        took = await best_seconds(Index().entity_ids)
        assert not budget_problem("entity_ids", took, baseline)
"""


def test_a_bounded_read_an_exemption_already_accepts_is_not_printed_as_the_bound_s(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flips if a read of a bounded table that a sound exemption already lets through is printed as
    ``partition-bound`` too: the printed list names only the reads the bound is what lets through."""
    (tmp_path / "tests").mkdir()
    (tmp_path / "tests" / "test_cold.py").write_text(textwrap.dedent(_COLD_PROOF), encoding="utf-8")
    findings = no_whole_reads_findings(_config(tmp_path, {"entities": _STORY}, ledger=_COLD_LEDGER))
    assert findings == _about(findings, "accounts"), findings
    printed = [line for line in capsys.readouterr().err.splitlines() if line.startswith("partition-bound ")]
    assert not [line for line in printed if "in Index.entity_ids:" in line], printed
    assert [line for line in printed if "in Index.entity_count: whole-aggregate entities" in line], printed


#: a bounded table joined to another: by the other's key (one row per partition row), and by no key of it
_JOINED = """
    class Joined:
        def __init__(self, conn):
            self._conn = conn

        def by_owner_name(self):
            return self._conn.execute(
                "SELECT e.id, a.id FROM entities e JOIN accounts a ON a.owner = e.name"
            ).fetchall()

        def every_pair(self):
            return self._conn.execute("SELECT e.id, a.id FROM entities e, accounts a").fetchall()

        def by_account_key(self):
            return self._conn.execute(
                "SELECT e.id, a.owner FROM entities e JOIN accounts a ON a.id = e.name"
            ).fetchall()

        def rebuild_pairs(self):
            self._conn.execute("DELETE FROM entities")
            return self.every_pair()

        def filtered(self, extra):
            return self._conn.execute(
                f"SELECT e.id, a.id FROM entities e JOIN accounts a ON a.id = e.name WHERE e.path = ? AND {extra}"
            ).fetchall()

        def drop_by_owner(self):
            self._conn.execute("DELETE FROM entities USING accounts a WHERE entities.name = a.owner")

        def stamp_by_owner(self, path):
            self._conn.execute("UPDATE entities SET path = ? FROM accounts a WHERE entities.name = a.owner", (path,))

        def drop_for_account(self, account, path):
            self._conn.execute(
                "DELETE FROM entities USING accounts a WHERE a.id = ? AND entities.name = a.owner AND entities.path = ?",
                (account, path),
            )

        def drop_matched(self):
            self._conn.execute("DELETE FROM accounts USING entities e WHERE accounts.id = e.name")

        def named(self, name):
            return self._conn.execute(
                "WITH picked AS (SELECT name FROM entities WHERE name = ?) "
                "SELECT a.owner FROM accounts a JOIN picked p ON a.id = p.name",
                (name,),
            ).fetchall()


    def reindex(joined: Joined):
        return joined.rebuild_pairs()


    class Store:
        def __init__(self, conn):
            self._conn = conn

        def rebuild_entities(self, rows):
            self._conn.execute("DELETE FROM entities")
            self._conn.executemany("INSERT INTO entities VALUES (?, ?, ?)", rows)

        def clear_accounts(self):
            self._conn.execute("DELETE FROM accounts")

        def rebuild_both(self, rows):
            self.rebuild_entities(rows)
            self.clear_accounts()


    def refill(store: Store, rows):
        store.rebuild_both(rows)
"""


def _joined_config(tmp_path: Path, bounds: dict[str, PartitionBound]) -> NoWholeReadsConfig:
    src = tmp_path / "src"
    src.mkdir(exist_ok=True)
    (src / "schema.py").write_text(textwrap.dedent(_SCHEMA), encoding="utf-8")
    (src / "joined.py").write_text(textwrap.dedent(_JOINED), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    return NoWholeReadsConfig(
        repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False, partition_bounds=bounds
    )


@pytest.mark.parametrize("function", ["Joined.by_owner_name", "Joined.every_pair"])
def test_a_bounded_table_joined_to_an_undeclared_table_read_by_no_key_is_reported(
    tmp_path: Path, function: str
) -> None:
    """Flips if a bound on the first table of a join (``JOIN ... ON`` a non-key column, or a comma) lets the other
    table's whole read through: the judge applies the bound per relation, so it goes on to ``accounts`` and reports
    it, while the bounded table's own read passes."""
    findings = no_whole_reads_findings(_joined_config(tmp_path, {"entities": _STORY}))
    assert _about(findings, f"in {function}: whole-select accounts"), findings
    assert _about(findings, f"in {function}: whole-select entities") == [], findings
    assert _about(findings, "in Joined.by_account_key:") == [], findings


@pytest.mark.parametrize("function", ["Joined.drop_by_owner", "Joined.stamp_by_owner"])
def test_a_bounded_write_target_does_not_hide_its_using_or_from_read(tmp_path: Path, function: str) -> None:
    """Flips if a bound on a ``DELETE``'s or an ``UPDATE``'s target lets the table its ``USING`` or ``FROM`` reads by
    no key through: that read is judged as a read (Pace 2026-12-23) and reported, the target's own write passing."""
    findings = no_whole_reads_findings(_joined_config(tmp_path, {"entities": _STORY}))
    assert _about(findings, f"in {function}: unbound-where accounts"), findings
    assert _about(findings, f"in {function}: unbound-where entities") == [], findings


def test_a_bounded_table_beside_a_bare_interpolation_does_not_hide_the_other_table(tmp_path: Path) -> None:
    """Flips if, in a statement whose predicates an interpolation written bare unbinds (so nothing it sees keys a
    read), a bound on its first table lets the joined table through: the bound counts there too, relation by
    relation, and the other table's read is reported."""
    findings = no_whole_reads_findings(_joined_config(tmp_path, {"entities": _STORY}))
    assert _about(findings, "in Joined.filtered: unknown-predicate accounts"), findings
    assert _about(findings, "in Joined.filtered: unknown-predicate entities") == [], findings


def test_a_table_keyed_through_a_bounded_one_passes_and_the_bound_is_printed(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flips if a table read by its key from a bounded table's rows (a join on its key, a write ``USING`` the bounded
    table, a CTE seeded from it) is reported, or reported without the bound, or if the bounded table's read that keys
    it is not printed as the bound's."""
    unbounded = no_whole_reads_findings(_joined_config(tmp_path, {}))
    for function in ("Joined.by_account_key", "Joined.drop_matched", "Joined.named"):
        assert _about(unbounded, f"in {function}:"), (function, unbounded)
    capsys.readouterr()
    findings = no_whole_reads_findings(_joined_config(tmp_path, {"entities": _STORY}))
    printed = capsys.readouterr().err.splitlines()
    for function, symbol in (
        ("Joined.by_account_key", "whole-select entities"),
        ("Joined.drop_matched", "unbound-where entities"),
        ("Joined.named", "unknown-schema entities"),
    ):
        assert _about(findings, f"in {function}:") == [], findings
        assert any(
            line.startswith("partition-bound story ") and f"in {function}: {symbol}" in line for line in printed
        ), (function, printed)


def test_a_whole_call_reaching_a_join_of_a_bounded_table_and_an_unkeyed_one_is_reported(tmp_path: Path) -> None:
    """Flips if a ``whole-call`` whose every reached function reads a bounded table passes although one of them also
    reads another table whole in the same statement: the whole-call pass reads the same per-relation judgement."""
    findings = no_whole_reads_findings(_joined_config(tmp_path, {"entities": _STORY}))
    assert _about(findings, "in reindex: whole-call rebuild_pairs"), findings


def test_a_whole_call_reaching_a_bounded_function_and_an_unbounded_one_is_reported(tmp_path: Path) -> None:
    """Flips if a ``whole-call`` passes when only some of the functions it reaches are bounded by a partition (every
    one must be): ``refill`` reaches the bounded ``Store.rebuild_entities`` and the unbounded
    ``Store.clear_accounts``."""
    findings = no_whole_reads_findings(_joined_config(tmp_path, {"entities": _STORY}))
    assert _about(findings, "in refill: whole-call rebuild_both"), findings
    assert _about(findings, "in Store.rebuild_both: whole-call rebuild_entities") == [], findings


def test_a_join_of_two_bounded_tables_passes(tmp_path: Path, capsys: pytest.CaptureFixture[str]) -> None:
    """Flips if a join whose every table is bounded by a partition is still reported, or the whole-calls reaching
    only such reads are, or if a bounded table a write's ``USING`` reads by its own key is printed as the bound's."""
    findings = no_whole_reads_findings(_joined_config(tmp_path, {"entities": _STORY, "accounts": _STORY}))
    assert findings == [], findings
    printed = [line for line in capsys.readouterr().err.splitlines() if "in Joined.drop_for_account:" in line]
    assert [line for line in printed if "unknown-schema entities" in line], printed
    assert [line for line in printed if "accounts" in line] == [], printed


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


@pytest.mark.parametrize(
    ("columns", "key"),
    [
        ("chunk_key TEXT PRIMARY KEY, embedding float[8], story TEXT partition key, +label TEXT", "chunk_key"),
        ("embedding float[8], story TEXT partition key, +label TEXT", "rowid"),
    ],
)
def test_a_sqlite_vec_table_is_keyed_by_its_primary_key_or_else_its_rowid(
    tmp_path: Path, columns: str, key: str
) -> None:
    """Flips if a ``vec0`` table declaring no ``PRIMARY KEY`` column is not keyed by its ``rowid`` (a read by rowid
    then ``unknown-schema``), or if its ``partition key`` column keys a read."""
    src = tmp_path / "src"
    src.mkdir()
    module = f"""
        DDL = "CREATE VIRTUAL TABLE IF NOT EXISTS vrows USING vec0({columns})"


        class Rows:
            def __init__(self, conn):
                self._conn = conn

            def one(self, value):
                return self._conn.execute("SELECT label FROM vrows WHERE {key} = ?", (value,)).fetchone()

            def of_story(self, story):
                return self._conn.execute("SELECT label FROM vrows WHERE story = ?", (story,)).fetchall()
    """
    (src / "rows.py").write_text(textwrap.dedent(module), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    findings = no_whole_reads_findings(
        NoWholeReadsConfig(repo_root=tmp_path, src_roots=(src,), ledger_dir=tmp_path, dependency_schema=False)
    )
    assert _about(findings, "in Rows.one:") == [], findings
    assert _about(findings, "in Rows.of_story: non-key-where vrows"), findings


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


#: a keyset listing of a bounded table whose second sort column names no index
_LISTING = """
    from typing import Final

    from threetears.core.collections.schema_backed import Index, TableSchema

    DATASOURCES = TableSchema(
        name="datasources",
        primary_key="id",
        columns=[],
        indexes=(
            Index("ds_kind_name", "kind", "name", purpose="src/listing.py::list_rows"),
            Index("ds_kind_created", "kind", "date_created", purpose="src/listing.py::list_rows"),
        ),
    )

    _SORT_COLUMNS: Final = {
        Field.NAME: SortColumn(column="name", index="ds_kind_name"),
        Field.CREATED: SortColumn(column="date_created"),
    }

    async def list_rows(pool, position, limit, spec):
        params = [limit + 1]
        conditions: list[str] = [f"kind = ${len(params) + 1}"]
        if position is not None:
            conditions.append(keyset_condition(spec, position, params))
        where_clause = where_sql(conditions)
        return await pool.fetch(f"SELECT * FROM datasources {where_clause} ORDER BY {order_by_clause(spec)} LIMIT $1")

    async def endpoint(pool, sort):
        spec = _SORT_COLUMNS[sort]
        return await list_rows(pool, None, 50, spec)

    async def every_source(pool):
        return await pool.fetch("SELECT id FROM datasources")
"""


def test_a_keyset_listing_of_a_bounded_table_sorted_by_no_index_is_still_reported(tmp_path: Path) -> None:
    """Flips if a partition bound lets an ``unkeyed-sort`` through: a listing's sort column naming no index fitting it
    is a wrong declaration of its pages, not a whole read, so a bound on the table never accepts it (while the
    table's whole select passes by the bound)."""
    src = tmp_path / "src"
    src.mkdir()
    (src / "listing.py").write_text(textwrap.dedent(_LISTING), encoding="utf-8")
    (tmp_path / "_no_whole_reads_exemptions.txt").write_text("", encoding="utf-8")
    findings = no_whole_reads_findings(
        NoWholeReadsConfig(
            repo_root=tmp_path,
            src_roots=(src,),
            ledger_dir=tmp_path,
            dependency_schema=False,
            partition_bounds={"datasources": _STORY},
        )
    )
    assert _about(findings, "in list_rows: unkeyed-sort datasources.date_created"), findings
    assert _about(findings, "in every_source:") == [], findings
