"""A call to a keyed-read helper is judged by the statement it sends: keyed when its literal key is, an
``unknown-predicate`` when the walk cannot read its arguments, a whole read when the key it names is not one."""

from __future__ import annotations

import ast
import re
from pathlib import Path

import pytest

from threetears.enforcement.no_whole_reads.helpers import (
    REVIEWED_ACL_MODULE,
    REVIEWED_VISIBLE_RECEIVER,
    UNSEEN,
    helper_statements,
    narrows,
)
from threetears.enforcement.no_whole_reads.schema import COPY_PREFIX, SchemaCatalog, collect_schema
from threetears.enforcement.no_whole_reads.sql import Reader, judge_sql
from threetears.enforcement.no_whole_reads.walker import DEFAULT_NARROWING_KEYWORDS

#: the function the purposed sweep index names
_SWEEP = "src/app.py::sweep"

_DDL = f"""
CREATE TABLE results (state TEXT, geo TEXT, id BIGINT, stamp TIMESTAMPTZ, kind TEXT, PRIMARY KEY (state, geo, id));
CREATE TABLE leases (purpose TEXT, key TEXT, expires_at TIMESTAMPTZ, PRIMARY KEY (purpose, key));
CREATE TABLE tenant_leases (customer_id UUID, key TEXT, expires_at TIMESTAMPTZ, PRIMARY KEY (customer_id, key));
-- purpose: {_SWEEP}
-- plan_test: tests/test_app.py::test_sweep_plan
CREATE INDEX tenant_leases_by_expiry ON tenant_leases (customer_id, expires_at);
CREATE TABLE grants (who TEXT, state TEXT, PRIMARY KEY (who, state));
CREATE TABLE fence (signal TEXT PRIMARY KEY, run_id BIGINT);
-- purpose: src/app.py::reader
-- plan_test: tests/test_app.py::test_fence_plan
CREATE INDEX fence_by_signal_c ON fence (signal COLLATE "C" ASC);
CREATE TABLE unindexed (name TEXT, run_id BIGINT PRIMARY KEY);
CREATE TABLE threads (thread_id TEXT, checkpoint_id TEXT, PRIMARY KEY (thread_id, checkpoint_id));
CREATE TABLE relations (id UUID PRIMARY KEY, customer_id UUID, name TEXT);
-- purpose: src/app.py::reader
-- plan_test: tests/test_app.py::test_relations_plan
CREATE INDEX relations_by_customer ON relations (customer_id, name, id);
-- purpose: src/app.py::reader
-- plan_test: tests/test_app.py::test_relations_plan
CREATE INDEX relations_by_lower_name ON relations (lower(name), id);
-- purpose: src/app.py::reader
-- plan_test: tests/test_app.py::test_relations_plan
CREATE INDEX relations_by_folded_name ON relations ((lower(name) COLLATE "C") ASC, customer_id ASC);
CREATE TABLE nodes (id UUID PRIMARY KEY, kind TEXT, metadata JSONB);
-- purpose: src/app.py::reader
-- plan_test: tests/test_app.py::test_nodes_plan
CREATE INDEX nodes_by_kind_pod ON nodes (kind, (metadata->>'pod'));
-- purpose: src/app.py::reader
-- plan_test: tests/test_app.py::test_nodes_plan
CREATE INDEX nodes_by_pod ON nodes ((metadata->>'pod'));
CREATE TABLE docs (id UUID PRIMARY KEY, owner TEXT, embedding vector(3));
-- purpose: src/app.py::reader
-- plan_test: tests/test_app.py::test_docs_plan
CREATE INDEX docs_by_embedding ON docs USING hnsw (embedding vector_cosine_ops);
"""


@pytest.fixture
def schema(tmp_path: Path) -> SchemaCatalog:
    (tmp_path / "src").mkdir()
    (tmp_path / "src" / "v001.sql").write_text(_DDL, encoding="utf-8")
    return collect_schema(tmp_path, (tmp_path / "src",))


#: what a call written here spells for the names the walk writes a reviewed acl clause onto once it has tied it to
#: the acl package: ``VisibleCustomers.fragment``'s receiver (:data:`REVIEWED_VISIBLE_RECEIVER`) and a builder's
#: module (:data:`REVIEWED_ACL_MODULE`), names a source spelling is itself a finding
_REVIEWED_SPELLED = {"REVIEWED_VISIBLE": REVIEWED_VISIBLE_RECEIVER, "REVIEWED_ACL": REVIEWED_ACL_MODULE}


def _call(code: str) -> ast.Call:
    node = ast.parse(code).body[0]
    assert isinstance(node, ast.Expr) and isinstance(node.value, ast.Call)
    for name in ast.walk(node.value):
        if isinstance(name, ast.Name) and name.id in _REVIEWED_SPELLED:
            name.id = _REVIEWED_SPELLED[name.id]
    return node.value


def _sent(code: str) -> list[str]:
    """The SQL of each statement the helper call in ``code`` sends, every one of which the walk read."""
    statements = list(helper_statements(_call(code)))
    assert all(statement.sql is not UNSEEN for statement in statements), statements
    return [statement.sql for statement in statements if statement.sql is not None]


def _judged(code: str, schema: SchemaCatalog, name: str = "src/app.py::reader") -> list[list[tuple[str, str]]]:
    judged = []
    for statement in helper_statements(_call(code)):
        assert statement.sql is not UNSEEN, statement
        reader = Reader(schema, frozenset({name}))
        judged.append([(finding.kind, finding.table.strip('"')) for finding in judge_sql(statement.sql, reader)])
    return judged


@pytest.mark.parametrize(
    "code",
    [
        # a keyed batch by a leading part of the key, or by the key's rest after a pinned prefix
        'read_keyed(c, "results", keys=KeyBatch(("state", "geo"), ks), columns=cols)',
        'read_keyed_arrow(c, "results", keys=KeyBatch(("id",), ks), by={"state": s, "geo": g}, types=t)',
        # read_keyed's statements, each sent as a COPY: judged as read_keyed is
        'copy_keyed_batch(c, "results", keys=KeyBatch(("state", "geo"), ks), columns=cols, force_quote=q)',
        # a fragment holding text the walk cannot see, bare inside it: the helper ANDs each fragment inside its own
        # parentheses, so nothing in it unbinds the pins (Pace 2026-11-21, interpolations only in their own
        # parentheses: the helper writes every fragment so)
        'read_by(c, "results", by={"state": s, "geo": g, "id": i}, columns=cols, '
        "where=[Fragment('r.\"kind\" = $1 AND {}'), Fragment('{}')])",
        # a page after a bound prefix, ordered by the key's next column; one across the whole key
        'keyset_page(c, "results", columns=cols, by={"state": s}, order=[Sort("geo"), Sort("id", "bigint")], limit=5)',
        'keyset_page(c, "results", columns=cols, by={}, order=[Sort("state"), Sort("geo"), Sort("id")], limit=5)',
        # its visibility a keyed probe, or a reviewed caller-visibility builder
        'keyset_page(c, "results", columns=cols, by={"state": s}, order=[Sort("geo"), Sort("id")], limit=5, '
        'visible=[exists_keyed("grants", on={"state": "state"}, by={"who": w})])',
        'keyset_page(c, "results", columns=cols, by={"state": s}, order=[Sort("geo"), Sort("id")], limit=5, '
        "visible=[Fragment.of(REVIEWED_ACL.caller_visible_customer_clause(user_id=u, customer_id_column=x, "
        "scope_namespace_type=n))])",
        # the caller's visible customers as a bound set (VisibleCustomers.fragment), as the walk writes it once it has
        # tied the receiver to that class (``REVIEWED_VISIBLE``, see _call): the page is theirs, by their index
        'keyset_page(c, "relations", columns=cols, by={}, order=[Sort("name"), Sort("id", "uuid")], limit=5, '
        "visible=[REVIEWED_VISIBLE.fragment('t.\"customer_id\"', platform_rows=True)])",
        # a sort by an expression an index holds
        'keyset_page(c, "relations", columns=cols, by={}, '
        'order=[Sort("name_key", expression=\'lower(t."name")\'), Sort("id", "uuid")], limit=5)',
        # ... in an explicit collation the index holds it in (the hub's name-search pages, v158), page after page;
        # a collation written quoted or bare is the same collation
        'keyset_page(c, "relations", columns=cols, by={}, '
        'order=[Sort("name_folded", expression=\'lower(t."name") COLLATE "C"\'), Sort("customer_id", "uuid")], '
        "limit=5, cursor=k)",
        'keyset_page(c, "relations", columns=cols, by={}, '
        'order=[Sort("name_folded", expression=\'lower(t."name") COLLATE C\'), Sort("customer_id", "uuid")], '
        "limit=5, cursor=k)",
        'keyset_rows(c, "relations", columns=cols, by={}, '
        'order=[Sort("name_folded", expression=\'lower(t."name") COLLATE "C"\'), Sort("customer_id", "uuid")], '
        "page=500)",
        # every row of a prefix, page after page
        'keyset_rows(c, "results", columns=cols, by={"state": s}, order=[Sort("geo"), Sort("id", "bigint")], page=500)',
        # a scope's changed rows by hash: its keys and hashes paged in the key's order, then those keys read
        'read_changed(c, "results", key=["state", "geo", Sort("id", "bigint")], columns=cols, held=h, '
        'hash_columns=hc, by={"state": s})',
        # ... its key handed at run time (a source's own key): phase 1 judged by its pins, a leading key's here
        # (R-D, coordinator 2026-11-12)
        'read_changed(c, "results", key=list(source.key), columns=cols, held=h, hash_columns=hc, by={"state": s})',
        'count_at_most(c, "results", by={"state": s}, at_most=3, order=["state", "geo", "id"])',
        # many scopes' group hashes in one statement: the scopes' rows, bound by the key's leading column
        'group_hashes(c, "results", scope="state", scopes=ss, group="geo", hash_columns=hc)',
        'group_hashes(c, "results", scope=Sort("state"), scopes=ss, group="geo", hash_columns=hc, '
        "where=[Fragment('t.\"geo\" = ANY($1)', (g,))])",
        # a delete of the rows a prefix names, through the C-ordered index its reader's purpose names
        'delete_keyed(c, "fence", prefix={"signal": p}, returning=("signal",))',
        'update_keyed(c, "fence", values={"run_id": r}, prefix={"signal": p})',
        # texts of a key prefix's rows, packed several to a row
        'read_packed(c, "results", "geo", by={"state": s}, packed_rows=5, items=100)',
        'read_packed(c, "results", "geo", where=[Fragment(\'r."state" = $1\', (s,))], packed_rows=5, items=9)',
        # a delete or update of the rows a key prefix or a batch of keys names
        'delete_keyed(c, "results", by={"state": s})',
        'delete_keyed(c, "results", keys=KeyBatch(("state", "geo", "id"), ks), returning=("id",))',
        'update_keyed(c, "results", values={"kind": k}, by={"state": s, "geo": g})',
        'update_keyed(c, "results", values={"kind": k}, keys=KeyBatch(("state", "geo", "id"), ks))',
        # a bounded look: any rows up to its limit, of the table or of a key's rows
        'any_rows(c, "results", ["state", "geo"], limit=500)',
        'any_rows(c, "results", cols, limit=1, by={"state": s})',
        'holds_any(c, "results", by={"state": s}, order=["state", "geo", "id"])',
        'holds_any(c, "results", order=("state", "geo", "id"))',
        'read_after(c, "results", columns=cols, id_column="id", after=0, limit=3, by={"state": s, "geo": g})',
        # an export's SELECT written out with literals: keyed as the bound read it writes out
        'literal_select("results", columns=cols, by={"state": AnyOf(ss)})',
        'literal_select("results", columns=cols, by={"state": s}, where=[Fragment(\'t."geo" IS NOT NULL\')])',
        # a change record read past its marks within the key prefix its by pins
        'read_past_marks(c, "results", columns=cols, marks={"up": m}, by={"state": s})',
        'read_past_marks(c, "results", columns=cols, marks={"up": m}, by={"state": s}, where=[Fragment(\'"geo" IS NULL\')])',
    ],
)
def test_a_helper_naming_a_key_is_keyed(code: str, schema: SchemaCatalog) -> None:
    """Flips if a keyed helper call is judged a whole read, or synthesizes no statement at all."""
    judged = _judged(code, schema)
    assert judged and all(findings == [] for findings in judged), judged


def test_a_sweep_of_a_key_prefix_is_keyed_anywhere(schema: SchemaCatalog) -> None:
    """Flips if a sweep binding a key prefix (purpose leads leases' key) is refused outside a purposed index."""
    code = 'delete_before("leases", collection=c, key=["purpose", "key"], column="expires_at", before=t, page=5, by={"purpose": p})'
    assert _judged(code, schema, "src/app.py::elsewhere") == [[]]


def test_a_tenant_sweep_is_keyed_only_through_the_index_naming_its_caller(schema: SchemaCatalog) -> None:
    """Flips if a sweep bound only by its tenant passes without its purposed index, or fails with it."""
    code = (
        'delete_before("tenant_leases", collection=c, key=["customer_id", "key"], column="expires_at", before=t, page=5, '
        'by={"customer_id": p})'
    )
    assert _judged(code, schema, _SWEEP) == [[]]
    assert _judged(code, schema, "src/app.py::elsewhere") != [[]]


def test_a_keyed_count_is_a_keyed_count(schema: SchemaCatalog) -> None:
    code = 'counts_by(c, "results", column="geo", values=AnyOf(g), by={"state": s})'
    assert _judged(code, schema) == [[("keyed-count", "results")]]


@pytest.mark.parametrize(
    "code",
    [
        # a count grouped by a column named at run time, its rows bound by a literal key pin (reports #55 ask 1)
        'counts_by(c, "results", column=column, by={"state": s})',
        'counts_by(c, "results", column=part.column, by={"state": AnyOf(ss)}, where=required)',
        # a literal key pin beside a mapping merged in at run time: the merge only narrows it (reports #55 ask 2)
        'counts_by(c, "results", column="geo", by={"state": AnyOf(ss), **others})',
        'counts_by(c, "results", column=column, by={"state": AnyOf(ss), **others}, where=required)',
        'counts_by_relations(c, {"a": "results"}, column=column, by={"state": AnyOf(ss), **others})',
    ],
)
def test_a_count_judged_by_its_literal_pins_beside_run_time_parts(code: str, schema: SchemaCatalog) -> None:
    """Flips if a grouped count whose literal ``by`` entry pins the key is left unknown because its grouped column or
    the rest of its pins are named at run time (reports #55 asks 1 and 2)."""
    assert _judged(code, schema) == [[("keyed-count", "results")]]


@pytest.mark.parametrize(
    "code",
    [
        # the literal entry pins no key: the merged pins may, but the walk cannot see them
        'counts_by(c, "results", column=column, by={"kind": k, **others})',
        'counts_by(c, "results", column="geo", by={"kind": AnyOf(ks), **others})',
    ],
)
def test_a_count_whose_literal_pins_bind_no_key_is_still_found(code: str, schema: SchemaCatalog) -> None:
    """Flips if a count beside run-time parts passes when its literal pins bind no key, or if its statement does not
    say its pins were merged (the walk then names it unknown-predicate, never a guessed non-key read)."""
    judged = _judged(code, schema)
    assert judged != [[("keyed-count", "results")]] and judged != [[]], judged
    assert [statement.merged for statement in helper_statements(_call(code))] == ["by"]


@pytest.mark.parametrize(
    ("code", "kind"),
    [
        # a batch of a later key column alone: every row is read to find them
        ('read_keyed(c, "results", keys=KeyBatch(("geo",), ks), columns=cols)', "whole-select"),
        ('copy_keyed_batch(c, "results", keys=KeyBatch(("geo",), ks), columns=cols)', "whole-select"),
        ('holds_any(c, "results", by={"kind": k}, order=["state", "geo", "id"])', "non-key-where"),
        ('count_at_most(c, "results", by={"kind": k}, at_most=3, order=["state", "geo", "id"])', "non-key-where"),
        # a page past a collated expression no index holds in that collation (only lower(name) COLLATE "C" is)
        (
            'keyset_page(c, "relations", columns=cols, by={}, order=[Sort("name_folded", '
            'expression=\'upper(t."name") COLLATE "C"\'), Sort("customer_id", "uuid")], limit=5, cursor=k)',
            "non-key-where",
        ),
        # a prefix delete on a column no index ranges
        ('delete_keyed(c, "unindexed", prefix={"name": p})', "non-key-where"),
        # ... or one only the primary key leads with: the prefix is a code-point (COLLATE "C") range, which a key in
        # the column's own collation does not order (and YugabyteDB hashes a key's first column): every row is read
        ('delete_keyed(c, "threads", prefix={"thread_id": p})', "non-key-where"),
        ('update_keyed(c, "threads", values={"checkpoint_id": r}, prefix={"thread_id": p})', "non-key-where"),
        ('update_keyed(c, "unindexed", values={"run_id": r}, prefix={"name": p})', "non-key-where"),
        # a packed read pinning a column no key leads with, or nothing
        ('read_packed(c, "results", "geo", by={"kind": k}, packed_rows=5, items=100)', "non-key-where"),
        ('read_packed(c, "results", "geo", packed_rows=5, items=100)', "whole-select"),
        # a relation ordered whole: every row read to order it
        ('ordered("results", [Sort("geo")])', "whole-select"),
        # a delete or update pinning a column no key leads with: every row is read to find them
        ('delete_keyed(c, "results", by={"kind": k})', "non-key-where"),
        ('update_keyed(c, "results", values={"geo": g}, by={"kind": k})', "non-key-where"),
        # a bounded look filtered on a column no key leads with
        ('any_rows(c, "results", cols, limit=5, by={"kind": k})', "non-key-where"),
        # the same listing with its customers' fragment missing: every customer's rows, by no index
        (
            'keyset_page(c, "relations", columns=cols, by={}, order=[Sort("name"), Sort("id", "uuid")], limit=5)',
            "non-key-where",
        ),
        # a sort by an expression no index holds
        (
            'keyset_page(c, "relations", columns=cols, by={}, '
            'order=[Sort("name_key", expression=\'upper(t."name")\'), Sort("id", "uuid")], limit=5)',
            "non-key-where",
        ),
        # a drain ordered by no index: each page reads and sorts every row
        ('keyset_rows(c, "results", columns=cols, by={}, order=[Sort("kind"), Sort("id")], page=500)', "non-key-where"),
        # group hashes scoped by a column no key leads with: every row is read to find the scopes'
        ('group_hashes(c, "results", scope="kind", scopes=ss, group="geo", hash_columns=hc)', "non-key-where"),
        # a literal select pinning no key column: every row is read for its filter
        ('literal_select("results", columns=cols, by={"kind": AnyOf(ks)})', "non-key-where"),
        # a relation's fingerprint (count and key digest), judged where it is built: whole with no filters, a predicate
        # the walk cannot read with them (coordinator 2026-11-14: the drivers declare their warehouse reads)
        ('fingerprint_sql("results", key, row_number=n)', "whole-aggregate"),
        ('postgres_fingerprint_sql("results", key, filters)', "unknown-predicate"),
        # a change record read past its marks pinning no key: every row's stamps are read
        ('read_past_marks(c, "results", columns=cols, marks={"up": m}, by={"kind": k})', "non-key-where"),
        # a changed-rows read keyed by no key of its relation: its hash pages read and sort every row
        (
            'read_changed(c, "results", key=["kind", "id"], columns=cols, held=h, hash_columns=hc, by={})',
            "non-key-where",
        ),
        # ... its key handed at run time: judged by its pins alone (R-D, coordinator 2026-11-12), none a whole read,
        # a column no key leads with read for its filter
        ('read_changed(c, "results", key=key, columns=cols, held=h, hash_columns=hc, by={})', "whole-select"),
        ('read_changed(c, "results", key=key, columns=cols, held=h, hash_columns=hc, by={"kind": k})', "non-key-where"),
    ],
)
def test_a_helper_naming_no_key_is_a_whole_read(code: str, kind: str, schema: SchemaCatalog) -> None:
    """Flips if a helper call passes on its name alone, whatever key it names."""
    judged = _judged(code, schema)
    assert any(found[0] == kind for findings in judged for found in findings), judged


@pytest.mark.parametrize(
    ("code", "argument"),
    [
        ('read_keyed(c, f(), keys=KeyBatch(("state",), ks), columns=cols)', "table"),
        ('read_keyed(c, table, keys=KeyBatch(("state",), ks), columns=cols)', "table"),
        ('read_keyed(c, "results", keys=batch, columns=cols)', "keys"),
        ('read_keyed(c, "results", keys=KeyBatch(f(), ks), columns=cols)', "keys"),
        ('keyset_page(c, "results", columns=cols, by=pinned, order=[Sort("geo")], limit=5)', "by"),
        ('keyset_page(c, "results", columns=cols, by={"state": s}, order=order, limit=5)', "order"),
        ('keyset_page(c, "results", columns=cols, by={"state": s}, order=[Sort(column)], limit=5)', "order"),
        ('keyset_page(c, "results", columns=cols, by={}, order=[Sort("geo")], limit=5, visible=[clause])', "visible"),
        # the caller's customers passed without their fragment: no reviewed builder says what it admits
        (
            'keyset_page(c, "results", columns=cols, by={"state": s}, order=[Sort("geo")], limit=5, visible=[customers])',
            "visible",
        ),
        # a builder as written, its callee not tied to the acl package by the walk: any function of the same name
        (
            'keyset_page(c, "results", columns=cols, by={"state": s}, order=[Sort("geo"), Sort("id")], limit=5, '
            "visible=[Fragment.of(caller_visible_customer_clause(user_id=u, customer_id_column=x, "
            "scope_namespace_type=n))])",
            "visible",
        ),
        # a ``.fragment(...)`` as written, its receiver not tied to VisibleCustomers by the walk: any object's method
        (
            'keyset_page(c, "relations", columns=cols, by={}, order=[Sort("name"), Sort("id", "uuid")], limit=5, '
            "visible=[customers.fragment('t.\"customer_id\"')])",
            "visible",
        ),
        ('counts_by(c, "results", column=name, values=AnyOf(g), by={"state": s})', "column"),
        # a run-time column bound to a set of values: a predicate no one can see
        ('counts_by(c, "results", column=name, values=AnyOf(g), by={"state": s, **others})', "column"),
        # a merged mapping with no literal entry
        ('counts_by(c, "results", column="geo", by={**others})', "by"),
        ('holds_any(c, "results", by={**pinned}, order=["state"])', "by"),
        ('holds_any(c, "results", by={"state": s})', "order"),
        ('count_at_most(c, "results", by={"state": s}, at_most=3)', "order"),
        ('count_at_most(c, "results", at_most=3, order=key)', "order"),
        ('delete_before("leases", collection=c, key=key, column="expires_at", before=t, page=5)', "key"),
        ('read_past_marks(c, "rel", columns=cols, marks=marks)', "marks"),
        # a run-time key whose by= the walk cannot read either
        ('read_changed(c, "results", key=key, columns=cols, held=h, hash_columns=hc, by=pinned)', "by"),
        ('group_hashes(c, "results", scope=column, scopes=ss, group="geo", hash_columns=hc)', "scope"),
        ('group_hashes(c, "results", scope="state", group="geo", hash_columns=hc)', "scopes"),
        # a look with no bound is no bounded look
        ('any_rows(c, "results", cols)', "limit"),
        ('delete_keyed(c, "results", by=pinned)', "by"),
        # a table named at run time read by a literal column: the walk cannot match it to any table's key
        ('read_row(c, table, by={"id": i})', "table"),
        ('read_row(c, table, by={pk_column: i, "id": j})', "table"),
    ],
)
def test_a_helper_whose_arguments_the_walk_cannot_read_is_unseen(code: str, argument: str) -> None:
    """Flips if a call the walk cannot read is passed (or judged on a guess) instead of named unknown-predicate."""
    statements = list(helper_statements(_call(code)))
    assert [(statement.sql, statement.unseen) for statement in statements] == [(UNSEEN, argument)]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # a generic collection's own row by its key column: keyed when the walk hands the helper ``pk`` (the column
        # flows from a declared key source, :mod:`~threetears.enforcement.no_whole_reads.keys`), as its SQL over
        # {pk} would be (``"{}"``: a table its caller names, as the walk writes it where the module declares no
        # template); a column whose NAME alone says key is no declared source, a predicate the walk cannot see
        ('delete_keyed(c, "{}", by={pk: i})', []),
        ('delete_keyed(c, "{}", by={pk_column: i})', ["unknown-schema"]),
        ('read_row(c, "{}", by={self._pk_column: i})', ["unknown-schema"]),
        # a write pinning a column named at run time that says nothing of the key (merge.repoint_user_rows' owner
        # column): a predicate the walk cannot see on a table it does not know
        ('update_keyed(c, "{}", values=v, by={user_column: u}, returning=pk)', ["unknown-schema"]),
        ('read_row(c, "results", by={column: v})', ["non-key-where"]),
        # every key column of a table the caller reads at run time, each bound to the row's value (SelectiveRestore's
        # live twin): keyed when the walk hands ``pk`` (a declared source), as SQL over {pk} would be; a list named
        # ``pk_columns`` the walk has not traced to one is not
        ('read_row(c, "{}", by=dict(zip(pk, key, strict=True)))', []),
        ('read_row(c, "{}", by=dict(zip(pk_columns, key, strict=True)))', ["unknown-schema"]),
        ('read_row(c, "results", by=dict(zip(columns, values)))', ["non-key-where"]),
        # a generic store's row by the primary key mapping its caller hands (SqlL3Backend.fetch_one / delete with no
        # schema registered; a generated collection's fetch_from_store): keyed, as its SQL over {table} / {pk} would
        # be; a mapping whose name says nothing of the key is a predicate the walk cannot see
        ("read_row(c, table, by=dict(pk))", []),
        ("delete_keyed(c, table, by=dict(pk))", []),
        ("read_row(c, tbl_name, by={pk: entity_id})", []),
        ("read_row(c, tbl_name, by={pk_column: entity_id})", ["unknown-schema"]),
        ("read_row(c, table, by=dict(filters))", ["unknown-schema"]),
        ('read_row(c, "results", by=dict(values))', ["non-key-where"]),
    ],
)
def test_a_by_column_named_at_run_time_is_judged_as_its_interpolation(
    code: str, expected: list[str], schema: SchemaCatalog
) -> None:
    """Flips if a ``by`` column the walk hands as the declared key (``pk``) stays unknown where SQL interpolating it
    would be judged, or a column named at run time passes on its name alone (``pk_column``, ``self._pk_column``)."""
    assert [[kind for kind, _ in findings] for findings in _judged(code, schema)] == [expected]


def test_an_ordered_step_is_judged_by_the_step_it_orders() -> None:
    """Flips if an ordered step over another step sends a statement of its own (the step it orders is judged where it
    is written), or one over a relation reads nothing."""
    assert list(helper_statements(_call('ordered(scan(c, "results"), [Sort("geo")], limit=3)'))) == []
    assert [s.sql for s in helper_statements(_call('ordered(change, [Sort("geo")])'))] == [
        "SELECT * FROM {change} AS t"
    ]


def test_any_other_call_sends_nothing() -> None:
    assert list(helper_statements(_call('fetch("SELECT 1")'))) == []
    assert list(helper_statements(_call('empty_tables(c, ["results"])'))) == []


@pytest.mark.parametrize(
    ("code", "narrowed"),
    [
        ("keyset_pages(c, head, key, page_size=10, after=last)", False),
        ("read_l3_rows(c, t, cols, key, since=mark)", False),
        ('keyset_pages(c, head, key, page_size=10, where={"state": s}, after=last)', True),
        ("read_l3_rows(c, t, cols, key, where_any=sets)", True),
    ],
)
def test_where_a_pager_starts_does_not_narrow_it(code: str, narrowed: bool) -> None:
    """Flips if a drain narrowed only by ``after=`` (every row from a place on) counts as keyed."""
    assert narrows(_call(code), DEFAULT_NARROWING_KEYWORDS) is narrowed


def test_a_reap_is_judged_as_the_paged_update_it_sends(schema: SchemaCatalog) -> None:
    """Flips if a paged update passes on a column no key or purposed index leads, or fails on a key prefix."""
    keyed = (
        'update_before("leases", collection=c, key=["purpose", "key"], column="expires_at", before=t, set_to={"purpose": x}, '
        'page=5, by={"purpose": p})'
    )
    assert _judged(keyed, schema) == [[]]
    unkeyed = (
        'update_before("tenant_leases", collection=c, key=["customer_id", "key"], column="expires_at", before=t, '
        'set_to={"customer_id": x}, page=5, by={"customer_id": p})'
    )
    assert _judged(unkeyed, schema, "src/app.py::elsewhere") != [[]]
    assert [
        s.unseen for s in helper_statements(_call('update_before("leases", collection=c, key=k, column="e", set_to=s)'))
    ] == ["key"]


@pytest.mark.parametrize(
    ("code", "expected"),
    [
        # a generic reader's keyed batch over the table it is handed, by that table's key: keyed when the walk hands
        # the helper ``pk`` (the columns flow from a declared key source), as its SQL would be
        ("read_keyed_arrow(l3, table.name, keys=KeyBatch(pk, chunk, casts), types=types)", []),
        ("delete_keyed(c, rows_stage, keys=KeyBatch(tuple(pk), named, as_list=True))", []),
        # columns the walk has not traced to a declared source, whatever they are named: a predicate it cannot see
        ("read_keyed_arrow(l3, table.name, keys=KeyBatch(table.columns, chunk), types=types)", ["unknown-predicate"]),
        (
            "read_keyed_arrow(l3, table.name, keys=KeyBatch(table.key, chunk, casts), types=types)",
            ["unknown-predicate"],
        ),
        ("delete_keyed(c, rows_stage, keys=KeyBatch(tuple(key), named, as_list=True))", ["unknown-schema"]),
        ("read_keyed(c, table, keys=KeyBatch(list(self.key_columns), ks))", ["unknown-predicate"]),
        ("read_keyed(c, table, keys=KeyBatch(tuple(columns), ks))", ["unknown-predicate"]),
    ],
)
def test_a_generic_keyed_batch_is_judged_as_its_interpolated_sql(
    code: str, expected: list[str], schema: SchemaCatalog
) -> None:
    """Flips if a generic reader's batch by its table's key is refused, or one by another column passes."""
    assert [[kind for kind, _ in findings] for findings in _judged(code, schema)] == [expected]


def test_a_page_s_filters_are_judged_with_it(schema: SchemaCatalog) -> None:
    """Flips if a page's literal where= fragments are dropped from the statement judged, or written outside their own
    parentheses (as the helper writes them)."""
    code = (
        'keyset_page(c, "results", columns=cols, by={"state": s}, where=[Fragment(\'t."geo" <= $1\', (g,))], '
        'order=[Sort("geo"), Sort("id")], limit=5)'
    )
    (statement,) = [s.sql for s in helper_statements(_call(code)) if s.sql]
    assert '(t."geo" <= $2)' in statement
    assert _judged(code, schema) == [[]]


@pytest.mark.parametrize(
    "call",
    [
        'literal_select("results", columns=cols, by={by}, where={where})',
        'read_keyed(c, "results", keys=KeyBatch(("state",), ks), columns=cols, by={by}, where={where})',
        'counts_by(c, "results", column="geo", by={by}, where={where})',
        'keyset_page(c, "results", columns=cols, by={by}, where={where}, order=[Sort("geo")], limit=5)',
    ],
)
@pytest.mark.parametrize(
    "where",
    ["where", "[Fragment(condition, tuple(params))]", "[*narrowing, Fragment(text)]"],
)
def test_a_run_time_where_only_narrows_so_the_call_is_judged_by_its_pins(
    call: str, where: str, schema: SchemaCatalog
) -> None:
    """Flips if a where= the walk cannot read is named unknown-predicate, or lets a call pinning nothing pass: every
    helper ANDs each fragment after its pins in its own parentheses (``keyed._filters.narrowing``), so a run-time
    fragment only narrows, and the call is keyed exactly when its by= is."""
    keyed = _call(call.replace("{by}", '{"state": s}').replace("{where}", where))
    statements = list(helper_statements(keyed))
    assert statements and not any(s.unseen for s in statements), [s.unseen for s in statements]
    # a keyed count is named so (a count by a key prefix); anything else keyed is clean
    keyed_kinds = {"keyed-count"}
    judged = _judged(ast.unparse(keyed), schema)
    assert judged and all(found[0] in keyed_kinds for findings in judged for found in findings), judged
    if call.startswith("read_keyed"):
        return  # its key batch keys it whatever it pins
    whole = ast.unparse(_call(call.replace("{by}", "{}").replace("{where}", where)))
    assert any(found[0] not in keyed_kinds for findings in _judged(whole, schema) for found in findings), whole


def test_joined_rows_are_judged_as_the_keyed_read_they_send(schema: SchemaCatalog) -> None:
    """Flips if a joined read by a non-key column passes, or one by the key fails."""
    assert _judged('read_joined(c, rows, "results", on={"state": "s", "geo": "g"}, columns=cols)', schema) == [[]]
    assert _judged('read_joined(c, rows, "results", on={"geo": "g"}, columns=cols)', schema) != [[]]


def test_a_read_with_joins_is_judged_as_its_read_and_each_joined_table_s_keyed_batch(schema: SchemaCatalog) -> None:
    """Flips if ``read_by_joined`` is judged as anything but the statements it sends: its read by its pins (keyed by a
    leading part of the key, a whole read by a non-key column) and each joined table by the columns it is joined on
    (keyed when they lead its key, else a finding), a join's own pins beside them."""
    keyed = (
        'read_by_joined(c, "grants", by={"who": w}, columns=None, '
        'joins=[Joined("results", on={"state": "state"}, columns={"g": "geo"}, by={"kind": "k"})])'
    )
    assert _judged(keyed, schema) == [[], []]
    by_kind = keyed.replace('"results", on={"state": "state"}', '"results", on={"geo": "state"}')
    assert _judged(by_kind, schema)[1] != []
    unpinned = keyed.replace('by={"who": w}', 'by={"state": s}')
    assert _judged(unpinned, schema)[0] != []
    two = keyed.replace("})])", '}), Joined("fence", on={"signal": "g"}, columns={"run": "run_id"}, left=True)])')
    assert _judged(two, schema) == [[], [], []]
    assert list(helper_statements(_call('read_by_joined(c, "grants", by={"who": w}, columns=None, joins=js)')))[
        -1
    ].unseen
    paged = keyed.replace('by={"who": w}', 'by={}, order=[Sort("who")], limit=n').replace(
        'by={"kind": "k"})', 'by={"kind": "k"}, left=True)'
    )
    assert _judged(paged, schema) == [[], []]
    assert _judged(paged.replace('Sort("who")', 'Sort("geo")'), schema)[0] != []


def test_a_walk_of_links_is_judged_as_its_first_read_and_its_keyed_batch_a_level(schema: SchemaCatalog) -> None:
    """Flips if ``read_reached`` is judged as anything but the statements it sends: its first rows by ``start``'s
    pins (keyed by a leading part of the key, a whole read by a non-key column), then each level by the column it is
    reached by and ``by`` beside (keyed when they lead the key, else a finding)."""
    keyed = 'read_reached(c, "results", start={"state": s}, on="state", to="geo", columns=("geo",), by={"kind": "k"})'
    assert _judged(keyed, schema) == [[], []]
    unkeyed_start = keyed.replace('start={"state": s}', 'start={"geo": g}')
    assert _judged(unkeyed_start, schema)[0] != []
    unkeyed_walk = keyed.replace('on="state"', 'on="geo"')
    assert _judged(unkeyed_walk, schema)[1] != []


def test_a_capped_walk_s_joins_are_judged_beside_its_levels(schema: SchemaCatalog) -> None:
    """Flips if ``read_reached`` with ``joins=`` (its capped one statement) is judged without the joined tables: each
    joined table is looked up by the columns it is joined on and its own pins, keyed when they lead its key (a
    finding when not), as ``read_by_joined``'s joins are; joins the walk cannot read are unseen."""
    walk = (
        'read_reached(c, "results", start={"state": s}, on="state", to="geo", columns=("geo",), depth=3, '
        'joins=[Joined("grants", on={"who": "geo"}, columns={"g": "state"}, left=True)])'
    )
    assert _judged(walk, schema) == [[], [], []]
    assert _judged(walk.replace('on={"who": "geo"}', 'on={"state": "geo"}'), schema)[2] != []
    assert list(helper_statements(_call(walk.replace("joins=[", "joins=js or ["))))[-1].unseen


@pytest.mark.parametrize(
    "code",
    [
        # a bounded probe of a table's first rows: at most its bound, bound as a parameter
        'count_at_most(c, "results", at_most=50, order=["state", "geo", "id"])',
        # a cache's trim by SQLite's rowid, the key its b-tree is stored by
        'delete_oldest(c, "results", count=n)',
        # several relations counted in one statement, one of them derived and judged on its own text
        'counts_by_relations(c, {"a": "results", "b": Derived("SELECT state, geo FROM results WHERE state = \'TX\'")}, '
        'column="geo", values=AnyOf(v), by={"state": s})',
        # a schema-qualified table, and a derived relation read by key
        'read_after(c, "public.results", columns=cols, id_column="id", after=0, limit=3, by={"state": s, "geo": g})',
        'read_keyed(c, Derived("SELECT * FROM results WHERE state = \'TX\'"), keys=KeyBatch(("state", "geo"), ks), '
        "columns=cols)",
    ],
)
def test_bounded_probes_rowid_trims_and_relations_are_keyed(code: str, schema: SchemaCatalog) -> None:
    """Flips if a bounded probe, a rowid trim, a multi-relation count or a derived/qualified relation is refused."""
    judged = _judged(code, schema)
    assert judged and all(not [kind for kind, _ in findings if kind != "keyed-count"] for findings in judged), judged


def test_a_derived_relation_reading_whole_is_named(schema: SchemaCatalog) -> None:
    """Flips if a derived relation is trusted without its own text being judged."""
    judged = _judged('holds_any(c, Derived("SELECT state FROM results WHERE kind = \'x\'"), order=["state"])', schema)
    assert any(findings for findings in judged), judged


def test_a_pinned_expression_is_judged_against_the_expression_index_holding_it(schema: SchemaCatalog) -> None:
    """Flips if a read_by pinning an expression (Pin.expr) is not keyed by the purposed index on that expression, or
    is keyed outside the read its purpose names, or an expression of another shape passes."""
    pinned = 'read_by(c, "nodes", by={Pin.expr("metadata->>\'pod\'"): pod})'
    assert _judged(pinned, schema) == [[]]
    assert _judged('read_by(c, "nodes", by={Pin.expr("t.\\"metadata\\"->>\'pod\'"): pod, "kind": k})', schema) == [[]]
    assert _judged(pinned, schema, "src/app.py::elsewhere") == [[("non-key-where", "nodes")]]
    assert _judged('read_by(c, "nodes", by={Pin.expr("lower(kind)"): v})', schema) == [[("non-key-where", "nodes")]]


@pytest.mark.parametrize(
    "code",
    [
        # a batch of pods, by the index on the expression alone
        'read_keyed(c, "nodes", keys=KeyBatch((Pin.expr("metadata->>\'pod\'"),), ks), columns=cols)',
        # ... its leading column pinned ahead of it, or batched beside it; its row written t."metadata"
        'read_keyed_arrow(c, "nodes", keys=KeyBatch((Pin.expr("metadata->>\'pod\'"),), ks), by={"kind": k}, types=t)',
        'copy_keyed_batch(c, "nodes", keys=KeyBatch(("kind", Pin.expr("metadata->>\'pod\'")), ks), columns=cols)',
        'read_keyed(c, "nodes", keys=KeyBatch((Pin.expr("t.\\"metadata\\"->>\'pod\'"),), ks), columns=cols)',
    ],
)
def test_a_batch_keyed_by_an_expression_is_judged_against_the_expression_index(
    code: str, schema: SchemaCatalog
) -> None:
    """Flips if a keyed batch by an expression (KeyBatch(Pin.expr(...))) is not keyed by the purposed index holding
    that expression, or is unseen."""
    assert _judged(code, schema) == [[]]


def test_a_batch_keyed_by_an_expression_no_index_holds_or_outside_its_purpose_is_named(schema: SchemaCatalog) -> None:
    """Flips if a keyed batch by an expression passes outside the read its index's purpose names, or by an expression
    no index holds."""
    by_pod = 'read_keyed(c, "nodes", keys=KeyBatch((Pin.expr("metadata->>\'pod\'"),), ks), columns=cols)'
    assert _judged(by_pod, schema, "src/app.py::elsewhere") == [[("non-key-where", "nodes")]]
    by_lower = 'read_keyed(c, "nodes", keys=KeyBatch((Pin.expr("lower(kind)"),), ks), columns=cols)'
    assert _judged(by_lower, schema) == [[("non-key-where", "nodes")]]


def test_a_write_keyed_by_an_expression_is_unseen() -> None:
    """Flips if a keyed write by an expression (refused where it runs) is judged on a guess, not named unseen."""
    statements = list(helper_statements(_call('delete_keyed(c, "nodes", keys=KeyBatch((Pin.expr("a->>\'b\'"),), ks))')))
    assert [(statement.sql, statement.unseen) for statement in statements] == [(UNSEEN, "keys")]


@pytest.mark.parametrize(
    ("builder", "runner"),
    [
        (
            'read_row_statement("results", by={"state": s, "geo": g}, columns=cols)',
            'read_row(c, "results", by={"state": s, "geo": g}, columns=cols)',
        ),
        ('read_by_statement("results", by={"kind": k})', 'read_by(c, "results", by={"kind": k})'),
        (
            'read_keyed_statements("results", keys=KeyBatch(("geo",), ks), columns=cols)',
            'read_keyed(c, "results", keys=KeyBatch(("geo",), ks), columns=cols)',
        ),
        (
            'keyset_page_statement("results", columns=cols, by={"state": s}, order=[Sort("geo"), Sort("id")], limit=5)',
            'keyset_page(c, "results", columns=cols, by={"state": s}, order=[Sort("geo"), Sort("id")], limit=5)',
        ),
        (
            'keyset_rows_statement("results", columns=cols, by={}, order=[Sort("kind"), Sort("id")], page=500)',
            'keyset_rows(c, "results", columns=cols, by={}, order=[Sort("kind"), Sort("id")], page=500)',
        ),
        (
            'delete_keyed_statements("unindexed", prefix={"name": p})',
            'delete_keyed(c, "unindexed", prefix={"name": p})',
        ),
        (
            'update_keyed_statements("unindexed", values={"run_id": r}, prefix={"name": p})',
            'update_keyed(c, "unindexed", values={"run_id": r}, prefix={"name": p})',
        ),
        (
            'delete_before_statement("tenant_leases", key=["customer_id", "key"], column="expires_at", before=t, '
            'page=5, by={"customer_id": p})',
            'delete_before("tenant_leases", collection=c, key=["customer_id", "key"], column="expires_at", '
            'before=t, page=5, by={"customer_id": p})',
        ),
        (
            'update_before_statement("leases", key=["purpose", "key"], column="expires_at", before=t, '
            'set_to={"purpose": q}, page=5, by={"purpose": p})',
            'update_before("leases", collection=c, key=["purpose", "key"], column="expires_at", before=t, '
            'set_to={"purpose": q}, page=5, by={"purpose": p})',
        ),
    ],
)
def test_a_builder_s_call_is_judged_as_its_runner_s(builder: str, runner: str, schema: SchemaCatalog) -> None:
    """Flips if a pure builder's call (threetears.interfaces.keyed, run on a caller's own connection) is judged
    otherwise than its runner's: keyed where the runner's is, the same whole read where it is not."""
    assert [statement.sql for statement in helper_statements(_call(builder))] == [
        statement.sql for statement in helper_statements(_call(runner))
    ]
    assert _judged(builder, schema, _SWEEP) == _judged(runner, schema, _SWEEP)


def test_a_builder_naming_no_key_is_a_whole_read(schema: SchemaCatalog) -> None:
    """Flips if a builder's call passes on its name alone (a point read pinning a column no key leads with)."""
    judged = _judged('read_row_statement("results", by={"kind": k})', schema)
    assert any(found[0] == "non-key-where" for findings in judged for found in findings), judged


@pytest.mark.parametrize(
    ("code", "argument"),
    [
        ('page_statement("results", cols, {}, order, 6, None, False, (), (), None)', "order"),
        ('keyed_read_statement("results", cols, KeyBatch(("geo",), ks), {})', "keys"),
    ],
)
def test_a_runners_positional_builder_called_elsewhere_is_unseen(code: str, argument: str) -> None:
    """Flips if a builder the runners call positionally (a page's statement, a keyed batch's), called outside the
    keyed packages, passes unjudged rather than being named unknown-predicate."""
    statements = list(helper_statements(_call(code)))
    assert [(statement.sql, statement.unseen) for statement in statements] == [(UNSEEN, argument)]


@pytest.mark.parametrize(
    "code",
    [
        'apply_stage(c, f"main.{name}", "_chunk", key=key)',
        'update_from(c, f"main.{name}", source=Derived("SELECT id FROM _chunk"), key=["id"])',
    ],
)
def test_a_stage_or_source_target_written_as_an_f_string_is_the_relation_it_names(code: str) -> None:
    """Flips if apply_stage's / update_from's target written as an f-string (``f"main.{name}"``: a local copy named at
    run time, R9) is written as an unknown ``"{}"`` instead of the relation it names, the default key every copy
    declares (``local_relations["*"]``), as the same f-string handed to any other helper is."""
    written = _sent(code)
    assert any(f"{COPY_PREFIX}{{}}" in sql and sql.startswith(("DELETE", "UPDATE")) for sql in written), written


def test_a_keyed_aggregate_over_a_prefix_and_a_range_of_the_next_column_is_keyed(schema: SchemaCatalog) -> None:
    """Flips if aggregate_keyed over the key's lead and a range of its next column (a set of states, a window of
    geographies) is refused, or one whose range leads no index (expires_at alone) is passed."""
    code = (
        'aggregate_keyed(c, "results", aggregates={"n": Count(), "s": Sum("t.id")}, by={"state": AnyOf(ss)}, '
        'ranges=[Range("geo", lo, hi), Range("geo", lo2, hi2)], group=[Selected("t.kind", "kind")])'
    )
    judged = _judged(code, schema, "src/app.py::elsewhere")
    assert judged and all(kind not in {"whole-select", "non-key-where", "whole-aggregate"} for kind, _ in judged[0])
    whole = 'aggregate_keyed(c, "tenant_leases", aggregates={"n": Count()}, ranges=[Range("expires_at", high=t)])'
    assert _judged(whole, schema, _SWEEP) != [[]]


def test_a_keyed_aggregate_through_an_index_is_keyed_only_for_the_caller_it_names(schema: SchemaCatalog) -> None:
    """Flips if a tenant's window (customer_id, expires_at) is keyed outside the index's purpose, or not inside it."""
    code = (
        'aggregate_keyed(c, "tenant_leases", aggregates={"n": Count()}, by={"customer_id": p}, '
        'ranges=[Range("expires_at", lo, hi, high_inclusive=True)])'
    )
    inside = _judged(code, schema, _SWEEP)
    assert inside and all(kind not in {"whole-select", "non-key-where", "whole-aggregate"} for kind, _ in inside[0])
    assert any(kind in {"whole-select", "non-key-where", "whole-aggregate"} for kind, _ in _judged(code, schema)[0])


@pytest.mark.parametrize(
    "code",
    [
        'aggregate_keyed(c, "results", aggregates={"n": Count()}, by={"state": s}, ranges=rs)',
        'aggregate_keyed(c, "results", aggregates={"n": Count()}, by={"state": s}, ranges=[Range(col, lo)])',
        'aggregate_keyed(c, "results", aggregates={"n": Count()}, by={"state": s}, ranges=[Range("geo", lo), Range("id", lo)])',
        'aggregate_keyed(c, "results", aggregates={"n": Count()}, by={"state": s}, ranges=[r])',
    ],
)
def test_a_keyed_aggregate_whose_ranges_the_walk_cannot_read_is_unseen(code: str) -> None:
    """Flips if ranges named at run time, a run-time range column, or ranges of two columns are passed on a guess."""
    statements = list(helper_statements(_call(code)))
    assert [(statement.sql, statement.unseen) for statement in statements] == [(UNSEEN, "ranges")]


@pytest.mark.parametrize(
    ("code", "found"),
    [
        # a correlated read of another table by its key: keyed, as the hand-written select list's was
        (
            'read_row(c, "results", by={"state": s, "geo": g, "id": i}, '
            'columns=("kind", Selected("(SELECT f.run_id FROM fence f WHERE f.signal = t.kind)", "run")))',
            [],
        ),
        # one reading another table by no key: found, as it was in the hand-written statement
        (
            'keyset_page(c, "results", by={"state": s}, order=[Sort("geo"), Sort("id")], limit=5, '
            'columns=("kind", Selected("(SELECT count(*) FROM unindexed u WHERE u.name = t.kind)", "n")))',
            [("whole-aggregate", "unindexed")],
        ),
    ],
)
def test_a_selected_sub_select_is_judged_with_its_read(
    code: str, found: list[tuple[str, str]], schema: SchemaCatalog
) -> None:
    """Flips if a ``Selected`` expression in a read's literal ``columns=`` is dropped from the statement judged: a
    sub-select there reads another table, and the walk must see it (and credit the index it uses) as it saw it in the
    hand-written statement the helper replaced."""
    (statement,) = [s.sql for s in helper_statements(_call(code)) if s.sql]
    assert " AS run" in statement or " AS n" in statement, statement
    assert _judged(code, schema)[0] == found


def test_a_correlated_exists_guard_is_judged_through_the_row_it_reaches(schema: SchemaCatalog) -> None:
    """Flips if a keyed write or read's ``where=`` EXISTS correlated to the helper's row (the codemod's guard: a
    write names its table bare, a read its row ``t``) is judged unbound, or if one reaching another table's rows by a
    column no key leads passes."""
    write = (
        'delete_keyed(c, "results", by={"state": s, "geo": g}, where=[Fragment("EXISTS (SELECT 1 FROM results k '
        'WHERE k.state = results.state AND k.geo = results.geo AND k.id = results.id AND k.kind = $1)", (x,))])'
    )
    assert _judged(write, schema) == [[]]
    read = (
        'read_by(c, "results", by={"state": s}, where=[Fragment("NOT EXISTS (SELECT 1 FROM grants k '
        'WHERE k.who = $1 AND k.state = t.state)", (w,))])'
    )
    assert _judged(read, schema) == [[]]
    loose = read.replace("k.who = $1 AND ", "")
    assert _judged(loose, schema) != [[]]


def test_a_link_chain_is_judged_as_the_recursive_read_it_sends(schema: SchemaCatalog) -> None:
    """Flips if ``read_link_chain`` is not judged as its recursive statement: keyed when its ``key`` is the table's
    key (each link one row by it), a finding when the rows are named by a column no key leads."""
    keyed = 'read_link_chain(c, "fence", key="signal", link="signal", start=s, most=10, columns=("run_id",))'
    assert _judged(keyed, schema) == [[]]
    assert _judged(keyed.replace('key="signal"', 'key="run_id"'), schema) != [[]]


def test_a_text_ranked_read_is_judged_by_its_pins_under_its_rank_order(schema: SchemaCatalog) -> None:
    """Flips if ``read_nearest`` given a ``TextRank`` is not judged as the statement it sends (its pins, ordered by the
    rank under a LIMIT, which no index serves): keyed when its pins lead the table's key, a finding when they do not,
    as the read pinning them is; and never as the vector order an approximate-nearest-neighbour index serves."""
    keyed = 'read_nearest(c, "results", by={"state": s}, nearest=TextRank("search_vector", q), limit=k)'
    assert _judged(keyed, schema) == [[]]
    (sent,) = _sent(keyed)
    assert "ts_rank_cd" in sent and "DESC LIMIT" in sent, sent
    assert _judged(keyed.replace('by={"state": s}', 'by={"kind": s}'), schema) == [[("non-key-where", "results")]]
    ranked = 'read_nearest(c, "docs", by={"owner": o}, nearest=TextRank("search_vector", q), limit=k)'
    assert _judged(ranked, schema) == [[("non-key-where", "docs")]]


def test_a_text_ranked_read_s_tie_order_is_in_the_statement_it_is_judged_as(schema: SchemaCatalog) -> None:
    """Flips if a ``TextRank``'s ``then=`` terms are left out of the statement the walk judges: the read sends
    ``ORDER BY <rank> DESC, <then>``, so it is judged under that order (its pins still key it or not), and a ``then``
    the walk cannot read (a name bound elsewhere) leaves the rank order alone."""
    keyed = (
        'read_nearest(c, "results", by={"state": s}, nearest=TextRank("search_vector", q, '
        'then=(Sort("geo", descending=True), Sort("kind"))), limit=k)'
    )
    assert _judged(keyed, schema) == [[]]
    (sent,) = _sent(keyed)
    assert re.search(r"DESC, \S*geo\S* DESC, \S*kind\S* LIMIT", sent), sent
    unread = keyed.replace('then=(Sort("geo", descending=True), Sort("kind"))', "then=ties")
    (sent,) = _sent(unread)
    assert re.search(r"\) DESC LIMIT", sent), sent
    assert _judged(keyed.replace('by={"state": s}', 'by={"kind": s}'), schema) == [[("non-key-where", "results")]]


def test_a_count_over_one_table_s_filtered_rows_is_judged_pulled_up(schema: SchemaCatalog) -> None:
    """Flips if a count over a derived relation that is one table's rows under one filter (``(SELECT * FROM t WHERE
    c)``, the hub broker's anchored shadow) is not judged as the planner reads it, the filter ANDed into the count's
    own conditions over the table (so a partial index the count's filter states is credited), or if a derived
    relation holding more than that (a join, a grouping, a cut) is pulled up."""
    call = (
        'counts_by_relations(c, {"a": Derived("SELECT * FROM results WHERE state = $1")}, column="kind", '
        "values=AnyOf(v), where=[Fragment(\"status = 'active'\")])"
    )
    (counted, inner) = (statement.sql for statement in helper_statements(_call(call)))
    assert counted is not None and counted.startswith('SELECT "kind", count(*) FROM results AS r WHERE (state = $1)')
    assert "status = 'active'" in counted, counted
    assert inner == "SELECT * FROM results WHERE state = $1"
    for kept in ("SELECT * FROM results WHERE state = $1 LIMIT 5", "SELECT * FROM results JOIN docs ON true WHERE x"):
        (counted, _) = (
            statement.sql
            for statement in helper_statements(_call(call.replace("SELECT * FROM results WHERE state = $1", kept)))
        )
        assert counted is not None and f"FROM ({kept}) AS r" in counted, counted


def test_a_pattern_ranked_read_is_judged_by_its_pins_under_its_rank_order(schema: SchemaCatalog) -> None:
    """Flips if ``read_nearest`` given a ``PatternCount`` is not judged as the statement it sends (its pins, ordered by
    the count of patterns matched under a LIMIT, which no index serves): keyed when its pins lead the table's key, a
    finding when they do not; its ``LEFT`` joins each judged by the columns it is joined on."""
    keyed = 'read_nearest(c, "results", by={"state": s}, nearest=PatternCount(("name",), ps), limit=k)'
    assert _judged(keyed, schema) == [[]]
    (sent,) = _sent(keyed)
    assert "pattern_count" in sent and "DESC LIMIT" in sent, sent
    (tied,) = _sent(keyed.replace("ps)", 'ps, then=("name", Sort("geo", descending=True)))'))
    assert re.search(r"DESC, \S*name\S*, \S*geo\S* DESC LIMIT", tied), tied
    assert _judged(keyed.replace('by={"state": s}', 'by={"kind": s}'), schema) == [[("non-key-where", "results")]]
    joined = (
        'read_nearest(c, "docs", by={"owner": o}, nearest=PatternCount(("g",), ps), limit=k, '
        'joins=[Joined("grants", on={"who": "owner"}, columns={"g": "state"}, left=True)])'
    )
    assert _judged(joined, schema)[1] == []
    assert _judged(joined.replace('on={"who": "owner"}', 'on={"state": "owner"}'), schema)[1] != []


def test_a_ranked_read_with_joins_is_judged_as_its_read_and_each_joined_table_s_keyed_batch(
    schema: SchemaCatalog,
) -> None:
    """Flips if ``read_nearest`` with ``joins=`` is judged as anything but the statements it sends: the ranked read by
    its pins, then each joined table's keyed batch by the columns it is joined on (keyed when they lead its key, else
    a finding), as ``read_by_joined``'s joins are judged; joins the walk cannot read are unseen."""
    near = (
        'read_nearest(c, "docs", by={"owner": o}, nearest=Nearest("embedding", v), limit=k, '
        'joins=[Joined("grants", on={"who": "owner"}, columns={"g": "state"}, left=True)])'
    )
    assert _judged(near, schema) == [[], []]
    assert _judged(near.replace('on={"who": "owner"}', 'on={"state": "owner"}'), schema)[1] != []
    assert list(helper_statements(_call(near.replace("joins=[", "joins=js or ["))))[-1].unseen


def test_a_nearest_rows_read_is_judged_as_its_distance_order_under_its_limit(schema: SchemaCatalog) -> None:
    """Flips if ``read_nearest`` is not judged as the statement it sends (its pins, ordered by the vector column's
    distance from a bound vector under a LIMIT): served by an approximate-nearest-neighbour index whose purpose names
    the reader it passes; read by any other reader, or by pins alone with no index's purpose, it is a finding."""
    near = 'read_nearest(c, "docs", by={"owner": o}, nearest=Nearest("embedding", v, similarity="s"), limit=k)'
    assert _judged(near, schema) == [[]]
    assert _judged(near, schema, name="src/app.py::other") == [[("non-key-where", "docs")]]
    assert _judged(
        near.replace("read_nearest", "read_by").replace(
            ', nearest=Nearest("embedding", v, similarity="s"), limit=k', ""
        ),
        schema,
    ) == [[("non-key-where", "docs")]]


def test_a_row_read_beside_a_derived_row_judges_that_derived_row_on_its_own_text(schema: SchemaCatalog) -> None:
    """Flips if read_row's ``beside=`` derived row is trusted without its own text being judged: a table-less one
    (the planner settings as they were) adds nothing, one reading a table whole is that whole read."""
    settings = "Derived(\"SELECT current_setting('enable_sort') AS sort OFFSET 0\")"
    assert _judged(f'read_row(c, "fence", by={{"signal": s}}, beside={settings})', schema) == [[], []]
    whole = 'Derived("SELECT name FROM unindexed")'
    judged = _judged(f'read_row(c, "fence", by={{"signal": s}}, beside={whole})', schema)
    assert judged[0] == [] and judged[1], judged


def test_a_row_read_beside_a_step_is_judged_by_its_pins(schema: SchemaCatalog) -> None:
    """Flips if read_row_beside (a point read and a step correlated to its row, one statement) is not judged as the
    point read its pins make, or a read of it pinning nothing passes; its step is judged where it is built."""
    assert _judged(
        'read_row_beside(c, "fence", by={"signal": s}, columns=["run_id"], beside=step, limit=n, present="p")', schema
    ) == [[]]
    assert _judged(
        'read_row_beside(c, "unindexed", by={"name": s}, columns=["run_id"], beside=step, limit=n, present="p")', schema
    ) == [[("non-key-where", "unindexed")]]


def test_a_dollar_number_or_a_percent_inside_a_fragment_s_literal_is_no_parameter() -> None:
    """Flips if the walk reads a ``$n`` inside a ``where=`` fragment's literal as a parameter: renumbering the literal's
    text in the statement it judges, or numbering the read's own parameters past it (a race named 'over $1 billion');
    a ``%`` in a pattern stays as written."""
    assert _sent(
        'read_by(c, "results", by={"state": s}, '
        "where=[Fragment('t.\"note\" <> \\'over $1 billion\\' AND t.\"geo\" = $1 AND t.\"tag\" LIKE \\'40%\\'', (g,))])"
    ) == [
        'SELECT * FROM "results" AS t WHERE t."state" = $1 AND '
        '(t."note" <> \'over $1 billion\' AND t."geo" = $2 AND t."tag" LIKE \'40%\')'
    ]
    (ranked,) = _sent(
        'read_nearest(c, "results", by={"state": s}, nearest=TextRank("search_vector", q), '
        "where=[Fragment('t.\"note\" <> \\'costs $9\\'')], limit=k)"
    )
    assert "(t.\"note\" <> 'costs $9')" in ranked
    assert ranked.endswith("websearch_to_tsquery('english', $2)) DESC LIMIT $3"), ranked
