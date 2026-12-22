"""lazy-surface consistency tests for the agent-tools package __init__.

pins the three-way agreement between ``__all__``, the lazily resolved names they declare,
and the ``TYPE_CHECKING`` import block, plus the headline import-cost
win from the separate-concerns proposal: importing the pure protocols
shim must no longer detonate the agent-memory/core trunk.
"""

from __future__ import annotations

import ast
import importlib
import importlib.util
import json
import subprocess
import sys
from pathlib import Path
from types import ModuleType

import threetears.agent.tools as tools


def _type_checking_names(init_path: Path) -> set[str]:
    """collect names imported inside ``if TYPE_CHECKING:`` blocks.

    :param init_path: path to the package ``__init__.py``
    :ptype init_path: Path
    :return: exported names (aliases respected) from the TC block
    :rtype: set[str]
    """
    return {alias.asname or alias.name for stmt in _type_checking_imports(init_path) for alias in stmt.names}


def _type_checking_imports(init_path: Path) -> list[ast.ImportFrom]:
    """the ``from ... import`` statements inside the file's ``if TYPE_CHECKING:`` blocks.

    :param init_path: path to the package ``__init__.py``
    :ptype init_path: Path
    :return: the statements, in source order
    :rtype: list[ast.ImportFrom]
    """
    tree = ast.parse(init_path.read_text())
    imports: list[ast.ImportFrom] = []
    for node in tree.body:
        if not isinstance(node, ast.If):
            continue
        test = node.test
        is_tc = (isinstance(test, ast.Name) and test.id == "TYPE_CHECKING") or (
            isinstance(test, ast.Attribute) and test.attr == "TYPE_CHECKING"
        )
        if is_tc:
            imports.extend(stmt for stmt in node.body if isinstance(stmt, ast.ImportFrom))
    return imports


def _import_type_checking_modules(package: ModuleType) -> None:
    """import, from this file, every module the package's ``TYPE_CHECKING`` block names.

    So the package's ``__getattr__`` finds each module already loaded when a test reads its names. testament records
    an import edge from the in-tree frame that starts a module's body, keeps it, and follows it from every test's
    closure that reaches the importer: imported by ``__getattr__``, each module would join the closure of every test
    that imports the package; imported here, the edge is this test file's. The block is the lazy surface's twin
    (``test_type_checking_block_matches_lazy``).

    :param package: the lazy package
    :ptype package: ModuleType
    """
    for stmt in _type_checking_imports(Path(package.__file__ or "")):
        assert stmt.module is not None and stmt.level == 0, f"{package.__name__}: a relative TYPE_CHECKING import"
        importlib.import_module(stmt.module)


def _lazy_names(package: ModuleType) -> set[str]:
    """names the package resolves on first access rather than binding at import.

    the names ``__all__`` declares and the ``TYPE_CHECKING`` block imports, less those a fresh execution of the package
    ``__init__`` binds: the module object is never registered in ``sys.modules``, so no other test's attribute access
    has materialized a lazy name into it yet. ``dir()`` no longer lists them (a lazy package lists only the names it
    holds, so a freeze's start reads none of them: ``tests/enforcement/test_lazy_names_unlisted.py``), and the private
    lazy map is the package's own, so this cannot see a name ``__getattr__`` serves that neither ``__all__`` nor the
    ``TYPE_CHECKING`` block names; ``test_every_public_name_resolves`` holds every declared one to resolving.

    :param package: the imported package whose lazy surface to read
    :ptype package: ModuleType
    :return: the declared names ``__getattr__`` resolves on first access
    :rtype: set[str]
    """
    declared = set(package.__all__) | _type_checking_names(Path(package.__file__ or ""))
    spec = importlib.util.find_spec(package.__name__)
    assert spec is not None
    assert spec.loader is not None
    fresh = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(fresh)
    return declared - set(vars(fresh))


class TestLazySurfaceConsistency:
    def test_all_is_subset_of_lazy(self) -> None:
        lazy = _lazy_names(tools)
        assert lazy, "the package declares no lazily-resolved names; the probe is vacuous"
        assert set(tools.__all__) <= lazy

    def test_type_checking_block_matches_lazy(self) -> None:
        init_path = Path(tools.__file__)
        type_checking = _type_checking_names(init_path)
        lazy = _lazy_names(tools)
        assert type_checking, "no TYPE_CHECKING imports found; the probe is vacuous"
        assert lazy, "the package declares no lazily-resolved names; the probe is vacuous"
        assert type_checking == lazy

    def test_every_public_name_resolves(self) -> None:
        """each name is still read through the package attribute; the modules are imported first so the import
        edges are this file's (``_import_type_checking_modules``)."""
        _import_type_checking_modules(tools)
        for name in tools.__all__:
            assert getattr(tools, name) is not None

    def test_alias_resolves_to_original(self) -> None:
        """the load_todo_tools alias keeps pointing at the storage loader."""
        from threetears.agent.tools.todo import load_todo_tools

        assert tools.load_todo_tools_from_storage is load_todo_tools

    def test_unknown_attribute_raises(self) -> None:
        try:
            tools.definitely_not_an_attribute
        except AttributeError as exc:
            assert "definitely_not_an_attribute" in str(exc)
        else:
            raise AssertionError("expected AttributeError")


class TestImportCost:
    def test_protocols_import_does_not_detonate_the_trunk(self) -> None:
        """the separate-concerns headline: pure protocols import stays pure."""
        probe = (
            "import json, sys\n"
            "import threetears.agent.tools.protocols\n"
            "prefixes = ('threetears.agent.memory', 'threetears.core', 'langgraph',"
            " 'sqlalchemy', 'asyncpg', 'nats', 'threetears.nats')\n"
            "loaded = sorted(n for n in sys.modules"
            " if any(n == p or n.startswith(p + '.') for p in prefixes))\n"
            "print(json.dumps(loaded))\n"
        )
        result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, f"probe failed:\n{result.stderr}"
        loaded = json.loads(result.stdout.strip())
        assert loaded == [], f"protocols import loaded the trunk: {loaded}"
