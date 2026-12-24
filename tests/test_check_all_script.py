"""behavioural tests for ``scripts/check-all.sh``: its steps at once, a red ending it, a suite given no verdict.

The suites run on the testament pool (unit, integration, the MCP SDK floors, the OpenTelemetry floor, the sidecar), so
check-all sends them first and runs lint and typecheck while they run. Off the pool route
``test.sh`` runs the unit suite on this machine, so check-all runs it first and alone, before any local step. A red anywhere ends
the gate at once with its status and stops the pool runs still going. The manifest is ``fallback = "pool-only"``, so
when the pool can't take the unit suite ``test.sh`` exits 2 instead of running it here, and the integration suite
(``test-integration.sh``, also on the pool) does the same, as do the floors and the sidecar: check-all then runs
everything else and fails at the end, saying which suite did not run.

Self-contained: check-all is staged in a miniature repo under ``tmp_path`` beside stand-in scripts
that record that they ran and exit as told, so nothing here runs a test or reaches the pool.

    ./scripts/test.sh tests/test_check_all_script.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

_SCRIPT = Path(__file__).resolve().parents[1] / "scripts" / "check-all.sh"

#: the scripts check-all runs: the pool suites run alongside the rest, so in no fixed order among them
_STEPS = (
    "lint.sh",
    "typecheck.sh",
    "test.sh",
    "test-integration.sh",
    "test-mcp-floor.sh",
    "test-otel-floor.sh",
    "test-sidecar.sh",
)

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="check-all.sh is bash; none on this host")


@dataclass(frozen=True)
class _Run:
    """what one invocation of the staged check-all did.

    :param returncode: its exit status
    :ptype returncode: int
    :param output: its stdout and stderr together
    :ptype output: str
    :param ran: the stand-in scripts that ran, in the order they started
    :ptype ran: list[str]
    :param seconds: how long the run took
    :ptype seconds: float
    """

    returncode: int
    output: str
    ran: list[str]
    seconds: float = 0.0


def _check_all(
    tmp_path: Path,
    *,
    test_sh_exit: int,
    integration_exit: int = 0,
    testament: bool = True,
    env: dict[str, str] | None = None,
    bodies: dict[str, str] | None = None,
    args: tuple[str, ...] = (),
    real_test_sh: bool = False,
) -> _Run:
    """Run a staged check-all whose ``test.sh`` exits ``test_sh_exit``, its integration step ``integration_exit``,
    and every other step 0.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param test_sh_exit: the unit step's exit status
    :ptype test_sh_exit: int
    :param integration_exit: the integration step's exit status
    :ptype integration_exit: int
    :param testament: whether a ``testament`` is on PATH (the pool route)
    :ptype testament: bool
    :param env: extra environment for the run
    :ptype env: dict[str, str] | None
    :param bodies: shell lines a step runs after recording that it ran, in place of exiting its status
    :ptype bodies: dict[str, str] | None
    :param args: check-all's arguments
    :ptype args: tuple[str, ...]
    :param real_test_sh: stage the real ``test.sh`` in place of its stand-in, with ``testament`` and ``uv`` stand-ins
        that append their name to ``calls.txt`` beside the repo and exit 0
    :ptype real_test_sh: bool
    :return: what the run did
    :rtype: _Run
    """
    scripts = tmp_path / "repo" / "scripts"
    scripts.mkdir(parents=True)
    shutil.copy(_SCRIPT, scripts / "check-all.sh")
    # the route check-all reads where test.sh and test-integration.sh will run, from the file they route by
    shutil.copy(_SCRIPT.parent / "_route.sh", scripts / "_route.sh")
    log = tmp_path / "ran.txt"
    for step in _STEPS:
        if real_test_sh and step == "test.sh":
            shutil.copy(_SCRIPT.parent / step, scripts / step)
            continue
        code = {"test.sh": test_sh_exit, "test-integration.sh": integration_exit}.get(step, 0)
        body = (bodies or {}).get(step, f"exit {code}")
        (scripts / step).write_text(f'#!/bin/sh\necho "{step}" >> "{log}"\n{body}\n')
        (scripts / step).chmod(0o755)
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    recorded = f'echo "$(basename "$0")" >> "{tmp_path / "calls.txt"}"\n' if real_test_sh else ""
    for name in (*(("testament",) if testament else ()), *(("uv",) if real_test_sh else ())):
        (bin_dir / name).write_text(f"#!/bin/sh\n{recorded}exit 0\n")
        (bin_dir / name).chmod(0o755)
    started = time.monotonic()
    result = subprocess.run(
        ["bash", str(scripts / "check-all.sh"), *args],
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", **(env or {})},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    ran = log.read_text().splitlines() if log.exists() else []
    return _Run(result.returncode, result.stdout + result.stderr, ran, time.monotonic() - started)


def test_a_unit_suite_the_pool_gave_no_verdict_on_fails_the_gate_at_the_end(tmp_path: Path) -> None:
    """exit 2 from test.sh: every other suite still runs, and the gate fails naming the unit suite.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=2)
    assert run.returncode == 2
    assert sorted(run.ran) == sorted(_STEPS)
    assert "Unit suite NOT run" in run.output
    assert "When the pool is down" in run.output
    assert "All checks passed" not in run.output


#: a step that takes far longer than any test here waits
_SLOW = "sleep 60"


def test_a_failing_test_stops_the_gate_at_once(tmp_path: Path) -> None:
    """a failure is the code's: check-all ends with the unit suite's status, without waiting for the slow
    integration suite still running.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=1, bodies={"test-integration.sh": _SLOW})
    assert run.returncode == 1
    assert "unit suite failed (exit 1)" in run.output
    assert run.seconds < 30
    assert "All checks passed" not in run.output


def test_all_green_passes(tmp_path: Path) -> None:
    """every step passing ends in the usual line.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=0)
    assert run.returncode == 0
    assert sorted(run.ran) == sorted(_STEPS)
    assert "All checks passed" in run.output


def test_an_integration_suite_the_pool_gave_no_verdict_on_fails_the_gate_at_the_end(tmp_path: Path) -> None:
    """exit 2 from the integration step: every other suite still runs, and the gate fails naming it.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=0, integration_exit=2)
    assert run.returncode == 2
    assert sorted(run.ran) == sorted(_STEPS)
    assert "Integration suite NOT run" in run.output
    assert "Unit suite NOT run" not in run.output
    assert "When the pool is down" in run.output


def test_both_suites_without_a_verdict_are_both_named(tmp_path: Path) -> None:
    """the pool down for both: both named, the rest still run.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=2, integration_exit=2)
    assert run.returncode == 2
    assert sorted(run.ran) == sorted(_STEPS)
    assert "Unit suite NOT run" in run.output and "Integration suite NOT run" in run.output


def test_a_failing_integration_test_stops_the_gate_at_once(tmp_path: Path) -> None:
    """a failure is the code's: check-all ends with the integration suite's status, without waiting for the slow
    unit suite still running.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=0, integration_exit=1, bodies={"test.sh": _SLOW})
    assert run.returncode == 1
    assert "integration suite failed (exit 1)" in run.output
    assert run.seconds < 30


def test_a_pool_run_whose_shell_dies_without_a_status_is_a_red_not_a_hang(tmp_path: Path) -> None:
    """a pool run killed outright (SIGKILL, the OOM killer) writes no status file; the gate reads it as red and ends,
    rather than polling for a file that will never come.

    The unit step kills the shell check-all backgrounded it in, its parent, before that shell can write the status.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=0, bodies={"test.sh": 'kill -KILL "$PPID"'})
    assert run.returncode == 1
    assert "the unit suite's run left no exit status" in run.output
    assert "unit suite failed (exit 1)" in run.output


def _alive(pid: int) -> bool:
    """Whether process ``pid`` still runs (a zombie, ended and waiting to be reaped, does not).

    :param pid: the process id
    :ptype pid: int
    :return: True while it runs
    :rtype: bool
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] == "Z")


def test_a_local_red_ends_the_gate_and_stops_the_pool_runs(tmp_path: Path) -> None:
    """a lint failure ends the gate with lint's status, and the pool runs it sent do not outlive it.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    pids = tmp_path / "pids.txt"
    pool = f'echo $$ >> "{pids}"\nexec sleep 60'
    run = _check_all(
        tmp_path, test_sh_exit=0, bodies={"lint.sh": "sleep 1; exit 3", "test.sh": pool, "test-integration.sh": pool}
    )
    assert run.returncode == 3
    assert "Lint failed (exit 3)" in run.output
    assert run.seconds < 30
    started = [int(line) for line in pids.read_text().split()]
    assert len(started) == 2
    for _ in range(100):
        if not any(_alive(pid) for pid in started):
            break
        time.sleep(0.05)
    assert not [pid for pid in started if _alive(pid)], "a pool run outlived the gate"


def _wait_for(marker: Path) -> str:
    """shell lines that wait up to ten seconds for ``marker`` to exist, and fail if it never does.

    :param marker: the file to wait for
    :ptype marker: Path
    :return: the lines
    :rtype: str
    """
    return f'waited=0\nwhile [ ! -e "{marker}" ]; do waited=$((waited + 1)); [ $waited -gt 100 ] && exit 1; sleep 0.1; done'


def test_the_pool_suites_run_while_the_local_steps_do(tmp_path: Path) -> None:
    """the unit suite and typecheck each wait for the other to have started: they pass only when the unit suite is sent
    first and both run at once. One after the other, the first to start waits out its ten seconds and fails.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    unit_started, typecheck_started = tmp_path / "unit-started", tmp_path / "typecheck-started"
    run = _check_all(
        tmp_path,
        test_sh_exit=0,
        bodies={
            "test.sh": f': > "{unit_started}"\n{_wait_for(typecheck_started)}',
            "typecheck.sh": f'{_wait_for(unit_started)}\n: > "{typecheck_started}"',
        },
    )
    assert run.returncode == 0, run.output
    assert "All checks passed" in run.output


#: the suites with dependency versions of their own, and what check-all calls each on the pool
_OWN_VERSIONS = {
    "test-mcp-floor.sh": "MCP floor suite",
    "test-otel-floor.sh": "OpenTelemetry floor suite",
    "test-sidecar.sh": "sidecar suite",
}


@pytest.mark.parametrize("script", _OWN_VERSIONS)
def test_the_floors_and_the_sidecar_run_on_the_pool_while_the_local_steps_do(tmp_path: Path, script: str) -> None:
    """each waits for typecheck to have started, and typecheck for it: they pass only when it was sent to the pool
    before the local steps and runs beside them.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param script: the suite's script
    :ptype script: str
    :return: nothing
    :rtype: None
    """
    suite_started, typecheck_started = tmp_path / "suite-started", tmp_path / "typecheck-started"
    run = _check_all(
        tmp_path,
        test_sh_exit=0,
        bodies={
            script: f': > "{suite_started}"\n{_wait_for(typecheck_started)}',
            "typecheck.sh": f'{_wait_for(suite_started)}\n: > "{typecheck_started}"',
        },
    )
    assert run.returncode == 0, run.output
    assert f"=== Tests ({_OWN_VERSIONS[script]}, on the pool): exit 0 ===" in run.output


@pytest.mark.parametrize(("script", "title"), _OWN_VERSIONS.items())
def test_a_floor_or_the_sidecar_keeps_the_pool_suites_status_rules(tmp_path: Path, script: str, title: str) -> None:
    """no verdict lets the rest run and fails the gate at the end, named; a red ends it with the red's status.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param script: the suite's script
    :ptype script: str
    :param title: what check-all calls it
    :ptype title: str
    :return: nothing
    :rtype: None
    """
    unavailable = _check_all(tmp_path / "unavailable", test_sh_exit=0, bodies={script: "exit 2"})
    assert unavailable.returncode == 2, unavailable.output
    assert sorted(unavailable.ran) == sorted(_STEPS)
    assert f"{title[0].upper()}{title[1:]} NOT run: testament gave no verdict" in unavailable.output
    assert "All checks passed" not in unavailable.output
    red = _check_all(tmp_path / "red", test_sh_exit=0, bodies={script: "exit 1", "test-integration.sh": _SLOW})
    assert red.returncode == 1, red.output
    assert f"{title} failed (exit 1); stopping the gate" in red.output


#: the steps that run on this machine off the pool route
_LOCAL_STEPS = ("lint.sh", "typecheck.sh", "test-mcp-floor.sh", "test-otel-floor.sh", "test-sidecar.sh")

#: the routes that keep test.sh's whole-suite run on this machine: (extra environment, testament on PATH)
_OFF_THE_POOL = [
    pytest.param({}, False, id="no-testament"),
    pytest.param({"CI": "true"}, True, id="ci"),
    pytest.param({"TESTAMENT": "off"}, True, id="testament-off"),
    pytest.param({"THREETEARS_LIVE_CLAUDE_CLI": "1"}, True, id="environment-gate"),
]


@pytest.mark.parametrize(("env", "testament"), _OFF_THE_POOL)
def test_off_the_pool_route_the_unit_suite_ends_before_any_local_step_starts(
    tmp_path: Path, env: dict[str, str], testament: bool
) -> None:
    """test.sh runs the suite here (four workers, then the loop_timing tests serially), so it must not share the
    cores with lint, strict mypy and the local suites: it runs first and alone, and ends before any of them starts.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param env: extra environment for the run
    :ptype env: dict[str, str]
    :param testament: whether a ``testament`` is on PATH
    :ptype testament: bool
    :return: nothing
    :rtype: None
    """
    log = tmp_path / "ran.txt"
    run = _check_all(
        tmp_path,
        test_sh_exit=0,
        testament=testament,
        env=env,
        bodies={"test.sh": f'sleep 1\necho "test.sh ended" >> "{log}"'},
    )
    assert run.returncode in (0, 2), run.output
    ended = run.ran.index("test.sh ended")
    assert all(run.ran.index(step) > ended for step in _LOCAL_STEPS), run.ran
    assert "Tests (unit suite, here: " in run.output


@pytest.mark.parametrize(("script", "title"), _OWN_VERSIONS.items())
def test_off_the_pool_route_a_floor_or_the_sidecar_keeps_the_unit_suites_status_rules(
    tmp_path: Path, script: str, title: str
) -> None:
    """run here, exit 2 (its script refused to run) is no verdict: the rest run, and the gate ends naming every suite
    that did not. A red ends it at once.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param script: the suite's script
    :ptype script: str
    :param title: what check-all calls it
    :ptype title: str
    :return: nothing
    :rtype: None
    """
    refused = _check_all(tmp_path / "refused", test_sh_exit=2, testament=False, bodies={script: "exit 2"})
    assert refused.returncode == 2, refused.output
    assert refused.ran == ["test.sh", *_LOCAL_STEPS]
    assert f"{title[0].upper()}{title[1:]} NOT run: {script} gave no verdict here (exit 2" in refused.output
    assert "Unit suite NOT run: test.sh gave no verdict here" in refused.output
    assert "Integration suite NOT run here" in refused.output
    assert "stopping the gate" not in refused.output and "All checks passed" not in refused.output
    red = _check_all(tmp_path / "red", test_sh_exit=0, testament=False, bodies={script: "exit 1"})
    assert red.returncode == 1, red.output
    assert red.ran[-1] == script
    assert f"{title} failed (exit 1); stopping the gate" in red.output


@pytest.mark.parametrize(
    ("code", "ran", "returncode"),
    [
        pytest.param(1, ["test.sh"], 1, id="red"),
        pytest.param(2, ["test.sh", *_LOCAL_STEPS], 2, id="no-verdict"),
    ],
)
def test_off_the_pool_route_the_unit_suite_keeps_its_status_rules(
    tmp_path: Path, code: int, ran: list[str], returncode: int
) -> None:
    """run here, a red unit suite still ends the gate at once, and exit 2 still lets the rest run and fails at the end.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param code: test.sh's exit status
    :ptype code: int
    :param ran: the steps that should run, in order
    :ptype ran: list[str]
    :param returncode: the gate's exit status
    :ptype returncode: int
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=code, testament=False)
    assert run.returncode == returncode, run.output
    assert run.ran == ran
    assert ("unit suite failed (exit 1)" in run.output) is (code == 1)
    assert ("Unit suite NOT run: test.sh gave no verdict here" in run.output) is (code == 2)
    assert "All checks passed" not in run.output


def test_the_boundary_gate_asks_for_the_yugabytedb_suites(tmp_path: Path) -> None:
    """``--boundary`` reaches test-integration.sh as THREETEARS_GATE=boundary, which runs the YugabyteDB suites
    whatever the branch changed; without it the variable is not set.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    seen = tmp_path / "gate.txt"
    record = f'echo "gate=${{THREETEARS_GATE:-}}" >> "{seen}"'
    run = _check_all(
        tmp_path / "boundary", test_sh_exit=0, bodies={"test-integration.sh": record}, args=("--boundary",)
    )
    assert run.returncode == 0, run.output
    plain = _check_all(tmp_path / "plain", test_sh_exit=0, bodies={"test-integration.sh": record})
    assert plain.returncode == 0, plain.output
    assert seen.read_text().splitlines() == ["gate=boundary", "gate="]


def test_an_unknown_argument_is_refused(tmp_path: Path) -> None:
    """a typo in ``--boundary`` must not run the per-merge gate as though it were the boundary's.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=0, args=("--boundry",))
    assert run.returncode == 2
    assert "unknown argument '--boundry'" in run.output
    assert run.ran == []


@pytest.mark.parametrize(
    ("env", "testament", "why"),
    [
        pytest.param({}, False, "testament is not on PATH", id="no-testament"),
        pytest.param({"CI": "true"}, True, "CI is set", id="ci"),
        pytest.param({"TESTAMENT": "off"}, True, "TESTAMENT=off", id="testament-off"),
    ],
)
def test_off_the_pool_route_the_integration_step_is_not_run_and_the_gate_says_so(
    tmp_path: Path, env: dict[str, str], testament: bool, why: str
) -> None:
    """the suite would run here through testcontainers (an hour, or green on nothing without Docker): the gate
    leaves it out, runs the rest, and fails at the end naming why and what to run instead.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param env: extra environment for the run
    :ptype env: dict[str, str]
    :param testament: whether a ``testament`` is on PATH
    :ptype testament: bool
    :param why: the reason the gate gives
    :ptype why: str
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=0, testament=testament, env=env)
    assert run.returncode == 2
    assert sorted(run.ran) == sorted(step for step in _STEPS if step != "test-integration.sh")
    assert f"Integration suite NOT run here: {why}" in run.output
    assert "./scripts/test-integration.sh -rs where the pool is reachable" in run.output
    assert "All checks passed" not in run.output


@pytest.mark.parametrize(
    ("env", "testament", "on_the_pool"),
    [
        pytest.param({}, True, True, id="pool"),
        pytest.param({}, False, False, id="no-testament"),
        pytest.param({"CI": "true"}, True, False, id="ci"),
        pytest.param({"CI": ""}, True, True, id="ci-empty"),
        pytest.param({"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "a test"}, True, False, id="testament-off"),
        pytest.param({"TESTAMENT": "OFF"}, True, True, id="testament-off-upper-case"),
        pytest.param({"THREETEARS_EVALS_RECORD": "1"}, True, False, id="record"),
        pytest.param({"THREETEARS_EVALS_RECORD": ""}, True, False, id="record-empty"),
        pytest.param({"THREETEARS_EVALS_RECORDING": "1"}, True, True, id="recording"),
        pytest.param({"THREETEARS_LIVE_CLAUDE_CLI": "1"}, True, False, id="live"),
        pytest.param({"THREETEARS_LIVEX": "1"}, True, True, id="livex"),
        pytest.param({"TAVILY_API_KEY": "a-key"}, True, False, id="tavily"),
        pytest.param({"CLAUDE_CODE_OAUTH_TOKEN": "a-token"}, True, True, id="claude-token"),
        pytest.param(
            {"TESTAMENT": "off", "THREETEARS_EVALS_RECORD": "1"}, True, False, id="gate-and-off-without-a-reason"
        ),
    ],
)
def test_the_gate_says_the_unit_suite_runs_where_test_sh_runs_it(
    tmp_path: Path, env: dict[str, str], testament: bool, on_the_pool: bool
) -> None:
    """check-all decides before it starts test.sh whether the unit suite runs on the pool (sent, beside the local
    steps) or here (first and alone), and test.sh then routes the run itself. The real test.sh runs here, so the two
    answers are compared, not two copies of one rule: this fails if they ever disagree.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param env: extra environment for the run
    :ptype env: dict[str, str]
    :param testament: whether a ``testament`` is on PATH
    :ptype testament: bool
    :param on_the_pool: whether the run should go to the pool
    :ptype on_the_pool: bool
    :return: nothing
    :rtype: None
    """
    run = _check_all(tmp_path, test_sh_exit=0, testament=testament, env=env, real_test_sh=True)
    said_pool = "=== Tests (unit suite, on the pool): sent ===" in run.output
    said_here = "=== Tests (unit suite, here: " in run.output
    assert said_pool != said_here, run.output
    calls = (tmp_path / "calls.txt").read_text().split() if (tmp_path / "calls.txt").exists() else []
    assert calls, run.output
    went_to_pool = calls[0] == "testament"
    assert (said_pool, went_to_pool) == (on_the_pool, on_the_pool), run.output
