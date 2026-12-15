"""keyset's reads are built only from the keys module's surface as its line's first release ships it.

core's bound on interfaces names one minor line (``3tears-interfaces>=0.97.0,<0.98.0``), so a core patch on that line
installs beside the line's first interfaces release. A name, or a keyword parameter, added to
``threetears.interfaces.keyed.keys`` inside the line and called from here raises on that install (ImportError,
TypeError) only when the call runs: for ``_live_scopes``, the writer's rebuild of its fulls. The API-growth gate
(``tests/enforcement/test_api_growth_requires_a_minor_bump.py``) compares the names a module exports; a new keyword
parameter on an existing function is not a name, so it does not see one. A ``seek_markers=`` switch on
``newest_relation`` nearly shipped in 0.96.6 that way (review of 2026-12-05).

Each line's surface below is its floor release's, for the names keyset imports: the 0.96 line's is interfaces 0.96.5
(``git show v0.96.5:packages/interfaces/src/threetears/interfaces/keyed/keys.py``), and the 0.97 line's is 0.97.0,
which adds the reset floor (``reset_floor``, ``RESET_FLOOR``, ``newest_relation(..., floor=)``). A call needing more
belongs in a minor release, and a new minor line adds its own floor's surface here.
"""

from __future__ import annotations

import ast
import re
from pathlib import Path

import threetears.core.keyset as keyset

_MODULE = "threetears.interfaces.keyed.keys"

#: each name keyset may import from the keys module, with its parameters at interfaces 0.96.5 (None: not callable,
#: or a dataclass whose fields keyset never constructs)
_AT_0965: dict[str, tuple[str, ...] | None] = {
    "NEWEST_KEPT": None,
    "NEWEST_LIVE": None,
    "NEWEST_VERSIONS": None,
    "VersionedTable": None,
    "marker_seek": ("table", "row", "read_as"),
    "newest_relation": ("table", "read_as", "within", "alias", "limit", "counted", "flagged", "order"),
    "newest_settings": ("yugabyte", "batch"),
    "next_newest_keys": ("keys", "versions", "asked"),
    "reset_cut": ("table", "row", "read_as"),
}

#: the same, at interfaces 0.97.0: the reset floor a Postgres page names as a number (#1502)
_AT_0970: dict[str, tuple[str, ...] | None] = {
    **_AT_0965,
    "RESET_FLOOR": None,
    "newest_relation": (*(_AT_0965["newest_relation"] or ()), "floor"),
    "reset_floor": ("table", "read_as"),
}

#: each minor line core may be bound to, with its floor release's surface
_LINE_FLOORS: dict[str, dict[str, tuple[str, ...] | None]] = {"0.96": _AT_0965, "0.97": _AT_0970}


def _line() -> str:
    """the minor line core's interfaces bound names, read from core's own pyproject."""
    pyproject = Path(keyset.__file__).resolve().parents[3] / "pyproject.toml"
    found = re.search(r'"3tears-interfaces>=(\d+\.\d+)\.0,', pyproject.read_text(encoding="utf-8"))
    assert found, f"{pyproject} names no 3tears-interfaces bound: the reader no longer matches the source"
    return found.group(1)


def _floor() -> dict[str, tuple[str, ...] | None]:
    line = _line()
    assert line in _LINE_FLOORS, f"core is bound to interfaces {line}.x: add that line's floor surface here"
    return _LINE_FLOORS[line]


def _tree() -> ast.Module:
    return ast.parse(Path(keyset.__file__).read_text(encoding="utf-8"))


def _imported() -> dict[str, str]:
    """each name keyset imports from the keys module, by the name it is bound to."""
    bound: dict[str, str] = {}
    for node in ast.walk(_tree()):
        if isinstance(node, ast.ImportFrom) and node.module == _MODULE:
            for alias in node.names:
                bound[alias.asname or alias.name] = alias.name
    return bound


def test_keyset_imports_only_names_its_lines_floor_exports() -> None:
    """Flips if keyset imports a name from the keys module that its line's first interfaces release does not have."""
    imported = _imported()
    assert imported, "keyset imports nothing from the keys module: the reader no longer matches the source"
    floor = _floor()
    assert set(imported.values()) <= set(floor), sorted(set(imported.values()) - set(floor))


def test_keyset_calls_keys_functions_only_with_parameters_its_lines_floor_takes() -> None:
    """Flips if keyset calls a keys function with a keyword, or more positional arguments, than its signature at the
    line's first release takes (the ``newest_relation(..., seek_markers=True)`` of 82fa8ae23)."""
    imported = _imported()
    floor = _floor()
    problems: list[str] = []
    for node in ast.walk(_tree()):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in imported):
            continue
        params = floor.get(imported[node.func.id])
        if params is None:
            continue
        unknown = [word.arg for word in node.keywords if word.arg is not None and word.arg not in params]
        if unknown or len(node.args) > len(params):
            problems.append(f"line {node.lineno}: {node.func.id}({len(node.args)} positional, keywords {unknown})")
    assert not problems, problems
