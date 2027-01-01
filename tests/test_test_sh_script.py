"""behavioural tests for ``scripts/test.sh``'s routing: what it runs, and where.

Two gaps sent runs local by accident. ``./scripts/test.sh evals <file>`` handed the pool the
whole evals package beside the file, so a one-file run took minutes and people stepped around
the script with a raw ``pytest`` or ``TESTAMENT=off``. And ``TESTAMENT=off`` went local without
saying why. These tests pin both: named test paths run alone on either route, and
``TESTAMENT=off`` demands ``TESTAMENT_OFF_REASON`` unless the run was going local anyway.
Testament's ``--area``, ``--not-area`` and ``--changed-since`` reach ``testament run`` ahead of the pytest
selection, and a local run, which knows no areas, refuses them.

Self-contained: the script is staged in a miniature repo under ``tmp_path`` (it derives
REPO_ROOT from its own location), and ``testament`` and ``uv`` are stand-in executables on PATH
that record their argv, so nothing here runs a test or reaches the pool.

    ./scripts/test.sh tests/test_test_sh_script.py
"""

from __future__ import annotations

import shutil
import subprocess
import tomllib
from dataclasses import dataclass
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]
_SCRIPT = _REPO_ROOT / "scripts" / "test.sh"

_EVALS_FILE = "packages/evals/tests/test_transport.py"

#: how every pool run starts: the manifest's unit suite, named, so a manifest with more suites leaves it the unit suite
_POOL = ["testament", "run", "--suite", "default"]

#: a stand-in executable: appends its own name and then each argument, one per line, and a line ending the call,
#: and exits ``code``
_RECORDER = '#!/bin/sh\n{{ basename "$0"; printf "%s\\n" "$@"; echo "{end}"; }} >> "{calls}"\nexit {code}\n'

#: the line a stand-in ends each recorded call with
_END_OF_CALL = "--end-of-call--"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="test.sh is bash; none on this host")


@dataclass(frozen=True)
class _Run:
    """what one invocation of the staged script did.

    :param returncode: the script's exit status
    :ptype returncode: int
    :param stderr: what it printed to stderr
    :ptype stderr: str
    :param argv: the first call's stand-in name and arguments, or empty when neither was called
    :ptype argv: list[str]
    :param calls: every call's stand-in name and arguments, in order
    :ptype calls: tuple[tuple[str, ...], ...]
    """

    returncode: int
    stderr: str
    argv: list[str]
    calls: tuple[tuple[str, ...], ...] = ()


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A miniature repo: the script, two packages with tests, and a root pyproject.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: the repo root
    :rtype: Path
    """
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    shutil.copy(_SCRIPT, root / "scripts" / "test.sh")
    (root / "scripts" / "test.sh").chmod(0o755)
    # the route test.sh sources, and the mark reader it runs
    for helper in ("_route.sh", "integration_marks.py"):
        shutil.copy(_REPO_ROOT / "scripts" / helper, root / "scripts" / helper)
    # the areas an --area run cuts the release suite's files to
    shutil.copy(_REPO_ROOT / ".testament.toml", root / ".testament.toml")
    for package in ("evals", "core"):
        (root / "packages" / package / "tests").mkdir(parents=True)
    (root / _EVALS_FILE).write_text("def test_y() -> None:\n    pass\n")
    (root / "pyproject.toml").write_text("[project]\nname = 'fixture'\n")
    # files and a directory that options name as their values, all existing
    (root / "packages" / "core" / "src").mkdir()
    for name in ("out.log", "report.jsonl", "report.html", ".coveragerc"):
        (root / name).write_text("")
    (root / "packages" / "core" / "tests" / "out.log").write_text("")
    return root


def _run(
    repo: Path,
    args: list[str],
    *,
    testament: bool = True,
    env: dict[str, str] | None = None,
    testament_exit: int = 0,
    suite_exits: dict[str, int] | None = None,
) -> _Run:
    """Run the staged script with recording stand-ins for ``uv`` and, optionally, ``testament``.

    :param repo: the miniature repo root
    :ptype repo: Path
    :param args: the script's arguments
    :ptype args: list[str]
    :param testament: whether a ``testament`` is on PATH
    :ptype testament: bool
    :param env: extra environment for the run
    :ptype env: dict[str, str] | None
    :param testament_exit: the exit status the ``testament`` stand-in returns
    :ptype testament_exit: int
    :param suite_exits: the exit status of ``testament run --suite <name>`` by suite, in place of ``testament_exit``
    :ptype suite_exits: dict[str, int] | None
    :return: what the run did
    :rtype: _Run
    """
    bin_dir = repo.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = repo.parent / "calls.txt"
    calls.unlink(missing_ok=True)
    for name in ("uv", "testament") if testament else ("uv",):
        stand_in = bin_dir / name
        script = _RECORDER.format(calls=calls, end=_END_OF_CALL, code=testament_exit if name == "testament" else 0)
        if name == "testament" and suite_exits:
            cases = "".join(f'    "run --suite {suite}") exit {code} ;;\n' for suite, code in suite_exits.items())
            script = script.replace("\nexit ", f'\ncase "$1 $2 $3" in\n{cases}esac\nexit ', 1)
        stand_in.write_text(script)
        stand_in.chmod(0o755)
    # the mark reader's interpreter (test.sh runs scripts/integration_marks.py), wherever this host keeps it
    python = shutil.which("python3")
    assert python is not None
    (bin_dir / "python3").unlink(missing_ok=True)
    (bin_dir / "python3").symlink_to(python)
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "test.sh"), *args],
        cwd=repo,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", **(env or {})},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    recorded: list[tuple[str, ...]] = []
    current: list[str] = []
    for line in calls.read_text().splitlines() if calls.exists() else []:
        if line == _END_OF_CALL:
            recorded.append(tuple(current))
            current = []
        else:
            current.append(line)
    argv = list(recorded[0]) if recorded else []
    return _Run(result.returncode, result.stderr, argv, tuple(recorded))


class TestNamedTestPathsRunAlone:
    """A package name with test paths runs those paths, not the package's whole ``tests/``."""

    def test_a_file_goes_to_the_pool_alone(self, repo: Path) -> None:
        """the file, and not ``packages/evals/tests/`` beside it.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", _EVALS_FILE, "-q"])
        assert run.returncode == 0, run.stderr
        assert run.argv == [*_POOL, "--", _EVALS_FILE, "-q"]

    def test_a_node_id_goes_to_the_pool_alone(self, repo: Path) -> None:
        """``file.py::name`` counts as a test path when the file exists.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        node = f"{_EVALS_FILE}::test_y"
        run = _run(repo, ["evals", node])
        assert run.argv == [*_POOL, "--", node]

    def test_a_file_runs_alone_on_the_local_route(self, repo: Path) -> None:
        """without testament, the same file runs locally and alone.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", _EVALS_FILE, "-q"], testament=False)
        assert run.returncode == 0, run.stderr
        assert run.argv == ["uv", "run", "pytest", _EVALS_FILE, "-q"]

    def test_a_file_runs_alone_on_an_env_gated_local_run(self, repo: Path) -> None:
        """a recording run of one file records that file, not the whole suite.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, [_EVALS_FILE], env={"THREETEARS_EVALS_RECORD": "1"})
        assert run.argv == ["uv", "run", "pytest", _EVALS_FILE]
        assert "running locally, not via testament: an environment gate is set" in run.stderr

    def test_a_tavily_key_keeps_the_run_local(self, repo: Path) -> None:
        """the live Tavily tier is a ``secrets`` test the pool deselects: with its key set, the run stays here.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", _EVALS_FILE], env={"TAVILY_API_KEY": "a-key"})
        assert run.argv == ["uv", "run", "pytest", _EVALS_FILE]
        assert "running locally, not via testament: an environment gate is set" in run.stderr


class TestAnotherSuite:
    """``--suite NAME`` sends the run to that suite of the manifest, in place of ``default``, and only on the pool."""

    _INTEGRATION_DIR = "packages/core/tests/integration"

    @pytest.fixture
    def integration_dir(self, repo: Path) -> str:
        """an integration directory in the miniature repo.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: its repo-relative path
        :rtype: str
        """
        (repo / self._INTEGRATION_DIR).mkdir(parents=True)
        return self._INTEGRATION_DIR

    @pytest.mark.parametrize(
        "suite",
        [pytest.param(["--suite", "integration"], id="apart"), pytest.param(["--suite=integration"], id="joined")],
    )
    def test_the_named_suite_replaces_default(self, repo: Path, integration_dir: str, suite: list[str]) -> None:
        """the run names the one suite given, never ``default`` beside it.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param integration_dir: a directory to run
        :ptype integration_dir: str
        :param suite: the flag, in either form
        :ptype suite: list[str]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, [*suite, integration_dir, "-rs"])
        assert run.returncode == 0, run.stderr
        assert run.argv == ["testament", "run", "--suite", "integration", "--", integration_dir, "-rs"]
        assert "suite integration" in run.stderr.splitlines()[0]

    def test_a_package_with_a_suite_runs_the_package_there(self, repo: Path) -> None:
        """``core --suite integration`` sends core's tests to that suite.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "--suite", "integration"])
        assert run.argv == ["testament", "run", "--suite", "integration", "--", "packages/core/tests/"]

    def test_areas_resolve_against_the_suite_named(self, repo: Path) -> None:
        """an area goes to testament beside the suite it belongs to.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--suite", "integration", "--area", "nats"])
        assert run.argv == ["testament", "run", "--suite", "integration", "--area", "nats", "--"]

    def test_a_suite_with_no_name_is_refused(self, repo: Path) -> None:
        """``--suite`` at the end names nothing.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "--suite"])
        assert run.returncode == 2
        assert run.argv == []
        assert "--suite needs a suite name" in run.stderr

    @pytest.mark.parametrize(
        ("env", "testament"),
        [
            pytest.param({"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "debugging"}, True, id="off-with-reason"),
            pytest.param({"THREETEARS_EVALS_RECORD": "1"}, True, id="env-gate"),
            pytest.param({"CI": "true"}, True, id="ci"),
            pytest.param({}, False, id="no-testament"),
        ],
    )
    def test_a_local_run_refuses_a_suite_other_than_default(
        self, repo: Path, integration_dir: str, env: dict[str, str], testament: bool
    ) -> None:
        """a suite is the pool's, and this script's local run is the unit suite's: it refuses, running nothing.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param integration_dir: a directory to run
        :ptype integration_dir: str
        :param env: extra environment for the run
        :ptype env: dict[str, str]
        :param testament: whether a ``testament`` is on PATH
        :ptype testament: bool
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--suite", "integration", integration_dir], testament=testament, env=env)
        assert run.returncode == 2
        assert run.argv == []
        assert "--suite integration selects a suite on the testament pool, and this run is local" in run.stderr

    def test_default_named_on_a_local_run_is_the_local_run(self, repo: Path) -> None:
        """``--suite default`` is what a local run is anyway.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "--suite", "default"], testament=False)
        assert run.returncode == 0, run.stderr
        assert run.argv == ["uv", "run", "pytest", "packages/core/tests/", "-m", "not long_simulation"]

    def test_a_local_flag_with_a_suite_is_refused(self, repo: Path) -> None:
        """named files with ``-s`` would run here, outside the suite named, so the pair is refused.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--suite", "integration", _EVALS_FILE, "-s"])
        assert run.returncode == 2
        assert run.argv == []
        assert "--suite integration runs on the testament pool, and -s keeps this run local" in run.stderr

    @pytest.mark.parametrize(
        ("suite", "advice"),
        [
            pytest.param("integration", "./scripts/test-integration.sh --pdb", id="integration"),
            pytest.param("mcp_floor", "./scripts/test-mcp-floor.sh --pdb -n 0", id="mcp-floor"),
            pytest.param("otel_floor", "./scripts/test-otel-floor.sh --pdb", id="otel-floor"),
            pytest.param("sidecar", "./scripts/test-sidecar.sh --pdb", id="sidecar"),
        ],
    )
    def test_a_local_flag_on_a_whole_suite_names_that_suites_own_script(
        self, repo: Path, suite: str, advice: str
    ) -> None:
        """a floor suite run through this script's local form would test the locked versions, so the advice is the
        suite's own script, never ``test.sh <package> <file>``.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param suite: the suite named
        :ptype suite: str
        :param advice: the command the refusal gives
        :ptype advice: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--suite", suite, "--pdb"])
        assert run.returncode == 2
        assert run.argv == []
        assert run.stderr.rstrip().endswith(advice)
        assert "./scripts/test.sh" not in run.stderr


class TestAPackageWithOnlyFlagsRunsTheWholePackage:
    """Flags, and the values of flags, are not test paths."""

    def test_flags_only(self, repo: Path) -> None:
        """``evals -q`` is the whole package, as before.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", "-q"])
        assert run.argv == [*_POOL, "--", "packages/evals/tests/", "-q"]

    def test_a_package_runs_its_loop_timing_suite_after_the_default_one(self, repo: Path) -> None:
        """a whole package runs its event-loop wall-clock tests in their own suite too, one batch a runner.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", "-q"])
        assert run.returncode == 0, run.stderr
        assert run.calls == (
            (*_POOL, "--", "packages/evals/tests/", "-q"),
            ("testament", "run", "--suite", "loop_timing", "--", "packages/evals/tests/", "-q"),
        )

    def test_a_flag_value_that_names_a_file_is_not_a_test_path(self, repo: Path) -> None:
        """``-c pyproject.toml`` names an existing file, but as the option's value.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "-c", "pyproject.toml", "-k", "lease"])
        assert run.argv == [*_POOL, "--", "packages/core/tests/", "-c", "pyproject.toml", "-k", "lease"]

    def test_a_word_that_is_not_a_path_is_not_a_test_path(self, repo: Path) -> None:
        """a ``-k`` expression's operand is passed through, not taken for a path.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "-k", "lease", "nonexistent_test.py"])
        assert run.argv[:6] == [*_POOL, "--", "packages/core/tests/"]


_RELEASE_FILE = "packages/core/tests/test_reads_a_tag.py"


class TestTheBannerSaysWhatIsLeftOut:
    """the unit suite deselects four kinds of test without a word; the line before the run says which and what runs
    them, and never that a suite follows which does not."""

    def test_named_files(self, repo: Path) -> None:
        """no loop_timing suite follows a named file, so its timing tests are among those left out.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", _EVALS_FILE, "-x"])
        assert [call[3] for call in run.calls] == ["default"]
        banner = run.stderr.splitlines()[0]
        assert "marked integration, loop_timing, docker or secrets is left out" in banner
        assert "./scripts/test-integration.sh <path>" in banner and "--suite loop_timing <path>" in banner
        assert "./scripts/test-integration.sh --here" in banner
        assert "after it" not in banner

    def test_a_package(self, repo: Path) -> None:
        """a package's loop_timing suite does follow, and the line says so.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core"])
        assert [call[3] for call in run.calls] == ["default", "loop_timing"]
        assert "the package's loop_timing tests in their own suite after it" in run.stderr.splitlines()[0]

    def test_the_whole_suite(self, repo: Path) -> None:
        """a whole run sends no loop_timing suite.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, [])
        assert "loop_timing" not in [call[3] for call in run.calls]
        assert "loop_timing tests in CI, or with a package's own run" in run.stderr.splitlines()[0]


class TestTheFirstFailureEndsTheRun:
    """``-x`` on a package: a suite that fails is the last one sent, as pytest's one session would stop there."""

    @pytest.mark.parametrize("flag", ["-x", "--exitfirst", "-vx"])
    def test_a_failing_unit_suite_sends_no_other(self, repo: Path, flag: str) -> None:
        """the loop_timing suite would wait for a quiet runner to say more about a run already red.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param flag: the flag, in one of its spellings
        :ptype flag: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", flag], suite_exits={"default": 1})
        assert run.returncode == 1
        assert [call[3] for call in run.calls] == ["default"]
        assert "-x stopped the run at a failure" in run.stderr

    @pytest.mark.parametrize(
        ("args", "exits"),
        [
            pytest.param(["core"], {"default": 1}, id="a-failure-without-x"),
            pytest.param(["core", "-rx"], {"default": 1}, id="a-report-of-xfails"),
            pytest.param(["core", "-x"], {"default": 5}, id="nothing-collected"),
            pytest.param(["core", "-x"], {"default": 75}, id="no-verdict"),
            pytest.param(["core", "-x"], {}, id="a-pass"),
        ],
    )
    def test_anything_else_sends_the_next(self, repo: Path, args: list[str], exits: dict[str, int]) -> None:
        """only a failure under ``-x`` ends the run early.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param args: the script's arguments
        :ptype args: list[str]
        :param exits: each suite's exit status
        :ptype exits: dict[str, int]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, args, suite_exits=exits)
        assert [call[3] for call in run.calls] == ["default", "loop_timing"]
        assert "-x stopped the run" not in run.stderr


class TestTheReleaseSuiteRunsWhereTheUnitSuiteDoes:
    """the tests marked ``release_tags`` run in the manifest's ``release`` suite, the one that ships tags, after the
    unit suite, which deselects them, wherever the run's selection holds one."""

    @pytest.fixture
    def marked(self, repo: Path) -> str:
        """a test file in the miniature repo that marks a test ``release_tags``.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: its repo-relative path
        :rtype: str
        """
        (repo / _RELEASE_FILE).write_text(
            "import pytest\n\n\n@pytest.mark.release_tags\ndef test_tag() -> None:\n    pass\n\n\n"
            "def test_plain() -> None:\n    pass\n"
        )
        return _RELEASE_FILE

    def test_a_package_runs_its_marked_files_in_the_release_suite(self, repo: Path, marked: str) -> None:
        """the package's marked files alone, not its whole ``tests/``, so the suite collects nothing else.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "-q"])
        assert run.returncode == 0, run.stderr
        assert run.calls == (
            (*_POOL, "--", "packages/core/tests/", "-q"),
            ("testament", "run", "--suite", "loop_timing", "--", "packages/core/tests/", "-q"),
            ("testament", "run", "--suite", "release", "--", marked, "-q"),
        )

    @pytest.mark.parametrize("option", [["--junit-xml=out.xml"], ["--junitxml", "out.xml"]], ids=["joined", "apart"])
    def test_each_suite_writes_a_junit_report_of_its_own(self, repo: Path, marked: str, option: list[str]) -> None:
        """Flips if a later suite writes its report over the unit suite's, which then reads as the whole run's.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the package's marked file
        :ptype marked: str
        :param option: the report path, as the caller spelled it
        :ptype option: list[str]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", *option])
        assert run.returncode == 0, run.stderr
        assert [call[-1].removeprefix("--junit-xml=") for call in run.calls] == [
            "out.xml",
            "out.loop_timing.xml",
            "out.release.xml",
        ]

    def test_a_python3_too_old_to_read_the_marks_is_refused_before_any_suite_runs(
        self, repo: Path, marked: str
    ) -> None:
        """Flips if an old ``python3`` first stops the run after the unit suite passed, which reads as a red.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the package's marked file
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        old = repo.parent / "old"
        old.mkdir()
        (old / "python3").write_text("#!/bin/sh\nexit 1\n")
        (old / "python3").chmod(0o755)
        run = _run(repo, ["core"], env={"PATH": f"{old}:{repo.parent / 'bin'}:/usr/bin:/bin"})
        assert run.returncode == 2 and run.calls == (), run.stderr
        assert "no python3 of 3.11 or later" in run.stderr
        whole = _run(repo, [], env={"PATH": f"{old}:{repo.parent / 'bin'}:/usr/bin:/bin"})
        assert whole.returncode == 0 and len(whole.calls) == 2, "a whole run reads no marks, so it needs no python3"

    def test_a_package_with_no_marked_file_runs_no_release_suite(self, repo: Path, marked: str) -> None:
        """evals holds no marked file in the miniature repo, so its run makes no release-suite call.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: a marked file in another package
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals"])
        assert [call[3] for call in run.calls] == ["default", "loop_timing"]

    def test_named_files_holding_a_marked_one_run_there_too(self, repo: Path, marked: str) -> None:
        """the same selection goes to the release suite, which keeps only its marked tests.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", _EVALS_FILE, f"{marked}::test_tag", "-q"])
        assert run.calls == (
            (*_POOL, "--", _EVALS_FILE, f"{marked}::test_tag", "-q"),
            ("testament", "run", "--suite", "release", "--", f"{marked}::test_tag", "-q"),
        )

    def test_only_the_marked_files_among_named_ones_reach_the_release_suite(self, repo: Path, marked: str) -> None:
        """the unmarked file is the unit suite's alone: the release suite would collect it only to deselect it.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", f"./{marked}", _EVALS_FILE, "-k", "tag"])
        assert run.calls == (
            (*_POOL, "--", f"./{marked}", _EVALS_FILE, "-k", "tag"),
            ("testament", "run", "--suite", "release", "--", marked, "-k", "tag"),
        )

    def test_named_files_with_none_marked_run_no_release_suite(self, repo: Path, marked: str) -> None:
        """
        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: a marked file not named
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", _EVALS_FILE])
        assert run.calls == ((*_POOL, "--", _EVALS_FILE),)

    def test_a_whole_run_runs_the_release_suite_s_own_selection(self, repo: Path) -> None:
        """
        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["-q"])
        assert run.calls == ((*_POOL, "--", "-q"), ("testament", "run", "--suite", "release", "--", "-q"))

    @pytest.mark.parametrize(
        ("areas", "runs_release"),
        [
            pytest.param(["--not-area", "evals"], True, id="not-area-keeps-core"),
            pytest.param(["--area=core"], True, id="area-of-the-file"),
            pytest.param(["--area", "evals"], False, id="area-without-it"),
        ],
    )
    def test_an_area_run_sends_the_release_suite_its_areas_marked_files(
        self, repo: Path, marked: str, areas: list[str], runs_release: bool
    ) -> None:
        """the release suite has no areas, so the run cuts the marked files to the areas named and sends those.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file, in the `core` area
        :ptype marked: str
        :param areas: the area options
        :ptype areas: list[str]
        :param runs_release: whether the area holds the marked file
        :ptype runs_release: bool
        :return: nothing
        :rtype: None
        """
        run = _run(repo, areas)
        assert run.returncode == 0, run.stderr
        assert run.calls[0] == (*_POOL, *areas, "--")
        release = [call for call in run.calls if call[3] == "release"]
        assert release == ([("testament", "run", "--suite", "release", "--", marked)] if runs_release else [])

    @pytest.mark.parametrize(
        ("args", "release"),
        [
            pytest.param(["--changed-since", "origin/develop"], ("--",), id="whole-run"),
            pytest.param(["--changed-since=origin/develop", "-q"], ("--", "-q"), id="whole-run-joined"),
            pytest.param(["core", "--changed-since", "origin/develop"], ("--", _RELEASE_FILE), id="package"),
            pytest.param(
                ["core", _RELEASE_FILE, "--changed-since", "origin/develop"], ("--", _RELEASE_FILE), id="named-file"
            ),
        ],
    )
    def test_changed_since_leaves_the_release_suite_s_selection_whole(
        self, repo: Path, marked: str, args: list[str], release: tuple[str, ...]
    ) -> None:
        """the unit suite takes ``--changed-since``; the release suite, which has no areas, runs what the run selects
        as it would without it, as testament runs a suite with no areas whole under one.

        Flips if ``--changed-since`` reaches the mark reader's area cut, which refuses it and ends a passing run red,
        or the release suite's own call, which testament refuses for a suite with no areas.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file
        :ptype marked: str
        :param args: the script's arguments
        :ptype args: list[str]
        :param release: what the release suite's call carries after ``--suite release``
        :ptype release: tuple[str, ...]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, args)
        assert run.returncode == 0, run.stderr
        assert run.calls[0][:4] == tuple(_POOL)
        assert any(arg.startswith("--changed-since") for arg in run.calls[0][4:]), run.calls[0]
        assert [call for call in run.calls if call[3] == "release"] == [
            ("testament", "run", "--suite", "release", *release)
        ]

    def test_a_file_named_whole_or_through_its_directory_is_not_narrowed(self, repo: Path, marked: str) -> None:
        """a node id narrows its file only when every named path reaching the file is a node id into it.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        for selection in (["packages/core/tests/", f"{marked}::test_tag"], [marked, f"{marked}::test_tag"]):
            run = _run(repo, ["core", *selection])
            assert run.calls[-1] == ("testament", "run", "--suite", "release", "--", marked), selection

    @pytest.mark.parametrize(
        ("selection", "exits", "verdict"),
        [
            # any suite failed: its status, whatever the others say
            pytest.param("marked", {"default": 1, "release": 0}, 1, id="unit-failed"),
            pytest.param(
                "package", {"default": 0, "loop_timing": 1, "release": 0}, 1, id="timing-failed-release-passed"
            ),
            pytest.param("package", {"default": 0, "loop_timing": 0, "release": 1}, 1, id="release-failed"),
            pytest.param("node", {"default": 5, "release": 1}, 1, id="unit-empty-release-failed"),
            pytest.param("marked", {"default": 1, "release": 75}, 1, id="failure-beats-no-verdict"),
            # otherwise, no verdict: 2
            pytest.param("node", {"default": 5, "release": 75}, 2, id="unit-empty-release-unserved"),
            pytest.param("package", {"default": 0, "loop_timing": 75, "release": 0}, 2, id="timing-unserved"),
            pytest.param("package", {"default": 5, "loop_timing": 5, "release": 2}, 2, id="empty-and-no-verdict"),
            # otherwise, every suite collected nothing: 5
            pytest.param("marked-k", {"default": 5, "release": 5}, 5, id="nothing-collected-anywhere"),
            pytest.param("package", {"default": 5, "loop_timing": 5, "release": 5}, 5, id="package-collected-nothing"),
            # otherwise 0: a suite collecting nothing beside one that ran tests, as one pytest session would
            pytest.param("node", {"default": 5, "release": 0}, 0, id="only-release-tag-node-ids"),
            pytest.param("unmarked-and-node", {"default": 5, "release": 0}, 0, id="unit-empty-release-ran"),
            pytest.param("marked", {"default": 0, "release": 5}, 0, id="release-empty-unit-ran"),
            pytest.param("package", {"default": 0, "loop_timing": 5, "release": 0}, 0, id="package-without-timing"),
            pytest.param("package", {"default": 0, "loop_timing": 0, "release": 0}, 0, id="all-passed"),
        ],
    )
    def test_the_verdict_over_the_suites(
        self, repo: Path, marked: str, selection: str, exits: dict[str, int], verdict: int
    ) -> None:
        """one row of docs/testing.md's "test.sh's verdict over the suites it ran" table each: pytest's rule over one
        session, its suites' statuses taken together.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file (one release-tag test, `test_tag`, and one other, `test_plain`)
        :ptype marked: str
        :param selection: what the run names
        :ptype selection: str
        :param exits: each suite's status
        :ptype exits: dict[str, int]
        :param verdict: the run's exit status
        :ptype verdict: int
        :return: nothing
        :rtype: None
        """
        args = {
            "package": ["core"],
            "marked": ["core", marked],
            "marked-k": ["core", marked, "-k", "nothing"],
            "node": ["core", f"{marked}::test_tag"],
            "unmarked-and-node": ["core", _EVALS_FILE, f"{marked}::test_tag"],
        }[selection]
        run = _run(repo, args, suite_exits=exits)
        assert [call[3] for call in run.calls] == list(exits), run.calls
        assert run.returncode == verdict, run.stderr
        if 75 in exits.values() and verdict == 2:
            assert "testament exit 75" in run.stderr
            assert "An agent stops here and tells the person" in run.stderr.strip().splitlines()[-1]

    def test_no_verdict_from_the_unit_suite_runs_no_release_suite(self, repo: Path, marked: str) -> None:
        """
        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", marked], testament_exit=2)
        assert run.returncode == 2
        assert run.calls == ((*_POOL, "--", marked),)

    def test_a_release_suite_failure_fails_the_run(self, repo: Path, marked: str) -> None:
        """
        :param repo: the miniature repo root
        :ptype repo: Path
        :param marked: the marked file
        :ptype marked: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", marked], testament_exit=1)
        assert run.returncode == 1
        assert [call[3] for call in run.calls] == ["default", "release"]
        assert "release suite exit 1" in run.stderr


class TestAnOptionsValueIsNotATestPath:
    """An existing file or directory given as an option's value leaves the package's ``tests/`` in place.

    Taking one for a test path would drop ``packages/<package>/tests/`` and hand the pool every test
    the run's other arguments reach, or none, with the package name silently ignored.
    """

    @pytest.mark.parametrize(
        "options",
        [
            pytest.param(["--log-file", "out.log"], id="log-file"),
            pytest.param(["--report-log", "report.jsonl"], id="report-log"),
            pytest.param(["--html", "report.html"], id="html"),
            pytest.param(["--cov", "packages/core/src"], id="cov-dir-under-packages"),
            pytest.param(["--cov-config", ".coveragerc"], id="cov-config"),
            pytest.param(["--log-file", "packages/core/tests/out.log"], id="log-file-under-tests"),
            pytest.param(["--an-unlisted-option", "report.html"], id="unlisted-option"),
        ],
    )
    def test_the_package_still_runs_whole(self, repo: Path, options: list[str]) -> None:
        """each value names something that exists, and none is a test path.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param options: an option and its value, written apart
        :ptype options: list[str]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", *options, "-q"])
        assert run.argv == [*_POOL, "--", "packages/core/tests/", *options, "-q"]

    def test_the_same_on_the_local_route(self, repo: Path) -> None:
        """without testament, ``--cov <dir>`` still runs the package's tests.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "--cov", "packages/core/src"], testament=False)
        assert run.argv == [
            "uv",
            "run",
            "pytest",
            "packages/core/tests/",
            "-m",
            "not long_simulation",
            "--cov",
            "packages/core/src",
        ]

    def test_an_option_after_cov_is_not_its_value(self, repo: Path) -> None:
        """``--cov``'s value is optional: ``--cov -q <file>`` still names the file.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", "--cov", "-q", _EVALS_FILE])
        assert run.argv == [*_POOL, "--", "--cov", "-q", _EVALS_FILE]


class TestWhatCountsAsATestPath:
    """A ``.py`` file, a node id or a directory, under ``packages/`` or ``tests/``, however it is spelled."""

    @pytest.mark.parametrize(
        "path",
        [
            pytest.param(f"./{_EVALS_FILE}", id="dot-slash"),
            pytest.param("packages/evals/tests", id="directory"),
            pytest.param("ABSOLUTE", id="absolute"),
        ],
    )
    def test_it_runs_alone(self, repo: Path, path: str) -> None:
        """each spelling replaces the package's ``tests/``.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param path: the test path as given, ``ABSOLUTE`` for the file's absolute path
        :ptype path: str
        :return: nothing
        :rtype: None
        """
        if path == "ABSOLUTE":
            path = str(repo / _EVALS_FILE)
        run = _run(repo, ["evals", path])
        assert run.argv == [*_POOL, "--", path]

    def test_a_non_python_file_outside_the_test_trees_is_not_one(self, repo: Path) -> None:
        """``pyproject.toml`` exists, but it names no tests.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "pyproject.toml"])
        assert run.argv == [*_POOL, "--", "packages/core/tests/", "pyproject.toml"]


class TestTestamentOffNeedsAReason:
    """``TESTAMENT=off`` takes a run off the pool only with ``TESTAMENT_OFF_REASON`` set."""

    def test_without_a_reason_it_exits_2_and_runs_nothing(self, repo: Path) -> None:
        """the message says how to run on the pool and how to state a reason.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", _EVALS_FILE], env={"TESTAMENT": "off"})
        assert run.returncode == 2
        assert run.argv == []
        assert "TESTAMENT_OFF_REASON" in run.stderr
        assert "./scripts/test.sh <package> <test file>" in run.stderr
        assert len(run.stderr.strip().splitlines()) == 1

    def test_an_empty_reason_is_no_reason(self, repo: Path) -> None:
        """an empty ``TESTAMENT_OFF_REASON`` is refused like a missing one.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core"], env={"TESTAMENT": "off", "TESTAMENT_OFF_REASON": ""})
        assert run.returncode == 2
        assert run.argv == []

    def test_with_a_reason_it_runs_locally_and_says_why(self, repo: Path) -> None:
        """the reason is printed on the line every local-only run prints.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core"], env={"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "debugging under pdb"})
        assert run.returncode == 0, run.stderr
        assert "test.sh: running locally, not via testament: debugging under pdb" in run.stderr
        assert run.argv == ["uv", "run", "pytest", "packages/core/tests/", "-m", "not long_simulation"]
        assert "the pool runs named test files too" not in run.stderr

    def test_named_files_with_a_reason_run_here_and_are_told_the_pool_takes_them(self, repo: Path) -> None:
        """a reason still takes named files local, and the run says the pool would have taken them.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(
            repo, ["evals", _EVALS_FILE], env={"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "delegate, named files"}
        )
        assert run.returncode == 0, run.stderr
        assert run.argv == ["uv", "run", "pytest", _EVALS_FILE]
        assert "the pool runs named test files too" in run.stderr

    def test_named_files_a_flag_keeps_here_anyway_are_not_told_so(self, repo: Path) -> None:
        """``-s`` needs this terminal, so dropping TESTAMENT=off would not send the run to the pool.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", _EVALS_FILE, "-s"], env={"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "printing"})
        assert run.argv == ["uv", "run", "pytest", _EVALS_FILE, "-s"]
        assert "the pool runs named test files too" not in run.stderr

    @pytest.mark.parametrize(
        ("args", "env", "testament"),
        [
            pytest.param(["core"], {"THREETEARS_EVALS_RECORD": "1"}, True, id="env-gate"),
            pytest.param(["core"], {"CI": "true"}, True, id="ci"),
            pytest.param(["core"], {}, False, id="no-testament"),
        ],
    )
    def test_the_automatic_local_routes_need_no_reason(
        self, repo: Path, args: list[str], env: dict[str, str], testament: bool
    ) -> None:
        """a run that goes local on its own does not ask why.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param args: the script's arguments
        :ptype args: list[str]
        :param env: extra environment for the run
        :ptype env: dict[str, str]
        :param testament: whether a ``testament`` is on PATH
        :ptype testament: bool
        :return: nothing
        :rtype: None
        """
        run = _run(repo, args, testament=testament, env={"TESTAMENT": "off", **env})
        assert run.returncode == 0, run.stderr
        assert run.argv[:3] == ["uv", "run", "pytest"]


class TestAreasGoToTestament:
    """``--area``, ``--not-area`` and ``--changed-since`` are testament's flags: they go ahead of the pytest
    selection."""

    @pytest.mark.parametrize(
        ("args", "argv"),
        [
            pytest.param(["--not-area", "evals"], [*_POOL, "--not-area", "evals", "--"], id="not-area"),
            pytest.param(["--area=core", "-q"], [*_POOL, "--area=core", "--", "-q"], id="joined-value"),
            pytest.param(
                ["--not-area", "evals", "--not-area", "enforcement", "-q"],
                [*_POOL, "--not-area", "evals", "--not-area", "enforcement", "--", "-q"],
                id="repeated",
            ),
            pytest.param(
                ["core", "--area", "core"],
                [*_POOL, "--area", "core", "--", "packages/core/tests/"],
                id="with-a-package",
            ),
            pytest.param(
                ["evals", _EVALS_FILE, "--area", "evals"],
                [*_POOL, "--area", "evals", "--", _EVALS_FILE],
                id="with-a-test-path",
            ),
            pytest.param(
                ["--changed-since", "origin/develop", "-q"],
                [*_POOL, "--changed-since", "origin/develop", "--", "-q"],
                id="changed-since",
            ),
            pytest.param(
                ["--changed-since=origin/evals/main"],
                [*_POOL, "--changed-since=origin/evals/main", "--"],
                id="changed-since-joined",
            ),
        ],
    )
    def test_they_reach_testament_not_pytest(self, repo: Path, args: list[str], argv: list[str]) -> None:
        """the area flags and their values come before ``--``; everything else after it, as before.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param args: the script's arguments
        :ptype args: list[str]
        :param argv: what testament is called with
        :ptype argv: list[str]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, args)
        assert run.returncode == 0, run.stderr
        assert run.argv == argv

    def test_a_flag_without_its_name_runs_nothing(self, repo: Path) -> None:
        """``--area`` last on the line names no area, so nothing runs.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["-q", "--area"])
        assert run.returncode == 2
        assert run.argv == []
        assert "--area needs an area name" in run.stderr

    def test_changed_since_without_its_ref_runs_nothing(self, repo: Path) -> None:
        """Flips if ``--changed-since`` last on the line reaches testament with no ref, or pytest as a path.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["-q", "--changed-since"])
        assert run.returncode == 2
        assert run.argv == []
        assert "--changed-since needs a git ref" in run.stderr

    @pytest.mark.parametrize(
        ("args", "env", "testament"),
        [
            pytest.param(["--not-area", "evals"], {}, False, id="no-testament"),
            pytest.param(["--not-area", "evals"], {"CI": "true"}, True, id="ci"),
            pytest.param(["--not-area", "evals"], {"THREETEARS_EVALS_RECORD": "1"}, True, id="env-gate"),
            pytest.param(
                ["--not-area", "evals"], {"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "debugging"}, True, id="off"
            ),
            pytest.param(["--changed-since", "origin/develop"], {"CI": "true"}, True, id="changed-since-ci"),
        ],
    )
    def test_a_local_run_refuses_them(self, repo: Path, args: list[str], env: dict[str, str], testament: bool) -> None:
        """only the pool knows the areas, so a local run refuses rather than run the whole suite.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param args: the script's arguments
        :ptype args: list[str]
        :param env: extra environment for the run
        :ptype env: dict[str, str]
        :param testament: whether a ``testament`` is on PATH
        :ptype testament: bool
        :return: nothing
        :rtype: None
        """
        run = _run(repo, args, testament=testament, env=env)
        assert run.returncode == 2
        assert run.argv == []
        assert "--area and --not-area select on the testament pool" in run.stderr


class TestDashMGoesToThePool:
    """testament narrows the manifest's marker expression by a ``-m`` given here, so ``-m`` no longer keeps a run local."""

    def test_a_package_run_with_dash_m(self, repo: Path) -> None:
        """the ``-m`` rides after the package's tests, for testament to AND with the manifest's own.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "-m", "slow"])
        assert run.returncode == 0, run.stderr
        assert run.argv == [*_POOL, "--", "packages/core/tests/", "-m", "slow"]

    def test_with_areas(self, repo: Path) -> None:
        """areas and ``-m`` together reach testament.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--not-area", "evals", "-m", "slow"])
        assert run.returncode == 0, run.stderr
        assert run.argv == [*_POOL, "--not-area", "evals", "--", "-m", "slow"]

    def test_a_local_whole_suite_run_keeps_the_callers_marks(self, repo: Path) -> None:
        """on the local route the caller's ``-m`` is the selection, as before.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        one = _run(repo, ["core", "-m", "slow"], env={"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "debugging"})
        assert one.argv == ["uv", "run", "pytest", "packages/core/tests/", "-m", "slow"]
        run = _run(repo, ["-m", "slow"], env={"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "debugging"})
        assert run.returncode == 0, run.stderr
        assert run.argv[:4] == ["uv", "run", "pytest", "packages/"]
        assert run.argv[-2:] == ["-m", "slow"]


class TestFlagsThatNeedOneLocalProcess:
    """``--sw``, ``-s``, ``--pdb`` and their kin: the pool can't take them, and the manifest is pool-only.

    A run naming only test files runs here with them; a wider one is refused rather than load this machine. The flags
    the pool takes itself (``-x``, ``--maxfail``, ``--lf``, ``--ff``, ``-n``) keep nothing here.
    """

    @pytest.mark.parametrize(
        "flags",
        [
            pytest.param(["--sw"], id="stepwise"),
            pytest.param(["--sw-skip"], id="stepwise-skip"),
            pytest.param(["--nf"], id="new-first"),
            pytest.param(["-xvs"], id="bundle-x-first"),
            pytest.param(["-s"], id="no-capture"),
            pytest.param(["-vs"], id="no-capture-bundle"),
            pytest.param(["-srx"], id="no-capture-before-a-value"),
            pytest.param(["--capture=no"], id="capture-no"),
            pytest.param(["--capture", "no"], id="capture-no-apart"),
            pytest.param(["--pdb"], id="pdb"),
            pytest.param(["--trace"], id="trace"),
        ],
    )
    def test_a_package_run_is_refused(self, repo: Path, flags: list[str]) -> None:
        """a whole package with such a flag runs nothing, and says how to run it.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param flags: the flags given
        :ptype flags: list[str]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", *flags])
        assert run.returncode == 2
        assert run.argv == []
        assert "needs one local pytest process" in run.stderr
        assert "name the files" in run.stderr

    def test_a_directory_is_wider_than_named_files(self, repo: Path) -> None:
        """a directory selection with ``-s`` is refused too.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", "packages/evals/tests", "-s"])
        assert run.returncode == 2
        assert run.argv == []

    @pytest.mark.parametrize(
        "selection",
        [pytest.param([_EVALS_FILE], id="file"), pytest.param([f"{_EVALS_FILE}::test_y"], id="node-id")],
    )
    def test_named_test_files_run_here_with_them(self, repo: Path, selection: list[str]) -> None:
        """named files with ``-s`` run locally, exactly as named, and say why.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param selection: the named tests
        :ptype selection: list[str]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", *selection, "-s"])
        assert run.returncode == 0, run.stderr
        assert run.argv == ["uv", "run", "pytest", *selection, "-s"]
        assert "running locally, not via testament: -s needs one local pytest process" in run.stderr

    @pytest.mark.parametrize(
        "flags",
        [
            pytest.param(["-rx"], id="report-chars"),
            pytest.param(["-rsx"], id="report-chars-with-s"),
            pytest.param(["-vv"], id="verbose"),
            pytest.param(["--capture", "sys"], id="capture-sys"),
            pytest.param(["-p", "no:randomly"], id="plugin"),
            pytest.param(["-x"], id="x"),
            pytest.param(["--exitfirst"], id="exitfirst"),
            pytest.param(["-vx"], id="x-bundle"),
            pytest.param(["-xrs"], id="x-bundle-before-a-value"),
            pytest.param(["--maxfail", "2"], id="maxfail"),
            pytest.param(["--maxfail=2"], id="maxfail-joined"),
            pytest.param(["--lf"], id="lf"),
            pytest.param(["--last-failed"], id="last-failed"),
            pytest.param(["--ff"], id="ff"),
            pytest.param(["--failed-first"], id="failed-first"),
            pytest.param(["-n", "4"], id="xdist"),
            pytest.param(["-n4"], id="xdist-joined"),
            pytest.param(["--numprocesses=auto"], id="numprocesses"),
        ],
    )
    @pytest.mark.parametrize(
        "selection", [pytest.param([], id="package"), pytest.param(["packages/core/tests/test_a.py"], id="file")]
    )
    def test_flags_that_keep_nothing_local_go_to_the_pool(
        self, repo: Path, flags: list[str], selection: list[str]
    ) -> None:
        """a report of skips is no ``-s``, and the pool stops at a failure, reruns the last ones and splits the work
        itself: these go to the pool as given, for a package and for a named file.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param flags: the flags given
        :ptype flags: list[str]
        :return: nothing
        :rtype: None
        """
        (repo / "packages/core/tests/test_a.py").write_text("def test_a() -> None:\n    pass\n")
        run = _run(repo, ["core", *selection, *flags])
        assert run.returncode == 0, run.stderr
        assert run.argv == [*_POOL, "--", *(selection or ["packages/core/tests/"]), *flags]
        assert not [call for call in run.calls if call[0] == "uv"], run.calls

    def test_areas_with_a_local_flag_are_refused(self, repo: Path) -> None:
        """named files with ``-s`` run here, where no areas exist, so an area flag beside them is refused.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["evals", _EVALS_FILE, "--area", "evals", "-s"])
        assert run.returncode == 2
        assert run.argv == []
        assert "-s keeps this run local; name test files instead" in run.stderr

    @pytest.mark.parametrize(
        ("env", "testament"),
        [
            pytest.param({"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "debugging"}, True, id="off-with-reason"),
            pytest.param({"THREETEARS_EVALS_RECORD": "1"}, True, id="env-gate"),
            pytest.param({"CI": "true"}, True, id="ci"),
            pytest.param({}, False, id="no-testament"),
        ],
    )
    def test_a_chosen_local_run_keeps_them(self, repo: Path, env: dict[str, str], testament: bool) -> None:
        """a run already going local takes the flag as it always did.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param env: extra environment for the run
        :ptype env: dict[str, str]
        :param testament: whether a ``testament`` is on PATH
        :ptype testament: bool
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "-x"], testament=testament, env=env)
        assert run.returncode == 0, run.stderr
        assert run.argv == ["uv", "run", "pytest", "packages/core/tests/", "-m", "not long_simulation", "-x"]


class TestTheManifest:
    """the pool's own settings that this script's routing relies on."""

    def test_the_pool_is_pool_only_and_leaves_out_every_local_only_kind(self) -> None:
        """a pool outage fails rather than run the suite here, and no local-only kind reaches a runner.

        :return: nothing
        :rtype: None
        """
        manifest = tomllib.loads((_REPO_ROOT / ".testament.toml").read_text())
        assert manifest["fallback"] == "pool-only"
        command = manifest["suites"]["default"]["command"]
        marks = command[command.index("-m") + 1]
        assert "not integration" in marks and "not loop_timing" in marks
        assert "not docker" in marks and "not secrets" in marks

    def test_the_suite_the_pool_route_names_is_the_manifest_s_unit_suite(self) -> None:
        """``--suite default`` names a suite the manifest declares, which also takes the paths and options it is given.

        :return: nothing
        :rtype: None
        """
        manifest = tomllib.loads((_REPO_ROOT / ".testament.toml").read_text())
        assert manifest["manifest_version"] == 3
        suite = manifest["suites"]["default"]
        assert suite["adapter"] == "pytest" and suite["default_for_paths"] is True
        assert suite["default_selection"] == ["packages/", "tests/"]
        # the suite a run names unless `--suite` says otherwise; the pool-route tests check it reaches testament
        assert 'SUITE="default"' in _SCRIPT.read_text()
        assert 'testament run --suite "$SUITE"' in _SCRIPT.read_text()

    def test_the_release_suite_alone_ships_tags_and_runs_only_the_release_tag_tests(self) -> None:
        """a tag set joins its suite's cache key, so no other suite ships one, and the unit suite deselects the mark.

        :return: nothing
        :rtype: None
        """
        manifest = tomllib.loads((_REPO_ROOT / ".testament.toml").read_text())
        assert "git" not in manifest
        suite = manifest["suites"]["release"]
        assert suite["git"] == {"tags": ["v[0-9]*"]} and "default_for_paths" not in suite
        marks = suite["command"][suite["command"].index("-m") + 1]
        assert marks == "release_tags and not integration and not loop_timing and not docker and not secrets"
        unit = manifest["suites"]["default"]["command"]
        assert "not release_tags" in unit[unit.index("-m") + 1]

    def test_the_integration_suite_runs_on_process_services_and_fails_a_missing_one(self) -> None:
        """``--suite integration`` names a suite whose services are child processes and whose skips are failures.

        Its ``env`` replaces the project's whole, so it repeats the uv cache. Its speed tests (``loop_timing``) run in
        ``integration_timing``, alone on a quiet runner, so it leaves them out.

        :return: nothing
        :rtype: None
        """
        manifest = tomllib.loads((_REPO_ROOT / ".testament.toml").read_text())
        suite = manifest["suites"]["integration"]
        assert suite["adapter"] == "pytest" and "default_for_paths" not in suite
        marks = suite["command"][suite["command"].index("-m") + 1]
        assert marks == "integration and not loop_timing and not docker and not secrets and not release_tags"
        assert suite["env"] == {
            "UV_CACHE_DIR": manifest["env"]["UV_CACHE_DIR"],
            "THREETEARS_TEST_SERVICES": "process",
            "THREETEARS_REQUIRE_SERVICES": "1",
        }


class TestWhenThePoolGivesNoVerdict:
    """testament's exit 2 means it gave no verdict on the tests; the last line says where to go on."""

    @pytest.mark.parametrize("args", [pytest.param(["core"], id="package"), pytest.param([], id="whole-suite")])
    def test_exit_2_ends_with_the_runbook_and_keeps_its_status(self, repo: Path, args: list[str]) -> None:
        """the status passes through, and the closing line names the runbook and the agents' rule.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param args: the script's arguments
        :ptype args: list[str]
        :return: nothing
        :rtype: None
        """
        run = _run(repo, args, testament_exit=2)
        assert run.returncode == 2
        last = run.stderr.strip().splitlines()[-1]
        assert 'docs/testing.md, "When the pool is down"' in last
        assert "An agent stops here and tells the person" in last
        assert "no package or whole-suite rerun with TESTAMENT=off" in last

    def test_an_integration_run_names_its_one_package_local_route(self, repo: Path) -> None:
        """after an integration run the closing line names the route the runbook allows, not the unit ban.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--suite", "integration"], testament_exit=2)
        assert run.returncode == 2
        last = run.stderr.strip().splitlines()[-1]
        assert "An agent stops here and tells the person" in last
        assert "one at a time on a machine with Docker, only if the person agrees" in last
        assert "no package or whole-suite rerun" not in last

    @pytest.mark.parametrize("suite", ["mcp_floor", "otel_floor", "sidecar"])
    def test_a_suite_with_a_script_of_its_own_names_that_scripts_local_run(self, repo: Path, suite: str) -> None:
        """after a floor or the sidecar the closing line names the script's own local form, a person's choice too.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param suite: the suite given no verdict
        :ptype suite: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--suite", suite], testament_exit=75)
        assert run.returncode == 2
        assert len(run.calls) == 1, "a local run took the pool's place"
        last = run.stderr.strip().splitlines()[-1]
        assert "An agent stops here and tells the person" in last
        assert "its script" in last and "only if the person agrees" in last
        assert "no package or whole-suite rerun" not in last

    def test_testament_s_exit_75_is_this_script_s_exit_2(self, repo: Path) -> None:
        """testament 0.46 exits 75 when the pool can't serve a run; the script still answers 2, with the runbook.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core"], testament_exit=75)
        assert run.returncode == 2
        assert "testament exit 75" in run.stderr
        last = run.stderr.strip().splitlines()[-1]
        assert 'docs/testing.md, "When the pool is down"' in last
        assert "An agent stops here and tells the person" in last

    def test_a_test_failure_passes_through_without_it(self, repo: Path) -> None:
        """a failing test (exit 1) is the code's, not the pool's: no runbook line.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core"], testament_exit=1)
        assert run.returncode == 1
        assert "gave no verdict" not in run.stderr

    def test_the_banner_points_at_the_runbook_not_at_a_local_run(self, repo: Path) -> None:
        """the line printed before the run no longer offers TESTAMENT=off as the way past the pool.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core"])
        banner = run.stderr.strip().splitlines()[0]
        assert banner.startswith("test.sh: via testament, pool only")
        assert "When the pool is down" in banner and "TESTAMENT=off" not in banner
