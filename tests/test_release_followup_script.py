"""behavioural tests for ``scripts/release-followup.sh``: the release's existence, then the back-merge PR.

After a tag's run publishes, the script confirms the tag is on the remote and its GitHub Release exists with an asset,
then opens the PR from ``main`` into ``develop`` (or comments the tag on the one already open). ``release.yml`` runs it
with ``--verify-only``, which checks and names the next command; the releaser runs it bare from their own checkout,
so the PR is theirs and its CI runs (owner ruling 2026-12-18). It never merges.

``git`` and ``gh`` are stand-ins on ``PATH`` that serve canned answers and record each call, so nothing here reaches
GitHub or a remote.

    ./scripts/test.sh tests/test_release_followup_script.py
"""

from __future__ import annotations

import os
import shutil
import subprocess
from dataclasses import dataclass
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "release-followup.sh"
_ATTRIBUTION = _REPO_ROOT / "scripts" / "check-attribution.sh"
_TAG = "v1.2.3"

#: ``git ls-remote`` prints the canned remote tags; nothing else is served
_GIT = """#!/bin/sh
printf '%s\\n' "$*" >> "$STAGE/git.calls"
[ "$1" = "ls-remote" ] && cat "$STAGE/ls-remote.out"
exit 0
"""

#: each call's argv, NUL-separated, in its own file; release view and pr list answer from canned files
_GH = """#!/bin/sh
n=$(( $(cat "$STAGE/gh.count" 2>/dev/null || echo 0) + 1 ))
echo "$n" > "$STAGE/gh.count"
printf '%s\\0' "$@" > "$STAGE/gh.call.$n"
case "$1 $2" in
    "release view") [ -f "$STAGE/release.missing" ] && { echo "release not found" >&2; exit 1; }; cat "$STAGE/assets" ;;
    "pr list") cat "$STAGE/open-pr" ;;
esac
exit 0
"""

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="release-followup.sh is bash")


@dataclass(frozen=True)
class _Run:
    """what one invocation did.

    :param returncode: the script's exit status
    :ptype returncode: int
    :param stdout: what it printed (annotations among it)
    :ptype stdout: str
    :param stderr: what it printed to stderr
    :ptype stderr: str
    :param gh: each ``gh`` call's argv, in order
    :ptype gh: list[list[str]]
    :param summary: what it wrote to ``$GITHUB_STEP_SUMMARY``
    :ptype summary: str
    """

    returncode: int
    stdout: str
    stderr: str
    gh: list[list[str]]
    summary: str

    def writes(self) -> list[list[str]]:
        """the ``gh`` calls that change something: every call but the reads.

        :return: those calls
        :rtype: list[list[str]]
        """
        return [call for call in self.gh if call[:2] not in (["release", "view"], ["pr", "list"])]


@pytest.fixture
def stage(tmp_path: Path) -> Path:
    """a stage holding the stand-ins and their canned answers: the tag is on the remote, the Release has assets.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: the stage
    :rtype: Path
    """
    bin_dir = tmp_path / "bin"
    bin_dir.mkdir()
    for name, body in (("git", _GIT), ("gh", _GH)):
        (bin_dir / name).write_text(body)
        (bin_dir / name).chmod(0o755)
    (tmp_path / "ls-remote.out").write_text(f"0123456789abcdef0123456789abcdef01234567\trefs/tags/{_TAG}\n")
    (tmp_path / "assets").write_text("68\n")
    (tmp_path / "open-pr").write_text("")
    return tmp_path


def _run(stage: Path, *args: str, actions: bool = False) -> _Run:
    """runs the script against the stage.

    :param stage: the stage
    :ptype stage: Path
    :param args: the script's arguments
    :ptype args: str
    :param actions: whether to run as a GitHub Actions step (``GITHUB_ACTIONS``, a step summary)
    :ptype actions: bool
    :return: what it did
    :rtype: _Run
    """
    summary = stage / "summary.md"
    env = {
        "PATH": f"{stage / 'bin'}{os.pathsep}{os.environ['PATH']}",
        "STAGE": str(stage),
        "HOME": str(stage),
        **({"GITHUB_ACTIONS": "true", "GITHUB_STEP_SUMMARY": str(summary)} if actions else {}),
    }
    done = subprocess.run(["bash", str(_SCRIPT), *args], capture_output=True, text=True, env=env, check=False)
    calls = sorted(stage.glob("gh.call.*"), key=lambda path: int(path.suffix[1:]))
    gh = [path.read_text().split("\0")[:-1] for path in calls]
    return _Run(done.returncode, done.stdout, done.stderr, gh, summary.read_text() if summary.exists() else "")


def _no_merge(run: _Run) -> None:
    """no recorded ``gh`` call merges anything.

    :param run: one invocation
    :ptype run: _Run
    :return: nothing
    :rtype: None
    """
    assert all("merge" not in call for call in run.gh), run.gh


class TestTheChecks:
    """a release that is not all there is a failure naming what is missing, and nothing is opened."""

    def test_a_tag_not_on_the_remote(self, stage: Path) -> None:
        """
        the tag must have been pushed.

        :param stage: the stage
        :ptype stage: Path
        :return: nothing
        :rtype: None
        """
        (stage / "ls-remote.out").write_text("")
        run = _run(stage, _TAG)
        assert run.returncode == 1
        assert f"{_TAG} is not a tag on the remote" in run.stderr
        assert run.gh == []

    def test_a_missing_release(self, stage: Path) -> None:
        """
        the Release ``github-release`` makes must exist, and the failure says where to look.

        :param stage: the stage
        :ptype stage: Path
        :return: nothing
        :rtype: None
        """
        (stage / "release.missing").write_text("")
        run = _run(stage, _TAG, "--verify-only", actions=True)
        assert run.returncode == 1
        assert f"{_TAG} has no GitHub Release" in run.stderr and "github-release" in run.stderr
        assert f"::error::{_TAG} has no GitHub Release" in run.stdout
        assert run.writes() == []
        _no_merge(run)

    def test_a_release_with_no_asset(self, stage: Path) -> None:
        """
        a Release without the distributions is not the release.

        :param stage: the stage
        :ptype stage: Path
        :return: nothing
        :rtype: None
        """
        (stage / "assets").write_text("0\n")
        run = _run(stage, _TAG)
        assert run.returncode == 1 and "carries no asset" in run.stderr
        assert run.writes() == []

    @pytest.mark.parametrize("args", [[], ["v1.2"], [_TAG, "--merge"], [_TAG, "--dry-run", "extra"]])
    def test_a_wrong_invocation(self, stage: Path, args: list[str]) -> None:
        """
        a missing or malformed tag, or an unknown flag, is a usage error that calls nothing.

        :param stage: the stage
        :ptype stage: Path
        :param args: the arguments
        :ptype args: list[str]
        :return: nothing
        :rtype: None
        """
        run = _run(stage, *args)
        assert run.returncode == 2 and "usage:" in run.stderr
        assert run.gh == []


class TestTheBackMergePR:
    """run bare, it opens the PR or notes the tag on the open one; it never merges."""

    def test_no_open_pr_opens_one_from_main_into_develop(self, stage: Path, tmp_path: Path) -> None:
        """
        ``gh pr create --base develop --head main``, with a body that credits no agent.

        :param stage: the stage
        :ptype stage: Path
        :param tmp_path: pytest's per-test directory
        :ptype tmp_path: Path
        :return: nothing
        :rtype: None
        """
        run = _run(stage, _TAG)
        assert run.returncode == 0, run.stderr
        [create] = run.writes()
        assert create[:2] == ["pr", "create"]
        assert create[create.index("--base") + 1] == "develop" and create[create.index("--head") + 1] == "main"
        assert create[create.index("--title") + 1] == f"Merge main ({_TAG}) into develop"
        body = create[create.index("--body") + 1]
        assert _TAG in body
        message = tmp_path / "body.txt"
        message.write_text(body)
        checked = subprocess.run(
            ["bash", str(_ATTRIBUTION), "--message", str(message)], capture_output=True, check=False
        )
        assert checked.returncode == 0, checked.stderr
        _no_merge(run)

    def test_an_open_pr_gets_a_comment_not_a_second_pr(self, stage: Path) -> None:
        """
        one PR from main into develop at a time: the tag is noted on the one open.

        :param stage: the stage
        :ptype stage: Path
        :return: nothing
        :rtype: None
        """
        (stage / "open-pr").write_text("1580\n")
        run = _run(stage, _TAG)
        assert run.returncode == 0, run.stderr
        [comment] = run.writes()
        assert comment[:3] == ["pr", "comment", "1580"] and _TAG in comment[comment.index("--body") + 1]
        _no_merge(run)

    def test_dry_run_prints_the_call_and_makes_none(self, stage: Path) -> None:
        """
        ``--dry-run`` checks, then prints what it would run.

        :param stage: the stage
        :ptype stage: Path
        :return: nothing
        :rtype: None
        """
        run = _run(stage, _TAG, "--dry-run")
        assert run.returncode == 0, run.stderr
        assert run.writes() == []
        assert "would run: gh pr create --base develop --head main" in run.stdout
        _no_merge(run)


class TestVerifyOnly:
    """``release.yml``'s mode: the checks, then the next command for the releaser, and no write at all."""

    @pytest.mark.parametrize(("open_pr", "said"), [("", "opens the PR from main into develop"), ("1582\n", "PR #1582")])
    def test_it_names_the_next_command(self, stage: Path, open_pr: str, said: str) -> None:
        """
        the summary and a notice carry ``scripts/release-followup.sh <tag>``; nothing is opened or commented.

        :param stage: the stage
        :ptype stage: Path
        :param open_pr: the open PR's number, if any
        :ptype open_pr: str
        :param said: what the next step says about it
        :ptype said: str
        :return: nothing
        :rtype: None
        """
        (stage / "open-pr").write_text(open_pr)
        run = _run(stage, _TAG, "--verify-only", actions=True)
        assert run.returncode == 0, run.stderr
        assert run.writes() == []
        assert "::notice::" in run.stdout and said in run.stdout
        assert f"`scripts/release-followup.sh {_TAG}`" in run.summary and said in run.summary
        _no_merge(run)
