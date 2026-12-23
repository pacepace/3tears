"""Enforcement: a tag is pushed, and a release published, only on code whose statistics are certified.

A tag is held to the files the certified claims are counted over (``stats_certificate.COUNTED``, or ``DECIDES`` in a
commit that names no more), as the unit suite holds every build, by ``scripts/check-stats-certificate.py``: run by the release workflow on the commit it publishes, and by
the pre-push hook ``scripts/install-hooks.sh`` installs on every commit a tag is pushed for, since a tag that publishes
nothing (a consumer's pin) starts no workflow and may be on a commit whose suite nobody ran.
"""

from __future__ import annotations

import hashlib
import importlib.util
import json
import shutil
import subprocess
from pathlib import Path
from typing import Any

import pytest
import yaml

from packages.evals.tests import stats_certificate

_REPO_ROOT = Path(__file__).resolve().parents[2]
_SCRIPT = "scripts/check-stats-certificate.py"
_CERTIFICATE = "packages/evals/tests/fixtures/stats_certificate.json"
_STATES = "packages/evals/tests/stats_certificate.py"
_COMMAND = "uv run python packages/evals/scripts/certify_stats.py"


def _run(*args: str, cwd: Path) -> subprocess.CompletedProcess[str]:
    return subprocess.run(args, cwd=cwd, capture_output=True, text=True, check=False)


def _git(repo: Path, *args: str) -> str:
    done = _run("git", "-c", "user.name=t", "-c", "user.email=t@example.invalid", *args, cwd=repo)
    assert done.returncode == 0, done.stderr
    return done.stdout.strip()


def _commit(repo: Path) -> str:
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "--allow-empty", "-m", "c")
    return _git(repo, "rev-parse", "HEAD")


def _certify(repo: Path, **changes: Any) -> None:
    certified = ("a.py", "deep/b.py", "report.py", _STATES)
    files = {path: hashlib.sha256((repo / path).read_bytes()).hexdigest() for path in certified}
    record = "".join(f"{path}\0{files[path]}\n" for path in sorted(files))
    document = {
        "files": files,
        "digest": hashlib.sha256(record.encode()).hexdigest(),
        "claims": [{"id": "one", "holds": True}, {"id": "two", "holds": True}],
        **changes,
    }
    target = repo / _CERTIFICATE
    target.parent.mkdir(parents=True, exist_ok=True)
    target.write_text(json.dumps(document))


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """a repository with four certified files, three of which decide the claims, the check script and the hook installer, all committed."""
    where = tmp_path / "repo"
    (where / "deep").mkdir(parents=True)
    _git(where, "init", "-q", "-b", "main")
    (where / "a.py").write_text("a\n")
    (where / "deep" / "b.py").write_text("b\n")
    (where / "report.py").write_text("r\n")
    (where / _STATES).parent.mkdir(parents=True)
    (where / _STATES).write_text(f'_DEEP = "deep/"\nDECIDES = ("a.py", _DEEP + "b.py", "{_STATES}")\n')
    (where / "scripts").mkdir()
    for script in (_SCRIPT, "scripts/install-hooks.sh", "scripts/check-attribution.sh"):
        shutil.copy2(_REPO_ROOT / script, where / script)
    _certify(where)
    _commit(where)
    return where


def _check(repo: Path, commit: str = "HEAD") -> subprocess.CompletedProcess[str]:
    return _run("python3", _SCRIPT, commit, cwd=repo)


class TestTheCheck:
    def test_a_commit_of_exactly_the_certified_files_passes(self, repo: Path) -> None:
        done = _check(repo)
        assert done.returncode == 0, done.stderr
        assert "2 claims, 3 files" in done.stdout

    @pytest.mark.parametrize("path", ["a.py", "deep/b.py", _STATES])
    def test_a_deciding_file_that_changed_is_named_with_the_command(self, repo: Path, path: str) -> None:
        with (repo / path).open("a") as file:
            file.write("other = 1\n")
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 1 and path in done.stderr and _COMMAND in done.stderr

    def test_only_files_that_decide_nothing_changing_passes(self, repo: Path) -> None:
        """one the certification imported changed, another went, and one it never saw came."""
        (repo / "report.py").write_text("other\n")
        (repo / "new.py").write_text("new\n")
        _commit(repo)
        assert _check(repo).returncode == 0
        (repo / "report.py").unlink()
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 0, done.stderr

    def test_a_deciding_file_never_certified_is_named(self, repo: Path) -> None:
        (repo / _STATES).write_text(f'DECIDES = ("a.py", "deep/b.py", "scripts/new.py", "{_STATES}")\n')
        (repo / "scripts" / "new.py").write_text("new\n")
        _certify(repo)
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 1 and "scripts/new.py (not certified)" in done.stderr

    def test_a_record_of_files_edited_since_it_was_written_is_refused(self, repo: Path) -> None:
        _certify(repo, digest="0" * 64)
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 1 and "not the one it was written with" in done.stderr

    @pytest.mark.parametrize(
        "source",
        ["", "DECIDES = (", "DECIDES = ()\n", "DECIDES = tuple(found())\n", 'DECIDES = (ELSEWHERE + "a.py",)\n'],
    )
    def test_a_list_of_deciding_files_it_cannot_read_is_never_a_pass(self, repo: Path, source: str) -> None:
        (repo / _STATES).write_text(source)
        _certify(repo)
        _commit(repo)
        assert _check(repo).returncode == 2

    def test_a_certificate_with_no_module_to_say_what_decides_it_is_never_a_pass(self, repo: Path) -> None:
        (repo / _STATES).unlink()
        _commit(repo)
        assert _check(repo).returncode == 2

    def test_it_reads_the_list_the_unit_suite_holds_the_certificate_to(self) -> None:
        spec = importlib.util.spec_from_file_location("check_stats_certificate", _REPO_ROOT / _SCRIPT)
        assert spec is not None and spec.loader is not None
        script = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(script)
        assert script.STATES == _STATES
        held = getattr(stats_certificate, "COUNTED", stats_certificate.DECIDES)
        assert script.counted((_REPO_ROOT / _STATES).read_bytes()) == list(held)

    @pytest.mark.parametrize("counted", ["(*DECIDES, *FOR_A_READER)", "DECIDES + FOR_A_READER"])
    def test_a_file_counted_that_decides_nothing_is_held_where_the_commit_names_it(
        self, repo: Path, counted: str
    ) -> None:
        (repo / _STATES).write_text(
            f'DECIDES = ("a.py", "deep/b.py", "{_STATES}")\nFOR_A_READER = ("report.py",)\nCOUNTED = {counted}\n'
        )
        _certify(repo)
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 0 and "2 claims, 4 files" in done.stdout, done.stderr
        (repo / "report.py").write_text("other\n")
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 1 and "    report.py\n" in done.stderr and _COMMAND in done.stderr

    @pytest.mark.parametrize(
        ("source", "unread"),
        [
            ("COUNTED = DECIDES + ELSEWHERE\n", "ELSEWHERE"),
            ("COUNTED = (*DECIDES, *found())\n", "COUNTED"),
            ("if True:\n    COUNTED = DECIDES\n", "COUNTED"),
            ("COUNTED = DECIDES\nCOUNTED += ('report.py',)\n", "COUNTED"),
            ("from elsewhere import COUNTED\n", "COUNTED"),
        ],
    )
    def test_a_list_of_counted_files_it_cannot_read_never_falls_back_to_the_shorter_one(
        self, repo: Path, source: str, unread: str
    ) -> None:
        (repo / _STATES).write_text(f'DECIDES = ("a.py", "{_STATES}")\n{source}')
        _certify(repo)
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 2 and unread in done.stderr

    def test_a_deciding_file_that_is_gone_is_named(self, repo: Path) -> None:
        (repo / "a.py").unlink()
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 1 and "a.py (not in the commit)" in done.stderr

    def test_a_claim_that_does_not_hold_is_named(self, repo: Path) -> None:
        _certify(repo, claims=[{"id": "one", "holds": True}, {"id": "two", "holds": False}])
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 1 and "two" in done.stderr

    def test_it_reads_the_commit_and_never_the_working_tree(self, repo: Path) -> None:
        (repo / "a.py").write_text("uncommitted\n")
        assert _check(repo).returncode == 0
        bad = _commit(repo)
        _git(repo, "checkout", "-q", "HEAD~1")
        assert _check(repo, bad).returncode == 1

    def test_an_annotated_tag_is_read_as_its_commit(self, repo: Path) -> None:
        _git(repo, "tag", "-a", "v1", "-m", "v1")
        assert _check(repo, "v1").returncode == 0

    def test_a_commit_from_before_the_certificate_has_nothing_to_check(self, repo: Path) -> None:
        (repo / _CERTIFICATE).unlink()
        _commit(repo)
        done = _check(repo)
        assert done.returncode == 0 and "nothing to check" in done.stdout

    @pytest.mark.parametrize(
        "broken", ["{", "[]", "{}", '{"files": {}, "claims": []}', '{"files": {"a.py": "x"}, "claims": [{}]}']
    )
    def test_a_certificate_it_cannot_read_is_never_a_pass(self, repo: Path, broken: str) -> None:
        (repo / _CERTIFICATE).write_text(broken)
        _commit(repo)
        assert _check(repo).returncode == 2

    def test_it_checks_the_whole_commit_from_any_directory(self, repo: Path) -> None:
        (repo / "a.py").write_text("other\n")
        _commit(repo)
        done = _run("python3", f"../{_SCRIPT}", "HEAD", cwd=repo / "deep")
        assert done.returncode == 1 and "a.py" in done.stderr

    def test_a_commit_that_does_not_exist_is_never_a_pass(self, repo: Path) -> None:
        assert _check(repo, "nowhere").returncode == 2


class TestTheHook:
    @pytest.fixture
    def pushed(self, repo: Path, tmp_path: Path) -> Path:
        _git(tmp_path, "init", "-q", "--bare", "remote.git")
        _git(repo, "remote", "add", "origin", str(tmp_path / "remote.git"))
        assert _run("./scripts/install-hooks.sh", cwd=repo).returncode == 0
        return repo

    def _push(self, repo: Path, *refs: str) -> subprocess.CompletedProcess[str]:
        return _run("git", "push", "-q", "origin", *refs, cwd=repo)

    def _move(self, repo: Path) -> None:
        (repo / "a.py").write_text("other\n")
        _commit(repo)

    @pytest.mark.parametrize("name", ["v1.2.3", "discodon-search-extract.9", "anything"])
    def test_a_tag_on_code_not_certified_is_refused(self, pushed: Path, name: str) -> None:
        self._move(pushed)
        _git(pushed, "tag", "-a", name, "-m", name)
        done = self._push(pushed, name)
        assert done.returncode != 0 and "a.py" in done.stderr
        assert _git(pushed, "ls-remote", "--tags", "origin") == ""

    def test_a_tag_on_certified_code_is_pushed(self, pushed: Path) -> None:
        _git(pushed, "tag", "v1.2.3")
        assert self._push(pushed, "v1.2.3").returncode == 0

    def test_a_tag_on_code_changed_only_where_nothing_is_decided_is_pushed(self, pushed: Path) -> None:
        (pushed / "report.py").write_text("other\n")
        _commit(pushed)
        _git(pushed, "tag", "v1.2.3")
        done = self._push(pushed, "v1.2.3")
        assert done.returncode == 0, done.stderr

    def test_a_branch_on_code_not_certified_is_pushed(self, pushed: Path) -> None:
        self._move(pushed)
        assert self._push(pushed, "main").returncode == 0

    def test_an_archive_tag_is_pushed(self, pushed: Path) -> None:
        self._move(pushed)
        _git(pushed, "tag", "archive/old")
        assert self._push(pushed, "archive/old").returncode == 0

    def test_deleting_a_tag_is_not_checked(self, pushed: Path) -> None:
        _git(pushed, "tag", "v1")
        assert self._push(pushed, "v1").returncode == 0
        self._move(pushed)
        assert self._push(pushed, ":refs/tags/v1").returncode == 0

    def test_one_bad_tag_among_several_refuses_the_push(self, pushed: Path) -> None:
        _git(pushed, "tag", "good")
        self._move(pushed)
        _git(pushed, "tag", "bad")
        assert self._push(pushed, "good", "bad").returncode != 0
        assert _git(pushed, "ls-remote", "--tags", "origin") == ""

    def test_a_tag_is_judged_by_its_own_commit_s_script_whatever_is_checked_out(self, pushed: Path) -> None:
        self._move(pushed)
        _git(pushed, "tag", "bad")
        _git(pushed, "checkout", "-q", "--orphan", "bare")
        _git(pushed, "rm", "-rfq", ".")
        _commit(pushed)
        assert self._push(pushed, "bad").returncode != 0

    def test_a_commit_from_before_the_check_is_pushed_and_said_so(self, pushed: Path) -> None:
        (pushed / _SCRIPT).unlink()
        _commit(pushed)
        _git(pushed, "tag", "old")
        done = self._push(pushed, "old")
        assert done.returncode == 0 and "not checked" in done.stderr

    def test_a_tag_that_names_no_commit_is_said_to_be_unchecked(self, pushed: Path) -> None:
        _git(pushed, "tag", "blob", _git(pushed, "rev-parse", "HEAD:a.py"))
        done = self._push(pushed, "blob")
        assert done.returncode == 0 and "names no commit" in done.stderr

    def test_a_check_script_that_is_empty_refuses_the_push(self, pushed: Path) -> None:
        (pushed / _SCRIPT).write_text("")
        _commit(pushed)
        _git(pushed, "tag", "bad")
        assert self._push(pushed, "bad").returncode != 0

    def test_a_refused_install_moves_no_hook(self, repo: Path) -> None:
        """a foreign pre-push whose place aside is taken stops the install before the commit-msg hook is moved."""
        hooks = repo / ".git" / "hooks"
        hooks.mkdir(exist_ok=True)
        for name in ("commit-msg.chained", "pre-push.chained"):
            (hooks / name).unlink(missing_ok=True)
        before = {"commit-msg": "#!/bin/sh\nexit 0\n", "pre-push": "#!/bin/sh\n:\n", "pre-push.chained": "#!/bin/sh\n"}
        for name, text in before.items():
            (hooks / name).write_text(text)
            (hooks / name).chmod(0o755)
        done = _run("./scripts/install-hooks.sh", cwd=repo)
        assert done.returncode != 0 and "pre-push" in done.stderr
        assert {name: (hooks / name).read_text() for name in before} == before
        assert not (hooks / "commit-msg.chained").exists()

    def test_a_pre_push_hook_it_did_not_write_still_runs_with_its_input(self, repo: Path, tmp_path: Path) -> None:
        hook = repo / ".git" / "hooks" / "pre-push"
        hook.parent.mkdir(exist_ok=True)
        seen = tmp_path / "seen"
        hook.write_text(f'#!/bin/sh\ncat > "{seen}"\n')
        hook.chmod(0o755)
        _git(tmp_path, "init", "-q", "--bare", "remote.git")
        _git(repo, "remote", "add", "origin", str(tmp_path / "remote.git"))
        for _ in range(2):
            assert _run("./scripts/install-hooks.sh", cwd=repo).returncode == 0
        self._move(repo)
        _git(repo, "tag", "bad")
        assert self._push(repo, "bad").returncode != 0
        assert "refs/tags/bad" in seen.read_text()


def test_the_release_workflow_checks_the_commit_it_publishes() -> None:
    """the job every publish waits for runs the script on the commit, and nothing lets it fail quietly."""
    workflow = yaml.safe_load((_REPO_ROOT / ".github" / "workflows" / "release.yml").read_text())
    steps = workflow["jobs"]["check"]["steps"]
    (step,) = [step for step in steps if _SCRIPT in step.get("run", "")]
    assert step["run"].strip() == f'python3 {_SCRIPT} "$GITHUB_SHA"'
    assert "if" not in step and "continue-on-error" not in step
    assert "check" in workflow["jobs"]["build"]["needs"]
