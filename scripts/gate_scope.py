"""Whether this branch's changes reach the database, so the gate runs the integration suite on YugabyteDB too.

``scripts/test-integration.sh`` runs it (``python3 -I scripts/gate_scope.py``) before sending the YugabyteDB suites
(``[suites.integration_yugabyte]`` and its timing suite) to the pool. Those suites cost about three times the whole
unit suite a run, and a change that never reaches SQL, a migration or a database backend cannot behave differently on
YugabyteDB than on PostgreSQL, which the integration suite always runs. So the per-merge gate runs them only for a
change that touches a database path; the boundary (``check-all.sh --boundary``, before a pull request into develop or
main) and CI's runs on a merge into either and nightly take them whatever changed.

It prints two lines: ``yes`` or ``no``, then why. With ``--base`` it prints only the nearest long-lived branch (below),
which the gate hands ``testament run --changed-since`` so the integration suites run only the areas the same changes
reach (``scripts/integration_areas.py``). It answers ``yes`` whenever it cannot tell (no git, no long-lived
branch to compare against): running the suites costs time, and skipping them on a guess could let a YugabyteDB
regression through.

The branch's changes are what it holds past the NEAREST long-lived branch (``origin/develop``, ``origin/evals/main``,
``origin/main``: the one HEAD is fewest commits past), plus anything staged, unstaged or untracked. Nearest, not
develop: a branch cut from ``evals/main`` holds thousands of commits develop lacks, and every one of them would count.

What reaches the database:

- a path :func:`reaches_database` names: a backend, the DDL, the testing harness, any ``*.sql``, a migration under a
  package's ``src/``, an integration test directory, ``tests/pg_template.py``, ``tests/require_services.py``,
  ``.testament.toml``;
- a changed test file marking a test ``integration`` wherever it lives, read by ``scripts/integration_marks.py`` (the
  one reading of that mark the suite's own selection uses);
- a changed module under a ``tests/`` directory that an integration test or its conftest imports, directly or through
  other test-side modules (:func:`helpers_integration_tests_load`, through ``scripts/integration_areas.py``'s import
  reading, the one its areas use);
- ``uv.lock`` moving a database package's locked version (:data:`DATABASE_DISTRIBUTIONS`, compared against the merge
  base's lock): commits touch the lock dozens of times a month, so its change alone is not enough.

What it cannot see: SQL composed inside a package's collection or store modules outside those paths. The boundary run
catches those, as do CI's run on a merge into develop or main and its nightly over develop and evals/main once that
workflow is on develop (docs/testing.md, "YugabyteDB at the boundary").

Standard library only, and no syntax newer than Python 3.11: the script runs whatever ``python3`` is on PATH.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
import tomllib
from pathlib import Path, PurePosixPath
from types import ModuleType

#: the long-lived branches a feature branch is cut from, as this clone names them
LONG_LIVED = ("origin/develop", "origin/evals/main", "origin/main")

#: path prefixes whose files reach the database: the backends and DDL that speak to it, and the harness that starts it
#: (an integration test directory anywhere is matched by reaches_database's last rule)
_DATABASE_PREFIXES = (
    "packages/core/src/threetears/core/backends/",
    "packages/core/src/threetears/core/ddl/",
    "packages/core/src/threetears/core/testing/",
)

#: single files that reach the database: the harness, and what the pool's image holds (its YugabyteDB) and is checked by
_DATABASE_FILES = frozenset(
    {
        ".testament.toml",
        "docker/testament.Dockerfile",
        "scripts/check-test-services.sh",
        "tests/pg_template.py",
        "tests/require_services.py",
    }
)

#: the distributions whose locked version moving reaches the database, by the name ``uv.lock`` gives them: the driver
#: the backends speak to it through (``asyncpg``), the SQL layer the collections compile their DDL and statements with
#: for the PostgreSQL dialect (``sqlalchemy``), the vector column type and codec (``pgvector``), and the containers the
#: harness starts it in (``testcontainers``). Grown when a backend imports another.
DATABASE_DISTRIBUTIONS = frozenset({"asyncpg", "pgvector", "sqlalchemy", "testcontainers"})


def reaches_database(path: str) -> bool:
    """Whether a changed path can change what the integration suite does on a database.

    :param path: a path relative to the repository root, with forward slashes
    :ptype path: str
    :return: True for SQL, a migration, a backend, an integration test or the harness that starts the database
    :rtype: bool
    """
    if path in _DATABASE_FILES or path.startswith(_DATABASE_PREFIXES):
        return True
    parts = PurePosixPath(path).parts
    if PurePosixPath(path).suffix == ".sql":
        return True
    # a package's migrations live under its src/ (packages/agent/memory/src/threetears/agent/memory/migrations/...)
    if "src" in parts and "migrations" in parts[parts.index("src") :]:
        return True
    # a package's integration tests (packages/core/tests/integration/...)
    return "tests" in parts and "integration" in parts[parts.index("tests") :]


def _beside(name: str) -> ModuleType:
    """``scripts/<name>.py``, loaded from beside this file (``python3 -I`` puts no script directory on the import path).

    :param name: the script's module name (``integration_marks``)
    :ptype name: str
    :return: the module
    :rtype: ModuleType
    :raises ImportError: the file is missing or cannot be loaded
    """
    spec = importlib.util.spec_from_file_location(name, Path(__file__).with_name(f"{name}.py"))
    if spec is None or spec.loader is None:
        raise ImportError(f"scripts/{name}.py cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    try:
        spec.loader.exec_module(module)
    except FileNotFoundError as error:
        raise ImportError(f"scripts/{name}.py cannot be loaded ({error})") from error
    return module


def _git(*args: str) -> str:
    """Run git in the current directory and return its stdout.

    :param args: git's arguments
    :ptype args: str
    :return: what git printed
    :rtype: str
    :raises subprocess.CalledProcessError: git exited non-zero
    :raises FileNotFoundError: no git on PATH
    """
    return subprocess.run(["git", *args], capture_output=True, text=True, check=True).stdout


def nearest_base() -> str | None:
    """The long-lived branch HEAD is fewest commits past, or None when this clone has none of them.

    :return: the branch's ref, the first listed in :data:`LONG_LIVED` on a tie
    :rtype: str | None
    """
    ahead: list[tuple[int, int, str]] = []
    for order, ref in enumerate(LONG_LIVED):
        try:
            _git("rev-parse", "--verify", "--quiet", f"{ref}^{{commit}}")
            count = int(_git("rev-list", "--count", f"{ref}..HEAD").strip())
        except subprocess.CalledProcessError:
            continue
        ahead.append((count, order, ref))
    return min(ahead)[2] if ahead else None


def changed_since(fork: str) -> list[str]:
    """Every path this branch changed past ``fork``: its commits, and what is staged, unstaged or untracked.

    :param fork: the commit the branch left its long-lived branch at (their merge base)
    :ptype fork: str
    :return: the paths, each once, sorted; a rename counts both its paths
    :rtype: list[str]
    """
    tracked = _git("diff", "--name-only", "--no-renames", fork).splitlines()
    untracked = _git("ls-files", "--others", "--exclude-standard").splitlines()
    return sorted({path for path in [*tracked, *untracked] if path})


def _locked_versions(lock: str) -> dict[str, list[str]]:
    """The versions a ``uv.lock`` locks each of :data:`DATABASE_DISTRIBUTIONS` at (more than one when markers split it).

    :param lock: the lock's text
    :ptype lock: str
    :return: each locked database distribution's versions, sorted
    :rtype: dict[str, list[str]]
    :raises ValueError: the text is no TOML
    :raises KeyError: an entry names no distribution
    """
    versions: dict[str, list[str]] = {}
    for entry in tomllib.loads(lock).get("package", []):
        if entry["name"] in DATABASE_DISTRIBUTIONS:
            versions.setdefault(entry["name"], []).append(str(entry.get("version", "")))
    return {name: sorted(found) for name, found in versions.items()}


def moved_database_packages(root: Path, fork: str) -> list[str]:
    """The database distributions whose locked version differs between ``fork``'s ``uv.lock`` and the worktree's.

    Only these: commits touch the lock dozens of times a month, and a bump elsewhere cannot make the database behave
    differently. A ``pyproject.toml`` change moves what runs only through the lock, so the lock is what is read.

    :param root: the repository root
    :ptype root: Path
    :param fork: the commit the branch left its long-lived branch at
    :ptype fork: str
    :return: each moved one as ``name before -> after`` (``absent`` for none), sorted by name
    :rtype: list[str]
    :raises subprocess.CalledProcessError: the fork holds no ``uv.lock``
    :raises OSError: the worktree's ``uv.lock`` cannot be read
    :raises ValueError: either lock is no TOML
    :raises KeyError: an entry names no distribution
    """
    before = _locked_versions(_git("show", f"{fork}:uv.lock"))
    after = _locked_versions((root / "uv.lock").read_text(encoding="utf-8"))
    return [
        f"{name} {', '.join(before.get(name, [])) or 'absent'} -> {', '.join(after.get(name, [])) or 'absent'}"
        for name in sorted(DATABASE_DISTRIBUTIONS)
        if before.get(name) != after.get(name)
    ]


def helpers_integration_tests_load(root: Path, paths: list[str]) -> list[str]:
    """The changed test-side modules among ``paths`` an integration test loads, directly or through other test-side
    modules: the integration suite's files (its ``default_selection`` in ``.testament.toml``, and the ``conftest.py``
    files above them), followed through their imports by ``scripts/integration_areas.py``, the reading its areas use.

    :param root: the repository root
    :ptype root: Path
    :param paths: the changed paths, relative to the root
    :ptype paths: list[str]
    :return: those an integration test loads, in the order given
    :rtype: list[str]
    :raises ImportError: ``scripts/integration_areas.py`` cannot be loaded
    :raises OSError: ``.testament.toml`` or a test file cannot be read
    :raises ValueError: ``.testament.toml`` is no TOML, or a test file is not UTF-8
    :raises KeyError: ``.testament.toml`` declares no integration suite selection
    :raises SyntaxError: a test file this interpreter cannot parse
    """
    candidates = [path for path in paths if path.endswith(".py") and "tests" in PurePosixPath(path).parts]
    if not candidates:
        return []
    areas = _beside("integration_areas")
    manifest = tomllib.loads((root / ".testament.toml").read_text(encoding="utf-8"))
    selection = manifest["suites"]["integration"]["default_selection"]
    loaded = set(areas.test_side_closure(root, areas.suite_files(root, selection)))
    return [path for path in candidates if root / path in loaded]


def decide() -> tuple[bool, str]:
    """Whether the YugabyteDB suites run, and why.

    :return: the answer and its reason, in words the gate prints
    :rtype: tuple[bool, str]
    """
    try:
        base = nearest_base()
        if base is None:
            return True, f"no long-lived branch ({', '.join(LONG_LIVED)}) to compare this branch against"
        root = Path(_git("rev-parse", "--show-toplevel").strip())
        fork = _git("merge-base", base, "HEAD").strip()
        paths = changed_since(fork)
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError) as error:
        return True, f"could not tell what this branch changed ({error})"
    touched = [path for path in paths if reaches_database(path)]
    if not touched:
        tests = [path for path in paths if PurePosixPath(path).name.startswith("test_") and path.endswith(".py")]
        try:
            touched = [str(found) for found in _beside("integration_marks").integration_files(tests)]
        except ImportError as error:
            return True, f"could not read which changed tests are integration tests ({error})"
    if not touched:
        try:
            touched = helpers_integration_tests_load(root, paths)
        except (ImportError, OSError, ValueError, KeyError, SyntaxError) as error:
            return True, f"could not read which test helpers the integration tests load ({error!r})"
    if not touched and "uv.lock" in paths:
        try:
            moved = moved_database_packages(root, fork)
        except (subprocess.CalledProcessError, OSError, ValueError, KeyError, TypeError) as error:
            return True, f"could not read the database packages' locked versions ({error!r})"
        touched = [f"uv.lock moves {'; '.join(moved)}"] if moved else []
    if touched:
        more = f" and {len(touched) - 1} more" if len(touched) > 1 else ""
        return True, f"this branch's changes since {base} reach the database ({touched[0]}{more})"
    return False, f"nothing this branch changed since {base} reaches the database"


def main(argv: list[str]) -> int:
    """Print ``yes`` or ``no``, then why; with ``--base``, the nearest long-lived branch alone.

    ``--base`` is the base ``scripts/test-integration.sh`` hands ``testament run --changed-since``, so the integration
    areas a change reaches are read against the same branch as this script's own answer. It prints the ref and exits
    0, or prints why there is none to stderr and exits 1.

    :param argv: the arguments after the script's name
    :ptype argv: list[str]
    :return: the exit status
    :rtype: int
    """
    if argv == ["--base"]:
        try:
            base = nearest_base()
        except FileNotFoundError as error:
            print(f"could not run git ({error})", file=sys.stderr)
            return 1
        if base is None:
            print(f"no long-lived branch ({', '.join(LONG_LIVED)}) to compare this branch against", file=sys.stderr)
            return 1
        print(base)
        return 0
    if argv:
        print("usage: python3 scripts/gate_scope.py [--base]", file=sys.stderr)
        return 2
    run, why = decide()
    print("yes" if run else "no")
    print(why)
    return 0


if __name__ == "__main__":
    sys.exit(main(sys.argv[1:]))
