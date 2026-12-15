"""a package serving names lazily lists in ``dir()`` only the names it holds, so a freeze imports none of them.

freezegun's start reads every name ``dir()`` lists of every loaded module, after it has put its fakes in place of
``datetime.datetime`` and ``datetime.date``. A package serving a name lazily (a module ``__getattr__``, PEP 562) whose
``__dir__`` listed that name had it imported by whichever freeze read it first, on the fake clock: a pydantic model
there with a ``datetime`` field is built on ``FakeDatetime`` and fails, and the failed start leaves the freeze half
applied for every later test of the process (``threetears.core.collections.epoch_change``). Resolving every lazy name
ahead of the freezes instead records, for testament, an import edge from each package to every module it serves, and
every test reaching the package is keyed on all of them. With no ``__dir__`` a freeze reads only what a package holds:
it imports nothing and runs no code of the package, and nothing need be resolved in advance.
"""

from __future__ import annotations

import ast
import datetime
import functools
import importlib.util
import itertools
import sys
import types
from collections.abc import Iterator
from pathlib import Path

import pytest
from freezegun import freeze_time

#: The repository's root.
_REPO_ROOT = Path(__file__).resolve().parents[2]

#: Numbers each copy's module name, so no two share one.
_PROBE_NUMBERS = itertools.count()


def _module_level(tree: ast.Module) -> Iterator[ast.stmt]:
    """Every statement a module's body runs at its top level, inside ``if`` and ``try`` blocks too, never inside a
    function or class: where a module ``__getattr__`` or ``__dir__`` is defined (``if not TYPE_CHECKING:`` holds one).
    """
    pending: list[ast.stmt] = list(tree.body)
    while pending:
        node = pending.pop()
        yield node
        if isinstance(node, ast.If):
            pending.extend([*node.body, *node.orelse])
        elif isinstance(node, ast.Try):
            pending.extend([*node.body, *node.orelse, *node.finalbody])
            for handler in node.handlers:
                pending.extend(handler.body)


def _defined(tree: ast.Module) -> set[str]:
    """The functions a module defines at its top level."""
    return {node.name for node in _module_level(tree) if isinstance(node, ast.FunctionDef)}


@functools.cache
def _lazily_serving() -> dict[str, set[str]]:
    """Every workspace source module that serves names lazily (defines a module ``__getattr__``), by its path from the
    repository's root, with the functions it defines at its top level."""
    found: dict[str, set[str]] = {}
    for root in sorted([*_REPO_ROOT.glob("packages/*/src"), *_REPO_ROOT.glob("packages/agent/*/src")]):
        for path in sorted(root.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            # parsed only where it could hold one
            if "def __getattr__(" not in text:
                continue
            defined = _defined(ast.parse(text))
            if "__getattr__" in defined:
                found[path.relative_to(_REPO_ROOT).as_posix()] = defined
    return found


#: The lazily serving packages a freeze is started over, one of each shape: core's (its collections, whose
#: ``epoch_change`` is the incident), nats' (the root most tests reach), and an agent package's. A fixed list, not the
#: scan, because a parametrization is computed at collection, outside any test, and code run there is keyed against
#: every test of the process (``conftest.py``): the scan reads every source file. The scan test below holds each to
#: still serve lazily, so the list cannot go stale unseen; the scan itself covers every module's ``__dir__``.
_FROZEN_OVER = (
    "packages/core/src/threetears/core/collections/__init__.py",
    "packages/nats/src/threetears/nats/__init__.py",
    "packages/agent/memory/src/threetears/agent/memory/__init__.py",
)


def test_no_package_serving_names_lazily_lists_them_in_dir() -> None:
    """A ``__dir__`` beside a module ``__getattr__`` lists names the module does not hold, the ones a freeze would read
    and import; the default ``dir()`` lists the names it holds."""
    serving = _lazily_serving()
    gone = [path for path in _FROZEN_OVER if path not in serving]
    assert gone == [], f"a package the freeze test starts over no longer serves names lazily: {gone}"
    listing = sorted(path for path, defined in serving.items() if "__dir__" in defined)
    assert listing == [], f"a lazily serving module defines __dir__, so a freeze imports what it lists: {listing}"


def _fresh_copy(path: str, served: list[str]) -> types.ModuleType:
    """A fresh execution of a lazily serving module under a name of its own, its names unread, whose ``__getattr__``
    records each name it is asked for and serves none: so a freeze that reads one imports nothing even where the module
    still lists it, and freezegun, which keeps what it read of a module by its name, reads this one afresh."""
    source = _REPO_ROOT / path
    name = f"lazy_names_unlisted_copy_{next(_PROBE_NUMBERS)}"
    package = source.name == "__init__.py"
    spec = importlib.util.spec_from_file_location(
        name, source, submodule_search_locations=[str(source.parent)] if package else None
    )
    assert spec is not None
    assert spec.loader is not None
    copy = importlib.util.module_from_spec(spec)
    # registered while its body runs, as an import registers a module: a body may look itself up there
    sys.modules[name] = copy
    try:
        spec.loader.exec_module(copy)
    finally:
        del sys.modules[name]

    def _record(attribute: str) -> object:
        served.append(attribute)
        raise AttributeError(attribute)

    vars(copy)["__getattr__"] = _record
    return copy


@pytest.mark.parametrize("path", _FROZEN_OVER)
def test_a_freeze_start_reads_no_name_a_lazy_package_serves(monkeypatch: pytest.MonkeyPatch, path: str) -> None:
    """A freeze started with the package loaded and none of its names read asks its ``__getattr__`` for nothing, so it
    imports nothing under its fakes; a ``__dir__`` listing the lazy names has the freeze ask for every one."""
    served: list[str] = []
    copy = _fresh_copy(path, served)
    monkeypatch.setitem(sys.modules, copy.__name__, copy)

    with freeze_time(datetime.datetime(2026, 1, 1, tzinfo=datetime.UTC)):
        pass

    assert served == []
