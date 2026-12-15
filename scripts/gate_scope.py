"""Whether this branch's changes reach the database, so the gate runs the integration suite on YugabyteDB too.

``scripts/test-integration.sh`` runs it (``python3 -I scripts/gate_scope.py``) before sending the YugabyteDB suites
(``[suites.integration_yugabyte]`` and its timing suite) to the pool. Those suites cost about three times the whole
unit suite a run, and a change that never reaches SQL, a migration or a database backend cannot behave differently on
YugabyteDB than on PostgreSQL, which the integration suite always runs. So the per-merge gate runs them only for a
change that touches a database path; the boundary (a pull request into develop or main, ``check-all.sh --boundary``)
and CI's nightly run take them whatever changed.

It prints two lines: ``yes`` or ``no``, then why. With ``--base`` it prints only the nearest long-lived branch (below),
which the gate hands ``testament run --changed-since`` so the integration suites run only the areas the same changes
reach (``scripts/integration_areas.py``). It answers ``yes`` whenever it cannot tell (no git, no long-lived
branch to compare against): running the suites costs time, and skipping them on a guess could let a YugabyteDB
regression through.

The branch's changes are what it holds past the NEAREST long-lived branch (``origin/develop``, ``origin/evals/main``,
``origin/main``: the one HEAD is fewest commits past), plus anything staged, unstaged or untracked. Nearest, not
develop: a branch cut from ``evals/main`` holds thousands of commits develop lacks, and every one of them would count.

A changed test file counts when it marks a test ``integration`` wherever it lives, read by
``scripts/integration_marks.py`` (the one reading of that mark the suite's own selection uses). What it cannot see: SQL
composed inside a package's collection or store modules outside the paths below. The boundary run catches those, and
CI's nightly over develop and evals/main once its workflow is on develop (docs/testing.md, "YugabyteDB at the boundary").

Standard library only, and no syntax newer than Python 3.11: the script runs whatever ``python3`` is on PATH.
"""

from __future__ import annotations

import importlib.util
import subprocess
import sys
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

#: single files that reach the database
_DATABASE_FILES = frozenset({".testament.toml", "tests/pg_template.py", "tests/require_services.py"})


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


def _integration_marks() -> ModuleType:
    """``scripts/integration_marks.py``, loaded from beside this file (``python3 -I`` puts no script directory on the
    import path).

    :return: the module
    :rtype: ModuleType
    :raises ImportError: the file is missing or cannot be loaded
    """
    spec = importlib.util.spec_from_file_location("integration_marks", Path(__file__).with_name("integration_marks.py"))
    if spec is None or spec.loader is None:
        raise ImportError("scripts/integration_marks.py cannot be loaded")
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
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


def changed_since(base: str) -> list[str]:
    """Every path this branch changed past ``base``: its commits, and what is staged, unstaged or untracked.

    :param base: a long-lived branch's ref
    :ptype base: str
    :return: the paths, each once, sorted; a rename counts both its paths
    :rtype: list[str]
    """
    fork = _git("merge-base", base, "HEAD").strip()
    tracked = _git("diff", "--name-only", "--no-renames", fork).splitlines()
    untracked = _git("ls-files", "--others", "--exclude-standard").splitlines()
    return sorted({path for path in [*tracked, *untracked] if path})


def decide() -> tuple[bool, str]:
    """Whether the YugabyteDB suites run, and why.

    :return: the answer and its reason, in words the gate prints
    :rtype: tuple[bool, str]
    """
    try:
        base = nearest_base()
        if base is None:
            return True, f"no long-lived branch ({', '.join(LONG_LIVED)}) to compare this branch against"
        paths = changed_since(base)
    except (subprocess.CalledProcessError, FileNotFoundError, ValueError) as error:
        return True, f"could not tell what this branch changed ({error})"
    touched = [path for path in paths if reaches_database(path)]
    if not touched:
        tests = [path for path in paths if PurePosixPath(path).name.startswith("test_") and path.endswith(".py")]
        try:
            touched = [str(found) for found in _integration_marks().integration_files(tests)]
        except ImportError as error:
            return True, f"could not read which changed tests are integration tests ({error})"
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
