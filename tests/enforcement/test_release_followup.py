"""Enforcement: after publishing, ``release.yml`` confirms the release exists and opens and merges no PR.

The ``release-followup`` job runs ``scripts/release-followup.sh <tag> --verify-only`` once PyPI has published: the tag
is on the remote, its GitHub Release exists with an asset, and the job names the next command. The releaser runs that
command from their own checkout to open the PR from ``main`` into ``develop``: a PR a workflow opens with
``GITHUB_TOKEN`` runs no CI, and there is no other token (owner ruling 2026-12-18, "the back-merge PR without a release
token"). So the job reads only, and no workflow line opens or merges a PR: a person merges, with a merge commit.

``tests/test_release_followup_script.py`` runs the script itself.
"""

from __future__ import annotations

import re
from pathlib import Path
from typing import Any

import pytest
import yaml

_WORKFLOWS = Path(__file__).resolve().parents[2] / ".github" / "workflows"

#: a ``gh`` call that opens or merges a pull request
_PR_WRITE = re.compile(r"\bgh\s+pr\s+(create|merge)\b")


def _jobs(name: str) -> dict[str, Any]:
    """one workflow's jobs.

    :param name: the workflow file's name
    :ptype name: str
    :return: its jobs by id
    :rtype: dict[str, Any]
    """
    workflow = yaml.safe_load((_WORKFLOWS / name).read_text())
    assert isinstance(workflow, dict)
    jobs = workflow["jobs"]
    assert isinstance(jobs, dict)
    return jobs


def _followup() -> dict[str, Any]:
    """``release.yml``'s ``release-followup`` job.

    :return: the job
    :rtype: dict[str, Any]
    """
    job = _jobs("release.yml").get("release-followup")
    assert isinstance(job, dict), "release.yml has no release-followup job"
    return job


def test_it_runs_after_publishing_on_tag_pushes_only() -> None:
    """
    after PyPI published, whatever ``github-release`` did, and never on a republish dispatch.

    :return: nothing
    :rtype: None
    """
    job = _followup()
    assert job["needs"] == ["pypi-publish", "github-release"]
    assert job["if"] == ("${{ !cancelled() && github.event_name == 'push' && needs.pypi-publish.result == 'success' }}")


def test_its_token_only_reads() -> None:
    """
    the job's permissions grant nothing writable.

    :return: nothing
    :rtype: None
    """
    permissions = _followup()["permissions"]
    assert isinstance(permissions, dict) and permissions, "the job declares its own permissions"
    assert set(permissions.values()) == {"read"}, permissions
    assert "contents" in permissions


def test_it_runs_the_script_in_verify_only_mode() -> None:
    """
    the job's one script call is ``release-followup.sh <the tag> --verify-only``.

    :return: nothing
    :rtype: None
    """
    runs = [str(step["run"]) for step in _followup()["steps"] if "run" in step]
    assert runs == ['./scripts/release-followup.sh "${GITHUB_REF#refs/tags/}" --verify-only'], runs


@pytest.mark.parametrize("workflow", sorted(path.name for path in _WORKFLOWS.glob("*.y*ml")))
def test_no_workflow_opens_or_merges_a_pr(workflow: str) -> None:
    """
    a workflow's PR would run no CI, and merging is a person's: no ``run:`` line calls ``gh pr create`` or ``gh pr merge``.

    :param workflow: the workflow file's name
    :ptype workflow: str
    :return: nothing
    :rtype: None
    """
    found = [
        f"{job_id}: {line.strip()}"
        for job_id, job in _jobs(workflow).items()
        for step in job.get("steps") or []
        if isinstance(step, dict)
        for line in str(step.get("run", "")).splitlines()
        if _PR_WRITE.search(line)
    ]
    assert not found, found
