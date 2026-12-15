"""lazy-surface consistency tests for the core package __init__.

pins the three-way agreement between ``__all__``, the lazy map as the
source declares it, and the ``TYPE_CHECKING`` import block (the decision record is
docs/separate-concerns-decisions.md), plus the import-cost win: a bare
``import threetears.core`` must not load the heavy backend stack.
"""

from __future__ import annotations

import ast
import importlib
import json
import subprocess
import sys
from pathlib import Path

import pytest

import threetears.core as core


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


def _import_type_checking_modules(package_name: str) -> None:
    """import, from this file, every module the package's ``TYPE_CHECKING`` block names, and a lazy one's in turn.

    So a lazy package's ``__getattr__`` finds each module already loaded when a test reads its names. testament
    records an import edge from the in-tree frame that starts a module's body, keeps it, and follows it from every
    test's closure that reaches the importer: imported by ``__getattr__``, each module would join the closure of
    every test that imports the package; imported here, the edge is this test file's. The block is the lazy map's
    twin (``test_type_checking_block_matches_lazy``); a name served through another lazy package (core's
    ``Sandbox``, from ``security``) is followed into that package's block.

    :param package_name: the dotted name of the lazy package
    :ptype package_name: str
    """
    package = importlib.import_module(package_name)
    for stmt in _type_checking_imports(Path(package.__file__ or "")):
        assert stmt.module is not None and stmt.level == 0, f"{package_name}: a relative TYPE_CHECKING import"
        if "__getattr__" in vars(importlib.import_module(stmt.module)):
            _import_type_checking_modules(stmt.module)


def _declared_lazy_names(init_path: Path) -> set[str]:
    """the names the package's lazy map declares, read from its source.

    Read from the file rather than from the module object, so these tests check the package's
    declaration without binding to the private map the package resolves names through.

    :param init_path: path to the package ``__init__.py``
    :ptype init_path: Path
    :return: the keys of the dict literal assigned to ``_LAZY``
    :rtype: set[str]
    :raises AssertionError: when the file declares no such map, so no test here passes vacuously
    """
    tree = ast.parse(init_path.read_text())
    for node in tree.body:
        target: ast.expr
        if isinstance(node, ast.AnnAssign) and node.value is not None:
            target, value = node.target, node.value
        elif isinstance(node, ast.Assign) and len(node.targets) == 1:
            target, value = node.targets[0], node.value
        else:
            continue
        if isinstance(target, ast.Name) and target.id == "_LAZY":
            names = set(ast.literal_eval(value))
            assert names, "the lazy map is declared empty"
            return names
    raise AssertionError(f"{init_path} no longer declares its lazy map as a literal")


class TestLazySurfaceConsistency:
    def test_all_and_lazy_are_the_same_set(self) -> None:
        """Both directions, because one of them had drifted and a subset check cannot see it.

        This asserted ``__all__ <= _LAZY`` while its module docstring claimed to pin a "three-way
        agreement". A name reachable through ``_LAZY`` but missing from ``__all__`` therefore
        passed -- and four were: ``Keyset``, ``Page``, ``decode_cursor`` and ``encode_cursor`` were
        importable, used by this package's own tests through ``from threetears.core import ...``,
        and absent from the declared surface, so ``import *`` missed them and anything reading
        ``__all__`` did not know they existed. Found by ruff's F401, which recognised them as
        undeclared re-exports.

        Equality is the honest contract for a lazy ``__init__``: ``_LAZY`` is the mechanism and
        ``__all__`` is the declaration, and a name in one and not the other is a surface nobody
        decided on. If a genuinely internal lazy import is ever wanted, that is a deliberate
        exception to add here with its reason -- not a hole to leave open for every name.
        """
        lazy, declared = _declared_lazy_names(Path(core.__file__)), set(core.__all__)
        assert lazy == declared, (
            f"reachable but undeclared: {sorted(lazy - declared)}; declared but unreachable: {sorted(declared - lazy)}"
        )

    def test_type_checking_block_matches_lazy(self) -> None:
        init_path = Path(core.__file__)
        assert _type_checking_names(init_path) == _declared_lazy_names(init_path)

    def test_every_public_name_resolves(self) -> None:
        """each name is still read through the package attribute; the modules are imported first so the import
        edges are this file's (``_import_type_checking_modules``)."""
        _import_type_checking_modules(core.__name__)
        for name in core.__all__:
            assert getattr(core, name) is not None

    def test_unknown_attribute_raises(self) -> None:
        try:
            core.definitely_not_an_attribute
        except AttributeError as exc:
            assert "definitely_not_an_attribute" in str(exc)
        else:
            raise AssertionError("expected AttributeError")

    def test_dir_lists_only_the_names_it_holds(self) -> None:
        """``dir()`` lists no lazily served name before it is read: freezegun's start reads every name ``dir()`` lists
        of every loaded module, so a listed one is imported, on the fake clock, by whichever freeze reads it first
        (``tests/enforcement/test_lazy_names_unlisted.py``). It replaces the check that ``dir()`` listed the lazy
        names, so nothing here sees what tab completion and introspection offer before a name is read: only the
        names the package holds."""
        assert set(dir(core)) == set(vars(core))


class TestImportCost:
    def test_bare_core_import_does_not_load_backends(self) -> None:
        """``import threetears.core`` must not pull sqlalchemy/asyncpg/nats."""
        probe = (
            "import json, sys\n"
            "import threetears.core\n"
            "prefixes = ('sqlalchemy', 'asyncpg', 'nats', 'threetears.nats')\n"
            "loaded = sorted(n for n in sys.modules"
            " if any(n == p or n.startswith(p + '.') for p in prefixes))\n"
            "print(json.dumps(loaded))\n"
        )
        result = subprocess.run([sys.executable, "-c", probe], capture_output=True, text=True, timeout=120)
        assert result.returncode == 0, f"probe failed:\n{result.stderr}"
        loaded = json.loads(result.stdout.strip())
        assert loaded == [], f"bare core import loaded heavy modules: {loaded}"


#: the subpackages that resolve their names lazily, so one light module in each does not load the
#: extras-backed modules beside it (``security`` and ``backends.nats_proxy`` need ``3tears[security]``)
_LAZY_SUBPACKAGES = ("threetears.core.backends", "threetears.core.security", "threetears.core.utils")


@pytest.mark.parametrize("package_name", _LAZY_SUBPACKAGES)
class TestLazySubpackageConsistency:
    """the same three-way agreement, for each lazy subpackage."""

    def test_all_and_lazy_are_the_same_set(self, package_name: str) -> None:
        package = importlib.import_module(package_name)
        lazy, declared = _declared_lazy_names(Path(package.__file__ or "")), set(package.__all__)
        assert lazy == declared, (
            f"reachable but undeclared: {sorted(lazy - declared)}; declared but unreachable: {sorted(declared - lazy)}"
        )

    def test_type_checking_block_matches_lazy(self, package_name: str) -> None:
        init_path = Path(importlib.import_module(package_name).__file__ or "")
        assert _type_checking_names(init_path) == _declared_lazy_names(init_path)

    def test_every_public_name_resolves(self, package_name: str) -> None:
        """as the core package's own test, for each lazy subpackage."""
        _import_type_checking_modules(package_name)
        package = importlib.import_module(package_name)
        for name in package.__all__:
            assert getattr(package, name) is not None

    def test_unknown_attribute_raises(self, package_name: str) -> None:
        package = importlib.import_module(package_name)
        with pytest.raises(AttributeError, match="definitely_not_an_attribute"):
            getattr(package, "definitely_not_an_attribute")

    def test_dir_lists_only_the_names_it_holds(self, package_name: str) -> None:
        """as the core package's own test, for each lazy subpackage."""
        package = importlib.import_module(package_name)
        assert set(dir(package)) == set(vars(package))
