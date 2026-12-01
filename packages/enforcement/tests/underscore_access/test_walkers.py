"""tests for the six underscore-access shape walkers."""

from __future__ import annotations

import ast
from typing import Any
import os
from pathlib import Path

import pytest

from threetears.enforcement.common import clear_parse_cache
from threetears.enforcement.underscore_access import walkers
from threetears.enforcement.underscore_access.walkers import (
    package_id,
    parse_ruff_slf001_output,
    same_package,
    shape_a_violations,
    shape_c_violations,
    shape_d_violations,
    shape_e_violations,
    shape_f_violations,
    shape_i_violations,
)


_DEFAULT_SHAPE_C_SKIP: frozenset[str] = frozenset(
    {
        "conftest.py",
        "__main__.py",
        "_version.py",
    }
)


def _write(path: Path, source: str) -> Path:
    path.parent.mkdir(parents=True, exist_ok=True)
    path.write_text(source)
    return path


# ------------------------------------------------------------------
# package-identity helpers
# ------------------------------------------------------------------


class TestPackageIdentity:
    def test_package_id_under_root(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        file = _write(src / "pkg" / "mod.py", "")
        ident = package_id(file, [src])
        assert ident == (str(src.resolve()), "pkg")

    def test_package_id_outside_root(self, tmp_path: Path) -> None:
        other = tmp_path / "other"
        file = _write(other / "x.py", "")
        ident = package_id(file, [tmp_path / "src"])
        assert ident == ()

    def test_same_package_true(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        a = _write(src / "pkg" / "a.py", "")
        b = _write(src / "pkg" / "sub" / "b.py", "")
        assert same_package(a, b, [src]) is True

    def test_same_package_false_different_top(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        a = _write(src / "alpha" / "a.py", "")
        b = _write(src / "beta" / "b.py", "")
        assert same_package(a, b, [src]) is False

    def test_same_package_false_outside_root(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        a = _write(src / "pkg" / "a.py", "")
        b = _write(tmp_path / "outer" / "b.py", "")
        assert same_package(a, b, [src]) is False


# ------------------------------------------------------------------
# shape A — cross-module private import
# ------------------------------------------------------------------


class TestShapeA:
    def test_cross_package_private_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(src / "pkg" / "__init__.py", "")
        _write(src / "pkg" / "_helper.py", "_name = 1\n")
        importer = _write(
            src / "consumer" / "__init__.py",
            '"""consumer."""\n\nfrom pkg._helper import _name\n',
        )
        violations = shape_a_violations((src,), tmp_path, (src,))
        assert [(v.category, v.file, v.line, v.symbol, v.reason) for v in violations] == [
            (
                "underscore_access.A",
                importer,
                3,
                "_name",
                "imports private name '_name' from 'pkg._helper' across package boundary",
            )
        ]

    def test_same_package_private_allowed(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(src / "pkg" / "__init__.py", "")
        _write(src / "pkg" / "_helper.py", "_name = 1\n")
        _write(
            src / "pkg" / "consumer.py",
            "from pkg._helper import _name\n",
        )
        violations = shape_a_violations((src,), tmp_path, (src,))
        assert violations == []

    def test_relative_import_allowed(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(src / "pkg" / "__init__.py", "")
        _write(src / "pkg" / "_helper.py", "_name = 1\n")
        _write(
            src / "pkg" / "consumer.py",
            "from ._helper import _name\n",
        )
        violations = shape_a_violations((src,), tmp_path, (src,))
        assert violations == []

    def test_unresolved_module_skipped(self, tmp_path: Path) -> None:
        # third-party module not in any src root must be skipped.
        src = tmp_path / "src"
        _write(
            src / "pkg" / "consumer.py",
            "from third_party import _name\n",
        )
        violations = shape_a_violations((src,), tmp_path, (src,))
        assert violations == []

    def test_public_import_not_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(src / "pkg" / "__init__.py", "")
        _write(src / "pkg" / "helper.py", "name = 1\n")
        _write(
            src / "consumer" / "__init__.py",
            "from pkg.helper import name\n",
        )
        violations = shape_a_violations((src,), tmp_path, (src,))
        assert violations == []

    def test_path_dep_walking_treated_as_same_package_under_combined_roots(
        self,
        tmp_path: Path,
    ) -> None:
        # option-B behaviour: when shape A receives the union of all
        # src roots from the runner, an importer in repo A and a
        # private module in path-dep package B that share a top-level
        # package name should still be flagged because they live under
        # different src roots. this asserts the (src_root, top_pkg)
        # identity rule.
        consumer_src = tmp_path / "consumer" / "src"
        lib_src = tmp_path / "lib" / "src"
        _write(lib_src / "lib" / "__init__.py", "")
        _write(lib_src / "lib" / "_internals.py", "_helper = 1\n")
        _write(
            consumer_src / "consumer_pkg" / "__init__.py",
            "from lib._internals import _helper\n",
        )
        # both src roots provided to the walker, mimicking
        # discover_src_roots's output for a repo with a path-dep.
        violations = shape_a_violations(
            (consumer_src, lib_src),
            tmp_path,
            (consumer_src, lib_src),
        )
        assert len(violations) == 1
        assert violations[0].symbol == "_helper"


# ------------------------------------------------------------------
# shape B — ruff SLF001 parsing
# ------------------------------------------------------------------


class TestShapeBParsing:
    def test_parses_ruff_concise_output(self, tmp_path: Path) -> None:
        stdout = (
            "src/pkg/file.py:42:5: SLF001 Private member accessed: `_internal`\n"
            "src/pkg/other.py:11:3: SLF001 Private member accessed: `_state`\n"
        )
        violations = parse_ruff_slf001_output(stdout, tmp_path)
        assert len(violations) == 2
        v1, v2 = violations
        assert v1.category == "underscore_access.B"
        assert v1.line == 42
        assert v1.symbol == "_internal"
        assert v1.file == (tmp_path / "src/pkg/file.py").resolve()
        assert v2.symbol == "_state"
        assert v2.line == 11

    def test_unrelated_lines_ignored(self, tmp_path: Path) -> None:
        stdout = (
            "noise\n"
            "src/pkg/file.py:1:1: F401 unused import\n"
            "src/pkg/file.py:42:5: SLF001 Private member accessed: `_x`\n"
        )
        violations = parse_ruff_slf001_output(stdout, tmp_path)
        assert len(violations) == 1
        assert violations[0].symbol == "_x"

    def test_message_without_backtick_falls_back(self, tmp_path: Path) -> None:
        stdout = "src/p.py:1:1: SLF001 some unusual message\n"
        violations = parse_ruff_slf001_output(stdout, tmp_path)
        assert len(violations) == 1
        assert violations[0].symbol == "_<unknown>"

    def test_absolute_path_preserved(self, tmp_path: Path) -> None:
        abs_file = tmp_path / "abs.py"
        stdout = f"{abs_file}:3:2: SLF001 Private member accessed: `_z`\n"
        violations = parse_ruff_slf001_output(stdout, tmp_path)
        assert violations[0].file == abs_file


# ------------------------------------------------------------------
# shape C — missing __all__
# ------------------------------------------------------------------


class TestShapeC:
    def test_missing_all_with_public_names_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            "def public_fn():\n    pass\n\nclass Foo:\n    pass\n",
        )
        violations = shape_c_violations((src,), tmp_path, _DEFAULT_SHAPE_C_SKIP)
        assert len(violations) == 1
        v = violations[0]
        assert v.category == "underscore_access.C"
        assert v.symbol == "__all__"
        assert "public_fn" in v.reason

    def test_with_all_not_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__ = ["public_fn"]\n\ndef public_fn():\n    pass\n',
        )
        violations = shape_c_violations((src,), tmp_path, _DEFAULT_SHAPE_C_SKIP)
        assert violations == []

    def test_skip_basename_not_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(src / "pkg" / "conftest.py", "def fixture():\n    pass\n")
        violations = shape_c_violations((src,), tmp_path, _DEFAULT_SHAPE_C_SKIP)
        assert violations == []

    def test_private_only_module_not_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "internal.py",
            "_private_var = 1\n\ndef _helper():\n    pass\n",
        )
        violations = shape_c_violations((src,), tmp_path, _DEFAULT_SHAPE_C_SKIP)
        assert violations == []

    def test_empty_init_not_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(src / "pkg" / "__init__.py", "")
        violations = shape_c_violations((src,), tmp_path, _DEFAULT_SHAPE_C_SKIP)
        assert violations == []

    def test_annotated_assignment_recognised(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            "VALUE: int = 1\n",
        )
        violations = shape_c_violations((src,), tmp_path, _DEFAULT_SHAPE_C_SKIP)
        assert len(violations) == 1
        assert "VALUE" in violations[0].reason

    def test_annotated_all_satisfies_check(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__: list[str] = ["public_fn"]\n\ndef public_fn():\n    pass\n',
        )
        violations = shape_c_violations((src,), tmp_path, _DEFAULT_SHAPE_C_SKIP)
        assert violations == []

    def test_custom_skip_basenames_honoured(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "weird.py",
            "def public_fn():\n    pass\n",
        )
        violations = shape_c_violations(
            (src,),
            tmp_path,
            frozenset({"weird.py"}),
        )
        assert violations == []


# ------------------------------------------------------------------
# shape D — subclass shadows base private
# ------------------------------------------------------------------


class TestShapeD:
    def test_subclass_shadows_base_method(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "base.py",
            "class Base:\n    def _internal(self):\n        return 1\n",
        )
        _write(
            src / "pkg" / "sub.py",
            "from pkg.base import Base\n\nclass Sub(Base):\n    def _internal(self):\n        return 2\n",
        )
        violations = shape_d_violations((src,), tmp_path, (src,))
        assert len(violations) == 1
        v = violations[0]
        assert v.category == "underscore_access.D"
        assert v.symbol == "_internal"
        assert "Sub" in v.reason
        assert "Base" in v.reason

    def test_subclass_shadows_base_attribute(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "base.py",
            "class Base:\n    _state = 0\n",
        )
        _write(
            src / "pkg" / "sub.py",
            "class Sub(Base):\n    _state = 1\n",
        )
        violations = shape_d_violations((src,), tmp_path, (src,))
        assert len(violations) == 1
        assert violations[0].symbol == "_state"

    def test_subclass_with_distinct_private_not_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "base.py",
            "class Base:\n    def _alpha(self):\n        return 1\n",
        )
        _write(
            src / "pkg" / "sub.py",
            "class Sub(Base):\n    def _beta(self):\n        return 2\n",
        )
        violations = shape_d_violations((src,), tmp_path, (src,))
        assert violations == []

    def test_class_without_base_not_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            "class Solo:\n    _x = 1\n",
        )
        violations = shape_d_violations((src,), tmp_path, (src,))
        assert violations == []

    def test_subclass_definition_does_not_flag_self(self, tmp_path: Path) -> None:
        # ensure a class doesn't flag itself when its own private attr
        # also lives in the class_privates map under its name.
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            "class Foo:\n    _x = 1\n",
        )
        violations = shape_d_violations((src,), tmp_path, (src,))
        assert violations == []

    def test_attribute_base_recognised(self, tmp_path: Path) -> None:
        # class Sub(pkg.Base): -- the attribute base resolves textually
        # to "Base" via the last-segment rule.
        src = tmp_path / "src"
        _write(
            src / "pkg" / "base.py",
            "class Base:\n    def _hidden(self):\n        return 1\n",
        )
        _write(
            src / "pkg" / "sub.py",
            "import pkg\n\nclass Sub(pkg.Base):\n    def _hidden(self):\n        return 2\n",
        )
        violations = shape_d_violations((src,), tmp_path, (src,))
        assert len(violations) == 1
        assert violations[0].symbol == "_hidden"


# ------------------------------------------------------------------
# shape E — __all__ lists private names
# ------------------------------------------------------------------


class TestShapeE:
    def test_private_name_in_all_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__ = ["_x"]\n\n_x = 1\n',
        )
        violations = shape_e_violations((src,), tmp_path)
        assert len(violations) == 1
        v = violations[0]
        assert v.category == "underscore_access.E"
        assert v.symbol == "_x"

    def test_public_name_in_all_not_flagged(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__ = ["x"]\n\nx = 1\n',
        )
        violations = shape_e_violations((src,), tmp_path)
        assert violations == []

    def test_dunder_not_flagged(self, tmp_path: Path) -> None:
        # ``__name__`` -ish entries: starts and ends with underscore;
        # is_private_name excludes them.
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__ = ["__init__"]\n',
        )
        violations = shape_e_violations((src,), tmp_path)
        assert violations == []

    def test_tuple_form_recognised(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__ = ("_x",)\n',
        )
        violations = shape_e_violations((src,), tmp_path)
        assert len(violations) == 1
        assert violations[0].symbol == "_x"

    def test_set_form_recognised(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__ = {"_x"}\n',
        )
        violations = shape_e_violations((src,), tmp_path)
        assert len(violations) == 1

    def test_computed_form_skipped(self, tmp_path: Path) -> None:
        # computed/non-literal forms can't be statically analysed.
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            "__all__ = list(['_x'])\n",
        )
        violations = shape_e_violations((src,), tmp_path)
        assert violations == []

    def test_annotated_assignment_form(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__: list[str] = ["_x"]\n',
        )
        violations = shape_e_violations((src,), tmp_path)
        assert len(violations) == 1
        assert violations[0].symbol == "_x"

    def test_multiple_private_entries(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            '__all__ = [\n    "_a",\n    "public",\n    "_b",\n]\n',
        )
        violations = shape_e_violations((src,), tmp_path)
        assert {v.symbol for v in violations} == {"_a", "_b"}


# ------------------------------------------------------------------
# shape F — a private name reached through setattr / getattr / delattr / hasattr
# ------------------------------------------------------------------


class TestShapeF:
    """the private access an attribute-node check cannot see: the name travels as data."""

    def test_it_reports_the_violating_snippet_it_exists_for(self, tmp_path: Path) -> None:
        """the fallibility test: the exact fixture shape that surfaced the gap is reported."""
        tests = tmp_path / "tests"
        path = _write(
            tests / "test_server.py",
            "def test_x(server, rec):\n    setattr(server, '_nc', rec)\n",
        )

        violations = shape_f_violations((tests,), tmp_path)

        assert [(v.category, v.file, v.line, v.symbol) for v in violations] == [("underscore_access.F", path, 2, "_nc")]

    def test_a_private_read_out_of_a_namespace_is_reported(self, tmp_path: Path) -> None:
        tests = tmp_path / "tests"
        _write(
            tests / "test_x.py",
            "from pkg import mod\n\ndef test_x():\n    assert vars(mod)['_SQL']\n    assert mod.__dict__['_OTHER']\n"
            "    assert vars(mod)['PUBLIC']\n",
        )

        assert [v.symbol for v in shape_f_violations((tests,), tmp_path)] == ["_SQL", "_OTHER"]

    def test_a_private_name_fed_to_getattr_from_literals_is_reported(self, tmp_path: Path) -> None:
        tests = tmp_path / "tests"
        _write(
            tests / "test_x.py",
            "import pytest\nfrom pkg import mod\n\n"
            "@pytest.mark.parametrize('statement', ['_A_SQL', '_B_SQL'])\n"
            "def test_p(statement):\n    getattr(mod, statement)\n\n"
            "def test_loop():\n    for name in ('_C', 'D'):\n        getattr(mod, name)\n\n"
            "@pytest.mark.parametrize('read', ['list_tables', 'table_hashes'])\n"
            "def test_public(read, driver):\n    getattr(driver, read)\n",
        )

        assert [v.symbol for v in shape_f_violations((tests,), tmp_path)] == ["_A_SQL", "_C"]

    def test_every_reflective_builtin_is_covered(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            "def f(obj, v):\n"
            "    setattr(obj, '_a', v)\n"
            "    getattr(obj, '_b')\n"
            "    getattr(obj, '_c', None)\n"
            "    delattr(obj, '_d')\n"
            "    hasattr(obj, '_e')\n",
        )

        violations = shape_f_violations((src,), tmp_path)

        assert [v.symbol for v in violations] == ["_a", "_b", "_c", "_d", "_e"]

    def test_self_and_cls_are_the_owner_and_are_allowed(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            "class C:\n"
            "    def m(self):\n"
            "        return getattr(self, '_x', None)\n"
            "    @classmethod\n"
            "    def k(cls):\n"
            "        return hasattr(cls, '_y')\n",
        )

        assert shape_f_violations((src,), tmp_path) == []

    def test_public_names_dunders_and_computed_names_are_not_its_business(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(
            src / "pkg" / "mod.py",
            "def f(obj, name):\n"
            "    getattr(obj, 'public')\n"
            "    getattr(obj, '__dict__')\n"
            "    getattr(obj, name)\n"
            "    getattr(obj, '_')\n",
        )

        assert shape_f_violations((src,), tmp_path) == []

    def test_a_module_may_stamp_and_read_a_marker_on_an_object_it_defines(self, tmp_path: Path) -> None:
        """the decorator-marker shape: the module that writes the name onto its own function owns it.

        a function defined by ``def`` in this module is this module's object, so stamping a private
        marker on it is internal; reading that same marker back anywhere in the module -- off any
        function handed in -- is reading the module's own protocol.
        """
        src = tmp_path / "src"
        _write(
            src / "pkg" / "deco.py",
            "def mark(target):\n"
            "    def wrapper(*a):\n"
            "        return target(*a)\n"
            "    setattr(wrapper, '_marked', True)\n"
            "    return wrapper\n"
            "\n"
            "def is_marked(method):\n"
            "    return getattr(method, '_marked', False) is True\n",
        )

        assert shape_f_violations((src,), tmp_path) == []

    def test_another_module_reading_that_marker_is_still_a_violation(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        _write(src / "pkg" / "deco.py", "def mark(t):\n    def w():\n        pass\n    setattr(w, '_marked', True)\n")
        reader = _write(src / "pkg" / "reader.py", "def check(fn):\n    return getattr(fn, '_marked', False)\n")

        violations = shape_f_violations((src,), tmp_path)

        assert [(v.file, v.symbol) for v in violations] == [(reader, "_marked")]

    def test_an_instance_of_another_modules_class_is_not_the_modules_own_object(self, tmp_path: Path) -> None:
        """constructing an object does not make its private slots yours: only a def or class does."""
        tests = tmp_path / "tests"
        _write(
            tests / "test_x.py",
            "from pkg import Server\n\ndef test_x(rec):\n    server = Server()\n    setattr(server, '_nc', rec)\n",
        )

        assert [v.symbol for v in shape_f_violations((tests,), tmp_path)] == ["_nc"]

    def test_a_name_rebound_by_assignment_is_not_treated_as_the_def_it_shadows(self, tmp_path: Path) -> None:
        tests = tmp_path / "tests"
        _write(
            tests / "test_x.py",
            "def helper():\n    pass\n\ndef test_x(make):\n    helper = make()\n    setattr(helper, '_slot', 1)\n",
        )

        assert [v.symbol for v in shape_f_violations((tests,), tmp_path)] == ["_slot"]


class TestShapeI:
    """a test subclass reaching its production base's private state through ``self``."""

    _BASE = (
        "class Backend:\n"
        "    _LIMIT = 3\n"
        "    def __init__(self):\n"
        "        self._lock = object()\n"
        "    def _hook(self):\n"
        "        return 1\n"
    )

    def test_it_reports_the_snippet_it_exists_for(self, tmp_path: Path) -> None:
        """the fallibility test: a test subclass holding its base's private lock is reported."""
        src, tests = tmp_path / "src", tmp_path / "tests"
        _write(src / "pkg" / "backend.py", self._BASE)
        path = _write(
            tests / "test_x.py",
            "from pkg.backend import Backend\n\nclass Held(Backend):\n    def write(self):\n"
            "        with self._lock:\n            pass\n",
        )

        violations = shape_i_violations((tests,), tmp_path, (src,))

        assert [(v.category, v.file, v.line, v.symbol, v.reason) for v in violations] == [
            (
                "underscore_access.I",
                path,
                5,
                "_lock",
                "class 'Held' reaches '_lock', private state of its base 'Backend' (src/pkg/backend.py:4); "
                "reach the base through its public surface, or a protected method it offers subclasses",
            )
        ]

    def test_class_state_and_a_write_of_it_are_reported_too(self, tmp_path: Path) -> None:
        src, tests = tmp_path / "src", tmp_path / "tests"
        _write(src / "pkg" / "backend.py", self._BASE)
        _write(
            tests / "test_x.py",
            "from pkg.backend import Backend\n\nclass Held(Backend):\n    def go(self):\n"
            "        self._LIMIT\n        self._lock = None\n",
        )

        assert sorted(v.symbol for v in shape_i_violations((tests,), tmp_path, (src,))) == ["_LIMIT", "_lock"]

    def test_a_protected_method_and_the_subclass_s_own_state_are_not_reported(self, tmp_path: Path) -> None:
        src, tests = tmp_path / "src", tmp_path / "tests"
        _write(src / "pkg" / "backend.py", self._BASE)
        _write(
            tests / "test_x.py",
            "from pkg.backend import Backend\n\nclass Held(Backend):\n    def __init__(self):\n"
            "        super().__init__()\n        self._mine = 1\n    def go(self):\n"
            "        return self._hook() + self._mine\n",
        )

        assert shape_i_violations((tests,), tmp_path, (src,)) == []

    def test_state_an_ancestor_two_levels_up_keeps_is_reported(self, tmp_path: Path) -> None:
        """the live case: a test subclass of a collection writing what the collection's base sets."""
        src, tests = tmp_path / "src", tmp_path / "tests"
        _write(src / "pkg" / "base.py", "class BaseCollection:\n    def __init__(self):\n        self._l1 = None\n")
        _write(
            src / "pkg" / "collection.py",
            "from pkg.base import BaseCollection\n\nclass Conversations(BaseCollection[int]):\n    def find(self):\n"
            "        return 1\n",
        )
        _write(
            tests / "test_x.py",
            "from pkg.collection import Conversations\n\nclass Harness(Conversations):\n    def __init__(self):\n"
            "        self._l1 = None\n",
        )

        assert [v.symbol for v in shape_i_violations((tests,), tmp_path, (src,))] == ["_l1"]

    def test_state_reached_through_a_test_defined_middle_class_is_reported(self, tmp_path: Path) -> None:
        src, tests = tmp_path / "src", tmp_path / "tests"
        _write(src / "pkg" / "backend.py", self._BASE)
        _write(
            tests / "test_x.py",
            "from pkg.backend import Backend\n\nclass Middle(Backend):\n    def own(self):\n        return 1\n\n"
            "class Leaf(Middle):\n    def go(self):\n        return self._lock\n",
        )

        assert [v.symbol for v in shape_i_violations((tests,), tmp_path, (src,))] == ["_lock"]

    def test_a_test_base_is_the_one_its_own_file_defines(self, tmp_path: Path) -> None:
        """two test files each define a helper of one name: the subclass's base is its own file's, not the other's.

        the live case: acl's ``_CountingStore`` (a plain fake declaring ``_count``) and evals'
        ``_CountingStore`` (over the in-memory store, whose state ``_count`` is) once merged by name.
        """
        src, tests = tmp_path / "src", tmp_path / "tests"
        _write(src / "pkg" / "backend.py", "class Backend:\n    def __init__(self):\n        self._count = 0\n")
        _write(tests / "test_z.py", "from pkg.backend import Backend\n\nclass Counting(Backend):\n    pass\n")
        _write(
            tests / "test_a.py",
            "class Counting:\n    def _count(self):\n        return 1\n\n"
            "class Leaf(Counting):\n    def go(self):\n        return self._count()\n",
        )

        assert shape_i_violations((tests,), tmp_path, (src,)) == []

    def test_a_base_defined_in_the_tests_is_the_tests_own(self, tmp_path: Path) -> None:
        tests = tmp_path / "tests"
        _write(
            tests / "test_x.py",
            "class Base:\n    def __init__(self):\n        self._x = 1\n\nclass Sub(Base):\n"
            "    def go(self):\n        return self._x\n",
        )

        assert shape_i_violations((tests,), tmp_path, (tmp_path / "src",)) == []


# ------------------------------------------------------------------
# one parse per module, shared by every shape
# ------------------------------------------------------------------


class TestEveryShapeReadsOneParse:
    """the shapes read each module's facts from one parse, and never a stale one."""

    def test_a_rewrite_that_keeps_size_mtime_and_inode_is_still_seen(self, tmp_path: Path) -> None:
        # the facts are current against the module's bytes, so a rewrite no stamp can tell apart is seen
        src = tmp_path / "src"
        path = _write(src / "pkg" / "mod.py", '__all__ = ["_x"]\n')
        assert [v.symbol for v in shape_e_violations((src,), tmp_path)] == ["_x"]
        stat = path.stat()
        path.write_text('__all__ = ["xy"]\n')
        os.utime(path, ns=(stat.st_atime_ns, stat.st_mtime_ns))
        assert (path.stat().st_size, path.stat().st_ino) == (stat.st_size, stat.st_ino)

        assert shape_e_violations((src,), tmp_path) == []

    def test_a_module_that_does_not_parse_is_reported_by_every_shape_that_skips_it(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        notes: list[str] = []
        monkeypatch.setattr(walkers, "note_unscanned", lambda target, reason: notes.append(reason))
        src = tmp_path / "src"
        _write(src / "pkg" / "bad.py", "def f(:\n")
        roots = (src,)

        assert shape_a_violations(roots, tmp_path, roots) == []
        assert shape_c_violations(roots, tmp_path, _DEFAULT_SHAPE_C_SKIP) == []
        assert shape_e_violations(roots, tmp_path) == []
        assert shape_f_violations(roots, tmp_path) == []
        assert len(notes) == 4
        # D and I each read the module twice: once for the inheritance roots' map, once to scan
        assert shape_d_violations(roots, tmp_path, roots) == []
        assert shape_i_violations(roots, tmp_path, roots) == []

        assert len(notes) == 4 + 2 + 3
        assert len(set(notes)) == 1
        assert notes[0] == "syntax error at line 1"

    def test_every_shape_reads_one_parse_and_a_later_walk_parses_only_what_changed(
        self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """one parse serves every shape; a later walk, even in a process holding nothing (the parse cache cleared),
        takes the module's facts from the scan cache by its bytes, and an edit is parsed again."""
        parses: list[str] = []
        real_parse = ast.parse

        def counting(source: str | bytes, filename: str = "<unknown>", *args: object, **kwargs: object) -> ast.AST:
            if str(filename).startswith(str(tmp_path)):  # the planted module, not the code key's own reads
                parses.append(str(filename))
            return real_parse(source, filename, *args, **kwargs)  # type: ignore[call-overload]

        monkeypatch.setattr(ast, "parse", counting)
        src = tmp_path / "src"
        module = _write(src / "pkg" / "mod.py", '__all__ = ["_x"]\n\nclass A:\n    _y = 1\n')
        roots = (src,)

        shape_a_violations(roots, tmp_path, roots)
        shape_c_violations(roots, tmp_path, _DEFAULT_SHAPE_C_SKIP)
        shape_d_violations(roots, tmp_path, roots)
        shape_e_violations(roots, tmp_path)
        shape_f_violations(roots, tmp_path)
        shape_i_violations(roots, tmp_path, roots)
        assert len(parses) == 1

        clear_parse_cache()
        assert [v.symbol for v in shape_e_violations(roots, tmp_path)] == ["_x"]
        assert len(parses) == 1, "a walk over bytes already seen parsed them again"

        module.write_text('__all__ = ["_z"]\n\nclass A:\n    _y = 1\n')
        assert [v.symbol for v in shape_e_violations(roots, tmp_path)] == ["_z"]
        assert len(parses) == 2

    def test_a_module_that_is_not_utf8_is_reported(self, tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
        notes: list[str] = []
        monkeypatch.setattr(walkers, "note_unscanned", lambda target, reason: notes.append(reason))
        src = tmp_path / "src"
        bad = src / "pkg" / "latin.py"
        bad.parent.mkdir(parents=True)
        bad.write_bytes(b'name = "caf\xe9"\n')

        assert shape_e_violations((src,), tmp_path) == []
        assert notes == ["not valid utf-8"]

    def test_crlf_source_reports_the_lines_a_text_read_gives(self, tmp_path: Path) -> None:
        src = tmp_path / "src"
        path = src / "pkg" / "mod.py"
        path.parent.mkdir(parents=True)
        path.write_bytes(b'"""doc."""\r\n\r\n__all__ = [\r\n    "a",\r\n    "_b",\r\n]\r\n')

        assert [(v.symbol, v.line) for v in shape_e_violations((src,), tmp_path)] == [("_b", 5)]
