"""the release tool against scratch git repositories: every refusal, every edit, every undo.

A refusal must leave the tree AND the index byte-identical; a failure after the
first edit must restore both. Each refusal below is asserted that way, so a
refusal that half-edits is a red test, not a review finding.
"""

from __future__ import annotations

from collections.abc import Callable
from pathlib import Path

import pytest

from packages.enforcement.tests.release.scratch_repos import TODAY, commit_all, git, release, snapshot
from threetears.enforcement.release import ConfigError, load_release_config, main

_ADDED_SECTION = "## [0.1.0] - unreleased\n\nThe first release.\n\n### Added\n\n- the first thing\n"


def _refused(root: Path, action: str, expected: str) -> str:
    """runs *action*, asserts it refused with *expected* in its message and changed nothing.

    :param root: scratch repository
    :ptype root: Path
    :param action: release action
    :ptype action: str
    :param expected: text the refusal must contain
    :ptype expected: str
    :return: stderr
    :rtype: str
    """
    before = snapshot(root)
    status, _, err = release(root, action)
    assert status == 1, err
    assert expected in err, err
    assert snapshot(root) == before, "a refusal changed the tree or the index"
    return err


class TestTheCommandLine:
    """help, and a wrong invocation, behave as a command line should."""

    def test_help_prints_to_stdout_and_exits_zero(self, capsys: pytest.CaptureFixture[str]) -> None:
        """
        ``--help`` is a request, not an error.

        :param capsys: pytest's output capture
        :ptype capsys: pytest.CaptureFixture[str]
        :return: nothing
        :rtype: None
        """
        with pytest.raises(SystemExit) as exited:
            main(["--help"])
        assert exited.value.code == 0
        captured = capsys.readouterr()
        assert "patch" in captured.out and "release" in captured.out
        assert captured.err == ""

    @pytest.mark.parametrize("argv", [["bogus"], ["verify"], ["patch", "1.2.3"], ["verify", "1.2"]])
    def test_a_wrong_invocation_exits_two_on_stderr(self, argv: list[str], capsys: pytest.CaptureFixture[str]) -> None:
        """
        an unknown action, a version on the wrong action, or a bad version is a usage error.

        :param argv: the invocation
        :ptype argv: list[str]
        :param capsys: pytest's output capture
        :ptype capsys: pytest.CaptureFixture[str]
        :return: nothing
        :rtype: None
        """
        with pytest.raises(SystemExit) as exited:
            main(argv)
        assert exited.value.code == 2
        assert capsys.readouterr().err

    def test_a_directory_that_is_not_a_checkout_root_is_refused(self, make_repo: Callable[..., Path]) -> None:
        """
        the tool acts on the top of a checkout and nothing below it.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",))
        nested = root / "nested"
        nested.mkdir()
        (nested / "pyproject.toml").write_text('[project]\nname = "n"\nversion = "0.1.0"\n')
        (nested / "CHANGELOG.md").write_text("## [Unreleased]\n\n- x\n")
        status, _, err = release(nested, "patch")
        assert status == 1
        assert "is not the top of a git checkout" in err


class TestRefusals:
    """each refusal fires, and leaves the tree and the index exactly as they were."""

    def test_a_hand_edited_version_line(self, make_repo: Callable[..., Path]) -> None:
        """
        the tool owns the version line.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",))
        (root / "pyproject.toml").write_text('[project]\nname = "proj"\nversion = "0.1.5"\n')
        _refused(root, "patch", "the version line is dirty")

    def test_staged_release_notes(self, make_repo: Callable[..., Path]) -> None:
        """
        the bump stages its own files; it will not mix in someone else's.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",))
        (root / "CHANGELOG.md").write_text((root / "CHANGELOG.md").read_text() + "\n- staged\n")
        git(root, "add", "CHANGELOG.md")
        _refused(root, "patch", "STAGED")

    def test_uncommitted_release_notes(self, make_repo: Callable[..., Path]) -> None:
        """
        the bump commit carries only the bump.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",))
        (root / "CHANGELOG.md").write_text((root / "CHANGELOG.md").read_text() + "\n- uncommitted\n")
        _refused(root, "patch", "CHANGELOG.md has uncommitted edits")

    def test_a_patch_from_an_untagged_version(self, make_repo: Callable[..., Path]) -> None:
        """
        a declared-but-unreleased version is released (or tagged), never patched past.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(version="0.1.1", tags=("v0.1.0",))
        err = _refused(root, "patch", "0.1.1 has no v0.1.1 tag")
        assert "./scripts/bump-version.sh release" in err
        assert "git fetch --tags" in err

    def test_a_minor_from_an_untagged_version_whose_line_has_no_tag(self, make_repo: Callable[..., Path]) -> None:
        """
        the untagged first release cannot be skipped by a minor: nothing anchors the line.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(version="0.1.0")
        err = _refused(root, "minor", "0.1.0 has no v0.1.0 tag")
        assert "0.1.x has none" in err

    def test_a_target_that_is_already_tagged(self, make_repo: Callable[..., Path]) -> None:
        """
        versions only move forward.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0", "v0.1.1"))
        _refused(root, "patch", "v0.1.1 is already tagged")

    def test_a_target_whose_section_already_exists(self, make_repo: Callable[..., Path]) -> None:
        """
        a second section for one version is refused.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",), sections="## [0.1.1] - 2026-01-01\n\n- old\n")
        _refused(root, "patch", "already has a section for 0.1.1")

    def test_a_bump_with_no_notes(self, make_repo: Callable[..., Path]) -> None:
        """
        a release with nothing to say is refused.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",), unreleased="")
        _refused(root, "patch", "nothing under `## [Unreleased]`")

    def test_a_release_with_no_notes(self, make_repo: Callable[..., Path]) -> None:
        """
        ``release`` with no section and nothing unreleased is refused.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(unreleased="")
        _refused(root, "release", "nothing under `## [Unreleased]`")

    def test_a_release_of_a_tagged_version(self, make_repo: Callable[..., Path]) -> None:
        """
        a tagged version is released already.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",))
        _refused(root, "release", "v0.1.0 is already tagged")


#: a scratch repository's API-growth gate, named by ``growth-config = "gate.py:GATE"``.
_GATE_FILE = """from pathlib import Path

from threetears.enforcement.release import ApiGrowthConfig

GATE = ApiGrowthConfig(
    repo_root=Path(__file__).resolve().parent,
    source_roots=("src/pkg",),
    first_release=(0, 1, 0),
    known_exports=(("src/pkg/api.py", "kept"),),
    fail_between_releases=False,
)
"""


def _gated_repo(make_repo: Callable[..., Path], exported_after_release: list[str]) -> Path:
    """a repository with a growth gate, released at v0.1.0 exporting ``kept``, then *exported_after_release*.

    :param make_repo: scratch repository factory
    :ptype make_repo: Callable[..., Path]
    :param exported_after_release: ``src/pkg/api.py``'s ``__all__`` committed after the tag
    :ptype exported_after_release: list[str]
    :return: the repository
    :rtype: Path
    """
    root = make_repo()
    with (root / "pyproject.toml").open("a") as pyproject:
        pyproject.write('\n[tool.threetears-release]\ngrowth-config = "gate.py:GATE"\n')
    (root / "gate.py").write_text(_GATE_FILE)
    (root / ".gitignore").write_text("__pycache__/\n")
    (root / "src/pkg").mkdir(parents=True)
    (root / "src/pkg/api.py").write_text('__all__ = ["kept"]\nkept = 1\n')
    commit_all(root, "release 0.1.0")
    git(root, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
    (root / "src/pkg/api.py").write_text(
        f"__all__ = {exported_after_release!r}\n" + "".join(f"{name} = 1\n" for name in exported_after_release)
    )
    commit_all(root, "work after the release")
    # load the gate once, so the bytecode its import writes is in place before any snapshot is taken
    assert main(["--root", str(root), "growth"]) == 0
    return root


class TestTheGrowthGateInTheBump:
    """``patch`` consults the gate ``growth-config`` names; the other bumps do not need to."""

    def test_a_patch_over_api_growth_is_refused(self, make_repo: Callable[..., Path]) -> None:
        """
        growth since the release that work PRs were not failed for must go out as a minor.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = _gated_repo(make_repo, ["kept", "added"])
        err = _refused(root, "patch", "the public API grew since v0.1.0")
        assert "src/pkg/api.py: added" in err and "./scripts/bump-version.sh minor" in err

    def test_a_minor_over_api_growth_proceeds(self, make_repo: Callable[..., Path]) -> None:
        """
        the remedy the refusal names works.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = _gated_repo(make_repo, ["kept", "added"])
        status, _, err = release(root, "minor")
        assert status == 0, err
        assert 'version = "0.2.0"' in (root / "pyproject.toml").read_text()

    def test_a_patch_with_no_growth_proceeds(self, make_repo: Callable[..., Path]) -> None:
        """
        the gate refuses growth, not patches.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = _gated_repo(make_repo, ["kept"])
        status, _, err = release(root, "patch")
        assert status == 0, err
        assert 'version = "0.1.1"' in (root / "pyproject.toml").read_text()

    def test_a_patch_while_the_gate_fails_is_refused(self, make_repo: Callable[..., Path]) -> None:
        """
        a gate that has stopped matching cannot vouch for a patch.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = _gated_repo(make_repo, ["kept"])
        (root / "gate.py").write_text(_GATE_FILE.replace('"kept"),)', '"missing"),)'))
        commit_all(root, "an anchor the reader cannot see")
        main(["--root", str(root), "growth"])
        _refused(root, "patch", "no longer sees 'missing'")


#: a records hook for a scratch repository: logs its argv, rolls ``RECORDS.txt``, and checks it.
_RECORDS_HOOK = """import os
import sys
from pathlib import Path

args = sys.argv[1:]
with open(os.environ["RECORDS_HOOK_LOG"], "a") as log:
    log.write(" ".join(args) + "\\n")
root = Path(args[args.index("--root") + 1])
version = args[args.index("--version") + 1]
records = root / "RECORDS.txt"
if args[0] == "roll":
    records.write_text(f"rolled for {version}\\n")
    if os.environ.get("RECORDS_HOOK_FAIL"):
        sys.stderr.write("the stub hook refused after writing\\n")
        sys.exit(1)
    print(f"  rolled RECORDS.txt for {version}")
elif f"rolled for {version}" not in records.read_text():
    sys.stderr.write(f"RECORDS.txt is not rolled for {version}\\n")
    sys.exit(1)
"""


@pytest.fixture
def hook_log(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Callable[[], list[str]]:
    """the argv of each records-hook call, in order.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :param monkeypatch: pytest's environment patcher
    :ptype monkeypatch: pytest.MonkeyPatch
    :return: reader
    :rtype: Callable[[], list[str]]
    """
    log = tmp_path / "records-hook.log"
    monkeypatch.setenv("RECORDS_HOOK_LOG", str(log))
    monkeypatch.delenv("RECORDS_HOOK_FAIL", raising=False)
    return lambda: log.read_text().splitlines() if log.exists() else []


def _recorded_repo(make_repo: Callable[..., Path], named: bool = True) -> Path:
    """a repository released at v0.1.0 with a records hook and its one records file.

    :param make_repo: scratch repository factory
    :ptype make_repo: Callable[..., Path]
    :param named: whether ``[tool.threetears-release]`` names the hook
    :ptype named: bool
    :return: the repository
    :rtype: Path
    """
    root = make_repo()
    (root / "hook.py").write_text(_RECORDS_HOOK)
    (root / "RECORDS.txt").write_text("rolled for 0.1.0\n")
    if named:
        with (root / "pyproject.toml").open("a") as pyproject:
            pyproject.write('\n[tool.threetears-release]\nrecords-hook = "hook.py"\nrecords-files = ["RECORDS.txt"]\n')
    commit_all(root, "release 0.1.0")
    git(root, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
    return root


class TestTheRecordsHook:
    """a bump rolls the records a ``records-hook`` names inside its transaction, and ``verify`` checks them."""

    def test_a_bump_rolls_with_the_newest_tag_and_the_new_version(
        self, make_repo: Callable[..., Path], hook_log: Callable[[], list[str]]
    ) -> None:
        """
        ``roll --version 0.2.0 --root <tree> --since v0.1.0``, and the records join the commit.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param hook_log: the hook's calls
        :ptype hook_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        root = _recorded_repo(make_repo)
        status, out, err = release(root, "minor")
        assert status == 0, err
        assert hook_log() == [f"roll --version 0.2.0 --root {root} --since v0.1.0"]
        assert (root / "RECORDS.txt").read_text() == "rolled for 0.2.0\n"
        assert "rolled RECORDS.txt for 0.2.0" in out
        assert "-- pyproject.toml uv.lock CHANGELOG.md RECORDS.txt" in out

    def test_release_rolls_for_the_declared_version(
        self, make_repo: Callable[..., Path], hook_log: Callable[[], list[str]]
    ) -> None:
        """
        ``release`` releases the version already declared, after the newest tag below it.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param hook_log: the hook's calls
        :ptype hook_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        root = _recorded_repo(make_repo)
        (root / "pyproject.toml").write_text((root / "pyproject.toml").read_text().replace("0.1.0", "0.1.1"))
        commit_all(root, "declare 0.1.1")
        status, out, err = release(root, "release")
        assert status == 0, err
        assert hook_log() == [f"roll --version 0.1.1 --root {root} --since v0.1.0"]
        assert "-- CHANGELOG.md RECORDS.txt" in out

    def test_a_failing_hook_restores_everything(
        self, make_repo: Callable[..., Path], hook_log: Callable[[], list[str]], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        the hook's refusal is the run's, with its stderr, and every file -- the hook's own included -- is restored.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param hook_log: the hook's calls
        :ptype hook_log: Callable[[], list[str]]
        :param monkeypatch: pytest's environment patcher
        :ptype monkeypatch: pytest.MonkeyPatch
        :return: nothing
        :rtype: None
        """
        root = _recorded_repo(make_repo)
        monkeypatch.setenv("RECORDS_HOOK_FAIL", "1")
        err = _refused(root, "minor", "the stub hook refused after writing")
        assert "the records hook hook.py refused `roll` for 0.2.0" in err
        assert len(hook_log()) == 1

    def test_uncommitted_records_are_refused(
        self, make_repo: Callable[..., Path], hook_log: Callable[[], list[str]]
    ) -> None:
        """
        the records files are the bump's to write, as its other files are.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param hook_log: the hook's calls
        :ptype hook_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        root = _recorded_repo(make_repo)
        (root / "RECORDS.txt").write_text("edited by hand\n")
        _refused(root, "minor", "RECORDS.txt has uncommitted edits")
        assert hook_log() == []

    def test_local_mode_stages_the_records_rolled_from_head(
        self, make_repo: Callable[..., Path], scratch: Path, hook_log: Callable[[], list[str]]
    ) -> None:
        """
        the scratch worktree's records are staged, and the working tree is rolled too.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param scratch: the scratch parent
        :ptype scratch: Path
        :param hook_log: the hook's calls
        :ptype hook_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        (scratch / "sibling").mkdir()
        root = _recorded_repo(make_repo)
        (root / "uv.lock").write_text((root / "uv.lock").read_text() + "# local resolution\n")
        status, _, err = release(root, "patch")
        assert status == 0, err
        in_worktree, in_root = hook_log()
        assert in_worktree.startswith("roll --version 0.1.1 --root ") and in_worktree != in_root
        assert in_root == f"roll --version 0.1.1 --root {root} --since v0.1.0"
        assert "RECORDS.txt" in git(root, "diff", "--cached", "--name-only").split()
        assert git(root, "show", ":RECORDS.txt") == "rolled for 0.1.1"
        assert (root / "RECORDS.txt").read_text() == "rolled for 0.1.1\n"

    def test_verify_runs_the_hooks_check(
        self, make_repo: Callable[..., Path], hook_log: Callable[[], list[str]]
    ) -> None:
        """
        records that do not match the version fail ``verify`` with the hook's message; matching ones pass.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param hook_log: the hook's calls
        :ptype hook_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        root = _recorded_repo(make_repo)
        status, out, err = release(root, "verify", "0.1.0")
        assert status == 0, err
        assert "All version locations at 0.1.0." in out
        (root / "RECORDS.txt").write_text("rolled for 0.0.9\n")
        status, _, err = release(root, "verify", "0.1.0")
        assert status == 1
        assert "RECORDS.txt is not rolled for 0.1.0" in err
        assert hook_log() == [f"check --version 0.1.0 --root {root}"] * 2

    def test_no_hook_named_means_no_hook_call(
        self, make_repo: Callable[..., Path], hook_log: Callable[[], list[str]]
    ) -> None:
        """
        a repository whose release table names no hook bumps and verifies as before.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param hook_log: the hook's calls
        :ptype hook_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        root = _recorded_repo(make_repo, named=False)
        assert release(root, "minor")[0] == 0
        assert release(root, "verify", "0.2.0")[0] == 0
        assert hook_log() == []

    @pytest.mark.parametrize(
        ("table", "refusal"),
        [
            ('records-hook = "hook.py"\n', "go together"),
            ('records-files = ["RECORDS.txt"]\n', "go together"),
            ('records-hook = "missing.py"\nrecords-files = ["RECORDS.txt"]\n', "missing.py, which does not exist"),
        ],
    )
    def test_a_half_or_missing_hook_config_is_refused(
        self, make_repo: Callable[..., Path], table: str, refusal: str
    ) -> None:
        """
        the hook writes only files the bump can restore, so it is named with them, and both must exist.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param table: the ``[tool.threetears-release]`` body
        :ptype table: str
        :param refusal: text the error must contain
        :ptype refusal: str
        :return: nothing
        :rtype: None
        """
        root = _recorded_repo(make_repo, named=False)
        with (root / "pyproject.toml").open("a") as pyproject:
            pyproject.write("\n[tool.threetears-release]\n" + table)
        with pytest.raises(ConfigError, match=refusal):
            load_release_config(root)


class TestBumps:
    """what a successful run writes."""

    def test_a_patch_moves_the_version_the_notes_and_the_lock(
        self, make_repo: Callable[..., Path], uvx_log: Callable[[], list[str]]
    ) -> None:
        """
        version line, dated section, empty unreleased heading, relock, and a pathspec commit hint.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param uvx_log: the stub relock log
        :ptype uvx_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",), sections="## [0.1.0] - 2026-01-01\n\n- old\n")
        status, out, err = release(root, "patch")
        assert status == 0, err
        assert 'version = "0.1.1"' in (root / "pyproject.toml").read_text()
        changelog = (root / "CHANGELOG.md").read_text()
        assert changelog.startswith(
            f"# Changelog\n\n## [Unreleased]\n\n## [0.1.1] - {TODAY}\n\n### Added\n\n- a new thing\n"
        )
        assert "## [0.1.0] - 2026-01-01" in changelog
        assert uvx_log() == [str(root)]
        assert "-- pyproject.toml uv.lock CHANGELOG.md" in out
        assert "git tag -a v0.1.1" in out
        assert git(root, "diff", "--cached", "--name-only") == ""

    @pytest.mark.parametrize(("kind", "expected"), [("patch", "0.1.1"), ("minor", "0.2.0"), ("major", "1.0.0")])
    def test_each_kind_resolves(self, make_repo: Callable[..., Path], kind: str, expected: str) -> None:
        """
        patch, minor and major arithmetic.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param kind: bump kind
        :ptype kind: str
        :param expected: resulting version
        :ptype expected: str
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",))
        status, out, err = release(root, kind)
        assert status == 0, err
        assert f"Done. Version: {expected}" in out

    def test_release_folds_unreleased_into_the_declared_section(self, make_repo: Callable[..., Path]) -> None:
        """
        ``### Added`` joins ``### Added``, a new subsection goes last, and the heading is dated.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(
            unreleased="### Added\n\n- a later thing\n\n### Fixed\n\n- a fix\n",
            sections=_ADDED_SECTION,
        )
        status, out, err = release(root, "release")
        assert status == 0, err
        assert (root / "CHANGELOG.md").read_text() == (
            "# Changelog\n\n## [Unreleased]\n\n"
            f"## [0.1.0] - {TODAY}\n\nThe first release.\n\n"
            "### Added\n\n- the first thing\n- a later thing\n\n### Fixed\n\n- a fix\n"
        )
        assert 'version = "0.1.0"' in (root / "pyproject.toml").read_text()
        assert "-- CHANGELOG.md" in out

    def test_a_minor_from_an_untagged_patch_takes_over_its_notes(
        self, make_repo: Callable[..., Path], uvx_log: Callable[[], list[str]]
    ) -> None:
        """
        0.1.1 declared and never tagged, the API grows: ``minor`` goes to 0.2.0 -- the gate's remedy works.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param uvx_log: the stub relock log
        :ptype uvx_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        root = make_repo(
            version="0.1.1",
            tags=("v0.1.0",),
            unreleased="### Added\n\n- new API\n",
            sections="## [0.1.1] - 2026-09-01\n\n### Fixed\n\n- a fix\n\n## [0.1.0] - 2026-08-01\n\n- first\n",
        )
        status, out, err = release(root, "minor")
        assert status == 0, err
        assert "0.1.1 was declared but never tagged" in out
        assert 'version = "0.2.0"' in (root / "pyproject.toml").read_text()
        changelog = (root / "CHANGELOG.md").read_text()
        assert "## [0.1.1]" not in changelog
        assert f"## [0.2.0] - {TODAY}\n\n### Fixed\n\n- a fix\n\n### Added\n\n- new API\n" in changelog
        assert "## [0.1.0] - 2026-08-01" in changelog
        assert uvx_log() == [str(root)]

    def test_a_failed_relock_restores_every_file_and_stages_nothing(
        self, make_repo: Callable[..., Path], monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        it changes nothing unless it can change everything.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param monkeypatch: pytest's environment patcher
        :ptype monkeypatch: pytest.MonkeyPatch
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",))
        monkeypatch.setenv("UVX_STUB_FAIL_MATCH", root.name)
        before = snapshot(root)
        status, _, err = release(root, "patch")
        assert status == 1
        assert "uvx uv@latest lock failed" in err
        assert "every file this run touched is restored" in err
        assert snapshot(root) == before


class TestLocalMode:
    """a sources block in the working tree never reaches the commit."""

    _SOURCES = '\n[tool.uv.sources]\nsibling = { path = "../sibling", editable = true }\n'

    def _local(self, make_repo: Callable[..., Path], scratch: Path) -> Path:
        """a tagged repository with an uncommitted sources block and local relock.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param scratch: the scratch parent
        :ptype scratch: Path
        :return: the repository
        :rtype: Path
        """
        (scratch / "sibling").mkdir()
        root = make_repo(tags=("v0.1.0",))
        (root / "pyproject.toml").write_text((root / "pyproject.toml").read_text() + self._SOURCES)
        (root / "uv.lock").write_text((root / "uv.lock").read_text() + "# local resolution\n")
        return root

    def test_the_index_holds_released_mode_and_the_tree_keeps_its_sources(
        self, make_repo: Callable[..., Path], scratch: Path, uvx_log: Callable[[], list[str]]
    ) -> None:
        """
        staged: HEAD plus the version, relocked in a scratch worktree. working tree: sources kept, relocked locally.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param scratch: the scratch parent
        :ptype scratch: Path
        :param uvx_log: the stub relock log
        :ptype uvx_log: Callable[[], list[str]]
        :return: nothing
        :rtype: None
        """
        root = self._local(make_repo, scratch)
        status, out, err = release(root, "patch")
        assert status == 0, err
        staged_pyproject = git(root, "show", ":pyproject.toml")
        assert staged_pyproject == '[project]\nname = "proj"\nversion = "0.1.1"'
        staged_lock = git(root, "show", ":uv.lock")
        assert "# local resolution" not in staged_lock
        worktree_relock, local_relock = uvx_log()
        assert worktree_relock.endswith("/proj") and worktree_relock != str(root)
        assert local_relock == str(root)
        assert f"# relocked {worktree_relock}" in staged_lock
        assert git(root, "diff", "--cached", "--name-only").split() == ["CHANGELOG.md", "pyproject.toml", "uv.lock"]
        working = (root / "pyproject.toml").read_text()
        assert 'version = "0.1.1"' in working and "[tool.uv.sources]" in working
        assert "# local resolution" in (root / "uv.lock").read_text()
        assert "NO pathspec" in out
        assert len(git(root, "worktree", "list").splitlines()) == 1
        assert not Path(worktree_relock).exists()

    def test_the_scratch_worktree_sees_the_siblings(
        self, make_repo: Callable[..., Path], scratch: Path, monkeypatch: pytest.MonkeyPatch, tmp_path: Path
    ) -> None:
        """
        a sibling path source resolves in the scratch worktree as it does here.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param scratch: the scratch parent
        :ptype scratch: Path
        :param monkeypatch: pytest's environment patcher
        :ptype monkeypatch: pytest.MonkeyPatch
        :param tmp_path: pytest's per-test directory
        :ptype tmp_path: Path
        :return: nothing
        :rtype: None
        """
        root = self._local(make_repo, scratch)
        probe = tmp_path / "probe.log"
        monkeypatch.setenv("UVX_STUB_PROBE", "sibling")
        monkeypatch.setenv("UVX_STUB_PROBE_OUT", str(probe))
        status, _, err = release(root, "patch")
        assert status == 0, err
        seen = probe.read_text().splitlines()
        assert len(seen) == 2 and seen[1] == str(root), seen
        assert "threetears-release-" in seen[0]

    def test_a_failed_worktree_relock_restores_and_unstages(
        self, make_repo: Callable[..., Path], scratch: Path, monkeypatch: pytest.MonkeyPatch
    ) -> None:
        """
        a failure after staging began leaves the index as it was.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :param scratch: the scratch parent
        :ptype scratch: Path
        :param monkeypatch: pytest's environment patcher
        :ptype monkeypatch: pytest.MonkeyPatch
        :return: nothing
        :rtype: None
        """
        root = self._local(make_repo, scratch)
        monkeypatch.setenv("UVX_STUB_FAIL_MATCH", "threetears-release-")
        before = snapshot(root)
        status, _, err = release(root, "patch")
        assert status == 1
        assert "scratch worktree" in err
        assert snapshot(root) == before
        assert len(git(root, "worktree", "list").splitlines()) == 1


class TestPrawductChangeLog:
    """a repository whose release record is a prawduct change-log."""

    _LOG = (
        "# Change Log\n\n"
        "## 2026-09-30: pending work\n\n<!-- prawduct: scope=new-thing -->\n\nbody\n\n"
        "## 2026-09-20: shipped work\n\n<!-- prawduct: scope=old-thing | release=v0.1.0 -->\n\nbody\n"
    )

    def test_only_pending_entries_are_marked(self, make_repo: Callable[..., Path]) -> None:
        """
        an entry that already carries ``release=`` keeps it.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        root = make_repo(tags=("v0.1.0",), notes={".prawduct/change-log.md": self._LOG})
        status, out, err = release(root, "patch")
        assert status == 0, err
        log = (root / ".prawduct/change-log.md").read_text()
        assert "<!-- prawduct: scope=new-thing | release=v0.1.1 -->" in log
        assert "<!-- prawduct: scope=old-thing | release=v0.1.0 -->" in log
        assert "1 change-log entries marked release=v0.1.1" in out

    def test_no_pending_entry_is_refused(self, make_repo: Callable[..., Path]) -> None:
        """
        nothing pending, nothing to release.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        log = self._LOG.replace("scope=new-thing -->", "scope=new-thing | release=v0.1.0 -->")
        root = make_repo(tags=("v0.1.0",), notes={".prawduct/change-log.md": log})
        _refused(root, "patch", "no release-pending entry")

    def test_a_minor_from_an_untagged_patch_moves_its_entries(self, make_repo: Callable[..., Path]) -> None:
        """
        entries marked for the never-tagged 0.1.1 move to 0.2.0 with the pending ones.

        :param make_repo: scratch repository factory
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        log = self._LOG.replace("release=v0.1.0", "release=v0.1.1")
        root = make_repo(version="0.1.1", tags=("v0.1.0",), notes={".prawduct/change-log.md": log})
        status, _, err = release(root, "minor")
        assert status == 0, err
        log_after = (root / ".prawduct/change-log.md").read_text()
        assert "release=v0.1.1" not in log_after
        assert log_after.count("release=v0.2.0") == 2


def test_the_restore_covers_a_commit_made_from_a_clean_tree(make_repo: Callable[..., Path]) -> None:
    """
    after a successful bump the committed result is exactly what the hint names.

    :param make_repo: scratch repository factory
    :ptype make_repo: Callable[..., Path]
    :return: nothing
    :rtype: None
    """
    root = make_repo(tags=("v0.1.0",))
    status, _, err = release(root, "patch")
    assert status == 0, err
    commit_all(root, "release: v0.1.1")
    assert git(root, "status", "--porcelain") == ""
    git(root, "tag", "-a", "v0.1.1", "-m", "v0.1.1")
    (root / "CHANGELOG.md").write_text(
        (root / "CHANGELOG.md").read_text().replace("## [Unreleased]\n", "## [Unreleased]\n\n- next\n")
    )
    commit_all(root, "notes")
    status, out, err = release(root, "patch")
    assert status == 0, err
    assert "Done. Version: 0.1.2" in out
