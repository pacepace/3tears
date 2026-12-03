"""tests for the ``source_modules`` helpers: a scanned file read as a module, shared by the resolving domains."""

from __future__ import annotations

import ast
import textwrap
from pathlib import Path

import pytest

from threetears.enforcement.common import import_bindings, import_entries, module_name, module_string_constants


def _entries(source: str) -> list[tuple[str, int, str, str | None]]:
    tree = ast.parse(textwrap.dedent(source))
    return [
        entry
        for statement in tree.body
        if isinstance(statement, ast.Import | ast.ImportFrom)
        for entry in import_entries(statement)
    ]


class TestModuleName:
    """a file's dotted name under its source root."""

    def test_a_module_is_named_by_its_path(self, tmp_path: Path) -> None:
        """``pkg/events.py`` is ``pkg.events``, not a package."""
        assert module_name(tmp_path / "pkg" / "events.py", tmp_path) == ("pkg.events", False)

    def test_a_package_init_is_named_as_its_package(self, tmp_path: Path) -> None:
        """``pkg/__init__.py`` is ``pkg``, a package."""
        assert module_name(tmp_path / "pkg" / "__init__.py", tmp_path) == ("pkg", True)


class TestImportBindings:
    """each import binds a local name to an absolute module and member."""

    def test_absolute_imports_bind_modules_and_members(self) -> None:
        """``import a.b`` binds ``a``; ``as`` binds the full module; ``from`` binds a member."""
        entries = _entries(
            """
            import a.b
            import c.d as cd
            from e.f import g, h as hh
            """
        )
        assert import_bindings(entries, importer="pkg.mod", is_package=False) == {
            "a": ("a", None),
            "cd": ("c.d", None),
            "g": ("e.f", "g"),
            "hh": ("e.f", "h"),
        }

    @pytest.mark.parametrize(
        ("is_package", "expected"),
        [
            pytest.param(
                False, {"x": ("pkg.sub.sibling", "x"), "y": ("pkg.other", "y"), "z": ("pkg.sub", "z")}, id="module"
            ),
            pytest.param(
                True,
                {"x": ("pkg.sub.mod.sibling", "x"), "y": ("pkg.sub.other", "y"), "z": ("pkg.sub.mod", "z")},
                id="package",
            ),
        ],
    )
    def test_a_relative_import_is_made_absolute_against_the_importer(
        self, is_package: bool, expected: dict[str, tuple[str, str]]
    ) -> None:
        """one dot is the importer's package (the importer itself when it is a package ``__init__``)."""
        entries = _entries(
            """
            from .sibling import x
            from ..other import y
            from . import z
            """
        )
        assert import_bindings(entries, importer="pkg.sub.mod", is_package=is_package) == expected

    def test_a_relative_import_that_climbs_past_the_root_binds_nothing(self) -> None:
        """a relative import above the source root names no scanned module, so it binds no name."""
        entries = _entries(
            """
            from ...outside import gone
            from . import kept
            """
        )
        assert import_bindings(entries, importer="pkg.mod", is_package=False) == {"kept": ("pkg", "kept")}

    def test_a_later_binding_of_a_name_wins(self) -> None:
        """the entries are read in order, as the interpreter binds them."""
        entries = _entries(
            """
            from a import name
            from b import other as name
            """
        )
        assert import_bindings(entries, importer="pkg", is_package=False) == {"name": ("b", "other")}


class TestModuleStringConstants:
    """module-level string literals bound to a name."""

    _SOURCE = """
        TABLE = "audit_events"
        LABEL: str = "label"
        TWICE = "first"
        TWICE = "second"
        RETYPED = "text"
        RETYPED = 3
        if flag:
            BRANCHED = "a"
        GLOBALLED = "start"
        NUMBER = 4

        def rebind():
            global GLOBALLED
            GLOBALLED = "changed"
    """

    def test_by_default_only_a_singly_bound_name_is_kept(self) -> None:
        """a name bound twice, in a branch as well, or rebound by ``global`` has no one value."""
        tree = ast.parse(textwrap.dedent(self._SOURCE))
        assert module_string_constants(tree) == (("TABLE", "audit_events"), ("LABEL", "label"))

    def test_every_binding_keeps_each_literal_binding(self) -> None:
        """a gate that must see every spelling takes each literal a top-level assignment binds."""
        tree = ast.parse(textwrap.dedent(self._SOURCE))
        assert module_string_constants(tree, every_binding=True) == (
            ("TABLE", "audit_events"),
            ("LABEL", "label"),
            ("TWICE", "first"),
            ("TWICE", "second"),
            ("RETYPED", "text"),
            ("GLOBALLED", "start"),
        )
