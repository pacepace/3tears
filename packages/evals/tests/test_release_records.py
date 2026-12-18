"""The release records hook (``scripts/release_records.py``) against copies of the real records in a scratch repository.

``threetears-release`` runs ``roll`` inside every bump and ``check`` inside ``verify``. Each case here runs the real
script over copies of the real ``MIGRATIONS.toml`` and judge pins, in a git repository this test builds and tags, so
it fails if a roll stops naming the section, stops rolling the pins, writes what the pins test and the surface test
would refuse, or lets an inconsistent record through.
"""

from __future__ import annotations

import ast
import os
import subprocess
from pathlib import Path
from types import ModuleType

import pytest

from packages.evals.tests.script_loader import load_script
from packages.evals.tests.test_judge_identity_pins import released_table_disagreement

records = load_script("release_records.py")
surface = load_script("public_surface.py")

_REPO = Path(__file__).resolve().parents[3]
_MIGRATIONS = records.MIGRATIONS_PATH
_PINS = surface.PINS_PATH
_INIT = "packages/evals/src/threetears/evals/__init__.py"

#: Fingerprints a release before the one being rolled shipped, so a roll that copies the wrong tag's table shows.
_OLDER = {"builtin:transcript-axis": "000000000000"}

#: Git with this test's own identity and nothing of the machine's configuration.
_GIT_ENV = {
    "GIT_AUTHOR_NAME": "records-test",
    "GIT_AUTHOR_EMAIL": "records-test@example.invalid",
    "GIT_COMMITTER_NAME": "records-test",
    "GIT_COMMITTER_EMAIL": "records-test@example.invalid",
    "GIT_AUTHOR_DATE": "@0 +0000",
    "GIT_COMMITTER_DATE": "@0 +0000",
    "GIT_CONFIG_GLOBAL": os.devnull,
    "GIT_CONFIG_NOSYSTEM": "1",
    "GIT_ATTR_NOSYSTEM": "1",
}


def _git(root: Path, *args: str) -> str:
    done = subprocess.run(
        ["git", "-C", str(root), *args], capture_output=True, text=True, check=True, env={**os.environ, **_GIT_ENV}
    )
    return done.stdout.strip()


def _commit_and_tag(root: Path, tag: str) -> None:
    _git(root, "add", "--all")
    _git(root, "commit", "-qm", tag)
    _git(root, "tag", "-a", tag, "-m", tag)


def _pins_with(source: str, table: dict[str, str]) -> str:
    """The real pins file with its ``JUDGE_IDENTITIES`` literal replaced, as a release that shipped ``table``."""
    nodes = {node.lineno: node for node in ast.parse(source).body}
    for node in nodes.values():
        if "JUDGE_IDENTITIES" in surface.assigned_names(node):
            lines = source.splitlines(keepends=True)
            rows = "".join(f'    "{key}": "{value}",\n' for key, value in table.items())
            lines[node.lineno - 1 : node.end_lineno] = [f"JUDGE_IDENTITIES: dict[str, str] = {{\n{rows}}}\n"]
            return "".join(lines)
    raise AssertionError("the real pins file assigns no JUDGE_IDENTITIES")


@pytest.fixture
def repo(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    """A repository holding copies of the real records: v0.97.1 shipped :data:`_OLDER`, v0.98.0 the real table.

    :param tmp_path: pytest's per-test directory.
    :ptype tmp_path: Path
    :param monkeypatch: pytest's environment patcher; the hook's own git reads get this test's git settings.
    :ptype monkeypatch: pytest.MonkeyPatch
    :return: The repository, at v0.98.0 with the real records as they stand.
    :rtype: Path
    """
    for key, value in _GIT_ENV.items():
        monkeypatch.setenv(key, value)
    root = tmp_path / "repo"
    root.mkdir()
    _git(root, "init", "-q", "-b", "main")
    real_pins = (_REPO / _PINS).read_text(encoding="utf-8")
    for path in (_MIGRATIONS, _PINS, _INIT):
        (root / path).parent.mkdir(parents=True, exist_ok=True)
        (root / path).write_text((_REPO / path).read_text(encoding="utf-8"), encoding="utf-8")
    (root / _PINS).write_text(_pins_with(real_pins, _OLDER), encoding="utf-8")
    _commit_and_tag(root, "v0.97.1")
    (root / _PINS).write_text(real_pins, encoding="utf-8")
    _commit_and_tag(root, "v0.98.0")
    return root


def _set_first_section(root: Path, version: str, since: str) -> None:
    """Puts a section ``version`` since ``since`` first in the repository's ``MIGRATIONS.toml``."""
    path = root / _MIGRATIONS
    text = path.read_text(encoding="utf-8")
    first = text.index("[[release]]")
    path.write_text(
        f'{text[:first]}[[release]]\nversion = "{version}"\nsince = "{since}"\nnotes = ["kept"]\n\n{text[first:]}',
        encoding="utf-8",
    )


def _run(
    module: ModuleType, root: Path, command: str, version: str, since: str | None, capsys: pytest.CaptureFixture[str]
) -> tuple[int, str, str]:
    argv = [command, "--version", version, "--root", str(root), *(["--since", since] if since else [])]
    status = module.main(argv)
    captured = capsys.readouterr()
    return status, captured.out, captured.err


def _first(root: Path) -> tuple[str, str | None]:
    release = surface.load_migrations(root / _MIGRATIONS).releases[0]
    return release.version, release.since


def _outside_the_pins(source: str) -> list[str]:
    """The pins file's lines but the two assignments a roll rewrites."""
    lines = source.splitlines()
    for node in sorted(records.pinned_assignments(source).values(), key=lambda node: node.lineno, reverse=True):
        del lines[node.lineno - 1 : node.end_lineno]
    return lines


def _snapshot(root: Path) -> tuple[str, str]:
    return (root / _MIGRATIONS).read_text(encoding="utf-8"), (root / _PINS).read_text(encoding="utf-8")


class TestRoll:
    """each MIGRATIONS case, and the pins, roll as the release needs them."""

    def test_no_section_since_the_release_inserts_one(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """The release's own section is first and nothing was recorded since: an empty section for the version."""
        status, out, err = _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)
        assert status == 0, err
        assert _first(repo) == ("0.99.0", "v0.98.0")
        assert surface.load_migrations(repo / _MIGRATIONS).releases[1].version == "0.98.0"
        assert f"rolled {_MIGRATIONS}" in out and f"rolled {_PINS}" in out

    def test_an_unreleased_section_since_the_release_is_renamed(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """What was recorded since the release ships under the version, notes and all."""
        _set_first_section(repo, "unreleased", "v0.98.0")
        status, _, err = _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)
        assert status == 0, err
        rolled = surface.load_migrations(repo / _MIGRATIONS).releases
        assert (rolled[0].version, rolled[0].since, rolled[0].notes) == ("0.99.0", "v0.98.0", ["kept"])
        assert [release.version for release in rolled].count("unreleased") == 0

    def test_an_untagged_version_a_minor_takes_over_is_renamed(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """0.98.1 declared and never tagged, then a minor: its section becomes the minor's, as its notes do."""
        _set_first_section(repo, "0.98.1", "v0.98.0")
        status, _, err = _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)
        assert status == 0, err
        assert _first(repo) == ("0.99.0", "v0.98.0")

    def test_the_pins_follow_the_release_before(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """RELEASED_AT is the tag, the released table is that tag's (not an older one's), and nothing else moves."""
        before = (repo / _PINS).read_text(encoding="utf-8")
        status, _, err = _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)
        assert status == 0, err
        after = (repo / _PINS).read_text(encoding="utf-8")
        pins = records.pinned_assignments(after)
        assert ast.literal_eval(pins["RELEASED_AT"].value) == "v0.98.0"
        typed = ast.literal_eval(pins["RELEASED_JUDGE_IDENTITIES"].value)
        assert typed == surface.judge_table_in(before) and typed != _OLDER
        assert _outside_the_pins(after) == _outside_the_pins(before)

    def test_a_second_roll_changes_nothing(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """Rolling is idempotent, so a re-run bump or a hook run twice in one bump writes nothing new."""
        _set_first_section(repo, "unreleased", "v0.98.0")
        assert _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)[0] == 0
        once = _snapshot(repo)
        status, out, err = _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)
        assert (status, out) == (0, ""), err
        assert _snapshot(repo) == once

    def test_the_rolled_records_pass_the_tests_own_validators(
        self, repo: Path, capsys: pytest.CaptureFixture[str]
    ) -> None:
        """What the roll writes is what the pins test and the surface test's labelling check hold it to."""
        assert _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)[0] == 0
        rolled = (repo / _PINS).read_text(encoding="utf-8")
        typed = ast.literal_eval(records.pinned_assignments(rolled)["RELEASED_JUDGE_IDENTITIES"].value)
        assert released_table_disagreement("v0.98.0", records.released_table(repo, "v0.98.0"), typed) is None
        migrations = surface.load_migrations(repo / _MIGRATIONS)
        assert surface.labelling_findings(migrations, "v0.98.0", shipped=True) == []


class TestRefusals:
    """a record only a person can settle is refused, naming both sides, and nothing is written."""

    @pytest.mark.parametrize(
        ("version", "since", "named"),
        [
            ("unreleased", "v0.97.1", "unreleased section is since v0.97.1"),
            ("0.99.0", "v0.97.1", "section for 0.99.0 is since v0.97.1"),
        ],
    )
    def test_a_section_since_another_release(
        self, repo: Path, capsys: pytest.CaptureFixture[str], version: str, since: str, named: str
    ) -> None:
        """An ``unreleased`` section, or the version's own, written against another release."""
        _set_first_section(repo, version, since)
        before = _snapshot(repo)
        status, _, err = _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)
        assert status == 1
        assert named in err and "v0.98.0" in err
        assert _snapshot(repo) == before

    def test_no_release_tag_below_the_version(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """The release tool omits ``--since`` when it sees no tag; the records cannot follow nothing."""
        status, _, err = _run(records, repo, "roll", "0.99.0", None, capsys)
        assert status == 1 and "fetch the tags" in err


class TestCheck:
    """``check`` is ``verify``'s half: it passes rolled records and names what is off in any other."""

    def test_rolled_records_pass(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """After a roll, the check for the same release passes and writes nothing."""
        assert _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)[0] == 0
        before = _snapshot(repo)
        status, out, err = _run(records, repo, "check", "0.99.0", "v0.98.0", capsys)
        assert status == 0, err
        assert "rolled for 0.99.0" in out
        assert _snapshot(repo) == before

    def test_unrolled_records_fail_naming_the_section(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """A release whose bump never rolled its records is refused at ``verify``."""
        status, _, err = _run(records, repo, "check", "0.99.0", "v0.98.0", capsys)
        assert status == 1
        assert "first section is 0.98.0 since v0.97.1" in err and "named 0.99.0, since v0.98.0" in err

    def test_a_released_at_that_lags_the_section_fails(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """The section rolled by hand and the pins left behind: RELEASED_AT is named against the section's since."""
        _set_first_section(repo, "0.99.0", "v0.98.0")
        status, _, err = _run(records, repo, "check", "0.99.0", "v0.98.0", capsys)
        assert status == 1
        assert "RELEASED_AT is 'v0.97.1', and MIGRATIONS.toml's first section is since v0.98.0" in err

    def test_a_released_table_that_is_not_the_tags_fails(self, repo: Path, capsys: pytest.CaptureFixture[str]) -> None:
        """RELEASED_AT right and the table typed from another release: the check reads the tag's own."""
        assert _run(records, repo, "roll", "0.99.0", "v0.98.0", capsys)[0] == 0
        path = repo / _PINS
        source = path.read_text(encoding="utf-8")
        node = records.pinned_assignments(source)["RELEASED_JUDGE_IDENTITIES"]
        lines = source.splitlines(keepends=True)
        lines[node.lineno - 1 : node.end_lineno] = ['RELEASED_JUDGE_IDENTITIES: dict[str, str] = {"x": "y"}\n']
        path.write_text("".join(lines), encoding="utf-8")
        status, _, err = _run(records, repo, "check", "0.99.0", "v0.98.0", capsys)
        assert status == 1 and "is not the JUDGE_IDENTITIES v0.98.0 shipped" in err
