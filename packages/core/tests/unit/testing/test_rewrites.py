"""the rewrite proof's source check and row factory (:mod:`threetears.core.testing.rewrites`); its database half runs
in each repo's generated equivalence test."""

from __future__ import annotations

import json
import re
from pathlib import Path
from typing import Any

import pytest

from threetears.core.testing.rewrites import (
    CatalogColumn,
    row_factory,
    seed_scalar,
    set_value,
    CatalogTable,
    assert_source_says,
    entry_id,
    record_paged,
)
from threetears.core.testing.same_results import Seeded

_ENTRY: dict[str, Any] = {
    "path": "m.py",
    "function": "Reader.one",
    "table": "agents",
    "helper": "read_row",
    "columns": ["id", "name"],
    "pins": [
        {"column": "id", "kind": "param", "param": 1, "literal": None},
        {"column": "is_deleted", "kind": "literal", "param": None, "literal": False},
    ],
    "args": ["self.key(agent_id)"],
}


def _module(tmp_path: Path, body: str) -> Path:
    (tmp_path / "m.py").write_text(f"class Reader:\n    async def one(self, conn, agent_id):\n{body}", encoding="utf-8")
    return tmp_path


def test_the_recorded_call_is_found() -> None:
    """Flips if an entry's id stops naming its module, function, helper, table and pins."""
    assert entry_id(_ENTRY) == "m.py::Reader.one:read_row(agents:id,is_deleted)"


def test_the_source_check_holds_the_recorded_call(tmp_path: Path) -> None:
    """Flips if the source check misses the call the manifest records."""
    root = _module(
        tmp_path,
        "        return await read_row(\n            conn, 'agents', by={'id': self.key( agent_id ), 'is_deleted': False},"
        " columns=('id', 'name'), records=True\n        )\n",
    )
    assert_source_says(root, _ENTRY)


@pytest.mark.parametrize(
    "call",
    [
        "read_row(conn, 'agents', by={'id': agent_id, 'is_deleted': False}, columns=('id', 'name'), records=True)",
        "read_row(conn, 'agents', by={'id': self.key(agent_id)}, columns=('id', 'name'), records=True)",
        "read_row(conn, 'agents', by={'id': self.key(agent_id), 'is_deleted': True}, columns=('id', 'name'), records=True)",
        "read_row(conn, 'agent', by={'id': self.key(agent_id), 'is_deleted': False}, columns=('id', 'name'), records=True)",
        "read_row(conn, 'agents', by={'id': self.key(agent_id), 'is_deleted': False}, columns=('id',), records=True)",
        "read_row(conn, 'agents', by={'id': self.key(agent_id), 'is_deleted': False}, columns=('id', 'name'))",
        "read_by(conn, 'agents', by={'id': self.key(agent_id), 'is_deleted': False}, columns=('id', 'name'), records=True)",
    ],
)
def test_the_source_check_refuses_any_other_call(tmp_path: Path, call: str) -> None:
    """Flips if a call differing from the manifest in its argument, pins, table, columns or helper passes."""
    root = _module(tmp_path, f"        return await {call}\n")
    with pytest.raises(AssertionError, match="as the manifest records it"):
        assert_source_says(root, _ENTRY)


def _module_with_columns(tmp_path: Path, constant: str, call_columns: str) -> Path:
    call = (
        f"read_row(conn, 'agents', by={{'id': self.key(agent_id), 'is_deleted': False}}, columns={call_columns},"
        " records=True)"
    )
    (tmp_path / "m.py").write_text(
        f"{constant}\n\nclass Reader:\n    async def one(self, conn, agent_id):\n        return await {call}\n",
        encoding="utf-8",
    )
    return tmp_path


@pytest.mark.parametrize("constant", ["_COLUMNS = ('id', 'name')", "_COLUMNS: tuple[str, ...] = ('id', 'name')"])
def test_the_source_check_reads_a_module_level_column_tuple(tmp_path: Path, constant: str) -> None:
    """Flips if a call naming its columns by a module-level tuple of the recorded columns is not found."""
    assert_source_says(_module_with_columns(tmp_path, constant, "_COLUMNS"), _ENTRY)


@pytest.mark.parametrize(
    ("constant", "call_columns"),
    [
        ("_COLUMNS = ('id',)", "_COLUMNS"),
        ("_COLUMNS = ('name', 'id')", "_COLUMNS"),
        ("_COLUMNS = tuple(c for c in ('id', 'name'))", "_COLUMNS"),
        ("_COLUMNS = ('id', 'name')", "_OTHER"),
        ("_NAME = 'name'", "('id', _NAME)"),
    ],
)
def test_the_source_check_refuses_columns_it_cannot_read_as_recorded(
    tmp_path: Path, constant: str, call_columns: str
) -> None:
    """Flips if columns named by a constant that differs, is not a literal tuple, or is not there pass the check."""
    with pytest.raises(AssertionError, match="as the manifest records it"):
        assert_source_says(_module_with_columns(tmp_path, constant, call_columns), _ENTRY)


#: the entry with a guard binding nothing (``WHERE id = $1 AND NOT "gone"``)
_GUARDED: dict[str, Any] = {
    **_ENTRY,
    "where": [
        {
            "cast": None,
            "column": "",
            "compared": [],
            "kind": "guard",
            "literal": 'NOT "gone"',
            "param": None,
            "params": [],
        }
    ],
}


@pytest.mark.parametrize("fragment", ["Fragment('NOT \"gone\"')", "Fragment('NOT \"gone\"', ())"])
def test_the_source_check_reads_a_guard_binding_nothing_either_way(tmp_path: Path, fragment: str) -> None:
    """Flips if a guard binding no parameter is missed when written without its empty arguments, or with them."""
    call = (
        "read_row(conn, 'agents', by={'id': self.key(agent_id), 'is_deleted': False},"
        f" where=[{fragment}], columns=('id', 'name'), records=True)"
    )
    assert_source_says(_module(tmp_path, f"        return await {call}\n"), _GUARDED)


@pytest.mark.parametrize("fragment", ["Fragment('NOT \"stale\"')", "Fragment('NOT \"gone\"', (agent_id,))"])
def test_the_source_check_refuses_another_guard(tmp_path: Path, fragment: str) -> None:
    """Flips if a guard of other text, or one binding an argument the entry does not record, passes."""
    call = (
        "read_row(conn, 'agents', by={'id': self.key(agent_id), 'is_deleted': False},"
        f" where=[{fragment}], columns=('id', 'name'), records=True)"
    )
    with pytest.raises(AssertionError, match="as the manifest records it"):
        assert_source_says(_module(tmp_path, f"        return await {call}\n"), _GUARDED)


def _shape() -> CatalogTable:
    def column(name: str, kind: str, category: str, *, nullable: bool = True) -> CatalogColumn:
        return CatalogColumn(name, kind, category, "", nullable, False, False)

    return CatalogTable(
        columns={
            "id": column("id", "uuid", "U", nullable=False),
            "customer_id": column("customer_id", "uuid", "U"),
            "slug": column("slug", "character varying(8)", "S"),
            "is_deleted": column("is_deleted", "boolean", "B", nullable=False),
            "note": column("note", "text", "S"),
        },
        unique=[frozenset({"id"}), frozenset({"customer_id", "slug"})],
    )


def _seed(index: int, tenant: int = 0, null: bool = False) -> Seeded:
    return Seeded(index=index, case="c", tenant=tenant, null=null, tie=index)


def test_a_key_column_is_shared_by_a_tenant_s_rows_unless_a_unique_key_needs_it_apart() -> None:
    """Flips if a bound column stops naming many rows of a tenant, or a fully pinned unique key collides."""
    by_customer = {
        "table": "agents",
        "pins": [{"column": "customer_id", "kind": "param", "param": 1, "literal": None}],
    }
    row, params = row_factory(_shape(), by_customer, {})
    assert row(_seed(0))["customer_id"] == row(_seed(5))["customer_id"] == params[0]
    assert row(_seed(5, tenant=1))["customer_id"] != params[0]
    assert len({row(_seed(index))["id"] for index in range(10)}) == 10
    assert all(len(row(_seed(index))["slug"]) <= 8 for index in range(30))

    by_slug = {
        "table": "agents",
        "pins": [
            {"column": "customer_id", "kind": "param", "param": 2, "literal": None},
            {"column": "slug", "kind": "param", "param": 1, "literal": None},
        ],
    }
    row, params = row_factory(_shape(), by_slug, {})
    assert len({(row(_seed(index))["customer_id"], row(_seed(index))["slug"]) for index in range(10)}) == 10
    assert params == [row(_seed(0))["slug"], row(_seed(0))["customer_id"]]


def test_a_literal_pin_holds_its_value_on_two_rows_in_three_and_nulls_follow_the_case() -> None:
    """Flips if a literal-pinned column never holds another value, or a nullable column ignores the NULLs case."""
    entry = {
        "table": "agents",
        "pins": [
            {"column": "id", "kind": "param", "param": 1, "literal": None},
            {"column": "is_deleted", "kind": "literal", "param": None, "literal": False},
        ],
    }
    row, _ = row_factory(_shape(), entry, {"note": lambda seed: "fixed"})
    assert [row(_seed(index))["is_deleted"] for index in range(6)] == [False, False, True, False, False, True]
    assert row(_seed(1, null=True))["customer_id"] is None
    assert row(_seed(1, null=True))["note"] == "fixed"


def test_a_null_safe_pin_is_bound_and_then_bound_none_over_null_rows() -> None:
    """Flips if a null-safe pin is not seeded and bound like ``= $n``, or its nulled case does not bind None over
    rows holding NULL there (two in three) beside rows holding a value -- the case ``= $n`` would read as none."""
    entry = {
        "table": "agents",
        "pins": [
            {"column": "id", "kind": "param", "param": 1, "literal": None},
            {"column": "note", "kind": "nullsafe", "param": 2, "literal": None},
        ],
    }
    row, params = row_factory(_shape(), entry, {})
    assert params[1] == row(_seed(0))["note"] is not None
    row, params = row_factory(_shape(), entry, {}, nulled=True)
    assert params[1] is None
    assert [row(_seed(index))["note"] is None for index in range(6)] == [True, True, False, True, True, False]


def test_a_literal_list_pin_holds_each_listed_value_and_one_row_in_three_none() -> None:
    """Flips if an ``IN (<literals>)`` column stops holding every listed value, or never holds an unlisted one."""
    entry = {
        "table": "agents",
        "pins": [
            {"column": "id", "kind": "param", "param": 1, "literal": None},
            {"column": "slug", "kind": "anylit", "param": None, "literal": ["platform", "customer"]},
        ],
    }
    row, params = row_factory(_shape(), entry, {})
    held = [row(_seed(index))["slug"] for index in range(6)]
    assert {"platform", "customer"} <= set(held)
    assert held[2] not in {"platform", "customer"} and held[5] not in {"platform", "customer"}
    assert len(params) == 1


def test_a_json_column_is_seeded_as_its_text() -> None:
    """Flips if a json or jsonb column is seeded as a Python mapping: asyncpg with no json codec refuses it (the
    generated test then errors seeding every table holding one), and takes the value as text."""
    for kind in ("jsonb", "json"):
        value = seed_scalar(CatalogColumn("doc", kind, "U", "", True, False, False), "U", 7)
        assert isinstance(value, str)
        assert json.loads(value) == {"n": 7}


def test_a_set_parameter_takes_the_table_s_override_past_the_seeded_rows() -> None:
    """Flips if a write's SET parameter ignores the override (a column of a type with no generic value then cannot be
    proven), or the override is handed a seed a seeded row could also have been handed."""
    mac = CatalogColumn("mac", "macaddr", "U", "", True, False, False)
    with pytest.raises(AssertionError, match="no generic value"):
        set_value(mac, 900_000, {})
    handed: list[Seeded] = []

    def override(seed: Seeded) -> str:
        handed.append(seed)
        return f"mac-{seed.index}"

    assert set_value(mac, 900_001, {"mac": override}) == "mac-900001"
    assert handed == [Seeded(index=900_001, case="sets", tenant=900_001, null=False, tie=900_001)]
    name = CatalogColumn("name", "text", "S", "", True, False, False)
    assert set_value(name, 900_000, {"mac": override}) == "name-900000"


def test_a_vector_column_is_seeded_as_pgvector_text_of_its_width() -> None:
    """Flips if a vector(n) column has no generic value (the hub's embedding writes then need an override each), or
    its text is not n dimensions, distinct for each n."""
    for spelled in ("vector(3)", "public.vector(3)"):
        column = CatalogColumn("embedding", spelled, "U", "", True, False, False)
        assert seed_scalar(column, "U", 7) == "[7,0,0]"
        assert seed_scalar(column, "U", 8) != seed_scalar(column, "U", 7)
    with pytest.raises(AssertionError, match="no declared width"):
        seed_scalar(CatalogColumn("embedding", "vector", "U", "", True, False, False), "U", 7)


def test_a_stamped_table_s_rows_are_seeded_live() -> None:
    """Flips if a stamped table's seeded rows hold its gone flag true (a boolean's generic value is true on every other
    row): a keyed read answers live rows alone, so the proof would compare the statement with the helper over rows the
    helper rightly skips. A plain table's boolean keeps its generic values."""
    shape = _shape()
    gone = CatalogColumn("gone", "boolean", "B", "", False, True, False)
    stamped = CatalogTable(columns={**shape.columns, "gone": gone}, unique=shape.unique, stamped=True)
    entry = {"table": "agents", "pins": [{"column": "customer_id", "kind": "param", "param": 1, "literal": None}]}
    row, _ = row_factory(stamped, entry, {})
    assert [row(_seed(index))["gone"] for index in range(6)] == [False] * 6
    plain = CatalogTable(columns={**shape.columns, "gone": gone}, unique=shape.unique)
    row, _ = row_factory(plain, entry, {})
    assert {row(_seed(index))["gone"] for index in range(6)} == {False, True}


_WRITE: dict[str, Any] = {
    "path": "m.py",
    "function": "Reader.one",
    "table": "agents",
    "helper": "update_keyed",
    "shape": "write",
    "pins": [{"column": "id", "kind": "param", "param": 2, "literal": None}],
    "sets": [{"column": "name", "kind": "param", "param": 1, "literal": None}],
    "args": ["name", "agent_id"],
}


@pytest.mark.parametrize(
    "values",
    [
        "{'name': name}",
        "self.stamped_values({'name': name}, conn=conn)",
        "stamped_values(SCHEMA, {'name': name}, conn=conn)",
        "stamped_set(conn, 'agents', {'name': name})",
    ],
)
def test_the_source_check_reads_a_write_s_values_through_the_call_stamping_them(tmp_path: Path, values: str) -> None:
    """Flips if a write whose values a stamping call wraps (a stamped table's update: ``stamped_values``, a repo's
    ``stamped_set``) is not found: the call's one dict is what it sets."""
    root = _module(tmp_path, f"        await update_keyed(conn, 'agents', values={values}, by={{'id': agent_id}})\n")
    assert_source_says(root, _WRITE)


@pytest.mark.parametrize(
    "values",
    [
        "self.stamped_values({'name': other}, conn=conn)",
        "stamped_set(conn, 'agents', {'name': name, 'slug': name})",
        "stamped_set(conn, {'name': name}, {'name': name})",
        "self.stamped_values(values, conn=conn)",
    ],
)
def test_the_source_check_refuses_a_stamping_call_setting_otherwise(tmp_path: Path, values: str) -> None:
    """Flips if a stamping call passes whose one dict sets other values, or that holds no single dict."""
    root = _module(tmp_path, f"        await update_keyed(conn, 'agents', values={values}, by={{'id': agent_id}})\n")
    with pytest.raises(AssertionError, match="as the manifest records it"):
        assert_source_says(root, _WRITE)


#: a whole read's entry, as the rewrite recorded it, whose call the module has since paged (``record_paged``)
_WHOLE: dict[str, Any] = {
    "path": "",
    "function": "Reader.many",
    "table": "grants",
    "helper": "read_by",
    "shape": "point",
    "method": "fetch",
    "line": 3,
    "columns": ["grant_id", "role_id"],
    "old_sql": "SELECT grant_id, role_id FROM grants WHERE group_id = ANY($1::uuid[])",
    "pins": [{"column": "group_id", "kind": "any", "cast": "uuid", "param": 1, "literal": None, "params": []}],
    "args": ["list(group_ids)"],
    "new_call": "read_by(conn, 'grants', by={'group_id': AnyOf(list(group_ids), cast='uuid')}, records=True)",
    "returning": [],
    "sets": [],
}

#: the paged module's head: a sort constant of its own, and a call naming its columns
_PAGED_HEAD = (
    "from threetears.core.keyed import AnyOf, Sort, keyset_rows\n"
    "ORDER = (Sort('group_id', 'uuid'), Sort('grant_id', 'uuid'))\n"
    "PAGE = 2\n"
    "def columns():\n"
    "    return ('grant_id', 'role_id', 'group_id')\n"
)


def _paged_module(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str) -> dict[str, Any]:
    """a module under ``src/`` (importable: the source check evaluates its constants there) whose ``Reader.many``
    makes ``call``; the whole-read entry pointed at it."""
    (tmp_path / "src").mkdir(exist_ok=True)
    # a name of its own in the process (the test's directory, and the modules already written there)
    directory = re.sub(r"\W", "_", tmp_path.name)
    name = f"paged_{directory}_{len(list((tmp_path / 'src').iterdir()))}"
    (tmp_path / "src" / f"{name}.py").write_text(
        f"{_PAGED_HEAD}class Reader:\n    async def many(self, conn, group_ids, group_id):\n        return await {call}\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    return {**_WHOLE, "path": f"src/{name}.py"}


_PAGED_CALL = (
    "keyset_rows(conn, 'grants', columns=columns(), by={'group_id': AnyOf(list(group_ids), cast='uuid')},"
    " order=ORDER, page=PAGE)"
)


def test_a_paged_call_is_recorded_as_the_rows_it_reads_and_its_source_check_holds(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if ``record_paged`` stops recording a read_by call since paged through keyset_rows as the columns, sort
    and page the module's names come to (keeping the old statement and its pins), or the source check misses it."""
    entry = _paged_module(tmp_path, monkeypatch, _PAGED_CALL)
    paged = record_paged(tmp_path, entry)
    assert isinstance(paged, dict), paged
    assert paged["shape"] == "rows" and paged["helper"] == "keyset_rows"
    assert paged["old_sql"] == _WHOLE["old_sql"] and paged["pins"] == _WHOLE["pins"]
    assert paged["read"] == ["grant_id", "role_id", "group_id"]
    assert [term["column"] for term in paged["order"]] == ["group_id", "grant_id"]
    assert paged["order"][0] == {
        "column": "group_id",
        "cast": "uuid",
        "descending": False,
        "nullable": False,
        "nulls": None,
    }
    assert paged["page"] == "PAGE"
    assert_source_says(tmp_path, paged)


def test_a_one_element_any_now_bound_as_its_element_restates_the_statement(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a pin recorded ``= ANY($1::uuid[])`` over ``[group_id]`` and now written ``group_id`` is not restated
    as ``= $1`` bound to ``group_id`` (the same rows), or is restated for any other argument."""
    entry = _paged_module(tmp_path, monkeypatch, _PAGED_CALL.replace("AnyOf(list(group_ids), cast='uuid')", "group_id"))
    paged = record_paged(tmp_path, {**entry, "args": ["[group_id]"]})
    assert isinstance(paged, dict), paged
    assert paged["old_sql"] == "SELECT grant_id, role_id FROM grants WHERE group_id = $1"
    assert paged["args"] == ["group_id"]
    assert paged["pins"][0]["kind"] == "param" and paged["pins"][0]["cast"] is None
    assert_source_says(tmp_path, paged)
    assert isinstance(record_paged(tmp_path, {**entry, "args": ["[other]"]}), str)


@pytest.mark.parametrize(
    ("call", "reason"),
    [
        (_PAGED_CALL.replace("order=ORDER", "order=ORDER, with_gone=True"), "writes"),
        (_PAGED_CALL.replace("list(group_ids)", "list(other_ids)"), "not written as recorded"),
        (_PAGED_CALL.replace("'grants'", "'roles'"), "0 keyset_rows calls"),
        (_PAGED_CALL.replace("columns=columns()", "columns=('grant_id', 'role_id', 'name')"), "did not read"),
        (_PAGED_CALL.replace("columns=columns()", "columns=cols"), "name a local"),
    ],
    ids=["with-gone", "other-argument", "other-table", "column-beyond-the-statement", "local-columns"],
)
def test_a_paged_call_reading_other_rows_or_columns_is_refused(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str, reason: str
) -> None:
    """Flips if ``record_paged`` records a call reading gone rows, binding another argument, of another table, reading
    a column the statement did not (no sort needs), or one whose columns it cannot know."""
    entry = _paged_module(tmp_path, monkeypatch, call)
    refused = record_paged(tmp_path, entry)
    assert isinstance(refused, str) and reason in refused, refused


@pytest.mark.parametrize(
    "call",
    [
        _PAGED_CALL.replace("order=ORDER", "order=(Sort('grant_id', 'uuid'),)"),
        _PAGED_CALL.replace("order=ORDER", "order=(Sort('group_id'), Sort('grant_id', 'uuid'))"),
        _PAGED_CALL.replace("page=PAGE", "page=3"),
        _PAGED_CALL.replace("columns=columns()", "columns=('grant_id', 'role_id')"),
        _PAGED_CALL.replace("order=ORDER", "order=ORDER, where=[]"),
    ],
    ids=["other-sort", "other-cast", "other-page", "other-columns", "a-where"],
)
def test_the_source_check_refuses_a_paged_call_other_than_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, call: str
) -> None:
    """Flips if the source check holds a paged entry to a keyset_rows call with another sort (a column or its cast),
    page, columns or guard than the one recorded."""
    entry = _paged_module(tmp_path, monkeypatch, _PAGED_CALL)
    paged = record_paged(tmp_path, entry)
    assert isinstance(paged, dict), paged
    changed = _paged_module(tmp_path, monkeypatch, call)
    with pytest.raises(AssertionError, match="as the manifest records it"):
        assert_source_says(tmp_path, {**paged, "path": changed["path"]})


def _spread_modules(tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, call: str, rules: str = "") -> str:
    """an importable module under ``src/`` (the source check evaluates a spread there) whose ``Reader.one`` makes
    ``call`` below ``head``, and beside it, when given, a rules module it may import (``from <name>_rules import ...``,
    ``<rules>`` written there); the module's repo-relative path. ``{rules}`` in ``head`` names the rules module."""
    (tmp_path / "src").mkdir(exist_ok=True)
    # a name of its own in the process (the test's directory, and the modules already written there)
    directory = re.sub(r"\W", "_", tmp_path.name)
    name = f"spread_{directory}_{len(list((tmp_path / 'src').iterdir()))}"
    if rules:
        (tmp_path / "src" / f"{name}_rules.py").write_text(rules, encoding="utf-8")
    (tmp_path / "src" / f"{name}.py").write_text(
        f"{head.replace('{rules}', f'{name}_rules')}\n\nclass Reader:\n"
        f"    async def one(self, conn, agent_id):\n        return await {call}\n",
        encoding="utf-8",
    )
    monkeypatch.syspath_prepend(str(tmp_path / "src"))
    return f"src/{name}.py"


def _spread_call(by: str) -> str:
    return f"read_row(conn, 'agents', by={by}, columns=('id', 'name'), records=True)"


@pytest.mark.parametrize(
    ("head", "by", "rules"),
    [
        ("RULE = {'is_deleted': False}", "{'id': self.key(agent_id), **RULE}", ""),
        (
            "from typing import Final\nRULE: Final = {'is_deleted': False}",
            "{'id': self.key(agent_id), **RULE}",
            "",
        ),
        (
            "from {rules} import RULE",
            "{'id': self.key(agent_id), **RULE}",
            "from collections.abc import Mapping\nfrom types import MappingProxyType\nfrom typing import Any, Final\n"
            "RULE: Final[Mapping[str, Any]] = MappingProxyType({'is_deleted': False})\n",
        ),
        ("import {rules} as rules", "{'id': self.key(agent_id), **rules.RULE}", "RULE = {'is_deleted': False}\n"),
        ("RULE = {'is_deleted': True}", "{'id': self.key(agent_id), **RULE, 'is_deleted': False}", ""),
        ("RULE = {'is_deleted': False}", "{'id': self.key(agent_id), 'is_deleted': True, **RULE}", ""),
    ],
    ids=["same-module", "final", "imported-final-proxy", "module-attribute", "written-after-wins", "spread-after-wins"],
)
def test_the_source_check_reads_pins_spread_from_a_shared_constant(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, by: str, rules: str
) -> None:
    """Flips if pins spread into a call from a module constant (its own, ``Final``, imported, or named through its
    module) are not read, or not merged as Python merges them (the last value written for a key wins)."""
    path = _spread_modules(tmp_path, monkeypatch, head, _spread_call(by), rules)
    assert_source_says(tmp_path, {**_ENTRY, "path": path})


@pytest.mark.parametrize(
    ("head", "by"),
    [
        ("RULE = {'is_deleted': True}", "{'id': self.key(agent_id), **RULE}"),
        ("RULE = {'is_deleted': 0}", "{'id': self.key(agent_id), **RULE}"),
        ("RULE = {'is_deleted': False}", "{'id': self.key(agent_id), **RULE, 'is_deleted': True}"),
        ("RULE = {'is_deleted': False, 'name': 'x'}", "{'id': self.key(agent_id), **RULE}"),
        ("RULE = {'id': 'k', 'is_deleted': False}", "{**RULE}"),
        ("RULE = {'is_deleted': False}", "{**RULE, 'id': self.key(agent_id)}"),
    ],
    ids=["other-value", "other-type", "overridden", "extra-pin", "argument-from-constant", "other-order"],
)
def test_the_source_check_refuses_spread_pins_other_than_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, by: str
) -> None:
    """Flips if a spread constant pinning another value (or ``0`` for ``False``), losing to a later key, pinning a
    column more, standing in for a call's argument, or putting the pins in another order passes."""
    path = _spread_modules(tmp_path, monkeypatch, head, _spread_call(by))
    with pytest.raises(AssertionError, match="as the manifest records it"):
        assert_source_says(tmp_path, {**_ENTRY, "path": path})


@pytest.mark.parametrize(
    ("head", "by", "why"),
    [
        ("def rule():\n    return {'is_deleted': False}", "{'id': self.key(agent_id), **rule()}", "not a module-level"),
        ("RULE = {'is_deleted': False}", "{'id': self.key(agent_id), **self.RULE}", "a local or a parameter"),
        ("RULE = {'is_deleted': False}", "{'id': self.key(agent_id), **{'is_deleted': False}}", "not a module-level"),
        ("", "{'id': self.key(agent_id), **MISSING}", "not in its module's namespace"),
        ("RULE = ('is_deleted',)", "{'id': self.key(agent_id), **RULE}", "not a mapping of column names"),
    ],
    ids=["a-call", "a-parameter", "a-dict-display", "not-there", "not-a-mapping"],
)
def test_the_source_check_fails_naming_a_spread_it_cannot_read(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, head: str, by: str, why: str
) -> None:
    """Flips if a spread the check cannot read as a module constant's mapping of columns (a call, a parameter's
    attribute, a name not there, a tuple) passes, or fails without naming the spread and why."""
    path = _spread_modules(tmp_path, monkeypatch, head, _spread_call(by))
    spread = by.split("**", 1)[1].removesuffix("}")
    with pytest.raises(AssertionError, match=re.escape(f"the spread **{spread}") + f".*{re.escape(why)}"):
        assert_source_says(tmp_path, {**_ENTRY, "path": path})


#: a repo's credential rules as a shared module writes them: read-only mappings over enum values, a status set
#: named beside them (the hub's ``aibots.hub.security.credential_rules``)
_CREDENTIAL_RULES = """\
from collections.abc import Mapping
from enum import StrEnum
from types import MappingProxyType
from typing import Any, Final

from threetears.core.keyed import AnyOf


class AgentStatus(StrEnum):
    ACTIVE = "active"
    PENDING_GRANTS = "pending_grants"


_STATUSES: Final[tuple[str, ...]] = (AgentStatus.ACTIVE.value, AgentStatus.PENDING_GRANTS.value)
AGENT_RULE: Final[Mapping[str, Any]] = MappingProxyType({"is_deleted": False, "status": AnyOf(_STATUSES, cast=None)})
POD_RULE: Final[Mapping[str, Any]] = MappingProxyType({"status": AgentStatus.ACTIVE.value})
"""

_AUTH_PIN: dict[str, Any] = {"cast": None, "param": None, "params": []}


@pytest.mark.parametrize(
    ("table", "rule", "pins"),
    [
        (
            "agents",
            "AGENT_RULE",
            [
                {**_AUTH_PIN, "column": "is_deleted", "kind": "literal", "literal": False},
                {**_AUTH_PIN, "column": "status", "kind": "anylit", "literal": ["active", "pending_grants"]},
            ],
        ),
        ("tool_pods", "POD_RULE", [{**_AUTH_PIN, "column": "status", "kind": "literal", "literal": "active"}]),
    ],
    ids=["agent-auth", "tool-pod-auth"],
)
def test_the_source_check_reads_an_auth_read_spreading_a_shared_credential_rule(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, table: str, rule: str, pins: list[dict[str, Any]]
) -> None:
    """Flips if an auth read pinning its key and spreading a shared credential rule (``by={"id": agent_uuid,
    **AGENT_RULE}``, the rule imported, read-only, over enum values) is not found as the manifest records it."""
    call = f"read_row(self.l3_pool, {table!r}, by={{'id': agent_id, **{rule}}}, records=True)"
    path = _spread_modules(tmp_path, monkeypatch, "from {rules} import " + rule, call, _CREDENTIAL_RULES)
    entry = {
        "path": path,
        "function": "Reader.one",
        "table": table,
        "helper": "read_row",
        "shape": "point",
        "columns": None,
        "pins": [{**_AUTH_PIN, "column": "id", "kind": "param", "param": 1}, *pins],
        "args": ["agent_id"],
    }
    assert_source_says(tmp_path, entry)
