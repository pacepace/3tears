"""Enforcement: the YugabyteDB suites run on the pool on a merge and nightly, and never decide ``check``.

The per-merge gate leaves ``integration_yugabyte`` and ``integration_yugabyte_timing`` out (a full run costs about
three times the unit suite). No push to a pull request starts them (owner ruling 2026-12-23). They run in three
places:

- ``scripts/check-all.sh --boundary``, on the author's side, before a pull request into develop or main;
- ``yugabyte-on-merge.yml``, on a merge into develop or main (a push to either);
- ``yugabyte-nightly.yml``, over develop and evals/main every night.

Both workflows run ``scripts/ci-unit-pool.sh run integration_yugabyte`` and then ``run integration_yugabyte_timing``
whatever the first ended. Neither is part of ``check``'s verdict: GitHub's runners have no YugabyteDB, so nothing
stands in when the pool cannot take the run. The key reaches each only for that workflow's own trigger.
tests/test_ci_unit_pool_script.py pins the script's runs.
"""

from __future__ import annotations

from pathlib import Path
from typing import Any

import yaml

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
_RUNS = (
    "./scripts/ci-unit-pool.sh run integration_yugabyte",
    "./scripts/ci-unit-pool.sh run integration_yugabyte_timing",
)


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
    assert timing.get("if") == "!cancelled()"
