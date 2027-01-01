"""behavioural tests for the scripts whose tests are a pool suite of their own: the two dependency floors, the sidecar.

``scripts/test-mcp-floor.sh``, ``test-otel-floor.sh`` and ``test-sidecar.sh`` run tests the workspace's locked
environment cannot: each has dependency versions of its own. Each sends its suite to the testament pool by the function
``test.sh`` routes by (``send_suite``, ``scripts/_route.sh``), and runs the same tests here off the pool route, never as
a fallback of a run the pool gave no verdict on. The manifest's command for a floor is the script's own ``pytest`` form.

Self-contained: the scripts are staged in a miniature repo under ``tmp_path`` with ``testament`` and ``uv`` stand-ins on
PATH that record their argv, so nothing here runs a test or reaches the pool.

    ./scripts/test.sh tests/test_own_version_suites_script.py
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]

#: each script and the manifest's suite it sends
_SUITES = {"test-mcp-floor.sh": "mcp_floor", "test-otel-floor.sh": "otel_floor", "test-sidecar.sh": "sidecar"}

#: a stand-in executable: records its name and arguments on one line, answers the floors a script asks Python for, and
#: exits ``code``. ``uv run ... python -`` is the scripts' only read of what a call prints.
_STAND_IN = """#!/bin/sh
echo "$(basename "$0") $*" >> "{calls}"
case "$*" in
    *"packages/observe/pyproject.toml") echo "opentelemetry-api==1.40"; exit {reader} ;;
    "run --no-project"*" python -") echo "2.0 4.0 4.0" ;;
esac
exit {code}
"""

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="the scripts are bash; none on this host")


@dataclass(frozen=True)
class _Run:
    """what one invocation of a staged script did.

    :param returncode: its exit status
    :ptype returncode: int
    :param stderr: what it printed to stderr
    :ptype stderr: str
    :param pool: each ``testament`` call's arguments
    :ptype pool: list[str]
    :param pytest: each ``uv`` call that runs pytest, its arguments
    :ptype pytest: list[str]
    """

    returncode: int
    stderr: str
    pool: list[str]
    pytest: list[str]


def _run(
    tmp_path: Path,
    script: str,
    args: tuple[str, ...] = (),
    *,
    testament: bool = True,
    testament_exit: int = 0,
    reader_exit: int = 0,
    env: dict[str, str] | None = None,
) -> _Run:
    """Run one of the scripts, staged, with recording stand-ins for ``uv`` and, optionally, ``testament``.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param script: the script's name
    :ptype script: str
    :param args: its arguments
    :ptype args: tuple[str, ...]
    :param testament: whether a ``testament`` is on PATH
    :ptype testament: bool
    :param testament_exit: the exit status the ``testament`` stand-in returns
    :ptype testament_exit: int
    :param reader_exit: the exit status of the read of observe's OpenTelemetry floors, after it printed one
    :ptype reader_exit: int
    :param env: extra environment for the run
    :ptype env: dict[str, str] | None
    :return: what the run did
    :rtype: _Run
    """
    root, bin_dir, calls = tmp_path / "repo", tmp_path / "bin", tmp_path / "calls.txt"
    for directory in (root / "scripts", root / "packages/observe", root / "packages/scrape/sidecar", bin_dir):
        directory.mkdir(parents=True)
    for name in (*_SUITES, "test.sh", "_route.sh"):
        shutil.copy(_REPO_ROOT / "scripts" / name, root / "scripts" / name)
        (root / "scripts" / name).chmod(0o755)
    evals = root / "packages/evals/tests"
    evals.mkdir(parents=True)
    (evals / "test_face.py").write_text("import fastmcp\n")
    (evals / "test_other.py").write_text("import json\n")
    for name, code in (("uv", 0), *((("testament", testament_exit),) if testament else ())):
        (bin_dir / name).write_text(_STAND_IN.format(calls=calls, code=code, reader=reader_exit))
        (bin_dir / name).chmod(0o755)
    result = subprocess.run(
        ["bash", str(root / "scripts" / script), *args],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", **(env or {})},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    lines = calls.read_text().splitlines() if calls.exists() else []
    return _Run(
        result.returncode,
        result.stderr,
        [line.removeprefix("testament ") for line in lines if line.startswith("testament ")],
        [line.removeprefix("uv ") for line in lines if line.startswith("uv ") and " pytest " in line],
    )


@pytest.mark.parametrize(("script", "suite"), _SUITES.items())
def test_the_script_sends_its_suite_to_the_pool_and_runs_nothing_here(tmp_path: Path, script: str, suite: str) -> None:
    """the pool route: the manifest's suite, with the options given, and no pytest on this machine."""
    run = _run(tmp_path, script, ("-q", "-k", "span"))
    assert run.returncode == 0, run.stderr
    assert run.pool == [f"run --suite {suite} -- -q -k span"]
    assert run.pytest == []


@pytest.mark.parametrize(("script", "suite"), _SUITES.items())
def test_no_verdict_from_the_pool_is_exit_2_and_no_local_run(tmp_path: Path, script: str, suite: str) -> None:
    """a pool that can't serve the run (testament's 75) fails it; running it here is then a person's choice."""
    run = _run(tmp_path, script, testament_exit=75)
    assert run.returncode == 2
    assert len(run.pool) == 1 and run.pytest == []
    assert "An agent stops here and tells the person" in run.stderr


@pytest.mark.parametrize(
    ("env", "testament"),
    [
        pytest.param({}, False, id="no-testament"),
        pytest.param({"CI": "true"}, True, id="ci"),
        pytest.param({"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "the pool is down"}, True, id="testament-off"),
        pytest.param({"THREETEARS_LIVE_CLAUDE_CLI": "1"}, True, id="environment-gate"),
        # the gate would keep the run here anyway, so TESTAMENT=off beside it owes no reason, as in test.sh
        pytest.param({"TESTAMENT": "off", "THREETEARS_LIVE_CLAUDE_CLI": "1"}, True, id="gate-and-off-without-a-reason"),
    ],
)
@pytest.mark.parametrize("script", _SUITES)
def test_off_the_pool_route_the_script_runs_its_tests_here(
    tmp_path: Path, script: str, env: dict[str, str], testament: bool
) -> None:
    """the routes that keep test.sh's run here keep this one here too, in one local pytest."""
    run = _run(tmp_path, script, ("-q",), env=env, testament=testament)
    assert run.returncode == 0, run.stderr
    assert run.pool == []
    assert len(run.pytest) == 1 and run.pytest[0].endswith(" -q"), run.pytest


@pytest.mark.parametrize("script", _SUITES)
def test_testament_off_needs_a_reason(tmp_path: Path, script: str) -> None:
    """as in test.sh: an unexplained local run is refused, and nothing runs."""
    run = _run(tmp_path, script, env={"TESTAMENT": "off"})
    assert run.returncode == 2
    assert run.pool == [] and run.pytest == []
    assert f"{script}: TESTAMENT=off needs a reason" in run.stderr


@pytest.mark.parametrize("script", ["test-mcp-floor.sh", "test-otel-floor.sh"])
def test_the_pytest_form_runs_pytest_at_the_floors_with_only_the_arguments_given(tmp_path: Path, script: str) -> None:
    """what a runner starts: it never sends the suite on again, and adds no path or option of the local run's."""
    run = _run(tmp_path, script, ("pytest", "-m", "a_mark", "some/test_x.py"))
    assert run.returncode == 0, run.stderr
    assert run.pool == []
    [command] = run.pytest
    assert "==" in command, "the floors are not pinned"
    assert command.endswith("-m a_mark some/test_x.py")
    assert "packages/mcp" not in command and "test_otel_internals.py" not in command


@pytest.mark.parametrize("args", [pytest.param((), id="local"), pytest.param(("pytest", "-q"), id="pytest-form")])
def test_the_otel_floor_tests_this_checkouts_observe_not_a_built_one(tmp_path: Path, args: tuple[str, ...]) -> None:
    """observe is installed editable. uv keeps a directory's built wheel until its pyproject.toml's timestamp or its src
    directory's own entry changes, and a pool runner moves one workspace from commit to commit over one uv cache: with
    ``--with`` a commit that edits only observe's source was tested on the build of the commit before it."""
    run = _run(tmp_path, "test-otel-floor.sh", args, testament=False)
    assert run.returncode == 0, run.stderr
    [command] = run.pytest
    observe = tmp_path / "repo" / "packages" / "observe"
    assert f"--with-editable {observe} " in command
    assert f"--with {observe}" not in command


def test_an_opentelemetry_requirement_with_no_readable_floor_stops_the_run(tmp_path: Path) -> None:
    """the read of the floors refuses one it cannot pin, after printing those before it: nothing runs on the rest."""
    run = _run(tmp_path, "test-otel-floor.sh", testament=False, reader_exit=1)
    assert run.returncode == 1
    assert run.pytest == []


def _manifest_suites() -> dict[str, dict[str, Any]]:
    """the manifest's suites, by name."""
    suites: dict[str, dict[str, Any]] = tomllib.loads((_REPO_ROOT / ".testament.toml").read_text())["suites"]
    return suites


def test_the_suites_leave_out_what_the_unit_suite_leaves_out() -> None:
    """the same marker expression: a test of another suite, or one reading a credential, is never collected to skip."""
    suites = _manifest_suites()
    unit = suites["default"]["command"]
    for name in _SUITES.values():
        command = suites[name]["command"]
        assert command[command.index("-m") + 1] == unit[unit.index("-m") + 1], name


def test_a_floor_suites_command_is_its_script() -> None:
    """the manifest names the script's ``pytest`` form, so the floors are pinned in one place."""
    suites = _manifest_suites()
    for script, name in _SUITES.items():
        if name == "sidecar":
            continue
        command, cwd = suites[name]["command"], suites[name].get("cwd", ".")
        assert (_REPO_ROOT / cwd / command[0]).resolve() == _REPO_ROOT / "scripts" / script
        assert command[1] == "pytest"


def test_the_sidecar_suite_runs_the_sidecar_s_python_one_batch_a_runner() -> None:
    """uv may fetch the Python the sidecar pins (the image forbids it to), and no two batches share its fixed port."""
    suite = _manifest_suites()["sidecar"]
    assert suite["cwd"] == "packages/scrape/sidecar" and suite["command"][:4] == ["uv", "run", "--frozen", "pytest"]
    assert suite["env"]["UV_PYTHON_DOWNLOADS"] == "automatic"
    assert suite["max_batches_per_runner"] == 1
