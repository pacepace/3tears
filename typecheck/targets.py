"""What the typecheck suite checks: every workspace package's import roots and test files, and the evals example hosts.

The roots are read off each package's ``src/threetears/`` tree rather than listed, so a new package is
checked from its first commit with no entry to add: a directory holding an ``__init__.py`` is a root, and
one without (``threetears/agent/``) is a namespace that is descended into. CLAUDE.md, "Namespace
packages", is the rule that makes the walk sound.

Test files are checked too (Pace, 2026-11-12: sources and tests, every package): each package's ``tests/``
tree, and the repository's own ``tests/``, is one target. A test file's module name is its path from the
repository root (``packages.core.tests.unit.conftest``), the name pytest imports it by and the one tests
spell in their own imports, so no two packages' ``tests/unit/conftest.py`` clash. A tree whose path is no
valid module name (``packages/scheduled-jobs/tests``) is checked from its own ``tests/`` base, the one its
relative imports resolve from (put on ``MYPYPATH`` by the suite).

``tests/enforcement/test_typecheck_targets.py`` holds the root pyproject's ``[tool.mypy] files``, which a
bare ``mypy`` reads, to the same set of source trees.
"""

from __future__ import annotations

import re
from dataclasses import dataclass
from pathlib import Path

REPO_ROOT = Path(__file__).resolve().parents[1]

#: the scrape sidecar is its own deployable with its own venv (pyproject's ``addopts`` ignores it too)
_NOT_WORKSPACE = ("packages/scrape/sidecar",)


@dataclass(frozen=True)
class Package:
    """one workspace package and the import roots its ``src/threetears/`` tree holds.

    :param path: the package's directory relative to the repo root (``packages/agent/memory``)
    :ptype path: str
    :param roots: its import roots (``threetears.agent.memory``), sorted
    :ptype roots: tuple[str, ...]
    """

    path: str
    roots: tuple[str, ...]

    @property
    def name(self) -> str:
        """the name ``scripts/test.sh`` and ``scripts/typecheck.sh`` take: the path under ``packages/``.

        :return: ``core``, ``agent/memory``
        :rtype: str
        """
        return self.path.removeprefix("packages/")

    @property
    def test_id(self) -> str:
        """the package's parameter id in the typecheck suite: its name with dots for slashes.

        :return: ``core``, ``agent.memory``
        :rtype: str
        """
        return self.name.replace("/", ".")


def _roots(directory: Path, dotted: str) -> list[str]:
    """the import roots under one directory of a ``src/threetears`` tree.

    :param directory: a directory of the tree
    :ptype directory: Path
    :param dotted: its dotted module name
    :ptype dotted: str
    :return: every root at or under it
    :rtype: list[str]
    """
    found: list[str] = []
    for child in sorted(directory.iterdir()):
        if not child.is_dir() or child.name == "__pycache__":
            continue
        if (child / "__init__.py").is_file():
            found.append(f"{dotted}.{child.name}")
        else:
            found.extend(_roots(child, f"{dotted}.{child.name}"))
    return found


def packages(root: Path = REPO_ROOT) -> tuple[Package, ...]:
    """every workspace package with a ``src/threetears`` tree, by path.

    :param root: the repository root
    :ptype root: Path
    :return: the packages and their import roots
    :rtype: tuple[Package, ...]
    """
    found: list[Package] = []
    for src in sorted((root / "packages").glob("**/src/threetears")):
        package = src.parent.parent.relative_to(root).as_posix()
        if ".venv" in src.parts or package.startswith(_NOT_WORKSPACE):
            continue
        roots = tuple(sorted(_roots(src, "threetears")))
        if roots:
            found.append(Package(package, roots))
    return tuple(found)


#: a path that is a valid dotted module name once its slashes are dots; one that is not is checked from its own base
_MODULE_PATH = re.compile(r"^[A-Za-z_][A-Za-z0-9_/]*$")


@dataclass(frozen=True)
class TestTree:
    """one ``tests/`` tree the suite checks: a package's, or the repository's own.

    :param test_id: its parameter id in the typecheck suite: the package's ``test_id``, or ``repo``
    :ptype test_id: str
    :param directory: the tree relative to the repo root (``packages/core/tests``, ``tests``)
    :ptype directory: str
    :param files: every ``.py`` file in it, repo-relative, sorted
    :ptype files: tuple[str, ...]
    """

    __test__ = False  # not a pytest class, whatever its name

    test_id: str
    directory: str
    files: tuple[str, ...]

    @property
    def is_module_path(self) -> bool:
        """whether the tree's path from the repo root is a valid module name, so its files are named by it.

        :return: false for ``packages/scheduled-jobs/tests``
        :rtype: bool
        """
        return _MODULE_PATH.match(self.directory) is not None


def trees_of_tests(root: Path = REPO_ROOT) -> tuple[TestTree, ...]:
    """every ``tests/`` tree to check: each workspace package's, then the repository's own.

    :param root: the repository root
    :ptype root: Path
    :return: the trees that hold at least one ``.py`` file
    :rtype: tuple[TestTree, ...]
    """
    candidates = [(package.test_id, f"{package.path}/tests") for package in packages(root)]
    candidates.append(("repo", "tests"))
    found: list[TestTree] = []
    for test_id, directory in candidates:
        files = tuple(
            sorted(
                f.relative_to(root).as_posix() for f in (root / directory).rglob("*.py") if "__pycache__" not in f.parts
            )
        )
        if files:
            found.append(TestTree(test_id, directory, files))
    return tuple(found)


#: the evals example hosts: reference code an adopter copies, held to strict mypy against the engine's
#: public roots. They live under a ``tests/`` tree, which no package root covers, so they are named by
#: directory, with the repository root on the path because they import their fixture package by its
#: repository path.
EXAMPLE_HOSTS = (
    "packages/evals/tests/fixtures/toyhost",
    "packages/evals/tests/fixtures/courierhost",
)
