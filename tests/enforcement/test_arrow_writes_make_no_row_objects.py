"""enforcement: an Arrow write or delete to L3 makes no Python object a row past the keys its enrolment takes.

Data that scales with rows or keys is Arrow end to end. ``SchemaBackedCollection.save_arrow`` turned every row's
invalidation columns into a dict of its own and found a key twice in a Python set of every key; ``delete_arrow`` made a
tuple a key for its delta file's markers (reports' diagnosis of 2026-12-06, "Rows becoming Python objects on the
pod's hot paths", item 2). A load writes tens of millions of rows through them.

**The rule:** the Arrow write and delete paths of ``schema_backed.py`` (:data:`_GUARDED`) hold no Python read of Arrow
(``to_pylist``, ``to_pydict``, ``as_py``, ``arrow_python_rows``, ``arrow_python_columns``), no Python duplicate check
(``_shares_a_key``), and no loop or comprehension, except the sites in :data:`_LEDGER`, each with what bounds it. A new
site fails until it is Arrow or ledgered with its bound; a ledgered site gone fails until its entry is removed.
"""

from __future__ import annotations

import ast
from collections import Counter
from pathlib import Path
from typing import Final

_REPO_ROOT: Final = Path(__file__).resolve().parents[2]

_SOURCE: Final = _REPO_ROOT / "packages/core/src/threetears/core/collections/schema_backed.py"

_CLASS: Final = "SchemaBackedCollection"

#: the methods an Arrow write or delete to L3 runs, the rows or keys in hand as Arrow
_GUARDED: Final = frozenset(
    {
        "save_arrow",
        "_arrow_enrollments",
        "_arrow_entity_keys",
        "delete_arrow",
        "_arrow_delete_enrollments",
        "_delete_marker_keys",
        "_arrow_key_tuples",
    }
)

#: a function that reads Arrow into Python, or checks keys in Python, called or handed to a thread
_CALLS: Final = frozenset({"arrow_python_rows", "arrow_python_columns", "_shares_a_key"})
_METHODS: Final = frozenset({"to_pylist", "to_pydict", "as_py"})

_KEY_COLUMNS: Final = "the key's columns: a few names, never the rows"

#: each site left, (method, site) -> (how many, why, and what bounds it)
_LEDGER: Final[dict[tuple[str, str], tuple[int, str]]] = {
    ("save_arrow", "listcomp over self.schema.pk_columns"): (1, _KEY_COLUMNS),
    ("save_arrow", "dictcomp over ('date_created', 'date_updated')"): (1, "the write's two time stamps"),
    ("save_arrow", "uses arrow_python_rows"): (
        1,
        "the fallback when the store has no Arrow write door or declines the rows (a direct connection, a jsonb or "
        "vector column, a conflict clause of raise): save_rows writes Python rows. Bound: the write's rows; counted "
        "(slow_path 'schema_backed.save_arrow'). Removed only by an Arrow door on that store",
    ),
    ("_arrow_enrollments", "listcomp over self.invalidation_columns"): (1, "the declared invalidation columns"),
    ("_arrow_enrollments", "uses arrow_python_columns"): (
        1,
        "the distinct combinations of the invalidation columns (arrow_keys.distinct_rows): a write's states",
    ),
    ("_arrow_enrollments", "for over enumerate(zip(*arrow_python_columns(distinct, named), strict=True))"): (
        1,
        "one dict a distinct combination of the invalidation columns: a write's states, never its rows",
    ),
    ("_arrow_entity_keys", "uses arrow_python_columns"): (
        1,
        "one Python key a row: the caller's transaction enrols, and L1 evicts, a key at a time "
        "(CallerTransaction.enroll_all, BaseCollection._evict_l1_many_off_loop). Bound: the write's rows, until the "
        "enrolment takes an Arrow key table",
    ),
    ("delete_arrow", "listcomp over key_columns"): (1, _KEY_COLUMNS),
    ("_delete_marker_keys", "listcomp over key_columns"): (1, _KEY_COLUMNS),
    ("_delete_marker_keys", "genexp over key_columns"): (1, _KEY_COLUMNS),
    ("_arrow_key_tuples", "uses arrow_python_columns"): (
        1,
        "the keys as delete_rows takes them: only its fallback (no Arrow door, invalidation columns whose messages "
        "carry each row) and a delta file's key column no Arrow cast spells as Python does (an instant, a NUMERIC). "
        "Bound: the delete's keys",
    ),
}

_COMPREHENSIONS: Final = {
    ast.ListComp: "listcomp",
    ast.SetComp: "setcomp",
    ast.DictComp: "dictcomp",
    ast.GeneratorExp: "genexp",
}


def _sites(node: ast.AST) -> list[str]:
    """every site in ``node`` the rule names: a read of Arrow into Python, a Python key check, a loop or comprehension.

    :param node: a method's definition
    :ptype node: ast.AST
    :return: each site, as the ledger names it
    :rtype: list[str]
    """
    found: list[str] = []
    for each in ast.walk(node):
        kind = _COMPREHENSIONS.get(type(each))
        if kind is not None:
            assert isinstance(each, ast.ListComp | ast.SetComp | ast.DictComp | ast.GeneratorExp)
            found.append(f"{kind} over {ast.unparse(each.generators[0].iter)}")
        elif isinstance(each, ast.For | ast.AsyncFor | ast.While):
            found.append("while" if isinstance(each, ast.While) else f"for over {ast.unparse(each.iter)}")
        elif isinstance(each, ast.Name) and each.id in _CALLS:
            # called, or handed to a thread to call (asyncio.to_thread(arrow_python_rows, rows))
            found.append(f"uses {each.id}")
        elif isinstance(each, ast.Attribute) and (each.attr in _METHODS or each.attr in _CALLS):
            found.append(f"uses {each.attr}")
    return found


def _found(source: str) -> Counter[tuple[str, str]]:
    """each guarded method's sites in ``source``, counted.

    :param source: a module's source holding :data:`_CLASS`
    :ptype source: str
    :return: (method, site) -> how many
    :rtype: Counter[tuple[str, str]]
    """
    found: Counter[tuple[str, str]] = Counter()
    seen: set[str] = set()
    for node in ast.walk(ast.parse(source)):
        if isinstance(node, ast.ClassDef) and node.name == _CLASS:
            for method in node.body:
                if isinstance(method, ast.FunctionDef | ast.AsyncFunctionDef) and method.name in _GUARDED:
                    seen.add(method.name)
                    found.update((method.name, site) for site in _sites(method))
    assert seen == _GUARDED, f"guarded methods not found in {_CLASS}: {sorted(_GUARDED - seen)}"
    return found


def test_the_arrow_write_and_delete_paths_make_no_python_object_a_row() -> None:
    found = _found(_SOURCE.read_text())
    ledgered = Counter({site: count for site, (count, _why) in _LEDGER.items()})
    new = found - ledgered
    gone = ledgered - found
    assert not new, (
        "an Arrow write or delete to L3 reads rows or keys into Python here: keep it in Arrow (arrow_keys, "
        "pyarrow.compute), or ledger it in this file with what bounds it:\n  "
        + "\n  ".join(f"{method}: {site} (x{count})" for (method, site), count in sorted(new.items()))
    )
    assert not gone, "ledgered sites no longer there; remove their entries:\n  " + "\n  ".join(
        f"{method}: {site}" for method, site in sorted(gone)
    )


_PLANTED: Final = """
class SchemaBackedCollection:
    async def save_arrow(self, rows, *, conn):
        seen = [dict(row) for row in rows.to_pylist()]
        return len(seen)

    def _arrow_enrollments(self, rows, loop=None):
        keys = arrow_python_columns(rows, ["k"])[0]
        return _shares_a_key(keys, None)

    def _arrow_entity_keys(self, rows, turns):
        return [value.as_py() for value in rows.column("k")]

    async def delete_arrow(self, keys, *, conn):
        for key in keys.to_pydict()["k"]:
            pass

    def _arrow_delete_enrollments(self, keys, loop=None): ...

    async def _delete_marker_keys(self, keys): ...

    def _arrow_key_tuples(self, keys, loop=None): ...
"""


def test_the_rule_names_a_row_read_into_python_on_the_arrow_paths() -> None:
    found = _found(_PLANTED)
    assert found == Counter(
        {
            ("save_arrow", "listcomp over rows.to_pylist()"): 1,
            ("save_arrow", "uses to_pylist"): 1,
            ("_arrow_enrollments", "uses arrow_python_columns"): 1,
            ("_arrow_enrollments", "uses _shares_a_key"): 1,
            ("_arrow_entity_keys", "listcomp over rows.column('k')"): 1,
            ("_arrow_entity_keys", "uses as_py"): 1,
            ("delete_arrow", "for over keys.to_pydict()['k']"): 1,
            ("delete_arrow", "uses to_pydict"): 1,
        }
    )
