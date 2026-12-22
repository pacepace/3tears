"""behavioural tests for ``scripts/integration_areas.py``: the integration suites' areas, read from the package graph.

Over a miniature workspace under ``tmp_path`` (a root ``pyproject.toml`` listing its members, each package's own, a
manifest whose integration suite selects some of them), so a test names the edge it holds rather than the repo's
graph of the day: a dependency two hops away, a package loaded only through a ``threetears.collections`` entry point,
an import a test makes past its package's declared dependencies, and a package no area can load, which the suites
ignore. The repo's own block is held to its graph by ``tests/enforcement/test_integration_areas_match_the_graph.py``.

    ./scripts/test.sh tests/test_integration_areas_script.py
"""

from __future__ import annotations

import ast
import fnmatch
import importlib.util
import tomllib
from pathlib import Path
from types import ModuleType
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "integration_areas.py"


def _load() -> ModuleType:
    """``scripts/integration_areas.py``, loaded from its file (``scripts/`` is no package).

    :return: the module
    :rtype: ModuleType
    """
    spec = importlib.util.spec_from_file_location("integration_areas", _SCRIPT)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_AREAS = _load()

#: the miniature workspace: each package's directory, distribution name, dependencies, import root, and whether it
#: registers a ``threetears.collections`` entry point
_PACKAGES: dict[str, dict[str, Any]] = {
    "packages/observe": {"name": "3tears-observe", "deps": [], "module": "observe", "collections": False},
    "packages/core": {"name": "3tears", "deps": ["3tears-observe>=1.0"], "module": "core", "collections": True},
    "packages/agent/skills": {
        "name": "3tears-agent-skills",
        "deps": ["3tears>=1.0", "3tears-scheduler>=1.0"],
        "module": "agent/skills",
        "collections": False,
    },
    # nothing loads it at runtime: only what depends on skills reaches it
    "packages/scheduler": {"name": "3tears-scheduler", "deps": [], "module": "scheduler", "collections": False},
    # two hops to scheduler, through skills
    "packages/agent/wake": {
        "name": "3tears-agent-wake",
        "deps": ["3tears-agent-skills[extra]>=1.0,<2.0"],
        "module": "agent/wake",
        "collections": False,
    },
    "packages/agent/memory": {
        "name": "3tears-agent-memory",
        "deps": [],
        "module": "agent/memory",
        "collections": False,
    },
    # registers collections, so every area loads it, and what it depends on (search)
    "packages/scrape": {"name": "3tears-scrape", "deps": ["3tears-search"], "module": "scrape", "collections": True},
    "packages/search": {"name": "3tears-search", "deps": [], "module": "search", "collections": False},
    # named only in an extra
    "packages/geo": {"name": "3tears-geo", "deps": [], "module": "geo", "collections": False},
    "packages/maps": {
        "name": "3tears-maps",
        "deps": [],
        "extras": {"tiles": ["3tears-geo"]},
        "module": "maps",
        "collections": False,
    },
    # imported by memory's integration test, never declared
    "packages/lonely": {"name": "3tears-lonely", "deps": [], "module": "lonely", "collections": False},
    # imported by memory's unit test only, which the integration suites never run
    "packages/unitonly": {"name": "3tears-unitonly", "deps": [], "module": "unitonly", "collections": False},
    # imported by maps' integration tests through a ``from`` import naming the package as an alias
    "packages/aliased": {"name": "3tears-aliased", "deps": [], "module": "aliased", "collections": False},
    "packages/agent/nested": {
        "name": "3tears-agent-nested",
        "deps": [],
        "module": "agent/nested",
        "collections": False,
    },
    "packages/agent/renamed": {
        "name": "3tears-agent-renamed",
        "deps": [],
        "module": "agent/renamed",
        "collections": False,
    },
    # imported only by test-side helpers maps' integration tests load: its own, another package's, the repo's
    "packages/viahelper": {"name": "3tears-viahelper", "deps": [], "module": "viahelper", "collections": False},
    "packages/deep": {"name": "3tears-deep", "deps": [], "module": "deep", "collections": False},
    "packages/fromroot": {"name": "3tears-fromroot", "deps": [], "module": "fromroot", "collections": False},
    # holds a test helper maps' integration tests load; nothing loads its own code
    "packages/shapes": {"name": "3tears-shapes", "deps": [], "module": "shapes", "collections": False},
    # nothing loads it
    "packages/evals": {"name": "3tears-evals", "deps": ["3tears-observe"], "module": "evals", "collections": False},
}

#: the integration suite's selection in the miniature workspace
_SELECTION = [
    "packages/agent/wake/tests/integration",
    "packages/agent/memory/tests/integration/test_reads_live.py",
    "packages/maps/tests/integration",
    "tests/integration",
]

_MANIFEST = f"""manifest_version = 3
name = "fixture"

[suites.integration]
adapter = "pytest"
command = ["uv", "run", "pytest", "-m", "integration"]
default_selection = {_SELECTION!r}
""".replace("'", '"')


def _toml_strings(values: list[str]) -> str:
    """A TOML array of strings.

    :param values: the strings
    :ptype values: list[str]
    :return: the array
    :rtype: str
    """
    return "[" + ", ".join(f'"{value}"' for value in values) + "]"


@pytest.fixture
def workspace(tmp_path: Path) -> Path:
    """The miniature workspace: packages, their tests, the repo's own ``tests/integration``, and a manifest.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: the repo root
    :rtype: Path
    """
    root = tmp_path / "repo"
    root.mkdir()
    (root / "pyproject.toml").write_text(
        '[tool.uv.workspace]\nmembers = ["packages/*", "packages/agent/*"]\nexclude = ["packages/agent"]\n'
    )
    for path, spec in _PACKAGES.items():
        package = root / path
        (package / "src" / "threetears" / spec["module"]).mkdir(parents=True)
        (package / "src" / "threetears" / spec["module"] / "__init__.py").write_text("")
        lines = ["[project]", f'name = "{spec["name"]}"', f"dependencies = {_toml_strings(spec['deps'])}"]
        if spec.get("extras"):
            lines.append("[project.optional-dependencies]")
            lines += [f"{extra} = {_toml_strings(deps)}" for extra, deps in spec["extras"].items()]
        if spec["collections"]:
            lines += ['[project.entry-points."threetears.collections"]', 'tables = "threetears.x.collections"']
        (package / "pyproject.toml").write_text("\n".join(lines) + "\n")
    # a sub-package of a leaf is no import root of its own
    (root / "packages/core/src/threetears/core/collections").mkdir()
    (root / "packages/core/src/threetears/core/collections/__init__.py").write_text("")
    memory_tests = root / "packages/agent/memory/tests"
    (memory_tests / "integration").mkdir(parents=True)
    (memory_tests / "integration/test_reads_live.py").write_text("from threetears.lonely import thing\n")
    # beside the selected file, never selected: what it imports is no input
    (memory_tests / "integration/test_not_selected.py").write_text("import threetears.unitonly\n")
    (memory_tests / "conftest.py").write_text("from threetears.agent.skills import fixture\n")
    (memory_tests / "test_unit.py").write_text("import threetears.unitonly.helpers\n")
    (root / "packages/agent/wake/tests/integration").mkdir(parents=True)
    (root / "packages/agent/wake/tests/integration/test_wakes.py").write_text("from . import helpers\n")
    (root / "packages/maps/tests/integration").mkdir(parents=True)
    (root / "packages/maps/tests/integration/test_tiles.py").write_text("")
    (root / "packages/maps/tests/integration/test_aliases.py").write_text(
        "from threetears import aliased\nfrom threetears.agent import nested\nimport threetears.agent.renamed as r\n"
    )
    # a helper beside the test, which loads another package's test helper, which loads a package
    (root / "packages/maps/tests/integration/test_helped.py").write_text("from .tile_support import grid\n")
    (root / "packages/maps/tests/integration/tile_support.py").write_text(
        "import threetears.viahelper\nfrom packages.shapes.tests.support import shape\n"
    )
    (root / "packages/shapes/tests").mkdir(parents=True)
    (root / "packages/shapes/tests/support.py").write_text("from threetears.deep import thing\n")
    # a conftest loading a repo-root test helper
    (root / "packages/maps/tests/conftest.py").write_text("from tests.root_support import thing\n")
    (root / "tests/integration").mkdir(parents=True)
    (root / "tests/root_support.py").write_text("import threetears.fromroot\n")
    (root / "tests/integration/test_same_results.py").write_text(
        "import threetears.agent.memory.collections as memory\nfrom threetears.observe import log\n"
    )
    (root / ".testament.toml").write_text(_MANIFEST)
    return root


def _made(root: Path) -> tuple[dict[str, Any], list[str]]:
    """The areas the script makes for the miniature workspace, by name, and its ignore list.

    :param root: the miniature workspace
    :ptype root: Path
    :return: each area by name, and the ignore globs
    :rtype: tuple[dict[str, Any], list[str]]
    """
    made, ignore = _AREAS.areas(root, _SELECTION)
    return {area.name: area for area in made}, ignore


#: what every area loads: the packages registering collections, and what those depend on
_LOADED_AT_RUNTIME = {"packages/core/**", "packages/observe/**", "packages/scrape/**", "packages/search/**"}


class TestTheAreas:
    """one area per selected package and one for tests/integration; each one's inputs are what its code can load."""

    def test_one_area_per_selected_package_named_by_its_tree(self, workspace: Path) -> None:
        """Flips if an area is missing, made for a package the suite does not select, or named otherwise.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        assert list(made) == ["agent.memory", "agent.wake", "maps", "tests.integration"]
        assert made["agent.wake"].tests == "packages/agent/wake/**"
        assert made["tests.integration"].tests == "tests/integration/**"

    def test_a_dependency_two_hops_away_is_an_input(self, workspace: Path) -> None:
        """Flips if dependencies are read one level deep: wake needs skills, which needs scheduler.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        assert (
            set(made["agent.wake"].inputs) == {"packages/agent/skills/**", "packages/scheduler/**"} | _LOADED_AT_RUNTIME
        )

    def test_a_package_named_only_in_an_extra_is_an_input(self, workspace: Path) -> None:
        """Flips if ``optional-dependencies`` are left out: maps' ``tiles`` extra loads geo.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        assert "packages/geo/**" in made["maps"].inputs

    def test_a_package_registering_collections_is_every_area_s_input_with_its_dependencies(
        self, workspace: Path
    ) -> None:
        """Flips if the entry-point packages, loaded at runtime with no import edge, are left out of an area that never
        depends on them, or their own dependencies are (scrape's search).

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        for area in made.values():
            assert set(area.inputs) >= _LOADED_AT_RUNTIME, area.name

    def test_what_a_selected_integration_test_imports_is_an_input(self, workspace: Path) -> None:
        """Flips if an import past the package's declared dependencies is missed, in a selected test (lonely) or a
        conftest above it (skills), or if a file the suite never runs adds one (unitonly).

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        inputs = set(made["agent.memory"].inputs)
        assert {"packages/lonely/**", "packages/agent/skills/**"} <= inputs
        assert "packages/unitonly/**" not in inputs

    @pytest.mark.parametrize(
        "package",
        [
            pytest.param("packages/aliased/**", id="from-threetears-import-a-package"),
            pytest.param("packages/agent/nested/**", id="from-a-namespace-import-a-package"),
            pytest.param("packages/agent/renamed/**", id="import-a-package-as-a-name"),
        ],
    )
    def test_a_package_imported_by_an_alias_form_is_an_input(self, workspace: Path, package: str) -> None:
        """Flips if a ``from`` import whose module is a namespace (``threetears``, ``threetears.agent``) is read by its
        module alone, which no package owns, so the package it names is left out.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :param package: the package the import names
        :ptype package: str
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        assert package in made["maps"].inputs

    @pytest.mark.parametrize(
        "package",
        [
            pytest.param("packages/viahelper/**", id="a-helper-beside-the-test"),
            pytest.param("packages/deep/**", id="another-package-s-helper-through-it"),
            pytest.param("packages/fromroot/**", id="a-repo-root-helper-a-conftest-loads"),
        ],
    )
    def test_what_a_test_side_helper_imports_is_an_input(self, workspace: Path, package: str) -> None:
        """Flips if the test-side modules an integration test or its conftest loads (relatively, or by an absolute name
        rooted at the repo) are not followed, transitively, so a package only they import is left out.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :param package: the package a helper imports
        :ptype package: str
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        assert package in made["maps"].inputs

    def test_a_helper_in_another_package_s_tree_is_an_input_and_a_repo_root_one_stays_unclaimed(
        self, workspace: Path
    ) -> None:
        """Flips if a helper in another package's tests (claimed by that package's area alone) does not select the area
        that loads it, or a repo-root helper is claimed, which would stop its change running every area.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        assert "packages/shapes/tests/support.py" in made["maps"].inputs
        assert "packages/shapes/**" not in made["maps"].inputs
        assert not [path for area in made.values() for path in area.inputs if path.startswith("tests/")]

    def test_the_repo_s_own_tests_take_what_they_import_and_its_dependencies(self, workspace: Path) -> None:
        """Flips if tests/integration, which has no pyproject of its own, gets no inputs past the runtime-loaded set.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        assert set(made["tests.integration"].inputs) == {"packages/agent/memory/**"} | _LOADED_AT_RUNTIME

    def test_an_area_s_own_tree_is_its_tests_not_an_input(self, workspace: Path) -> None:
        """Flips if an area lists itself as an input.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, _ = _made(workspace)
        assert "packages/agent/wake/**" not in made["agent.wake"].inputs

    def test_a_selected_path_in_no_package_is_refused(self, workspace: Path) -> None:
        """Flips if a path the generator cannot place is dropped, so its tests would run in no area.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        with pytest.raises(ValueError, match="lies in no workspace package"):
            _AREAS.areas(workspace, [*_SELECTION, "elsewhere/tests"])


class TestTheIgnoreList:
    """what no area's code can load selects nothing; the harness is never ignored."""

    def test_a_package_no_area_loads_is_ignored_and_one_any_area_loads_is_not(self, workspace: Path) -> None:
        """Flips if evals (nothing loads it) runs every area, or a package some area loads is ignored.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        _, ignore = _made(workspace)
        assert ignore == ["packages/evals/**", "packages/shapes/**", "packages/unitonly/**", *_AREAS.FIXED_IGNORE]

    @pytest.mark.parametrize(
        "path", ["conftest.py", "tests/pg_template.py", "tests/require_services.py", "uv.lock", ".testament.toml"]
    )
    def test_the_shared_harness_is_never_ignored(self, workspace: Path, path: str) -> None:
        """Flips if an ignore glob would match a harness path, which must stay unclaimed so its change runs every area.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :param path: a harness path
        :ptype path: str
        :return: nothing
        :rtype: None
        """
        _, ignore = _made(workspace)
        assert not [glob for glob in ignore if fnmatch.fnmatchcase(path, glob)]


class TestTheBlock:
    """the block parses as the four suites' areas and selection, and replaces only what lies between its markers."""

    def test_it_declares_the_same_table_form_areas_and_ignore_in_every_suite(self, workspace: Path) -> None:
        """Flips if a suite is left out, or its areas differ from another's.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        made, ignore = _AREAS.areas(workspace, _SELECTION)
        suites = tomllib.loads(_AREAS.block(made, ignore))["suites"]
        assert list(suites) == list(_AREAS.SUITES)
        for declared in suites.values():
            assert declared["selection"] == {"ignore": ignore}
            assert declared["areas"] == {
                area.name: {"tests": [area.tests], "inputs": list(area.inputs)} for area in made
            }

    def test_the_manifest_gains_the_block_once_and_keeps_the_rest(self, workspace: Path) -> None:
        """Flips if a rewrite drops hand-written lines around the block, or a second run changes anything.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        current, wanted = _AREAS.expected(workspace)
        assert current == _MANIFEST
        assert wanted.startswith(_MANIFEST.rstrip("\n"))
        (workspace / ".testament.toml").write_text(wanted + "\n# after the block\n")
        again_current, again = _AREAS.expected(workspace)
        assert again == again_current
        assert tomllib.loads(again)["suites"]["integration"]["default_selection"] == _SELECTION

    def test_a_stale_block_is_rewritten_whole(self, workspace: Path) -> None:
        """Flips if a block from an older graph survives a rewrite.

        :param workspace: the miniature workspace
        :ptype workspace: Path
        :return: nothing
        :rtype: None
        """
        _, wanted = _AREAS.expected(workspace)
        (workspace / ".testament.toml").write_text(wanted.replace("packages/lonely/**", "packages/gone/**"))
        current, rewritten = _AREAS.expected(workspace)
        assert current != rewritten == wanted

    @pytest.mark.parametrize(
        "markers",
        [pytest.param("begin", id="begin-alone"), pytest.param("end-first", id="end-before-begin")],
    )
    def test_a_broken_block_is_refused(self, markers: str) -> None:
        """Flips if a manifest with a lone or misordered marker is rewritten, which could drop the lines between.

        :param markers: which damage
        :ptype markers: str
        :return: nothing
        :rtype: None
        """
        text = f"{_AREAS.BEGIN}\n" if markers == "begin" else f"{_AREAS.END}\n{_AREAS.BEGIN}\n"
        with pytest.raises(ValueError, match="generated block is broken"):
            _AREAS.with_block("name = 'x'\n" + text, "new\n")


def test_it_parses_as_python_3_11() -> None:
    """``python3 scripts/integration_areas.py`` runs under whatever python3 is on PATH, as old as 3.11.

    :return: nothing
    :rtype: None
    """
    ast.parse(_SCRIPT.read_text(encoding="utf-8"), feature_version=(3, 11))
    ast.parse((_REPO_ROOT / "scripts" / "gate_scope.py").read_text(encoding="utf-8"), feature_version=(3, 11))
