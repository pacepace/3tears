"""CI cancels a run that a newer run of the same ref supersedes, and nothing else.

Two merges into develop seconds apart each ran the whole suite (2026-11-12): a fresh, uncached unit run
on the testament pool apiece, though only the newer head's result is ever read. ``ci.yml``'s workflow-level
``concurrency`` cancels the older run of the same event and ref. Its group must name both, so that runs
of different refs, or a PR run and a develop push, never cancel each other: a cancelled required check
on another PR would block it.

A pull request that closes supersedes its own runs too: ``cancel-closed.yml`` starts then, in that pull request's group.
"""

from __future__ import annotations

from pathlib import Path

import yaml

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"
_CI = _WORKFLOWS / "ci.yml"
_CLOSED = _WORKFLOWS / "cancel-closed.yml"


def test_a_newer_run_of_the_same_ref_cancels_the_older() -> None:
    """the workflow's concurrency group is per event and ref, and cancels the run in progress.

    :return: nothing
    :rtype: None
    """
    workflow = yaml.safe_load(_CI.read_text())
    concurrency = workflow["concurrency"]
    assert concurrency["cancel-in-progress"] is True
    group = concurrency["group"]
    assert "${{ github.ref }}" in group and "${{ github.event_name }}" in group, group


def test_a_closed_pull_request_cancels_its_own_ci_and_no_other() -> None:
    """``cancel-closed.yml`` runs when a pull request CI covers closes, in exactly the group ``ci.yml`` gave that pull
    request. Flips if either group's spelling drifts from the other, which would cancel nothing and say so nowhere.

    :return: nothing
    :rtype: None
    """
    ci, closed = yaml.safe_load(_CI.read_text()), yaml.safe_load(_CLOSED.read_text())
    # YAML reads the key `on` as true
    assert closed[True]["pull_request"]["types"] == ["closed"]
    assert closed[True]["pull_request"]["branches"] == ci[True]["pull_request"]["branches"]
    assert closed["concurrency"]["cancel-in-progress"] is True
    of_the_pull_request = (
        ci["concurrency"]["group"]
        .replace("${{ github.event_name }}", "pull_request")
        .replace("${{ github.ref }}", "refs/pull/${{ github.event.pull_request.number }}/merge")
    )
    assert closed["concurrency"]["group"] == of_the_pull_request
