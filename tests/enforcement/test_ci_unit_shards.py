"""Enforcement: the unit gates of CI and the release run the whole suite, and their checks wait for it.

``scripts/ci-unit-tests.sh --shard <name>`` runs one piece of the unit + enforcement suite;
``ci.yml`` runs the pieces as a ``unit`` matrix. A shard missing from the matrix is a slice of the
suite that silently never runs, with every job green. And the shards only gate anything through the
job that waits for them, ``check`` (the required status).

``release.yml`` has no shards (2026-11-30): its ``unit`` job runs both pool suites,
``ci-unit-pool.sh run`` and ``run loop_timing``, and fails unless both passed, never falling back to
a GitHub runner, since a release needs a verdict. Its ``check`` needs that job, and ``build`` needs
``check``. This module pins both workflows.

``ci.yml`` has a second route: ``unit-pool`` runs the same suite on the testament pool when
``route`` chose it (``scripts/ci-unit-pool.sh route``: the key, a same-repo event, ``TESTAMENT_CI``
not off, and a pool that answers its probe). The shards run when route chose them, or when the pool
was lost during ``unit-pool``'s run (its outcome ``unreachable``), never after a test failed there.
``check`` is green only when the route that ran to a verdict passed; this module pins the wiring and
runs ``check``'s verdict step against every combination. On the pool route the loop_timing tests run
in the pool's own ``loop_timing`` suite (``ci-unit-pool.sh run loop_timing``) in the ``loop-timing``
job beside ``unit-pool``, and serially on that job's GitHub runner only when the pool gives that suite
no verdict; ``check`` reads that job's verdict only after a pool verdict on the unit suite. Lint,
typecheck and the dependency floors run in ``static``, which waits for nothing, and ``check`` is red
unless it succeeded; this module runs that step against every result too.
tests/test_ci_unit_pool_script.py pins the script's own decisions.
"""

from __future__ import annotations

import importlib.util
import re
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_REPO_ROOT = Path(__file__).resolve().parents[2]
_WORKFLOWS = _REPO_ROOT / ".github" / "workflows"
_SCRIPT = _REPO_ROOT / "scripts" / "ci-unit-tests.sh"


def _script_shards() -> list[str]:
    """Return the shard names the script accepts.

    :return: the names in its ``SHARDS`` list
    :rtype: list[str]
    """
    match = re.search(r'^SHARDS="([^"]+)"$', _SCRIPT.read_text(), re.MULTILINE)
    assert match is not None, "scripts/ci-unit-tests.sh no longer declares SHARDS; update this test with it"
    return match[1].split()


def _jobs(workflow: str) -> dict[str, dict[str, object]]:
    """Return a workflow's jobs.

    :param workflow: the file name under .github/workflows
    :ptype workflow: str
    :return: job name to job mapping
    :rtype: dict[str, dict[str, object]]
    """
    jobs: dict[str, dict[str, object]] = yaml.safe_load((_WORKFLOWS / workflow).read_text())["jobs"]
    return jobs


def _needs(job: dict[str, object]) -> list[str]:
    """Return a job's ``needs`` as a list.

    :param job: the job mapping
    :ptype job: dict[str, object]
    :return: the job names it needs
    :rtype: list[str]
    """
    needs = job.get("needs") or []
    if isinstance(needs, str):
        return [needs]
    assert isinstance(needs, list)
    return [str(name) for name in needs]


def test_the_shards_partition_the_suite() -> None:
    """the eleven shards are the eight evals groups, core, tests and rest -- what the no-selector run runs."""
    evals = [f"evals-{group}" for group in range(1, 9)]
    assert _script_shards() == [*evals, "core", "tests", "rest"]


def test_the_evals_shards_are_every_group_of_the_split() -> None:
    """pytest-split's groups partition packages/evals only when every group 1..N runs, N being ``--splits``.

    a shard list one short of ``--splits`` leaves a group, a slice of the evals tests, that no job runs.
    """
    script = _SCRIPT.read_text()
    splits = re.findall(r"--splits (\d+) --group \$\{shard#evals-\}", script)
    assert len(splits) == 1, "scripts/ci-unit-tests.sh no longer splits evals as --splits N --group <shard>"
    groups = [name.removeprefix("evals-") for name in _script_shards() if name.startswith("evals-")]
    assert groups == [str(group) for group in range(1, int(splits[0]) + 1)]
    assert "--durations-path .test_durations" in script
    assert (_REPO_ROOT / ".test_durations").is_file(), "the evals split balances by .test_durations"


@pytest.mark.parametrize("workflow", ["ci.yml"])
def test_the_unit_matrix_runs_every_shard(workflow: str) -> None:
    """every shard the script knows is in the matrix, and the job runs the selected one.

    :param workflow: the file name under .github/workflows
    :ptype workflow: str
    :return: nothing
    :rtype: None
    """
    unit = _jobs(workflow)["unit"]
    strategy = unit["strategy"]
    assert isinstance(strategy, dict)
    assert strategy.get("fail-fast") is False, f"{workflow}: a failing shard must not cancel the others"
    assert sorted(strategy["matrix"]["shard"]) == sorted(_script_shards()), (
        f"{workflow}'s unit matrix does not run every shard of scripts/ci-unit-tests.sh"
    )
    steps = unit["steps"]
    assert isinstance(steps, list)
    runs = [str(step.get("run", "")) for step in steps]
    assert any("./scripts/ci-unit-tests.sh --shard ${{ matrix.shard }}" in run for run in runs), (
        f"{workflow}'s unit job does not run ./scripts/ci-unit-tests.sh --shard ${{{{ matrix.shard }}}}"
    )


@pytest.mark.parametrize("workflow", ["ci.yml"])
def test_the_evals_shards_install_chromium_and_require_it(workflow: str) -> None:
    """the evals render tests (the ``browser`` marker) run in the evals shards: each installs headless Chromium
    before its test step, and that step sets THREETEARS_REQUIRE_CHROMIUM, so a failed install fails the tests rather
    than skipping them. tests/enforcement/test_browser_marker.py keeps every browser test in packages/evals.

    :param workflow: the file name under .github/workflows
    :ptype workflow: str
    :return: nothing
    :rtype: None
    """
    steps = _jobs(workflow)["unit"]["steps"]
    assert isinstance(steps, list)
    runs = [str(step.get("run", "")) for step in steps]
    install = [i for i, run in enumerate(runs) if "playwright install --with-deps --only-shell chromium" in run]
    test = [i for i, run in enumerate(runs) if "./scripts/ci-unit-tests.sh --shard" in run]
    assert install and test and install[0] < test[0], (
        f"{workflow}'s unit job does not install Chromium before its tests"
    )
    assert "startsWith(matrix.shard, 'evals-')" in str(steps[install[0]].get("if", "")), (
        f"{workflow}: the Chromium install should run on the evals shards, where the browser tests are"
    )
    env = steps[test[0]].get("env") or {}
    assert env.get("THREETEARS_REQUIRE_CHROMIUM") == "${{ startsWith(matrix.shard, 'evals-') && '1' || '' }}", (
        f"{workflow}: the evals shards' test step must require Chromium"
    )
    fonts = [i for i, run in enumerate(runs) if run.strip() == "./scripts/check-fallback-fonts.sh"]
    assert fonts and install[0] < fonts[0] < test[0], (
        f"{workflow}'s unit job must check the fallback fonts are DejaVu after installing them and before its tests"
    )
    assert "startsWith(matrix.shard, 'evals-')" in str(steps[fonts[0]].get("if", "")), workflow
    # the cache key's version: assigned before it is written, so a failed read fails the step rather than caching
    # under an empty version
    version = [step for step in steps if step.get("id") == "playwright"]
    assert len(version) == 1, f"{workflow}: one step reads the locked playwright version"
    read = str(version[0].get("run", ""))
    assert re.search(r'^version="\$\(uv run python .*\)"$', read, re.M) and 'test -n "$version"' in read, read
    assert read.index('test -n "$version"') < read.index('echo "version=${version}"'), read


@pytest.mark.parametrize("workflow", ["ci.yml", "release.yml"])
def test_check_waits_for_the_shards_and_fails_unless_all_passed(workflow: str) -> None:
    """``check`` needs ``unit`` (the shards in ci.yml, the pool job in release.yml), always reports, and its first
    step refuses anything but success.

    :param workflow: the file name under .github/workflows
    :ptype workflow: str
    :return: nothing
    :rtype: None
    """
    check = _jobs(workflow)["check"]
    assert "unit" in _needs(check), f"{workflow}: check must need the unit job"
    assert check.get("if") == "always()", f"{workflow}: check must report even when a shard failed"
    steps = check["steps"]
    assert isinstance(steps, list)
    first = steps[0]
    assert "needs.unit.result" in str(first.get("env", "")), f"{workflow}: check's first step must read unit"
    assert '!= "success"' in str(first.get("run", "")) and "exit 1" in str(first.get("run", ""))


#: the key reaches a job only for a push or a pull request from a branch of this repo
_GATED_KEY = (
    "${{ (github.event_name == 'push' || github.event.pull_request.head.repo.full_name == github.repository)"
    " && secrets.TESTAMENT_KEY || '' }}"
)


def _step(job: str, script: str) -> dict[str, object]:
    """Return the one step of a ci.yml job that runs ``script``.

    :param job: the job name in ci.yml
    :ptype job: str
    :param script: the command the step's ``run`` must be
    :ptype script: str
    :return: the step mapping
    :rtype: dict[str, object]
    """
    steps = _jobs("ci.yml")[job]["steps"]
    assert isinstance(steps, list)
    found = [step for step in steps if str(step.get("run", "")).strip() == script]
    assert len(found) == 1, f"ci.yml's {job} job no longer runs {script} in one step"
    step: dict[str, object] = found[0]
    return step


def test_route_chooses_with_the_script_and_a_gated_key() -> None:
    """``route`` runs ``ci-unit-pool.sh route``, which probes the pool, and only same-repo events get the key."""
    route = _jobs("ci.yml")["route"]
    step = _step("route", "./scripts/ci-unit-pool.sh route")
    env = step["env"]
    assert isinstance(env, dict)
    assert env["TESTAMENT_KEY"] == _GATED_KEY, "route must withhold the key from anything but this repo's events"
    assert env["TESTAMENT_CI"] == "${{ vars.TESTAMENT_CI }}", "TESTAMENT_CI=off must reach route"
    assert env["TESTAMENT_COORDINATOR"] == "${{ vars.TESTAMENT_COORDINATOR }}"
    assert env["EVENT_NAME"] == "${{ github.event_name }}"
    assert env["HEAD_REPO"] == "${{ github.event.pull_request.head.repo.full_name }}"
    assert env["REPO"] == "${{ github.repository }}"
    outputs = route["outputs"]
    assert isinstance(outputs, dict)
    assert outputs == {
        "pool": f"${{{{ steps.{step['id']}.outputs.pool }}}}",
        "why": f"${{{{ steps.{step['id']}.outputs.why }}}}",
    }


def test_the_pool_runs_when_route_chose_it() -> None:
    """``unit-pool`` runs the pool script's ``run`` as the gated key, and reports its outcome."""
    jobs = _jobs("ci.yml")
    pool = jobs["unit-pool"]
    assert pool.get("if") == "needs.route.outputs.pool == 'true'"
    assert _needs(pool) == ["route"]
    step = _step("unit-pool", "./scripts/ci-unit-pool.sh run")
    env = step["env"]
    assert isinstance(env, dict)
    assert env["TESTAMENT_KEY"] == _GATED_KEY
    assert env["TESTAMENT_COORDINATOR"] == "${{ vars.TESTAMENT_COORDINATOR }}"
    assert env["TESTAMENT_BRANCH"] == "${{ github.head_ref || github.ref_name }}"
    outputs = pool["outputs"]
    assert isinstance(outputs, dict)
    assert outputs["outcome"] == f"${{{{ steps.{step['id']}.outputs.outcome }}}}"


#: the serial loop_timing session, as ci-unit-tests.sh runs it: every loop_timing test, one at a time
_LOOP_TIMING_SESSION = "pytest packages tests -m loop_timing and not integration -n 0"


def test_the_loop_timing_job_runs_beside_the_pool_job_and_serially_only_without_a_verdict() -> None:
    """the pool run leaves the loop_timing tests out, so ``loop-timing`` runs them in the pool's own suite.

    A job of its own beside ``unit-pool`` (both need only ``route``, on the pool route), not a step
    after it, so the unit run and this suite's wait for a quiet runner overlap; ``unit-pool`` runs no
    loop_timing tests at all. The serial run on the job's own (shared) runner is the fallback, only
    when the pool gave the loop_timing suite no verdict, and says so in its name; every step it needs
    is gated the same way. The job hands both outcomes to ``check``.
    """
    jobs = _jobs("ci.yml")
    job = jobs["loop-timing"]
    assert _needs(job) == ["route"], "loop-timing must not wait for unit-pool"
    assert job.get("if") == jobs["unit-pool"].get("if") == "needs.route.outputs.pool == 'true'"
    steps = job["steps"]
    assert isinstance(steps, list)
    pool_steps = jobs["unit-pool"]["steps"]
    assert isinstance(pool_steps, list)
    pool_runs = [str(step.get("run", "")) for step in pool_steps]
    assert not [run for run in pool_runs if "loop_timing" in run or "--loop-timing" in run], pool_runs
    timing = _step("loop-timing", "./scripts/ci-unit-pool.sh run loop_timing")
    assert timing.get("if") == "steps.scope.outputs.needed == 'true'"
    env = timing["env"]
    assert isinstance(env, dict)
    assert env["TESTAMENT_KEY"] == _GATED_KEY, "the loop_timing run must withhold the key as the unit run does"
    assert env["TESTAMENT_COORDINATOR"] == "${{ vars.TESTAMENT_COORDINATOR }}"
    assert env["TESTAMENT_BRANCH"] == "${{ github.head_ref || github.ref_name }}"

    fallback = _step("loop-timing", "./scripts/ci-unit-tests.sh --loop-timing -v")
    assert "FALLBACK" in str(fallback.get("name")) and "shared" in str(fallback.get("name")), fallback.get("name")
    after = steps[steps.index(timing) + 1 :]
    serial = after[: after.index(fallback) + 1]
    gate = (
        f"!cancelled() && steps.scope.outputs.needed == 'true' && steps.{timing['id']}.outputs.outcome == 'unreachable'"
    )
    assert [step.get("run") for step in serial if step.get("if") != gate] == [], "a fallback step is gated otherwise"
    runs = [str(step.get("run", "")).strip() for step in steps]
    assert runs.count("./scripts/ci-unit-tests.sh --loop-timing -v") == 1, "loop_timing runs on the runner only once"

    outputs = job["outputs"]
    assert isinstance(outputs, dict)
    assert outputs == {
        "outcome": f"${{{{ steps.{timing['id']}.outputs.outcome }}}}",
        "why": f"${{{{ steps.{timing['id']}.outputs.why }}}}",
        "fallback": f"${{{{ steps.{fallback['id']}.outcome }}}}",
    }


@pytest.mark.skipif(shutil.which("bash") is None, reason="ci-unit-tests.sh is bash; none on this host")
@pytest.mark.parametrize(
    ("args", "sessions"),
    [
        pytest.param(["--loop-timing", "-v"], 0, id="loop-timing-alone"),
        pytest.param(["--shard", "rest", "-v"], 2, id="rest-shard"),
        pytest.param(["--shard", "core", "-v"], 1, id="core-shard"),
    ],
)
def test_loop_timing_runs_once_serially_and_only_where_it_should(
    args: list[str], sessions: int, tmp_path: Path
) -> None:
    """``--loop-timing`` runs the serial session and nothing else; ``rest`` runs it after its parallel sessions.

    Run against a stand-in ``uv`` that records each pytest call.

    :param args: the script's arguments
    :ptype args: list[str]
    :param sessions: how many parallel (``not loop_timing``) sessions run first
    :ptype sessions: int
    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    calls = tmp_path / "uv.calls"
    uv = tmp_path / "bin" / "uv"
    uv.parent.mkdir()
    uv.write_text(f'#!/bin/sh\nprintf "%s\\n" "$*" >> "{calls}"\n')
    uv.chmod(0o755)
    result = subprocess.run(
        ["bash", str(_SCRIPT), *args],
        # as GitHub Actions runs it: CI is always set there (outside CI the script wants a stated reason)
        env={"PATH": f"{uv.parent}:/usr/bin:/bin", "CI": "true"},
        capture_output=True,
        text=True,
        timeout=60,
        check=False,
    )
    assert result.returncode == 0, result.stdout + result.stderr
    ran = calls.read_text().splitlines()
    parallel = [call for call in ran if "-m not integration and not loop_timing" in call]
    serial = [call for call in ran if _LOOP_TIMING_SESSION in call]
    assert len(parallel) == sessions, ran
    assert len(serial) == (0 if args[:2] == ["--shard", "core"] else 1), ran
    assert len(ran) == len(parallel) + len(serial), ran


def test_the_shards_run_when_route_chose_them_or_the_pool_was_lost() -> None:
    """the shards wait for ``unit-pool`` and run for route's ``false`` or the pool's ``unreachable``, nothing else.

    A pool outcome of ``failed`` (a test failed) never runs them: the pool's verdict stands.
    """
    unit = _jobs("ci.yml")["unit"]
    assert set(_needs(unit)) == {"route", "unit-pool"}
    assert unit.get("if") == (
        "!cancelled() && needs.route.result == 'success' && "
        "(needs.route.outputs.pool == 'false' || needs.unit-pool.outputs.outcome == 'unreachable')"
    )


def _verdict_step() -> tuple[dict[str, str], str]:
    """Return ci.yml's ``check`` verdict step: its env and its shell text.

    :return: the env mapping and the run text
    :rtype: tuple[dict[str, str], str]
    """
    check = _jobs("ci.yml")["check"]
    assert {"route", "unit", "unit-pool", "loop-timing", "static"} <= set(_needs(check))
    steps = check["steps"]
    assert isinstance(steps, list)
    env, run = steps[0].get("env"), steps[0].get("run")
    assert isinstance(env, dict) and isinstance(run, str)
    return {str(k): str(v) for k, v in env.items()}, run


def test_check_reads_both_routes() -> None:
    """``check``'s verdict step reads route's choice, the pool's result and outcome, the shards' result, and
    the loop-timing job's outcome and fallback."""
    env, _ = _verdict_step()
    assert env == {
        "ROUTE": "${{ needs.route.outputs.pool }}",
        "ROUTE_WHY": "${{ needs.route.outputs.why }}",
        "UNIT_RESULT": "${{ needs.unit.result }}",
        "POOL_RESULT": "${{ needs.unit-pool.result }}",
        "POOL_OUTCOME": "${{ needs.unit-pool.outputs.outcome }}",
        "POOL_WHY": "${{ needs.unit-pool.outputs.why }}",
        "TIMING": "${{ needs.loop-timing.outputs.outcome }}",
        "TIMING_WHY": "${{ needs.loop-timing.outputs.why }}",
        "TIMING_FALLBACK": "${{ needs.loop-timing.outputs.fallback }}",
        "DRAFT": "${{ github.event.pull_request.draft }}",
    }


#: a draft pull request runs nothing; one run when it is marked ready (owner ruling 2026-12-04)
_NOT_A_DRAFT = "github.event_name != 'pull_request' || github.event.pull_request.draft == false"


def test_a_draft_runs_no_suite_and_ready_for_review_runs_it() -> None:
    """every job that does not need ``route`` skips a draft itself; ``ready_for_review`` is a trigger, so marking it ready runs once.

    Skipping ``route`` skips ``unit-pool`` and ``unit`` through their own conditions; ``check`` keeps
    ``always()`` (pinned above), so the required context is reported on a draft rather than skipped.
    """
    workflow = yaml.safe_load((_WORKFLOWS / "ci.yml").read_text())
    trigger = workflow.get("on", workflow.get(True))["pull_request"]
    assert set(trigger["types"]) >= {"opened", "synchronize", "reopened", "ready_for_review"}, trigger
    assert trigger["branches"] == ["develop", "main"], trigger
    jobs = _jobs("ci.yml")
    # a job that needs `route` is skipped with it; every other one carries the gate itself, but `check`, red on a draft
    own_gate = {name for name, job in jobs.items() if name != "check" and "route" not in _needs(job)}
    assert own_gate >= {"route", "static", "integration"}, own_gate
    assert {name: jobs[name].get("if") for name in own_gate} == dict.fromkeys(own_gate, _NOT_A_DRAFT)


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is bash; none on this host")
@pytest.mark.parametrize("draft", ["true", "false", ""])
def test_check_is_red_on_a_draft_never_skipped_or_green(draft: str, tmp_path: Path) -> None:
    """on a draft ``route`` is skipped, so ``check`` sees no route: red, and it says how to get a run.

    Red rather than skipped: a skipped job reads as success to a required context, and after "ready
    for review" that success would stand on the head commit until the new run's ``check`` starts.
    Not a draft (a PR whose route broke, or a push), the same inputs keep the old error.

    :param draft: ``github.event.pull_request.draft`` as the step sees it ('' on a push)
    :ptype draft: str
    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    result, _ = _run_verdict(
        {"ROUTE": "", "UNIT_RESULT": "skipped", "POOL_RESULT": "skipped", "DRAFT": draft},
        tmp_path,
    )
    assert result.returncode != 0, result.stdout + result.stderr
    if draft == "true":
        assert "::error title=draft::a draft pull request runs no CI; mark it ready for review" in result.stdout
    else:
        assert "::error::the route job chose no unit route" in result.stdout


#: (route's pool output, unit-pool's outcome, unit-pool's result, the shards' result) -> check green?
_VERDICTS = [
    pytest.param("true", "passed", "success", "skipped", True, "unit (testament pool)", id="pool-passed"),
    pytest.param("true", "", "success", "skipped", True, "unit (testament pool)", id="pool-doc-only"),
    pytest.param("true", "failed", "failure", "skipped", False, "unit (testament pool)", id="pool-test-failed"),
    pytest.param(
        "true", "failed", "failure", "success", False, "unit (testament pool)", id="pool-failed-shards-ignored"
    ),
    pytest.param("true", "", "failure", "skipped", False, "unit (testament pool)", id="pool-job-broke"),
    pytest.param("true", "", "cancelled", "skipped", False, "unit (testament pool)", id="pool-cancelled"),
    pytest.param("true", "unreachable", "success", "success", True, "the unit shards", id="pool-lost-shards-passed"),
    pytest.param("true", "unreachable", "success", "failure", False, "the unit shards", id="pool-lost-shards-failed"),
    pytest.param(
        "true", "unreachable", "success", "skipped", False, "the unit shards", id="pool-lost-shards-never-ran"
    ),
    pytest.param(
        "true", "unreachable", "success", "cancelled", False, "the unit shards", id="pool-lost-shards-cancelled"
    ),
    pytest.param("false", "", "skipped", "success", True, "the unit shards", id="shards-passed"),
    pytest.param("false", "", "skipped", "failure", False, "the unit shards", id="shards-failed"),
    pytest.param("false", "", "skipped", "skipped", False, "the unit shards", id="shards-skipped"),
    pytest.param("", "", "skipped", "skipped", False, "no unit route", id="route-decided-nothing"),
    pytest.param("", "", "skipped", "success", False, "no unit route", id="route-broke-shards-ran"),
]


def _run_verdict(env: dict[str, str], tmp_path: Path) -> tuple[subprocess.CompletedProcess[str], str]:
    """Run ``check``'s verdict step with ``env``.

    :param env: the step's environment, beyond PATH and the summary file
    :ptype env: dict[str, str]
    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: the finished step and what it wrote to the job summary
    :rtype: tuple[subprocess.CompletedProcess[str], str]
    """
    _, run = _verdict_step()
    summary = tmp_path / "summary"
    summary.write_text("")
    result = subprocess.run(
        ["bash", "-e", "-c", run],
        env={"PATH": "/usr/bin:/bin", "GITHUB_STEP_SUMMARY": str(summary), **env},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    return result, summary.read_text()


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is bash; none on this host")
@pytest.mark.parametrize(("route", "outcome", "pool", "shards", "green", "ran"), _VERDICTS)
def test_check_is_green_iff_the_route_that_ran_to_a_verdict_passed(
    route: str, outcome: str, pool: str, shards: str, green: bool, ran: str, tmp_path: Path
) -> None:
    """runs ``check``'s own verdict step: the pool's verdict, or the shards' when they ran in its place.

    :param route: route's pool output
    :ptype route: str
    :param outcome: unit-pool's outcome output
    :ptype outcome: str
    :param pool: unit-pool's job result
    :ptype pool: str
    :param shards: the unit matrix's job result
    :ptype shards: str
    :param green: whether check must pass
    :ptype green: bool
    :param ran: the route the step must name
    :ptype ran: str
    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    # after a pool verdict the loop_timing suite ran too, and passed: these rows are about the unit suite
    timing = "passed" if route == "true" and outcome in ("passed", "failed") else ""
    result, summary = _run_verdict(
        {
            "ROUTE": route,
            "ROUTE_WHY": "the pool answered the probe" if route == "true" else "no TESTAMENT_KEY secret",
            "UNIT_RESULT": shards,
            "POOL_RESULT": pool,
            "POOL_OUTCOME": outcome,
            "POOL_WHY": "connection_lost: gone" if outcome == "unreachable" else "",
            "TIMING": timing,
            "TIMING_FALLBACK": "skipped" if timing else "",
        },
        tmp_path,
    )
    assert (result.returncode == 0) is green, result.stdout + result.stderr
    if ran == "no unit route":
        assert "::error::the route job chose no unit route" in result.stdout
        return
    # the route that ran, and why, as an annotation and in the job summary: a fallback is never silent
    assert f"title=unit route::{ran}: " in result.stdout
    assert f"### unit route: {ran}" in summary
    if outcome == "unreachable":
        assert "::warning title=unit route::the unit shards: pool unreachable during the run" in result.stdout


#: (loop-timing's outcome, its fallback step's outcome, unit-pool's result) -> check green, and what it says
_TIMING_VERDICTS = [
    pytest.param("passed", "skipped", "success", True, "passed on the pool", id="timing-passed-on-the-pool"),
    pytest.param("failed", "skipped", "failure", False, "failed on the pool", id="timing-failed-on-the-pool"),
    pytest.param("failed", "skipped", "success", False, "failed on the pool", id="timing-failed-job-green"),
    pytest.param(
        "unreachable",
        "success",
        "success",
        True,
        "fallback, serial on a shared GitHub runner, passed",
        id="timing-no-verdict-fallback-passed",
    ),
    pytest.param(
        "unreachable", "failure", "failure", False, "finished 'failure'", id="timing-no-verdict-fallback-failed"
    ),
    pytest.param(
        "unreachable", "skipped", "success", False, "finished 'skipped'", id="timing-no-verdict-fallback-skipped"
    ),
    pytest.param("unreachable", "", "success", False, "finished 'not run'", id="timing-no-verdict-no-fallback"),
    pytest.param("", "", "success", False, "never ran to a verdict", id="timing-skipped"),
    pytest.param("", "", "failure", False, "never ran to a verdict", id="timing-step-broke"),
]


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is bash; none on this host")
@pytest.mark.parametrize(("timing", "fallback", "pool", "green", "says"), _TIMING_VERDICTS)
def test_check_needs_a_loop_timing_verdict_after_a_pool_verdict(
    timing: str, fallback: str, pool: str, green: bool, says: str, tmp_path: Path
) -> None:
    """after the pool passed the unit suite, ``check`` is green only if the loop_timing suite passed too.

    On the pool, or with no verdict there and its serial fallback on loop-timing's runner a success. A
    suite skipped or never run is red, never a pass; the fallback is named in a warning and the summary.

    :param timing: loop-timing's ``outcome`` output
    :ptype timing: str
    :param fallback: loop-timing's ``fallback`` output
    :ptype fallback: str
    :param pool: unit-pool's job result
    :ptype pool: str
    :param green: whether check must pass
    :ptype green: bool
    :param says: what the loop_timing line must say
    :ptype says: str
    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    result, summary = _run_verdict(
        {
            "ROUTE": "true",
            "ROUTE_WHY": "the pool answered the probe",
            "UNIT_RESULT": "skipped",
            "POOL_RESULT": pool,
            "POOL_OUTCOME": "passed",
            "TIMING": timing,
            "TIMING_WHY": "runners_loaded: no quiet runner" if timing == "unreachable" else "",
            "TIMING_FALLBACK": fallback,
        },
        tmp_path,
    )
    assert (result.returncode == 0) is green, result.stdout + result.stderr
    assert "### loop_timing" in summary and says in summary, summary
    if timing == "unreachable":
        assert "runners_loaded" in summary
        assert ("::warning title=loop_timing::" if green else "::error title=loop_timing::") in result.stdout


#: (loop-timing's outcome, its fallback, the shards' result) after unit-pool lost the pool -> check green
_TIMING_AFTER_A_LOST_POOL = [
    pytest.param("failed", "skipped", "success", True, id="timing-failed-shards-passed"),
    pytest.param("unreachable", "failure", "success", True, id="timing-fallback-failed-shards-passed"),
    pytest.param("", "", "success", True, id="timing-never-ran-shards-passed"),
    pytest.param("passed", "skipped", "success", True, id="timing-passed-shards-passed"),
    pytest.param("passed", "skipped", "failure", False, id="timing-passed-shards-failed"),
]


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is bash; none on this host")
@pytest.mark.parametrize(("timing", "fallback", "shards", "green"), _TIMING_AFTER_A_LOST_POOL)
def test_after_a_lost_pool_the_shards_verdict_stands_whatever_loop_timing_did(
    timing: str, fallback: str, shards: str, green: bool, tmp_path: Path
) -> None:
    """``loop-timing`` runs beside ``unit-pool`` and cannot know the pool will be lost there; when it is, the
    shards run the whole suite, the loop_timing tests included (in ``rest``), and ``check`` reads their verdict
    alone: loop-timing's neither passes nor fails it, and no loop_timing line is written.

    :param timing: loop-timing's ``outcome`` output
    :ptype timing: str
    :param fallback: loop-timing's ``fallback`` output
    :ptype fallback: str
    :param shards: the unit matrix's job result
    :ptype shards: str
    :param green: whether check must pass
    :ptype green: bool
    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    result, summary = _run_verdict(
        {
            "ROUTE": "true",
            "ROUTE_WHY": "the pool answered the probe",
            "UNIT_RESULT": shards,
            "POOL_RESULT": "success",
            "POOL_OUTCOME": "unreachable",
            "POOL_WHY": "connection_lost: gone",
            "TIMING": timing,
            "TIMING_WHY": "runners_loaded: no quiet runner" if timing == "unreachable" else "",
            "TIMING_FALLBACK": fallback,
        },
        tmp_path,
    )
    assert (result.returncode == 0) is green, result.stdout + result.stderr
    assert "### loop_timing" not in summary and "title=loop_timing" not in result.stdout, summary


def test_static_runs_beside_the_unit_route_and_check_reads_it() -> None:
    """``static`` (lint, typecheck, the CHANGELOG check, the dependency floors) needs nothing, so it never waits
    for the unit route, and ``check`` needs it. No YugabyteDB job is among ``check``'s needs (where those suites
    run: tests/enforcement/test_ci_yugabyte_boundary.py).
    """
    jobs = _jobs("ci.yml")
    static = jobs["static"]
    assert _needs(static) == [], "static must not wait for the unit route"
    assert static.get("if") == _NOT_A_DRAFT, "static runs for every event but a draft's, on which check is red already"
    static_steps = static["steps"]
    assert isinstance(static_steps, list)
    runs = [str(step.get("run", "")) for step in static_steps]
    for wanted in (
        "ruff check",
        "./scripts/typecheck.sh",
        "scripts/check_changelog.py",
        "./scripts/test-otel-floor.sh",
        "./scripts/test-mcp-floor.sh",
    ):
        assert any(wanted in run for run in runs), f"static no longer runs {wanted}"
    check = jobs["check"]
    assert "static" in _needs(check)
    assert "yugabyte" not in _needs(check), "a YugabyteDB run is never part of check's verdict"
    check_steps = check["steps"]
    assert isinstance(check_steps, list)
    check_runs = [str(step.get("run", "")) for step in check_steps]
    # check reads verdicts and refuses attribution; it runs no suite, so it waits on nothing but its needs
    scripts = {name for run in check_runs for name in re.findall(r"\./scripts/([\w.-]+)", run)}
    assert scripts == {"check-attribution.sh"}, scripts
    assert not [run for run in check_runs if re.search(r"\buv (run|sync)\b", run)], check_runs


def _static_step() -> dict[str, object]:
    """Return ci.yml's ``check`` step that reads ``static``'s result.

    :return: the step
    :rtype: dict[str, object]
    """
    steps = _jobs("ci.yml")["check"]["steps"]
    assert isinstance(steps, list)
    found = [step for step in steps if isinstance(env := step.get("env"), dict) and "STATIC_RESULT" in env]
    assert len(found) == 1, "check has no step reading static's result"
    step: dict[str, object] = found[0]
    assert step["env"] == {"STATIC_RESULT": "${{ needs.static.result }}"}
    assert steps.index(step) > 0, "the unit verdict stays check's first step"
    assert step.get("if") == "always()", "static's result must be read whatever the unit verdict ended"
    return step


#: static's job result -> check's static step green
_STATIC_RESULTS = [
    pytest.param("success", True, id="static-passed"),
    pytest.param("failure", False, id="static-failed"),
    pytest.param("cancelled", False, id="static-cancelled"),
    pytest.param("skipped", False, id="static-skipped"),
    pytest.param("", False, id="static-no-result"),
]


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is bash; none on this host")
@pytest.mark.parametrize(("result", "green"), _STATIC_RESULTS)
def test_check_is_red_unless_static_succeeded(result: str, green: bool, tmp_path: Path) -> None:
    """runs ``check``'s static step: only ``success`` passes. A doc-only PR's ``static`` skips its steps and
    succeeds, as the unit jobs do; a ``skipped`` job means the run broke before it, never a pass.

    :param result: static's job result
    :ptype result: str
    :param green: whether the step must pass
    :ptype green: bool
    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = str(_static_step()["run"])
    done = subprocess.run(
        ["bash", "-e", "-c", run],
        env={"PATH": "/usr/bin:/bin", "STATIC_RESULT": result},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (done.returncode == 0) is green, done.stdout + done.stderr
    if not green:
        assert "::error title=static::" in done.stdout and f"finished '{result or 'not run'}'" in done.stdout


def _release_unit_steps() -> list[dict[str, object]]:
    """Return release.yml's ``unit`` job steps.

    :return: the steps
    :rtype: list[dict[str, object]]
    """
    steps = _jobs("release.yml")["unit"]["steps"]
    assert isinstance(steps, list)
    return steps


def test_the_release_runs_both_suites_on_the_pool_and_no_shards() -> None:
    """release.yml's ``unit`` runs the unit suite, then the loop_timing suite, on the pool, as the release's ref.

    No matrix, no ``ci-unit-tests.sh`` (no shards, no serial run on a GitHub runner), no cache, no browser
    install: the pool's image carries the browser. The loop_timing run follows whatever the unit run ended.
    """
    unit = _jobs("release.yml")["unit"]
    assert "strategy" not in unit, "release.yml's unit job must not be a shard matrix"
    assert _needs(unit) == ["tag-on-main"]
    steps = _release_unit_steps()
    runs = [str(step.get("run", "")).strip() for step in steps]
    assert not [run for run in runs if "ci-unit-tests.sh" in run or "playwright" in run], runs
    assert not [step for step in steps if str(step.get("uses", "")).startswith("actions/cache")]
    pool = [step for step in steps if str(step.get("run", "")).strip() == "./scripts/ci-unit-pool.sh run"]
    timing = [step for step in steps if str(step.get("run", "")).strip() == "./scripts/ci-unit-pool.sh run loop_timing"]
    assert len(pool) == 1 and len(timing) == 1, runs
    assert steps.index(pool[0]) < steps.index(timing[0])
    assert timing[0].get("if") == "!cancelled()", "the loop_timing suite must run whatever the unit suite ended"
    for step in (pool[0], timing[0]):
        env = step["env"]
        assert isinstance(env, dict)
        assert env["TESTAMENT_KEY"] == "${{ secrets.TESTAMENT_KEY }}"
        assert env["TESTAMENT_COORDINATOR"] == "${{ vars.TESTAMENT_COORDINATOR }}"
        assert env["TESTAMENT_BRANCH"] == "${{ github.ref_name }}"
        assert "TESTAMENT_CONSOLE" in env and "OUT" in env
    checkout = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkout) == 1
    assert checkout[0]["with"] == {"persist-credentials": False, "fetch-depth": 0}


def _release_verdict_step() -> dict[str, object]:
    """Return release.yml's ``unit`` step that turns both suites' outcomes into the job's verdict.

    :return: the step
    :rtype: dict[str, object]
    """
    steps = _release_unit_steps()
    pool = next(step for step in steps if str(step.get("run", "")).strip() == "./scripts/ci-unit-pool.sh run")
    timing = next(
        step for step in steps if str(step.get("run", "")).strip() == "./scripts/ci-unit-pool.sh run loop_timing"
    )
    found = [step for step in steps if isinstance(env := step.get("env"), dict) and "UNIT_OUTCOME" in env]
    assert len(found) == 1, "release.yml's unit job has no step reading both suites' outcomes"
    step = found[0]
    assert steps.index(step) > steps.index(timing)
    assert step.get("if") == "!cancelled()", "the verdict must be read whatever the suites ended"
    assert step["env"] == {
        "UNIT_OUTCOME": f"${{{{ steps.{pool['id']}.outputs.outcome }}}}",
        "UNIT_WHY": f"${{{{ steps.{pool['id']}.outputs.why }}}}",
        "TIMING_OUTCOME": f"${{{{ steps.{timing['id']}.outputs.outcome }}}}",
        "TIMING_WHY": f"${{{{ steps.{timing['id']}.outputs.why }}}}",
    }
    return step


#: (the unit suite's outcome, the loop_timing suite's) -> the release's unit job green
_RELEASE_VERDICTS = [
    pytest.param("passed", "passed", True, id="both-passed"),
    pytest.param("failed", "passed", False, id="unit-failed"),
    pytest.param("passed", "failed", False, id="timing-failed"),
    pytest.param("unreachable", "passed", False, id="unit-no-verdict"),
    pytest.param("passed", "unreachable", False, id="timing-no-verdict"),
    pytest.param("unreachable", "unreachable", False, id="pool-down"),
    pytest.param("passed", "", False, id="timing-never-ran"),
    pytest.param("", "passed", False, id="unit-never-ran"),
]


@pytest.mark.skipif(shutil.which("bash") is None, reason="the workflow step is bash; none on this host")
@pytest.mark.parametrize(("unit", "timing", "green"), _RELEASE_VERDICTS)
def test_a_release_needs_a_verdict_from_both_suites(unit: str, timing: str, green: bool, tmp_path: Path) -> None:
    """runs the release's verdict step: green only when both suites passed on the pool.

    ``ci-unit-pool.sh`` exits 0 for ``unreachable`` (CI falls back then); a release refuses it and says to
    re-run when the pool answers, rather than falling back to a shared runner.

    :param unit: the unit suite's outcome
    :ptype unit: str
    :param timing: the loop_timing suite's outcome
    :ptype timing: str
    :param green: whether the step must pass
    :ptype green: bool
    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    run = str(_release_verdict_step()["run"])
    summary = tmp_path / "summary"
    summary.write_text("")
    result = subprocess.run(
        ["bash", "-e", "-c", run],
        env={
            "PATH": "/usr/bin:/bin",
            "GITHUB_STEP_SUMMARY": str(summary),
            "UNIT_OUTCOME": unit,
            "UNIT_WHY": "runners_loaded: no quiet runner" if unit == "unreachable" else "",
            "TIMING_OUTCOME": timing,
            "TIMING_WHY": "runners_loaded: no quiet runner" if timing == "unreachable" else "",
        },
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    assert (result.returncode == 0) is green, result.stdout + result.stderr
    said = summary.read_text()
    assert "### unit" in said and "### loop_timing" in said, said
    if "unreachable" in (unit, timing):
        assert (
            "the pool gave no verdict (runners_loaded: no quiet runner); a release does not fall back to a shared "
            "runner: re-run when the pool answers"
        ) in result.stdout
    if not green:
        assert "::error title=" in result.stdout


def test_the_release_build_waits_for_check() -> None:
    """``build`` publishes nothing until ``check`` -- and through it every shard -- passed."""
    assert "check" in _needs(_jobs("release.yml")["build"])


#: the API-growth gate's test module, whose ``REPUBLISH_ENV`` names the variable a republish sets
_GROWTH_GATE = "tests/enforcement/test_api_growth_requires_a_minor_bump.py"


def test_a_republish_judges_the_released_version_before_it_builds() -> None:
    """``build`` runs the API-growth gate with the republish variable on a dispatch, before ``uv build``.

    A dispatch publishes an already-tagged version again from main's tree, and only this step judges growth under that
    version (owner ruling 2026-12-31): fails if the step goes, runs on another event, sets another variable, runs
    another file, comes after the build, or if the checkout cannot see the tag it compares against.
    """
    spec = importlib.util.spec_from_file_location("growth_gate", _REPO_ROOT / _GROWTH_GATE)
    assert spec is not None and spec.loader is not None
    gate = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(gate)
    steps: list[dict[str, Any]] = _jobs("release.yml")["build"]["steps"]  # type: ignore[assignment]
    (checkout,) = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert checkout["with"]["fetch-depth"] == 0, "the gate compares against the tag: the checkout needs the history"
    (judge,) = [step for step in steps if gate.REPUBLISH_ENV in step.get("env", {})]
    assert judge["if"] == "github.event_name == 'workflow_dispatch'"
    assert judge["env"][gate.REPUBLISH_ENV] == "1"
    assert judge["run"].split() == [
        "uv",
        "run",
        "--frozen",
        "pytest",
        "-p",
        "no:cacheprovider",
        "-m",
        "release_tags",
        _GROWTH_GATE,
    ]
    (build,) = [step for step in steps if str(step.get("run", "")).startswith("uv build")]
    assert steps.index(checkout) < steps.index(judge) < steps.index(build)
