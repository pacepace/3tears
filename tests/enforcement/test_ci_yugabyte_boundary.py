"""Enforcement: the YugabyteDB suites run on the pool at the boundary, and never decide ``check``.

The per-merge gate leaves ``integration_yugabyte`` and ``integration_yugabyte_timing`` out (a full run costs about
three times the unit suite), so CI runs them where the boundary is: ci.yml's ``yugabyte`` job on a pull request into
develop or main, and ``yugabyte-nightly.yml`` over develop and evals/main. Both run
``scripts/ci-unit-pool.sh run integration_yugabyte`` and then ``run integration_yugabyte_timing`` whatever the first
ended. Neither is part of ``check``'s verdict: GitHub's runners have no YugabyteDB, so nothing stands in when the pool
cannot take the run. The key reaches each only for an event of this repository: a same-repo pull request (through
``route``, which a fork's never passes), and the schedule. tests/test_ci_unit_pool_script.py pins the script's runs.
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
#: the key only for a push or a pull request from a branch of this repo, as every ci.yml pool job has it
_GATED_KEY = (
    "${{ (github.event_name == 'push' || github.event.pull_request.head.repo.full_name == github.repository)"
    " && secrets.TESTAMENT_KEY || '' }}"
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


def test_a_pull_request_into_develop_or_main_runs_both_suites_on_the_pool() -> None:
    """ci.yml's ``yugabyte``: pull requests into develop or main, on the pool route, the key gated as elsewhere.

    :return: nothing
    :rtype: None
    """
    jobs = _load("ci.yml")["jobs"]
    job = jobs["yugabyte"]
    assert job["needs"] in ("route", ["route"])
    assert job["if"] == (
        "github.event_name == 'pull_request' && (github.base_ref == 'develop' || github.base_ref == 'main') "
        "&& needs.route.outputs.pool == 'true'"
    )
    suite, timing = _suite_steps(job)
    assert suite["env"]["TESTAMENT_KEY"] == _GATED_KEY
    assert suite["env"]["TESTAMENT_BRANCH"] == "${{ github.head_ref || github.ref_name }}"
    # a doc-only PR skips them, with the classifier every other job uses (tests/enforcement/test_ci_doc_only_skip.py)
    assert suite.get("if") == "steps.scope.outputs.needed == 'true'"
    assert timing.get("if") == "!cancelled() && steps.scope.outputs.needed == 'true'"


def test_the_yugabyte_job_is_never_part_of_checks_verdict() -> None:
    """``check`` (the required status) neither needs nor reads it: a pool that cannot take the run has no fallback.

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
