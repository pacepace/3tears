"""keyset's reads are built only from the keys module's surface as the 0.97 line's first release ships it.

core's bound on interfaces is ``3tears-interfaces>=0.97.0,<0.98.0``, so a core 0.97.x installs beside interfaces 0.97.0.
A name, or a keyword parameter, added to ``threetears.interfaces.keyed.keys`` inside the line and called from here
raises on that install (ImportError, TypeError) only when the call runs: for ``_live_scopes``, the writer's rebuild of
its fulls. The API-growth gate (``tests/enforcement/test_api_growth_requires_a_minor_bump.py``) compares the names a
module exports; a new keyword parameter on an existing function is not a name, so it does not see one. A
``seek_markers=`` switch on ``newest_relation`` nearly shipped in 0.96.6 that way (review of 2026-12-05).

The names and parameters below are interfaces 0.97.0's, for the names keyset imports: 0.96.5's (``git show
v0.96.5:packages/interfaces/src/threetears/interfaces/keyed/keys.py``, the 0.96 line's baseline) and what 0.97.0 adds
for keyset's fill pages (``NEWEST_READ``, ``KnownFloor``, ``reset_floor_read``, and ``newest_relation``'s ``running``
and ``floor``, ``reset_cut``'s ``floor``: keep_record's paged read, 2026-12-13). Once 0.97.0 is tagged, a call needing
more belongs in a minor release.
"""

from __future__ import annotations

import ast
from pathlib import Path

import threetears.core.keyset as keyset

_MODULE = "threetears.interfaces.keyed.keys"

#: each name keyset may import from the keys module, with its parameters at interfaces 0.97.0 (None: not callable,
#: or a dataclass whose fields keyset never constructs)
_AT_0970: dict[str, tuple[str, ...] | None] = {
    "NEWEST_KEPT": None,
    "NEWEST_LIVE": None,
    "NEWEST_READ": None,
    "NEWEST_VERSIONS": None,
    "KnownFloor": ("epoch",),
    "VersionedTable": None,
    "marker_seek": ("table", "row", "read_as"),
    "newest_relation": (
        "table",
        "read_as",
        "within",
        "alias",
        "limit",
        "counted",
        "running",
        "flagged",
        "order",
        "floor",
    ),
    "newest_settings": ("yugabyte", "batch"),
    "next_newest_keys": ("keys", "versions", "asked"),
    "reset_cut": ("table", "row", "read_as", "floor"),
    "reset_floor_read": ("table", "read_as"),
}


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


def test_keyset_imports_only_names_interfaces_0970_exports() -> None:
    """Flips if keyset imports a name from the keys module that interfaces 0.97.0 does not have."""
    imported = _imported()
    assert imported, "keyset imports nothing from the keys module: the reader no longer matches the source"
    assert set(imported.values()) <= set(_AT_0970), sorted(set(imported.values()) - set(_AT_0970))


def test_keyset_calls_keys_functions_only_with_parameters_interfaces_0970_takes() -> None:
    """Flips if keyset calls a keys function with a keyword, or more positional arguments, than its 0.97.0 signature
    takes (the ``newest_relation(..., seek_markers=True)`` of 82fa8ae23)."""
    imported = _imported()
    problems: list[str] = []
    for node in ast.walk(_tree()):
        if not (isinstance(node, ast.Call) and isinstance(node.func, ast.Name) and node.func.id in imported):
            continue
        params = _AT_0970.get(imported[node.func.id])
        if params is None:
            continue
        unknown = [word.arg for word in node.keywords if word.arg is not None and word.arg not in params]
        if unknown or len(node.args) > len(params):
            problems.append(f"line {node.lineno}: {node.func.id}({len(node.args)} positional, keywords {unknown})")
    assert not problems, problems
