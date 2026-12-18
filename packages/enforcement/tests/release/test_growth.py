"""the API-growth gate against scratch repositories: each refusal fires, and each allowed state passes."""

from __future__ import annotations

import ast
from collections.abc import Callable
from pathlib import Path

import pytest

from packages.enforcement.tests.release.scratch_repos import commit_all, git, release
from threetears.enforcement.release import (
    ApiGrowthConfig,
    ApiGrowthReport,
    api_growth_findings,
    api_growth_report,
    http_routes,
    main,
)
from threetears.enforcement.release import growth as growth_module

#: a scratch repository's gate file, which ``growth-config`` names as ``gate.py:GATE``.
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


@pytest.fixture
def repo(scratch: Path) -> Path:
    """an empty git repository in the scratch parent.

    :param scratch: the scratch parent
    :ptype scratch: Path
    :return: the repository
    :rtype: Path
    """
    root = scratch / "gated"
    root.mkdir()
    git(root, "init", "-q", "-b", "main")
    return root


def _write(root: Path, version: str, exported: list[str], route: str | None = None) -> None:
    """declares *version* and a public module exporting *exported*.

    :param root: scratch repository
    :ptype root: Path
    :param version: ``[project] version``
    :ptype version: str
    :param exported: the module's ``__all__``
    :ptype exported: list[str]
    :param route: one ``@router.get`` path to declare, if any
    :ptype route: str | None
    :return: nothing
    :rtype: None
    """
    (root / "pyproject.toml").write_text(f'[project]\nname = "gated"\nversion = "{version}"\n')
    package = root / "src" / "pkg"
    package.mkdir(parents=True, exist_ok=True)
    body = [f"__all__ = {exported!r}", ""] + [f"def {name}() -> None:\n    pass\n" for name in exported]
    if route is not None:
        body.append(f'@router.get("{route}")\nasync def handler() -> None:\n    pass\n')
    (package / "api.py").write_text("\n".join(body))


def _release(root: Path, version: str, exported: list[str]) -> None:
    """commits and tags a release.

    :param root: scratch repository
    :ptype root: Path
    :param version: ``X.Y.Z``
    :ptype version: str
    :param exported: the module's ``__all__``
    :ptype exported: list[str]
    :return: nothing
    :rtype: None
    """
    _write(root, version, exported)
    commit_all(root, f"release {version}")
    git(root, "tag", "-a", f"v{version}", "-m", version)


def _findings(root: Path, roots: tuple[str, ...] = ("src/pkg",), anchor: str = "kept") -> list[str]:
    """the gate's findings for a scratch repository.

    :param root: scratch repository
    :ptype root: Path
    :param roots: source roots
    :ptype roots: tuple[str, ...]
    :param anchor: a name ``src/pkg/api.py`` must export
    :ptype anchor: str
    :return: findings
    :rtype: list[str]
    """
    config = ApiGrowthConfig(
        repo_root=root,
        source_roots=roots,
        first_release=(0, 1, 0),
        known_exports=(("src/pkg/api.py", anchor),),
        extractors=(http_routes,),
    )
    return api_growth_findings(config)


def _report(root: Path, fail_between_releases: bool = False, anchor: str = "kept") -> ApiGrowthReport:
    """the gate's report for a scratch repository.

    :param root: scratch repository
    :ptype root: Path
    :param fail_between_releases: whether growth between releases is a finding
    :ptype fail_between_releases: bool
    :param anchor: a name ``src/pkg/api.py`` must export
    :ptype anchor: str
    :return: the report
    :rtype: ApiGrowthReport
    """
    config = ApiGrowthConfig(
        repo_root=root,
        source_roots=("src/pkg",),
        first_release=(0, 1, 0),
        known_exports=(("src/pkg/api.py", anchor),),
        fail_between_releases=fail_between_releases,
    )
    return api_growth_report(config)


def _between(repo: Path) -> None:
    """v0.5.0 released, then ``added`` committed under the same declared version.

    :param repo: scratch repository
    :ptype repo: Path
    :return: nothing
    :rtype: None
    """
    _release(repo, "0.5.0", ["kept"])
    _write(repo, "0.5.0", ["kept", "added"])
    commit_all(repo, "work after the release")


class TestTheGateCanFail:
    """each refusal fires on a repository this test authors."""

    def test_growth_inside_a_patch(self, repo: Path) -> None:
        """
        a name added after v0.1.0 under 0.1.1 is named.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        _write(repo, "0.1.1", ["kept", "added"])
        findings = _findings(repo)
        assert len(findings) == 1
        assert "src/pkg/api.py: added" in findings[0]
        assert "./scripts/bump-version.sh minor" in findings[0]

    def test_a_new_route_inside_a_patch(self, repo: Path) -> None:
        """
        a route with no new name is still growth.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        _write(repo, "0.1.1", ["kept"], route="/things")
        findings = _findings(repo)
        assert len(findings) == 1 and "route GET /things" in findings[0]

    def test_growth_under_a_local_label_inside_a_patch(self, repo: Path) -> None:
        """
        ``0.1.0+line.1`` is a build of 0.1.0, not a release past it: a name added under it is growth.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        _write(repo, "0.1.0+line.1", ["kept", "added"])
        findings = _findings(repo)
        assert len(findings) == 1 and "src/pkg/api.py: added" in findings[0]

    def test_growth_in_a_module_without_all(self, repo: Path) -> None:
        """
        a module with no ``__all__`` exports what it defines.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _write(repo, "0.1.0", ["kept"])
        (repo / "src/pkg/plain.py").write_text("import os\n\n\ndef old() -> None:\n    pass\n")
        commit_all(repo, "release")
        git(repo, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
        _write(repo, "0.1.1", ["kept"])
        (repo / "src/pkg/plain.py").write_text("import sys\n\n\ndef old() -> None: ...\ndef new() -> None: ...\n")
        findings = _findings(repo)
        assert len(findings) == 1 and "src/pkg/plain.py: new\n" in findings[0] + "\n"

    def test_growth_in_a_new_source_root(self, repo: Path) -> None:
        """
        a source root absent at the tag is wholly new, so all of it is growth.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        _write(repo, "0.1.1", ["kept"])
        (repo / "src/newpkg").mkdir()
        (repo / "src/newpkg/mod.py").write_text('__all__ = ["fresh"]\nfresh = 1\n')
        findings = _findings(repo, roots=("src/pkg", "src/newpkg"))
        assert len(findings) == 1 and "src/newpkg/mod.py: fresh" in findings[0]

    def test_no_tag_past_the_first_release(self, repo: Path) -> None:
        """
        the no-tag state is accepted at the first release only.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _write(repo, "0.1.1", ["kept"])
        commit_all(repo, "untagged")
        findings = _findings(repo)
        assert len(findings) == 1 and "no vX.Y.Z release tag is visible" in findings[0]

    def test_a_version_below_the_latest_release(self, repo: Path) -> None:
        """
        versions only move forward.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.2.0", ["kept"])
        _write(repo, "0.1.9", ["kept"])
        findings = _findings(repo)
        assert len(findings) == 1 and "BELOW the latest release v0.2.0" in findings[0]

    def test_a_tag_whose_commit_this_clone_lacks(self, repo: Path) -> None:
        """
        a shallow clone's tag is unreadable, and that is a refusal, not an empty baseline.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _write(repo, "0.1.0", ["kept"])
        commit_all(repo, "head")
        (repo / ".git/refs/tags").mkdir(parents=True, exist_ok=True)
        (repo / ".git/refs/tags/v0.1.0").write_text("0123456789abcdef0123456789abcdef01234567\n")
        findings = _findings(repo)
        assert len(findings) == 1 and "could not be read at v0.1.0" in findings[0]

    def test_a_blob_this_clone_lacks(self, repo: Path) -> None:
        """
        a ``<sha> missing`` reply is an unreadable baseline, not a crash.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        blob = git(repo, "rev-parse", "v0.1.0:src/pkg/api.py")
        (repo / ".git/objects" / blob[:2] / blob[2:]).unlink()
        _write(repo, "0.1.1", ["kept", "added"])
        findings = _findings(repo)
        assert len(findings) == 1, findings
        assert "could not be read at v0.1.0" in findings[0] and f"object {blob} missing" in findings[0]

    def test_a_non_literal_all_is_a_finding_on_both_sides(self, repo: Path) -> None:
        """
        a computed ``__all__`` names its module, at the tag and in the tree.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _write(repo, "0.1.0", ["kept"])
        (repo / "src/pkg/computed.py").write_text('from x import base\n__all__ = [*base.__all__, "y"]\n')
        commit_all(repo, "release")
        git(repo, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
        _write(repo, "0.1.1", ["kept"])
        findings = _findings(repo)
        assert [f for f in findings if "src/pkg/computed.py" in f and "at v0.1.0" not in f]
        assert [f for f in findings if "src/pkg/computed.py" in f and "at v0.1.0" in f]

    def test_a_stale_anchor(self, repo: Path) -> None:
        """
        a reader that stops seeing a known export fails, rather than comparing empty sets.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _write(repo, "0.1.0", ["kept"])
        commit_all(repo, "first")
        findings = _findings(repo, anchor="gone")
        assert len(findings) == 1 and "no longer sees 'gone'" in findings[0]


class TestWhatTheGateAllows:
    """the states that are NOT findings."""

    def test_growth_inside_a_minor(self, repo: Path) -> None:
        """
        a minor bump is what growth is for.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        _write(repo, "0.2.0", ["kept", "added"], route="/things")
        assert _findings(repo) == []

    def test_a_local_label_reads_as_its_public_version(self, repo: Path) -> None:
        """
        ``0.2.0+line.1`` is held to 0.2.0's line: growth over v0.1.0 passes, as at 0.2.0.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        _write(repo, "0.2.0+line.1", ["kept", "added"])
        assert _findings(repo) == []

    def test_the_first_release_with_no_tag(self, repo: Path) -> None:
        """
        before anything was released there is nothing to compare against.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _write(repo, "0.1.0", ["kept"])
        commit_all(repo, "first")
        assert _findings(repo) == []

    def test_growth_in_a_private_module(self, repo: Path) -> None:
        """
        a ``_``-prefixed module is internal.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        _write(repo, "0.1.1", ["kept"])
        (repo / "src/pkg/_internal.py").write_text('__all__ = ["helper"]\n')
        assert _findings(repo) == []

    def test_byte_identical_modules_keep_their_own_baselines(self, repo: Path) -> None:
        """
        two modules with one blob at the tag both have a baseline, so neither reads as all-new.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _write(repo, "0.1.0", ["kept"])
        for name in ("one", "two"):
            (repo / f"src/pkg/{name}.py").write_text('__all__ = ["same"]\nsame = 1\n')
        commit_all(repo, "release")
        git(repo, "tag", "-a", "v0.1.0", "-m", "v0.1.0")
        _write(repo, "0.1.1", ["kept"])
        assert _findings(repo) == []

    def test_the_untagged_patch_then_growth_remedy_works(self, repo: Path, make_repo: Callable[..., Path]) -> None:
        """
        0.1.1 declared, the API grows, the gate says ``minor``, and ``minor`` clears the gate.

        :param repo: scratch repository
        :ptype repo: Path
        :param make_repo: scratch repository factory (sets up the uvx stub)
        :ptype make_repo: Callable[..., Path]
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.1.0", ["kept"])
        (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n\n## [0.1.1] - 2026-09-01\n\n- a fix\n")
        (repo / "uv.lock").write_text('[[package]]\nname = "gated"\nversion = "0.1.1"\nsource = { editable = "." }\n')
        _write(repo, "0.1.1", ["kept"])
        commit_all(repo, "declare 0.1.1")
        _write(repo, "0.1.1", ["kept", "added"])
        commit_all(repo, "new API")
        findings = _findings(repo)
        assert len(findings) == 1 and "./scripts/bump-version.sh minor" in findings[0]
        status, _, err = release(repo, "minor")
        assert status == 0, err
        assert _findings(repo) == []


class TestWhereAVersionIsChosen:
    """the gate's state comes from git alone, and growth fails wherever a version is chosen."""

    def test_between_releases_growth_is_pending_not_a_finding(self, repo: Path) -> None:
        """
        a work PR after a release, in a repository that does not fail between releases, passes and lists the growth.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _between(repo)
        report = _report(repo)
        assert (report.state, report.baseline, report.findings) == ("between", "v0.5.0", ())
        assert report.pending == ("  src/pkg/api.py: added",)

    def test_between_releases_growth_is_a_finding_by_default(self, repo: Path) -> None:
        """
        a repository that keeps the default fails a work PR that grew the API, as before.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _between(repo)
        report = _report(repo, fail_between_releases=True)
        assert report.state == "between"
        assert len(report.findings) == 1 and "src/pkg/api.py: added" in report.findings[0]
        assert report.pending == ("  src/pkg/api.py: added",)
        assert ApiGrowthConfig.fail_between_releases is True

    def test_a_chosen_patch_over_growth_is_a_finding(self, repo: Path) -> None:
        """
        0.5.1 declared over v0.5.0 is a version chosen: growth fails even where between releases would not.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.5.0", ["kept"])
        _write(repo, "0.5.1", ["kept", "added"])
        commit_all(repo, "bump")
        report = _report(repo)
        assert (report.state, report.baseline, report.pending) == ("chosen", "v0.5.0", ())
        assert len(report.findings) == 1 and "src/pkg/api.py: added" in report.findings[0]

    def test_the_release_is_held_against_the_release_before_it(self, repo: Path) -> None:
        """
        the tag's own run compares against v0.5.0, not against v0.5.1 itself.

        This is the regression: the gate used to take the highest tag as the baseline, so in a
        tag's own run it compared the release with its own tree and could never find anything --
        this repository passed then. Against the tag below, the growth v0.5.1 shipped is a finding.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.5.0", ["kept"])
        _release(repo, "0.5.1", ["kept", "added"])
        report = _report(repo)
        assert (report.state, report.baseline, report.pending) == ("release", "v0.5.0", ())
        assert len(report.findings) == 1 and "grew since v0.5.0" in report.findings[0]

    def test_a_release_whose_previous_tag_is_an_older_minor(self, repo: Path) -> None:
        """
        v0.5.0 after v0.4.0 is a minor: its growth is what the minor is for.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.4.0", ["kept"])
        _release(repo, "0.5.0", ["kept", "added"])
        report = _report(repo)
        assert (report.state, report.baseline, report.findings) == ("release", "v0.4.0", ())

    def test_a_synthetic_commit_of_the_tags_tree_is_the_release(self, repo: Path) -> None:
        """
        the release is recognised by its tree, so a commit made elsewhere of the same tree is it too.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.4.0", ["kept"])
        _release(repo, "0.5.0", ["kept", "added"])
        git(repo, "commit", "-q", "--allow-empty", "-m", "same tree, another commit")
        assert _report(repo).state == "release"

    def test_uncommitted_source_edits_on_the_tag_are_not_the_release(self, repo: Path) -> None:
        """
        the gate reads the working tree, so a tag's checkout with new API in it has moved on.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.4.0", ["kept"])
        _release(repo, "0.5.0", ["kept"])
        _write(repo, "0.5.0", ["kept", "added"])
        report = _report(repo)
        assert (report.state, report.pending) == ("between", ("  src/pkg/api.py: added",))

    def test_a_missing_anchor_between_releases_is_still_a_finding(self, repo: Path) -> None:
        """
        leniency between releases covers growth only, never a reader that stopped matching.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _between(repo)
        findings = _report(repo, anchor="gone").findings
        assert len(findings) == 1 and "no longer sees 'gone'" in findings[0]

    def test_an_unreadable_surface_between_releases_is_still_a_finding(self, repo: Path) -> None:
        """
        a module whose surface cannot be read is a finding in every state.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _between(repo)
        (repo / "src/pkg/computed.py").write_text('from x import base\n__all__ = [*base.__all__, "y"]\n')
        commit_all(repo, "computed __all__")
        report = _report(repo)
        assert report.state == "between"
        assert [finding for finding in report.findings if "src/pkg/computed.py" in finding]

    def test_the_state_reads_no_environment(self) -> None:
        """
        nothing but git decides the state: the gate's module never reads the environment.

        :return: nothing
        :rtype: None
        """
        source = Path(growth_module.__file__).read_text(encoding="utf-8")
        tree = ast.parse(source)
        imported = {alias.name for node in ast.walk(tree) if isinstance(node, ast.Import) for alias in node.names}
        imported |= {node.module or "" for node in ast.walk(tree) if isinstance(node, ast.ImportFrom)}
        attributes = {node.attr for node in ast.walk(tree) if isinstance(node, ast.Attribute)}
        assert "os" not in imported and not {"environ", "getenv", "environb"} & attributes


class TestTheGrowthCommand:
    """``threetears-release growth`` runs the gate ``growth-config`` names and says where it stood."""

    @staticmethod
    def _configure(repo: Path) -> None:
        """names ``gate.py:GATE`` as the repository's growth gate and gives it release notes, uncommitted.

        :param repo: scratch repository
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        (repo / "gate.py").write_text(_GATE_FILE)
        (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n")
        with (repo / "pyproject.toml").open("a") as pyproject:
            pyproject.write('\n[tool.threetears-release]\ngrowth-config = "gate.py:GATE"\n')

    def _growth(self, repo: Path, *args: str) -> int:
        """runs ``growth`` against *repo* with the gate configured.

        :param repo: scratch repository
        :ptype repo: Path
        :param args: further arguments
        :ptype args: str
        :return: exit status
        :rtype: int
        """
        self._configure(repo)
        return main(["--root", str(repo), "growth", *args])

    def test_expect_release_fails_in_chosen(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """
        a bump PR is not the release.

        :param repo: scratch repository
        :ptype repo: Path
        :param capsys: pytest's output capture
        :ptype capsys: pytest.CaptureFixture[str]
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.5.0", ["kept"])
        _write(repo, "0.6.0", ["kept"])
        commit_all(repo, "bump")
        assert self._growth(repo, "--expect", "release") == 1
        captured = capsys.readouterr()
        assert "state: chosen" in captured.out and "expects release" in captured.err

    def test_expect_release_fails_between_releases(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """
        a lenient state can never pass where the release is expected; without the expectation it passes.

        :param repo: scratch repository
        :ptype repo: Path
        :param capsys: pytest's output capture
        :ptype capsys: pytest.CaptureFixture[str]
        :return: nothing
        :rtype: None
        """
        _between(repo)
        assert self._growth(repo, "--expect", "release") == 1
        assert "src/pkg/api.py: added" in capsys.readouterr().out
        assert main(["--root", str(repo), "growth"]) == 0

    def test_expect_release_passes_a_clean_release(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """
        the tag's own run, with nothing grown since the release before it, passes.

        :param repo: scratch repository
        :ptype repo: Path
        :param capsys: pytest's output capture
        :ptype capsys: pytest.CaptureFixture[str]
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.4.0", ["kept"])
        _release(repo, "0.4.1", ["kept"])
        assert self._growth(repo, "--expect", "release") == 0
        assert "state: release\nbaseline: v0.4.0" in capsys.readouterr().out

    def test_a_finding_fails_the_command(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """
        growth in the release itself exits 1 and names it.

        :param repo: scratch repository
        :ptype repo: Path
        :param capsys: pytest's output capture
        :ptype capsys: pytest.CaptureFixture[str]
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.4.0", ["kept"])
        _release(repo, "0.4.1", ["kept", "added"])
        assert self._growth(repo, "--expect", "release") == 1
        assert "finding: the public API grew since v0.4.0" in capsys.readouterr().err

    def test_no_growth_config_is_an_error(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """
        a repository that names no gate cannot run it, and says so.

        :param repo: scratch repository
        :ptype repo: Path
        :param capsys: pytest's output capture
        :ptype capsys: pytest.CaptureFixture[str]
        :return: nothing
        :rtype: None
        """
        _release(repo, "0.4.0", ["kept"])
        (repo / "CHANGELOG.md").write_text("# Changelog\n\n## [Unreleased]\n")
        assert main(["--root", str(repo), "growth"]) == 1
        assert "growth-config is not set" in capsys.readouterr().err

    def test_expect_goes_with_growth_only(self, capsys: pytest.CaptureFixture[str]) -> None:
        """
        ``--expect`` on a bump is a usage error.

        :param capsys: pytest's output capture
        :ptype capsys: pytest.CaptureFixture[str]
        :return: nothing
        :rtype: None
        """
        with pytest.raises(SystemExit) as exited:
            main(["patch", "--expect", "release"])
        assert exited.value.code == 2
        assert "--expect goes with growth only" in capsys.readouterr().err
