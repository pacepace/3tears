"""Enforcement: the YugabyteDB suites run on the pool on a merge and nightly, and never decide ``check``.

The per-merge gate leaves ``integration_yugabyte`` and ``integration_yugabyte_timing`` out (a full run costs about
three times the unit suite). No push to a pull request starts them (owner ruling 2026-12-23). They run in three
places:

- ``scripts/check-all.sh --boundary``, on the author's side, before a pull request into develop or main;
- ``yugabyte-on-merge.yml``, on a merge into develop or main (a push to either);
- ``yugabyte-nightly.yml``, over develop and evals/main every night, less a commit both suites already gave a verdict
  (owner ruling 2026-12-31).

Both workflows run ``scripts/ci-unit-pool.sh run integration_yugabyte`` and then ``run integration_yugabyte_timing``
whatever the first ended. Neither is part of ``check``'s verdict: GitHub's runners have no YugabyteDB, so nothing
stands in when the pool cannot take the run. The key reaches each only for that workflow's own trigger.
tests/test_ci_unit_pool_script.py pins the script's runs.
"""

from __future__ import annotations

import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
_RUNS = (
    "./scripts/ci-unit-pool.sh run integration_yugabyte",
    "./scripts/ci-unit-pool.sh run integration_yugabyte_timing",
)
_VERDICT_DIR = "${{ runner.temp }}/yugabyte-verdict"
_THIS_RUN = "${{ github.run_id }}-${{ github.run_attempt }}"
_UNTESTED = "steps.tested.outputs.cache-matched-key == ''"


def _load(name: str) -> dict[Any, Any]:
    """Parse one workflow file.

    :param name: the file name under .github/workflows
    :ptype name: str
    :return: the parsed workflow
    :rtype: dict[Any, Any]
    """
    workflow = yaml.safe_load((_WORKFLOWS / name).read_text())
    assert isinstance(workflow, dict), name
    return workflow


def _suite_steps(job: dict[str, Any]) -> list[dict[str, Any]]:
    """The job's two suite steps, in order, after checking it runs each once and the second whatever the first ended.

    :param job: the job mapping
    :ptype job: dict[str, Any]
    :return: the YugabyteDB suite step and its timing suite step
    :rtype: list[dict[str, Any]]
    """
    steps = job["steps"]
    found = [[step for step in steps if str(step.get("run", "")).strip() == run] for run in _RUNS]
    assert [len(each) for each in found] == [1, 1], f"each of {_RUNS} must run in exactly one step"
    suite, timing = found[0][0], found[1][0]
    assert steps.index(suite) < steps.index(timing)
    assert str(timing.get("if", "")).startswith("!cancelled()"), "the timing suite runs whatever the suite ended"
    for step in (suite, timing):
        env = step["env"]
        assert env["TESTAMENT_COORDINATOR"] == "${{ vars.TESTAMENT_COORDINATOR }}"
        assert "TESTAMENT_CONSOLE" in env and "OUT" in env and "TESTAMENT_BRANCH" in env
    assert suite["env"] == timing["env"]
    return [suite, timing]


def _note_step(job: dict[str, Any], commit: str) -> dict[str, Any]:
    """The step that notes a commit's verdict, after checking when it runs and that its note is saved for the commit.

    :param job: the job mapping
    :ptype job: dict[str, Any]
    :param commit: the expression naming the commit the job tested
    :ptype commit: str
    :return: the note step
    :rtype: dict[str, Any]
    """
    steps: list[dict[str, Any]] = job["steps"]
    (note,) = [step for step in steps if step.get("id") == "note"]
    (save,) = [step for step in steps if str(step.get("uses", "")).startswith("actions/cache/save@")]
    timing = _suite_steps(job)[1]
    assert steps.index(timing) < steps.index(note) < steps.index(save)
    # `unreachable`, and a step that ended before it wrote an outcome, are no verdict: the commit was not measured
    assert " ".join(note["if"].split()) == (
        '!cancelled() && contains(fromJSON(\'["passed","failed"]\'), steps.yugabyte.outputs.outcome)'
        ' && contains(fromJSON(\'["passed","failed"]\'), steps.yugabyte_timing.outputs.outcome)'
    )
    assert note["env"]["SUITE"] == "${{ steps.yugabyte.outputs.outcome }}"
    assert note["env"]["TIMING"] == "${{ steps.yugabyte_timing.outputs.outcome }}"
    assert save["if"] == "!cancelled() && steps.note.outcome == 'success'", "a red run's verdict is saved too"
    assert save["with"] == {"path": _VERDICT_DIR, "key": f"yugabyte-verdict-{commit}-{_THIS_RUN}"}
    return note


def _run_step(step: dict[str, Any], env: dict[str, str], temp: Path) -> subprocess.CompletedProcess[str]:
    """Run a step's own script as GitHub does (``bash -e``), its expressions replaced by ``env``.

    :param step: the step mapping
    :ptype step: dict[str, Any]
    :param env: a value for each name in the step's ``env``
    :ptype env: dict[str, str]
    :param temp: the directory that stands for ``RUNNER_TEMP``
    :ptype temp: Path
    :return: the finished process
    :rtype: subprocess.CompletedProcess[str]
    """
    assert set(env) == set(step["env"])
    runner = {"PATH": "/usr/bin:/bin", "RUNNER_TEMP": str(temp), "GITHUB_STEP_SUMMARY": str(temp / "summary.md")}
    return subprocess.run(
        ["bash", "-e", "-c", step["run"]], env=runner | env, capture_output=True, text=True, check=False, timeout=30
    )


def test_no_ci_job_runs_a_yugabyte_suite() -> None:
    """``ci.yml``, which every push to a pull request starts, runs neither suite.

    Fails if ci.yml gains a ``yugabyte`` job again, or a step in any of its jobs whose ``run`` names
    ``integration_yugabyte``.

    :return: nothing
    :rtype: None
    """
    jobs = _load("ci.yml")["jobs"]
    assert "yugabyte" not in jobs
    running = [
        name
        for name, job in jobs.items()
        if any("integration_yugabyte" in str(step.get("run", "")) for step in job.get("steps", []))
    ]
    assert not running, f"ci.yml jobs {running} run a YugabyteDB suite, which a pull request would start"


def test_a_merge_into_develop_or_main_runs_both_suites_on_the_pool() -> None:
    """``yugabyte-on-merge.yml``: a push to develop or main alone, over the pushed commit.

    Fails if it gains another trigger (a ``pull_request`` one among them) or branch, checks out anything but the
    pushed commit with its history, drops or reorders a suite, hands the key to another event, lets two code
    merges into one branch each keep a run, runs a suite for a merge the shared classifier calls documentation only,
    or lets such a merge into the suites' concurrency group, where it would cancel the run of the code merge before it
    and run nothing in its place.

    :return: nothing
    :rtype: None
    """
    workflow = _load("yugabyte-on-merge.yml")
    # YAML 1.1 reads the bare key `on` as the boolean true
    triggers = workflow.get("on", workflow.get(True))
    assert triggers is not None, "yugabyte-on-merge.yml declares no trigger"
    assert set(triggers) == {"push"}, triggers
    assert triggers["push"] == {"branches": ["develop", "main"]}
    assert "concurrency" not in workflow, "the group is the suite job's: a skipped merge must not be in it"
    assert set(workflow["jobs"]) == {"scope", "yugabyte"}
    # a merge that changed only documentation skips both suites, by the classifier every ci.yml job uses, fed the
    # branch's head before the push (tests/enforcement/test_ci_doc_only_skip.py runs the script itself)
    scope = workflow["jobs"]["scope"]
    assert "concurrency" not in scope and "if" not in scope
    assert scope["outputs"] == {"needed": "${{ steps.scope.outputs.needed }}"}
    (decides,) = [step for step in scope["steps"] if step.get("id") == "scope"]
    assert str(decides["run"]).strip() == "./scripts/ci-scope.sh"
    assert decides["env"] == {"EVENT_NAME": "merge", "BASE_SHA": "${{ github.event.before }}"}
    (diffed,) = [step for step in scope["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert diffed["with"]["fetch-depth"] == 0, "the classifier diffs against the head before the push"
    job = workflow["jobs"]["yugabyte"]
    assert job["needs"] in ("scope", ["scope"])
    assert job["if"] == "needs.scope.outputs.needed == 'true' && vars.TESTAMENT_CI != 'off'", (
        "TESTAMENT_CI=off keeps every CI run off the pool, and a documentation-only merge runs nothing"
    )
    # only merges that run the suites share a group: one that skips would cancel the run before it and replace it
    # with nothing
    assert job["concurrency"] == {
        "group": "yugabyte-on-merge-${{ github.ref }}-${{ needs.scope.outputs.needed }}",
        "cancel-in-progress": True,
    }
    checkouts = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1 and "ref" not in checkouts[0]["with"], "a push checks out the pushed commit"
    assert checkouts[0]["with"]["fetch-depth"] == 0
    suite, timing = _suite_steps(job)
    assert suite["env"]["TESTAMENT_KEY"] == "${{ github.event_name == 'push' && secrets.TESTAMENT_KEY || '' }}"
    assert suite["env"]["TESTAMENT_BRANCH"] == "${{ github.ref_name }}"
    assert "if" not in suite and timing.get("if") == "!cancelled()"
    _note_step(job, "${{ github.sha }}")


def test_the_yugabyte_job_is_never_part_of_checks_verdict() -> None:
    """``check`` (the required status) neither needs nor reads it: a pool that cannot take the run has no fallback.

    Fails if ``check`` needs a ``yugabyte`` job or reads its result.

    :return: nothing
    :rtype: None
    """
    check = _load("ci.yml")["jobs"]["check"]
    assert "yugabyte" not in check["needs"]
    assert "needs.yugabyte" not in yaml.safe_dump(check)


def test_the_nightly_runs_both_suites_over_develop_and_evals_main() -> None:
    """``yugabyte-nightly.yml``: a schedule alone, one matrix entry a ref, each checked out by name.

    A schedule runs against the default branch, so a ref that is not checked out explicitly would be tested as
    develop. The key is stated per event (the schedule), so a trigger added later does not inherit it unexamined.

    :return: nothing
    :rtype: None
    """
    workflow = _load("yugabyte-nightly.yml")
    # YAML 1.1 reads the bare key `on` as the boolean true
    triggers = workflow.get("on", workflow.get(True))
    assert triggers is not None, "yugabyte-nightly.yml declares no trigger"
    assert set(triggers) == {"schedule"} and triggers["schedule"], triggers
    (job,) = workflow["jobs"].values()
    assert job["if"] == "vars.TESTAMENT_CI != 'off'", "TESTAMENT_CI=off keeps every CI run off the pool"
    strategy = job["strategy"]
    assert strategy["fail-fast"] is False, "one ref's failure must not cancel the other's run"
    refs = [entry["ref"] for entry in strategy["matrix"]["include"]]
    assert sorted(refs) == ["develop", "evals/main"]
    artifacts = [entry["artifact"] for entry in strategy["matrix"]["include"]]
    assert len(set(artifacts)) == len(artifacts) and not [name for name in artifacts if "/" in name], artifacts
    checkouts = [step for step in job["steps"] if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert len(checkouts) == 1 and checkouts[0]["with"]["ref"] == "${{ matrix.ref }}"
    assert checkouts[0]["with"]["fetch-depth"] == 0
    suite, timing = _suite_steps(job)
    assert suite["env"]["TESTAMENT_KEY"] == "${{ github.event_name == 'schedule' && secrets.TESTAMENT_KEY || '' }}"
    assert suite["env"]["TESTAMENT_BRANCH"] == "${{ matrix.ref }}"
    # both suites run unless the commit already has a verdict, which is looked for before either
    assert suite.get("if") == _UNTESTED
    assert timing.get("if") == f"!cancelled() && {_UNTESTED}"


def test_the_nightly_looks_for_a_verdict_on_the_commit_it_checked_out() -> None:
    """The nightly reads the newest verdict noted for the ref's commit, by either workflow, before it runs a suite.

    Fails if the lookup names anything but the checked-out commit (a schedule's ``github.sha`` is develop's), if the
    two workflows note a verdict differently, or if a re-run by hand stops running the suites, which would leave a red
    that was the pool's fault standing until the branch moved.

    :return: nothing
    :rtype: None
    """
    (job,) = _load("yugabyte-nightly.yml")["jobs"].values()
    commit = "${{ steps.checkout.outputs.commit }}"
    steps = job["steps"]
    (checkout,) = [step for step in steps if str(step.get("uses", "")).startswith("actions/checkout@")]
    assert checkout["id"] == "checkout"
    (tested,) = [step for step in steps if step.get("id") == "tested"]
    assert tested["uses"].startswith("actions/cache/restore@")
    assert tested["if"] == "github.run_attempt == 1"
    assert tested["with"] == {
        "path": _VERDICT_DIR,
        "key": f"yugabyte-verdict-{commit}-{_THIS_RUN}",
        "restore-keys": f"yugabyte-verdict-{commit}-",
    }
    assert steps.index(checkout) < steps.index(tested) < steps.index(_suite_steps(job)[0])
    merged = _note_step(_load("yugabyte-on-merge.yml")["jobs"]["yugabyte"], "${{ github.sha }}")
    assert _note_step(job, commit) == merged


@pytest.mark.parametrize(
    ("suite", "timing", "green"),
    [("passed", "passed", True), ("failed", "passed", False), ("passed", "failed", False)],
)
def test_a_night_not_run_again_reports_the_verdict_the_commit_has(
    suite: str, timing: str, green: bool, tmp_path: Path
) -> None:
    """The nightly's report step reads what the merge run's note step wrote: red stays red, and the run is named.

    :param suite: how the suite ended
    :ptype suite: str
    :param timing: how its speed tests ended
    :ptype timing: str
    :param green: whether the night is green
    :ptype green: bool
    :param tmp_path: stands for the runner's temporary directory
    :ptype tmp_path: Path
    :return: nothing
    :rtype: None
    """
    url = "https://github.com/pacepace/3tears/actions/runs/1"
    note = _note_step(_load("yugabyte-on-merge.yml")["jobs"]["yugabyte"], "${{ github.sha }}")
    noted = _run_step(note, {"SUITE": suite, "TIMING": timing, "RUN_URL": url}, tmp_path)
    assert noted.returncode == 0, noted.stderr
    (job,) = _load("yugabyte-nightly.yml")["jobs"].values()
    (report,) = [step for step in job["steps"] if step.get("if") == "steps.tested.outputs.cache-matched-key != ''"]
    said = _run_step(report, {"COMMIT": "abc123"}, tmp_path)
    assert (said.returncode == 0) is green, said.stderr
    summary = (tmp_path / "summary.md").read_text()
    assert f"abc123 already has a finished run (integration {suite}, speed tests {timing}): {url}" in summary
    assert summary.strip() in said.stdout, "the run's page says it as an annotation too"
