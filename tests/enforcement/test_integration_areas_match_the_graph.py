"""Enforcement: ``.testament.toml``'s integration areas are the package graph's, as ``scripts/integration_areas.py``
writes them.

The four integration suites run, on the per-merge gate, only the areas a change reaches (``scripts/test-integration.sh``
sends ``testament run --changed-since``). An area whose inputs miss a package its tests load would let a change to that
package skip them, with every gate green. So the areas are never hand-edited: the script writes them from each
``pyproject.toml``'s dependencies, the ``threetears.collections`` entry points and the integration tests' own imports,
and this test fails, naming the command, when the manifest's block and the graph disagree (a dependency added, a
package or an integration directory added or removed, an entry point registered).

    ./scripts/test.sh tests/enforcement/test_integration_areas_match_the_graph.py
"""

from __future__ import annotations

import importlib.util
import tomllib
from pathlib import Path
from types import ModuleType

_REPO_ROOT = Path(__file__).resolve().parents[2]


def _generator() -> ModuleType:
    """``scripts/integration_areas.py``, loaded from its file (``scripts/`` is no package).

    :return: the module
    :rtype: ModuleType
    """
    spec = importlib.util.spec_from_file_location("integration_areas", _REPO_ROOT / "scripts" / "integration_areas.py")
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


_GENERATOR = _generator()


def test_the_manifest_s_integration_areas_are_the_graph_s() -> None:
    """Flips when a pyproject's dependencies, an entry point, an integration test's imports or the integration suite's
    selection change and the block was not regenerated, or the block was edited by hand.

    :return: nothing
    :rtype: None
    """
    current, wanted = _GENERATOR.expected(_REPO_ROOT)
    assert current == wanted, (
        f".testament.toml's integration areas disagree with the package graph: run `{_GENERATOR.FIX}` and commit the "
        "result"
    )


def test_every_integration_suite_declares_them() -> None:
    """Flips if a suite the gate sends ``--changed-since`` to has no areas, which testament refuses (a suite without
    areas runs whole only when another suite in the run declares some), or keeps another map than the others.

    :return: nothing
    :rtype: None
    """
    suites = tomllib.loads((_REPO_ROOT / ".testament.toml").read_text(encoding="utf-8"))["suites"]
    maps = [(suites[name].get("areas"), suites[name].get("selection")) for name in _GENERATOR.SUITES]
    assert maps[0][0], "the integration suite declares no areas"
    assert all(found == maps[0] for found in maps), [
        name for name, found in zip(_GENERATOR.SUITES, maps) if found != maps[0]
    ]
