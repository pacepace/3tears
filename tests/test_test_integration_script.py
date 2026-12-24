"""behavioural tests for ``scripts/test-integration.sh``: the suite on the pool, ``--here`` on this machine.

The integration suite runs on the testament pool: the manifest's ``[suites.integration] default_selection``,
through ``scripts/test.sh --suite integration``, and nothing on this machine. ``--here`` runs the tests marked
``docker`` or ``secrets`` (the script's ``HERE_FILES``) locally. Where the pool route is not taken (no testament,
CI, ``TESTAMENT=off`` with a reason) the suite's paths run here through testcontainers, less the ``process_only``
modules. These tests pin each route, what a package or a named path selects, the dry run, the environment gates
the pool call clears, and test.sh's rules the pool call inherits.

Self-contained: both scripts are staged in a miniature repo under ``tmp_path`` beside a manifest of its
own, and ``testament`` and ``uv`` are stand-in executables on PATH that record their argv, so nothing
here runs a test or reaches the pool.

    ./scripts/test.sh tests/test_test_integration_script.py
"""

from __future__ import annotations

import os
import shlex
import shutil
import signal
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[1]

_SUITE_FILE = "packages/core/tests/integration/test_process_services.py"
_SUITE_DIR = "packages/scheduled-jobs/tests/integration"
_CORE_DIR = "packages/core/tests/integration"
_NATS_DIR = "packages/nats/tests/integration"

_MANIFEST = f"""manifest_version = 3
name = "fixture"

[suites.default]
adapter = "pytest"
command = ["uv", "run", "pytest", "-m", "not integration"]
default_selection = ["packages/", "tests/"]
default_for_paths = true

[suites.integration]
adapter = "pytest"
command = ["uv", "run", "pytest", "-m", "integration"]
default_selection = ["{_SUITE_FILE}", "{_SUITE_DIR}/"]
"""

#: a stand-in's first lines: append one line to ``{calls}``, its name and then each argument tab-separated, in ONE
#: write, so the suites the script sends at once never split each other's lines
_RECORD_CALL = (
    'tab="$(printf \'\\t\')"; line="$(basename "$0")"\n'
    'for arg in "$@"; do line="$line$tab$arg"; done\n'
    'printf "%s\\n" "$line" >> "{calls}"\n'
)

#: a stand-in executable: appends one line to ``calls`` (``_RECORD_CALL``), and one to ``gates``, its name and then
#: every variable it was given named like one of test.sh's environment gates (starting THREETEARS_EVALS_RECORD, TAVILY or
#: THREETEARS_LIVE); then exits ``code``
_RECORDER = (
    "#!/bin/sh\n"
    + _RECORD_CALL
    + 'line="$(basename "$0")"; for gate in $(env | cut -d= -f1 | grep -E "^(THREETEARS_EVALS_RECORD|TAVILY|THREETEARS_LIVE)" | sort); '
    'do line="$line$tab$gate"; done\n'
    'printf "%s\\n" "$line" >> "{gates}"\n'
    "exit {code}\n"
)

#: a test file the scripts count as an integration test
_MARKED = "import pytest\n\npytestmark = pytest.mark.integration\n\n\ndef test_y() -> None:\n    pass\n"

pytestmark = pytest.mark.skipif(shutil.which("bash") is None, reason="the scripts are bash; none on this host")


@dataclass(frozen=True)
class _Run:
    """what one invocation of the staged script did.

    :param returncode: the script's exit status
    :ptype returncode: int
    :param stderr: what it printed to stderr
    :ptype stderr: str
    :param calls: each stand-in call, its name first, in order
    :ptype calls: list[list[str]]
    :param gates: each stand-in call's name, then the environment gates it saw
    :ptype gates: list[list[str]]
    :param stdout: what it printed to stdout
    :ptype stdout: str
    """

    returncode: int
    stderr: str
    calls: list[list[str]]
    gates: list[list[str]]
    stdout: str = ""

    def gates_seen(self, name: str) -> list[str]:
        """the environment gates the stand-in ``name`` saw when it was called.

        :param name: ``testament`` or ``uv``
        :ptype name: str
        :return: the gates' names
        :rtype: list[str]
        """
        found = [call[1:] for call in self.gates if call[0] == name]
        assert len(found) == 1, f"{name} called {len(found)} times"
        return found[0]

    def call(self, name: str) -> list[str] | None:
        """the one call of the stand-in ``name``, or None when it was not called.

        :param name: ``testament`` or ``uv``
        :ptype name: str
        :return: its argv after its name
        :rtype: list[str] | None
        """
        found = [call[1:] for call in self.calls if call[0] == name]
        assert len(found) <= 1, f"{name} called more than once: {found}"
        return found[0] if found else None


def _here_files() -> list[str]:
    """the script's ``HERE_FILES``, as written.

    :return: the paths
    :rtype: list[str]
    """
    text = (_REPO_ROOT / "scripts" / "test-integration.sh").read_text()
    block = text.split("\nHERE_FILES=(\n", 1)[1].split("\n)\n", 1)[0]
    return [line.strip() for line in block.splitlines() if line.strip()]


@pytest.fixture
def repo(tmp_path: Path) -> Path:
    """A miniature repo: both scripts, a manifest with an integration suite, and the paths it names.

    :param tmp_path: pytest's per-test directory
    :ptype tmp_path: Path
    :return: the repo root
    :rtype: Path
    """
    root = tmp_path / "repo"
    (root / "scripts").mkdir(parents=True)
    for name in ("test.sh", "test-integration.sh"):
        shutil.copy(_REPO_ROOT / "scripts" / name, root / "scripts" / name)
        (root / "scripts" / name).chmod(0o755)
    for helper in ("_route.sh", "integration_marks.py", "gate_scope.py", "integration_areas.py"):
        shutil.copy(_REPO_ROOT / "scripts" / helper, root / "scripts" / helper)
    (root / ".testament.toml").write_text(_MANIFEST)
    for directory in (_CORE_DIR, _SUITE_DIR, _NATS_DIR, "packages/models/tests"):
        (root / directory).mkdir(parents=True)
    for path in (_SUITE_FILE, f"{_CORE_DIR}/test_other.py", f"{_SUITE_DIR}/test_jobs.py", f"{_NATS_DIR}/test_bus.py"):
        (root / path).write_text(_MARKED)
    # a package's own unit tests, beside its integration directory
    (root / "packages" / "scheduled-jobs" / "tests" / "test_unit.py").write_text("def test_u() -> None:\n    pass\n")
    # a repository of its own, so what the script reads of "this branch" is this one, never one enclosing tmp_path
    _git(root, "init", "-q")
    return root


def _git(root: Path, *args: str) -> str:
    """Run git in the miniature repo, as a fixed author.

    :param root: the miniature repo root
    :ptype root: Path
    :param args: git's arguments
    :ptype args: str
    :return: what git printed
    :rtype: str
    """
    return subprocess.run(
        ["git", "-c", "user.name=fixture", "-c", "user.email=fixture@example.invalid", *args],
        cwd=root,
        capture_output=True,
        text=True,
        check=True,
    ).stdout


def _run(
    repo: Path,
    args: list[str],
    *,
    testament: bool = True,
    env: dict[str, str] | None = None,
    testament_exit: int = 0,
    uv_exit: int = 0,
    script: str = "test-integration.sh",
    old_python: bool = False,
) -> _Run:
    """Run a staged script with recording stand-ins for ``uv`` and, optionally, ``testament``.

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
    :param uv_exit: the exit status the ``uv`` stand-in returns
    :ptype uv_exit: int
    :param script: the staged script to run, ``test-integration.sh`` or ``test.sh``
    :ptype script: str
    :param old_python: whether the ``python3`` on PATH is one older than 3.11 (a stand-in that fails the check)
    :ptype old_python: bool
    :return: what the run did
    :rtype: _Run
    """
    bin_dir = repo.parent / "bin"
    bin_dir.mkdir(exist_ok=True)
    calls = repo.parent / "calls.txt"
    calls.unlink(missing_ok=True)
    gates = repo.parent / "gates.txt"
    gates.unlink(missing_ok=True)
    codes = {"uv": uv_exit, "testament": testament_exit}
    for name in ("uv", "testament") if testament else ("uv",):
        stand_in = bin_dir / name
        stand_in.write_text(_RECORDER.format(calls=calls, gates=gates, code=codes[name]))
        stand_in.chmod(0o755)
    python = shutil.which("python3")
    assert python is not None
    (bin_dir / "python3").unlink(missing_ok=True)
    if old_python:
        (bin_dir / "python3").write_text("#!/bin/sh\nexit 1\n")
        (bin_dir / "python3").chmod(0o755)
    else:
        (bin_dir / "python3").symlink_to(python)
    result = subprocess.run(
        ["bash", str(repo / "scripts" / script), *args],
        cwd=repo,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", **(env or {})},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    lines = calls.read_text().splitlines() if calls.exists() else []
    seen = gates.read_text().splitlines() if gates.exists() else []
    return _Run(
        result.returncode,
        result.stderr,
        [line.split("\t") for line in lines],
        [line.split("\t") for line in seen],
        result.stdout,
    )


_POOL = ["run", "--suite", "integration", "--"]


#: the off-pool command's marker expression: the pool suite's
_LOCAL_MARKS = ["-m", "integration and not docker and not secrets"]


class TestThePoolRunsTheSuite:
    """the suite's paths go to the pool, and nothing runs on this machine."""

    def test_a_whole_run_is_the_whole_suite_on_the_pool(self, repo: Path) -> None:
        """no package: every suite path, with the options; ``uv`` never runs here.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["-rs"])
        assert run.returncode == 0, run.stderr
        assert run.call("testament") == [*_POOL, _SUITE_FILE, _SUITE_DIR, "-rs"]
        assert run.call("uv") is None

    def test_a_package_runs_its_part_of_the_suite(self, repo: Path) -> None:
        """scheduled-jobs: its suite directory alone.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["scheduled-jobs", "-v"])
        assert run.call("testament") == [*_POOL, _SUITE_DIR, "-v"]
        assert run.call("uv") is None

    def test_a_package_with_nothing_in_the_suite_runs_nothing_and_says_where_to_look(self, repo: Path) -> None:
        """models has no suite path: exit 5, nothing run, and the message names ``--here``.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["models"])
        assert run.returncode == 5
        assert run.calls == []
        assert "--here" in run.stderr

    @pytest.mark.parametrize(("pool", "status"), [(0, 0), (1, 1), (2, 2)])
    def test_the_pool_s_status_is_the_run_s(self, repo: Path, pool: int, status: int) -> None:
        """a red is a red, and the pool's exit 2 (no verdict) passes through with test.sh's runbook line.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param pool: the pool's exit status
        :ptype pool: int
        :param status: the script's expected exit status
        :ptype status: int
        :return: nothing
        :rtype: None
        """
        run = _run(repo, [], testament_exit=pool)
        assert run.returncode == status
        assert ("testament gave no verdict" in run.stderr) == (pool == 2)


class TestNamedPaths:
    """named paths select within the suite; one outside it is refused, naming ``--here``."""

    def test_a_file_in_a_suite_directory_runs_alone(self, repo: Path) -> None:
        """one scheduled-jobs file: that file only.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        path = f"{_SUITE_DIR}/test_jobs.py"
        run = _run(repo, ["scheduled-jobs", path, "-q"])
        assert run.call("testament") == [*_POOL, path, "-q"]

    def test_a_directory_holding_a_suite_file_runs_that_file(self, repo: Path) -> None:
        """core's integration directory holds one suite file: that file runs.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, [_CORE_DIR])
        assert run.call("testament") == [*_POOL, _SUITE_FILE]

    def test_a_suite_path_named_itself_runs_once(self, repo: Path) -> None:
        """naming the suite's file directly sends it once.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, [_SUITE_FILE])
        assert run.call("testament") == [*_POOL, _SUITE_FILE]

    def test_a_path_outside_the_suite_is_refused_naming_here(self, repo: Path) -> None:
        """a nats file is in no suite path: refused, nothing run.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, [f"{_NATS_DIR}/test_bus.py"])
        assert run.returncode == 2
        assert run.calls == []
        assert "--here" in run.stderr

    @pytest.mark.parametrize("path", ["README.md", "packages/core/tests/integration/test_missing.py"])
    def test_a_path_that_is_not_a_test_path_is_refused(self, repo: Path, path: str) -> None:
        """outside packages/ and tests/, or missing: refused, nothing run.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param path: the bad path
        :ptype path: str
        :return: nothing
        :rtype: None
        """
        run = _run(repo, [path])
        assert run.returncode == 2
        assert run.calls == []


class TestHere:
    """``--here`` runs exactly the docker and secrets tests on this machine."""

    def test_it_runs_the_here_files_with_their_marks_and_keeps_the_environment(self, repo: Path) -> None:
        """HERE_FILES, ``-m "docker or secrets"``, the options; a credential reaches the run.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--here", "-rs"], env={"TAVILY_API_KEY": "a-key"})
        assert run.returncode == 0, run.stderr
        assert run.call("uv") == ["run", "pytest", *_here_files(), "-m", "docker or secrets", "-rs"]
        assert run.call("testament") is None
        assert run.gates_seen("uv") == ["TAVILY_API_KEY"]

    def test_its_dry_run_prints_the_command_and_runs_nothing(self, repo: Path) -> None:
        """``-rs --here --dry-run``, in any order.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["-rs", "--dry-run", "--here"])
        assert run.returncode == 0, run.stderr
        assert run.calls == []
        (line,) = run.stdout.splitlines()
        assert shlex.split(line.removeprefix("here: ")) == [
            "uv",
            "run",
            "pytest",
            *_here_files(),
            "-m",
            "docker or secrets",
            "-rs",
        ]


class TestTheDryRun:
    """``--dry-run``, anywhere among the arguments, prints the command a run would run, quoted, and runs nothing."""

    def test_the_pool_command_and_nothing_run(self, repo: Path) -> None:
        """the pool's command, with the options.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["-rs", "--dry-run"])
        assert run.returncode == 0, run.stderr
        assert run.calls == []
        assert run.stdout.splitlines() == [
            f"on the pool: ./scripts/test.sh --suite integration {_SUITE_FILE} {_SUITE_DIR} -rs"
        ]

    def test_the_flag_counts_after_a_package(self, repo: Path) -> None:
        """``core --dry-run`` is a dry run too.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["core", "--dry-run"])
        assert run.calls == []
        assert run.stdout.splitlines() == [f"on the pool: ./scripts/test.sh --suite integration {_SUITE_FILE}"]

    def test_it_prints_the_real_command_quoted_with_the_gates_it_clears(self, repo: Path) -> None:
        """the pool line carries the ``env -u`` of a set gate, and an argument with a space comes back as one word.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["--dry-run", "scheduled-jobs", "-k", "a or b"], env={"TAVILY_API_KEY": "a-key"})
        assert run.returncode == 0, run.stderr
        (line,) = run.stdout.splitlines()
        assert shlex.split(line.removeprefix("on the pool: ")) == [
            "env",
            "-u",
            "TAVILY_API_KEY",
            "./scripts/test.sh",
            "--suite",
            "integration",
            _SUITE_DIR,
            "-k",
            "a or b",
        ]


class TestWhenThePoolRouteIsNotTaken:
    """no testament, CI, or TESTAMENT=off with a reason: the suite's paths run here, through testcontainers."""

    @pytest.mark.parametrize(
        ("env", "testament"),
        [
            pytest.param({"TESTAMENT": "off", "TESTAMENT_OFF_REASON": "the pool is down"}, True, id="off-with-reason"),
            pytest.param({"CI": "true"}, True, id="ci"),
            pytest.param({}, False, id="no-testament"),
        ],
    )
    def test_the_suite_s_paths_run_here_with_the_suite_s_marks(
        self, repo: Path, env: dict[str, str], testament: bool
    ) -> None:
        """scheduled-jobs runs here with the pool suite's marker expression.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param env: extra environment for the run
        :ptype env: dict[str, str]
        :param testament: whether a ``testament`` is on PATH
        :ptype testament: bool
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["scheduled-jobs"], testament=testament, env=env)
        assert run.returncode == 0, run.stderr
        assert run.call("testament") is None
        assert run.call("uv") == ["run", "pytest", _SUITE_DIR, *_LOCAL_MARKS]

    def test_a_process_only_module_is_left_out_here_and_kept_on_the_pool(self, repo: Path) -> None:
        """a suite module marked ``process_only`` checks child processes, which testcontainers can't stand in for.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        (repo / _SUITE_FILE).write_text(
            "import pytest\n\npytestmark = [pytest.mark.integration, pytest.mark.process_only]\n\n\n"
            "def test_y() -> None:\n    pass\n"
        )
        off = _run(repo, ["-rs"], testament=False)
        assert off.call("uv") == ["run", "pytest", _SUITE_DIR, *_LOCAL_MARKS, "-rs"]
        on = _run(repo, ["-rs"])
        assert on.call("testament") == [*_POOL, _SUITE_FILE, _SUITE_DIR, "-rs"]

    def test_a_selection_that_is_all_process_only_runs_nothing_here(self, repo: Path) -> None:
        """only the process-mode module selected, off the pool: nothing to run, exit 5.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        (repo / _SUITE_FILE).write_text(
            "import pytest\n\npytestmark = [pytest.mark.integration, pytest.mark.process_only]\n"
        )
        run = _run(repo, ["core"], testament=False)
        assert run.returncode == 5
        assert run.calls == []

    def test_off_without_a_reason_is_refused(self, repo: Path) -> None:
        """TESTAMENT=off needs a stated reason, as test.sh's does.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["scheduled-jobs"], env={"TESTAMENT": "off"})
        assert run.returncode == 2
        assert run.calls == []
        assert "TESTAMENT=off needs a reason" in run.stderr

    def test_a_python_older_than_3_11_is_refused(self, repo: Path) -> None:
        """the manifest is read with tomllib: an older ``python3`` stops the run, naming the floor.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["scheduled-jobs"], old_python=True)
        assert run.returncode == 2
        assert run.calls == []
        assert "python3 3.11 or later" in run.stderr


class TestEnvironmentGates:
    """test.sh keeps a run local under an environment gate; the integration suite's pool call must not be kept."""

    _GATES = {"THREETEARS_EVALS_RECORD": "1", "TAVILY_API_KEY": "a-key", "THREETEARS_LIVE_CLAUDE_CLI": "1"}

    def test_the_pool_call_runs_without_the_gates(self, repo: Path) -> None:
        """with every kind of gate set, the suite still goes to the pool, which sees none of them.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["-rs"], env=self._GATES)
        assert run.returncode == 0, run.stderr
        assert run.call("testament") == [*_POOL, _SUITE_FILE, _SUITE_DIR, "-rs"]
        assert run.gates_seen("testament") == []
        assert run.call("uv") is None

    @pytest.mark.parametrize(
        ("name", "is_a_gate"),
        [
            ("THREETEARS_EVALS_RECORD", True),
            ("TAVILY_API_KEY", True),
            ("THREETEARS_LIVE_CLAUDE_CLI", True),
            ("THREETEARS_LIVE_price2", True),
            ("THREETEARS_EVALS_RECORDING", False),
            ("TAVILY_API_KEY_OLD", False),
            ("THREETEARS_LIVEX", False),
        ],
    )
    def test_the_two_scripts_agree_on_what_a_gate_is(self, repo: Path, name: str, is_a_gate: bool) -> None:
        """a variable test.sh takes for a gate (the run stays local) is one test-integration.sh clears for its pool
        call, and one it does not take for a gate reaches the pool untouched.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param name: the variable
        :ptype name: str
        :param is_a_gate: whether test.sh should take it for one
        :ptype is_a_gate: bool
        :return: nothing
        :rtype: None
        """
        alone = _run(repo, [f"{_SUITE_DIR}/test_jobs.py"], env={name: "1"}, script="test.sh")
        kept_local = alone.call("testament") is None
        # kept local means it ran here, not that it was refused
        assert (alone.call("uv") is not None) == kept_local, alone.stderr
        through = _run(repo, ["scheduled-jobs"], env={name: "1"})
        assert through.returncode == 0, through.stderr
        cleared = name not in through.gates_seen("testament")
        assert kept_local == cleared == is_a_gate


class TestTestShRulesHold:
    """the pool call goes through test.sh, so its rules hold."""

    def test_a_local_only_flag_on_a_pool_directory_is_refused(self, repo: Path) -> None:
        """``-x`` needs one local process, and a directory is wider than named files: test.sh refuses.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["scheduled-jobs", "-x"])
        assert run.returncode == 2
        assert run.calls == []


#: the fixture's manifest with the integration suite's speed tests in a suite of their own, as the repo's declares
_TIMING_MANIFEST = (
    _MANIFEST
    + """
[suites.integration_timing]
adapter = "pytest"
command = ["uv", "run", "pytest", "-m", "integration and loop_timing"]
default_selection = ["packages/", "tests/"]
exclusive = true
"""
)

#: a ``testament`` stand-in that records each call as ``_RECORDER`` does and exits ``{timing}`` for the timing suite's
#: run and ``{suite}`` for any other
_SUITE_RECORDER = (
    "#!/bin/sh\n" + _RECORD_CALL + 'case " $* " in *" integration_timing "*) exit {timing} ;; esac\nexit {suite}\n'
)


def _timing_run(repo: Path, args: list[str], *, suite: int = 0, timing: int = 0) -> _Run:
    """Run the staged ``test-integration.sh`` under the timing manifest, ``testament`` exiting ``suite`` for the
    integration suite and ``timing`` for its speed tests.

    :param repo: the miniature repo root
    :ptype repo: Path
    :param args: the script's arguments
    :ptype args: list[str]
    :param suite: the integration suite's exit status
    :ptype suite: int
    :param timing: the timing suite's exit status
    :ptype timing: int
    :return: what the run did
    :rtype: _Run
    """
    (repo / ".testament.toml").write_text(_TIMING_MANIFEST)
    _run(repo, ["--dry-run"])  # stages the stand-ins and python3 on PATH
    bin_dir = repo.parent / "bin"
    calls = repo.parent / "calls.txt"
    calls.unlink(missing_ok=True)
    (bin_dir / "testament").write_text(_SUITE_RECORDER.format(calls=calls, suite=suite, timing=timing))
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "test-integration.sh"), *args],
        cwd=repo,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    lines = calls.read_text().splitlines() if calls.exists() else []
    return _Run(result.returncode, result.stderr, [line.split("\t") for line in lines], [], result.stdout)


_TIMING_POOL = ["run", "--suite", "integration_timing", "--"]


class TestTheSpeedTestsRunApart:
    """with ``[suites.integration_timing]`` declared, the suite's speed tests run after it over the same paths, in
    their own suite (alone on a quiet runner), and the run's status is both suites'."""

    def test_a_whole_run_is_the_suite_then_its_speed_tests_over_the_same_paths(self, repo: Path) -> None:
        """Flips if the speed tests are not run, or run over other paths or options than the suite.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _timing_run(repo, ["-rs"])
        assert run.returncode == 0, run.stderr
        # sent at once, so in no fixed order
        assert sorted(call[1:] for call in run.calls) == sorted(
            [[*_POOL, _SUITE_FILE, _SUITE_DIR, "-rs"], [*_TIMING_POOL, _SUITE_FILE, _SUITE_DIR, "-rs"]]
        )

    def test_without_the_timing_suite_the_suite_runs_alone(self, repo: Path) -> None:
        """Flips if a manifest declaring no timing suite is sent a run of one.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _run(repo, ["-rs"])
        assert [call[0:4] for call in run.calls] == [["testament", *_POOL[:3]]]

    @pytest.mark.parametrize(
        ("suite", "timing", "status"),
        [
            pytest.param(0, 0, 0, id="both-green"),
            pytest.param(1, 0, 1, id="suite-red"),
            pytest.param(0, 1, 1, id="timing-red"),
            pytest.param(0, 2, 2, id="timing-no-verdict"),
            pytest.param(1, 2, 1, id="suite-red-first"),
            pytest.param(0, 5, 0, id="no-speed-test-here"),
            pytest.param(5, 0, 0, id="only-speed-tests-here"),
            pytest.param(5, 1, 1, id="only-speed-tests-red"),
            pytest.param(5, 5, 5, id="nothing-here"),
        ],
    )
    def test_the_run_s_status_is_both_suites(self, repo: Path, suite: int, timing: int, status: int) -> None:
        """Flips if a red or a no verdict of either suite is lost, or a suite with nothing among the paths reads as
        a failure while the other ran them.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param suite: the integration suite's exit
        :ptype suite: int
        :param timing: the timing suite's exit
        :ptype timing: int
        :param status: the run's expected exit
        :ptype status: int
        :return: nothing
        :rtype: None
        """
        run = _timing_run(repo, [], suite=suite, timing=timing)
        assert run.returncode == status, run.stderr
        assert len(run.calls) == 2

    def test_the_dry_run_prints_both_commands(self, repo: Path) -> None:
        """Flips if the dry run hides the timing suite's command.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _timing_run(repo, ["scheduled-jobs", "--dry-run"])
        assert run.returncode == 0, run.stderr
        assert run.calls == []
        first, second = run.stdout.splitlines()
        assert shlex.split(first.removeprefix("on the pool: ")) == [
            "./scripts/test.sh",
            "--suite",
            "integration",
            _SUITE_DIR,
        ]
        assert shlex.split(second.removeprefix("on the pool, timing: ")) == [
            "./scripts/test.sh",
            "--suite",
            "integration_timing",
            _SUITE_DIR,
        ]

    def test_off_the_pool_one_local_run_holds_every_test(self, repo: Path) -> None:
        """Flips if a run off the pool sends anything to a timing suite (a pool thing) instead of its one local run.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        (repo / ".testament.toml").write_text(_TIMING_MANIFEST)
        run = _run(repo, ["scheduled-jobs"], testament=False)
        assert run.call("uv") == ["run", "pytest", _SUITE_DIR, *_LOCAL_MARKS]


#: the timing manifest with the integration suite and its speed tests again on YugabyteDB, as the repo's declares
_YUGABYTE_MANIFEST = (
    _TIMING_MANIFEST
    + """
[suites.integration_yugabyte]
adapter = "pytest"
command = ["uv", "run", "pytest", "-m", "integration and not loop_timing"]
default_selection = ["packages/", "tests/"]

[suites.integration_yugabyte_timing]
adapter = "pytest"
command = ["uv", "run", "pytest", "-m", "integration and loop_timing"]
default_selection = ["packages/", "tests/"]
exclusive = true
"""
)

#: the four suites a whole run sends to the pool, in order
_YUGABYTE_ORDER = ["integration", "integration_timing", "integration_yugabyte", "integration_yugabyte_timing"]

#: a ``testament`` stand-in that records each call as ``_RECORDER`` does and exits the status given for the suite it
#: is sent (``--suite <name>``)
_PER_SUITE_RECORDER = (
    "#!/bin/sh\n" + _RECORD_CALL + 'case " $* " in\n'
    '  *" integration_yugabyte_timing "*) exit {yugabyte_timing} ;;\n'
    '  *" integration_yugabyte "*) exit {yugabyte} ;;\n'
    '  *" integration_timing "*) exit {timing} ;;\n'
    "esac\n"
    "exit {suite}\n"
)


def _yugabyte_run(
    repo: Path,
    args: list[str],
    statuses: tuple[int, int, int, int] = (0, 0, 0, 0),
    env: dict[str, str] | None = None,
) -> _Run:
    """Run the staged ``test-integration.sh`` under the YugabyteDB manifest, ``testament`` exiting each suite's status.

    :param repo: the miniature repo root
    :ptype repo: Path
    :param args: the script's arguments
    :ptype args: list[str]
    :param statuses: the exits of the integration suite, its speed tests, and both again on YugabyteDB
    :ptype statuses: tuple[int, int, int, int]
    :param env: extra environment for the run
    :ptype env: dict[str, str] | None
    :return: what the run did
    :rtype: _Run
    """
    (repo / ".testament.toml").write_text(_YUGABYTE_MANIFEST)
    _run(repo, ["--dry-run"])  # stages the stand-ins and python3 on PATH
    bin_dir = repo.parent / "bin"
    calls = repo.parent / "calls.txt"
    calls.unlink(missing_ok=True)
    suite, timing, yugabyte, yugabyte_timing = statuses
    (bin_dir / "testament").write_text(
        _PER_SUITE_RECORDER.format(
            calls=calls, suite=suite, timing=timing, yugabyte=yugabyte, yugabyte_timing=yugabyte_timing
        )
    )
    result = subprocess.run(
        ["bash", str(repo / "scripts" / "test-integration.sh"), *args],
        cwd=repo,
        env={"PATH": f"{bin_dir}:/usr/bin:/bin", **(env or {})},
        capture_output=True,
        text=True,
        timeout=30,
        check=False,
    )
    lines = calls.read_text().splitlines() if calls.exists() else []
    return _Run(result.returncode, result.stderr, [line.split("\t") for line in lines], [], result.stdout)


class TestTheSuitesRunAgainOnYugabyteDB:
    """with ``[suites.integration_yugabyte]`` and its timing suite declared, a run sends the same paths to both after
    the PostgreSQL ones, and its status is all four suites': a red anywhere is the run's, ahead of a no verdict."""

    def test_a_whole_run_is_four_suites_over_the_same_paths(self, repo: Path) -> None:
        """Flips if a YugabyteDB suite is not run, or runs over other paths or options than the suite.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _yugabyte_run(repo, ["-rs"])
        assert run.returncode == 0, run.stderr
        # sent at once, so in no fixed order
        assert sorted(call[1:] for call in run.calls) == sorted(
            ["run", "--suite", name, "--", _SUITE_FILE, _SUITE_DIR, "-rs"] for name in _YUGABYTE_ORDER
        )

    def test_a_package_runs_its_part_on_both_engines(self, repo: Path) -> None:
        """Flips if a package's run leaves YugabyteDB out.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _yugabyte_run(repo, ["scheduled-jobs"])
        assert sorted(call[1:] for call in run.calls) == sorted(
            ["run", "--suite", name, "--", _SUITE_DIR] for name in _YUGABYTE_ORDER
        )

    @pytest.mark.parametrize(
        ("statuses", "status"),
        [
            pytest.param((0, 0, 0, 0), 0, id="all-green"),
            pytest.param((0, 0, 1, 0), 1, id="yugabyte-red"),
            pytest.param((0, 0, 0, 1), 1, id="yugabyte-timing-red"),
            pytest.param((0, 0, 2, 0), 2, id="yugabyte-no-verdict"),
            pytest.param((2, 0, 1, 0), 1, id="a-red-outranks-an-earlier-no-verdict"),
            pytest.param((0, 2, 0, 1), 1, id="a-timing-red-outranks-a-no-verdict"),
            pytest.param((1, 0, 3, 0), 1, id="the-first-red"),
            pytest.param((0, 5, 0, 5), 0, id="no-speed-test-here"),
            pytest.param((5, 0, 5, 0), 0, id="only-speed-tests-here"),
            pytest.param((5, 5, 5, 5), 5, id="nothing-here"),
            pytest.param((0, 0, 5, 5), 0, id="nothing-reaching-the-database"),
        ],
    )
    def test_the_run_s_status_is_every_suite_s(
        self, repo: Path, statuses: tuple[int, int, int, int], status: int
    ) -> None:
        """Flips if a red or a no verdict of any suite is lost, a no verdict hides a red (the gate would report the
        suite as not run while it failed), or a suite with nothing among the paths reads as a failure.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param statuses: each suite's exit, in run order
        :ptype statuses: tuple[int, int, int, int]
        :param status: the run's expected exit
        :ptype status: int
        :return: nothing
        :rtype: None
        """
        run = _yugabyte_run(repo, [], statuses)
        assert run.returncode == status, run.stderr
        assert len(run.calls) == 4

    def test_the_dry_run_prints_every_command(self, repo: Path) -> None:
        """Flips if the dry run hides a YugabyteDB suite's command.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _yugabyte_run(repo, ["scheduled-jobs", "--dry-run"])
        assert run.returncode == 0, run.stderr
        assert run.calls == []
        lines = run.stdout.splitlines()
        assert [shlex.split(line.split(": ", 1)[1]) for line in lines] == [
            ["./scripts/test.sh", "--suite", name, _SUITE_DIR] for name in _YUGABYTE_ORDER
        ]
        assert [line.split(": ", 1)[0] for line in lines] == [
            "on the pool",
            "on the pool, timing",
            "on the pool, yugabyte",
            "on the pool, yugabyte timing",
        ]

    def test_off_the_pool_one_local_run_holds_every_test(self, repo: Path) -> None:
        """Flips if a run off the pool sends anything to a YugabyteDB suite (a pool thing) instead of its one local
        run.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        (repo / ".testament.toml").write_text(_YUGABYTE_MANIFEST)
        run = _run(repo, ["scheduled-jobs"], testament=False)
        assert run.call("uv") == ["run", "pytest", _SUITE_DIR, *_LOCAL_MARKS]
        assert run.call("testament") is None


#: a docs-only change, which reaches no database
_DOCS = "docs/notes.md"


def _branch(repo: Path, changed: list[str], *, commit: bool = True, unmarked: tuple[str, ...] = ()) -> None:
    """Commit the miniature repo as ``origin/develop``, then change ``changed`` on top of it.

    :param repo: the miniature repo root
    :ptype repo: Path
    :param changed: paths to write, relative to the root
    :ptype changed: list[str]
    :param commit: whether the changes are committed, or left in the worktree (untracked)
    :ptype commit: bool
    :param unmarked: Python files among ``changed`` written with no integration mark (any other is marked)
    :ptype unmarked: tuple[str, ...]
    :return: nothing
    :rtype: None
    """
    (repo / ".testament.toml").write_text(_YUGABYTE_MANIFEST)
    _git(repo, "add", "-A")
    _git(repo, "commit", "-q", "-m", "base")
    _git(repo, "update-ref", "refs/remotes/origin/develop", "HEAD")
    for path in changed:
        (repo / path).parent.mkdir(parents=True, exist_ok=True)
        marked = path.endswith(".py") and path not in unmarked
        (repo / path).write_text(_MARKED if marked else "def test_u() -> None:\n    pass\n")
    if commit and changed:
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "change")


def _suites_sent(run: _Run) -> list[str]:
    """The suites a dry run would send to the pool, from its printed commands.

    :param run: a dry run's result
    :ptype run: _Run
    :return: each suite's name, as printed
    :rtype: list[str]
    """
    return [shlex.split(line.split(": ", 1)[1])[2] for line in run.stdout.splitlines()]


class TestTheYugabyteDBSuitesRunWhereTheChangeReachesTheDatabase:
    """the YugabyteDB suites cost about three times the unit suite a run, so the per-merge gate sends them only for a
    change that reaches the database, when asked, or at the boundary; and says which, and why."""

    def test_a_change_reaching_no_database_runs_neither_yugabytedb_suite(self, repo: Path) -> None:
        """Flips if a branch of docs, a module outside the database paths and an unmarked unit test still pays for the
        YugabyteDB suites, or the skip goes unsaid.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        unit_test, module = "packages/evals/tests/test_plain.py", "packages/evals/src/threetears/evals/report.py"
        _branch(repo, [_DOCS, unit_test, module], unmarked=(unit_test, module))
        run = _yugabyte_run(repo, ["--dry-run"])
        assert run.returncode == 0, run.stderr
        assert _suites_sent(run) == ["integration", "integration_timing"]
        assert (
            "the YugabyteDB suites are not run: nothing this branch changed since origin/develop reaches the database"
            in run.stderr
        )
        assert "--yugabyte" in run.stderr and "check-all.sh --boundary" in run.stderr

    @pytest.mark.parametrize(
        "changed",
        [
            pytest.param("packages/agent/memory/src/threetears/agent/memory/migrations/m_0042.py", id="a-migration"),
            pytest.param("packages/core/src/threetears/core/backends/dialect.py", id="a-backend"),
            pytest.param("packages/core/src/threetears/core/ddl/row_epoch.py", id="ddl"),
            pytest.param("packages/epoch/src/threetears/epoch/schema.sql", id="sql"),
            pytest.param("packages/nats/tests/integration/test_new.py", id="an-integration-directory"),
            pytest.param("packages/evals/tests/test_marked_elsewhere.py", id="an-integration-mark-elsewhere"),
            pytest.param("tests/pg_template.py", id="the-template-harness"),
            pytest.param("docker/testament.Dockerfile", id="the-pools-image"),
            pytest.param("scripts/check-test-services.sh", id="the-images-service-check"),
        ],
    )
    def test_a_change_reaching_the_database_runs_both(self, repo: Path, changed: str) -> None:
        """Flips if a change to SQL, a migration, a backend, an integration test or the database harness skips
        YugabyteDB.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param changed: the one path the branch changes
        :ptype changed: str
        :return: nothing
        :rtype: None
        """
        _branch(repo, [_DOCS, changed])
        run = _yugabyte_run(repo, ["--dry-run"])
        assert run.returncode == 0, run.stderr
        assert _suites_sent(run) == _YUGABYTE_ORDER
        assert (
            f"the YugabyteDB suites run: this branch's changes since origin/develop reach the database ({changed}"
            in (run.stderr)
        )

    def test_a_scope_check_that_fails_runs_both(self, repo: Path) -> None:
        """Flips if ``gate_scope.py`` failing (a crash, an unreadable path) skips YugabyteDB: the gate cannot tell what
        the branch changed, so it runs them, and says why.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _branch(repo, [_DOCS])
        (repo / "scripts" / "gate_scope.py").write_text("raise RuntimeError('the scope check broke')\n")
        run = _yugabyte_run(repo, ["--dry-run"])
        assert run.returncode == 0, run.stderr
        assert _suites_sent(run) == _YUGABYTE_ORDER
        assert "the YugabyteDB suites run: scripts/gate_scope.py could not tell what this branch changed" in run.stderr

    def test_an_uncommitted_change_counts(self, repo: Path) -> None:
        """Flips if only committed changes are read, so a gate run before committing skips YugabyteDB.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _branch(repo, ["packages/core/src/threetears/core/backends/new_backend.py"], commit=False)
        run = _yugabyte_run(repo, ["--dry-run"])
        assert _suites_sent(run) == _YUGABYTE_ORDER

    def test_the_branch_is_read_against_the_nearest_long_lived_branch(self, repo: Path) -> None:
        """Flips if a branch cut from ``evals/main`` is read against develop, where every commit evals/main holds
        past develop (a migration among them) would count as the branch's own.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _branch(repo, ["packages/core/src/threetears/core/ddl/evals_line.py"])
        _git(repo, "update-ref", "refs/remotes/origin/evals/main", "HEAD")
        (repo / _DOCS).parent.mkdir(parents=True, exist_ok=True)
        (repo / _DOCS).write_text("a docs change on a branch cut from evals/main\n")
        _git(repo, "add", "-A")
        _git(repo, "commit", "-q", "-m", "docs")
        run = _yugabyte_run(repo, ["--dry-run"])
        assert _suites_sent(run) == ["integration", "integration_timing"]
        assert "since origin/evals/main" in run.stderr

    def test_with_no_long_lived_branch_to_read_against_both_run(self, repo: Path) -> None:
        """Flips if a clone the script cannot read a branch from skips YugabyteDB on a guess.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _yugabyte_run(repo, ["--dry-run"])
        assert _suites_sent(run) == _YUGABYTE_ORDER
        assert "no long-lived branch" in run.stderr

    @pytest.mark.parametrize(
        ("args", "env", "why"),
        [
            pytest.param(["--yugabyte"], {}, "--yugabyte", id="asked"),
            pytest.param([], {"THREETEARS_GATE": "boundary"}, "THREETEARS_GATE=boundary", id="the-boundary"),
        ],
    )
    def test_asked_or_at_the_boundary_both_run_whatever_changed(
        self, repo: Path, args: list[str], env: dict[str, str], why: str
    ) -> None:
        """Flips if ``--yugabyte`` or the boundary gate leaves YugabyteDB out of a docs-only branch.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param args: the script's arguments besides ``--dry-run``
        :ptype args: list[str]
        :param env: extra environment
        :ptype env: dict[str, str]
        :param why: the reason the script gives
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        _branch(repo, [_DOCS])
        run = _yugabyte_run(repo, [*args, "--dry-run"], env=env)
        assert _suites_sent(run) == _YUGABYTE_ORDER
        assert f"the YugabyteDB suites run: {why}" in run.stderr


def _lock(versions: dict[str, str]) -> str:
    """A ``uv.lock`` locking each distribution at its version, as uv writes one ``[[package]]`` entry per package.

    :param versions: each distribution's locked version
    :ptype versions: dict[str, str]
    :return: the lock's text
    :rtype: str
    """
    entries = [
        f'\n[[package]]\nname = "{name}"\nversion = "{version}"\nsource = {{ registry = "https://pypi.org/simple" }}\n'
        for name, version in versions.items()
    ]
    return 'version = 1\nrevision = 3\nrequires-python = ">=3.14"\n' + "".join(entries)


#: the lock the miniature repo's base holds
_BASE_LOCK = {"asyncpg": "0.31.0", "sqlalchemy": "2.1.3", "httpx": "0.28.0", "pytest": "9.0.1"}


def _lock_branch(repo: Path, moved: dict[str, str]) -> None:
    """Commit the miniature repo with :data:`_BASE_LOCK` as ``origin/develop``, then commit the lock with ``moved``.

    :param repo: the miniature repo root
    :ptype repo: Path
    :param moved: the versions the branch locks instead
    :ptype moved: dict[str, str]
    :return: nothing
    :rtype: None
    """
    (repo / "uv.lock").write_text(_lock(_BASE_LOCK))
    _branch(repo, [])
    (repo / "uv.lock").write_text(_lock({**_BASE_LOCK, **moved}))
    _git(repo, "commit", "-q", "-am", "lock")


class TestALockChangeReachesTheDatabaseWhenADatabasePackageMoves:
    """``uv.lock`` changes most weeks, so its change alone runs no YugabyteDB suite; a database package's locked version
    moving does, since the driver or SQL layer is the change most likely to behave differently there."""

    @pytest.mark.parametrize(
        ("moved", "named"),
        [
            pytest.param({"asyncpg": "0.32.0"}, "asyncpg 0.31.0 -> 0.32.0", id="the-driver"),
            pytest.param({"sqlalchemy": "2.1.4", "httpx": "0.28.1"}, "sqlalchemy 2.1.3 -> 2.1.4", id="the-sql-layer"),
            pytest.param({"pgvector": "0.5.0"}, "pgvector absent -> 0.5.0", id="one-newly-locked"),
        ],
    )
    def test_a_database_package_s_bump_runs_both(self, repo: Path, moved: dict[str, str], named: str) -> None:
        """Flips if a branch that only moves a database package in the lock skips YugabyteDB, or the gate does not say
        which package moved.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param moved: the versions the branch locks
        :ptype moved: dict[str, str]
        :param named: what the gate's reason names
        :ptype named: str
        :return: nothing
        :rtype: None
        """
        _lock_branch(repo, moved)
        run = _yugabyte_run(repo, ["--dry-run"])
        assert run.returncode == 0, run.stderr
        assert _suites_sent(run) == _YUGABYTE_ORDER
        assert f"reach the database (uv.lock moves {named})" in run.stderr

    def test_an_unrelated_package_s_bump_runs_neither(self, repo: Path) -> None:
        """Flips if every lock change runs YugabyteDB.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _lock_branch(repo, {"httpx": "0.28.1", "pytest": "9.0.2"})
        run = _yugabyte_run(repo, ["--dry-run"])
        assert run.returncode == 0, run.stderr
        assert _suites_sent(run) == ["integration", "integration_timing"]
        assert "nothing this branch changed since origin/develop reaches the database" in run.stderr

    def test_a_lock_it_cannot_read_at_the_base_runs_both(self, repo: Path) -> None:
        """Flips if a lock the base never held (so no version to compare against) skips YugabyteDB on a guess.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _branch(repo, [])
        (repo / "uv.lock").write_text(_lock({"httpx": "0.28.1"}))
        _git(repo, "add", "uv.lock")
        _git(repo, "commit", "-q", "-m", "lock")
        run = _yugabyte_run(repo, ["--dry-run"])
        assert _suites_sent(run) == _YUGABYTE_ORDER
        assert "the YugabyteDB suites run: could not read the database packages' locked versions" in run.stderr


#: an integration test in the suite's selection, importing a helper of another package's tests by its absolute name
#: and one of its own package's by a relative one
_IMPORTING_TEST = (
    _MARKED + "\nfrom packages.core.tests.dialect_support import pg_dialect\nfrom ..jobs_support import make_job\n"
)


class TestAHelperAnIntegrationTestImportsReachesTheDatabase:
    """a test-side module an integration test imports, directly or through another, is part of that test: its change
    can change what the test does on a database, though it is no ``test_*.py`` and lies in no integration directory."""

    @pytest.mark.parametrize(
        "helper",
        [
            pytest.param("packages/core/tests/dialect_support.py", id="imported-directly"),
            pytest.param("packages/scheduled-jobs/tests/jobs_support.py", id="imported-relatively"),
            pytest.param("tests/schema_support.py", id="through-another-helper"),
        ],
    )
    def test_a_changed_helper_runs_both(self, repo: Path, helper: str) -> None:
        """Flips if a change to a helper an integration test loads skips YugabyteDB.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param helper: the one path the branch changes
        :ptype helper: str
        :return: nothing
        :rtype: None
        """
        (repo / f"{_SUITE_DIR}/test_jobs.py").write_text(_IMPORTING_TEST)
        (repo / "packages/core/tests/dialect_support.py").write_text("from tests.schema_support import columns\n")
        (repo / "packages/scheduled-jobs/tests/jobs_support.py").write_text("make_job = 1\n")
        (repo / "tests").mkdir(exist_ok=True)
        (repo / "tests/schema_support.py").write_text("columns = 1\n")
        _branch(repo, [helper], unmarked=(helper,))
        run = _yugabyte_run(repo, ["--dry-run"])
        assert run.returncode == 0, run.stderr
        assert _suites_sent(run) == _YUGABYTE_ORDER
        assert f"reach the database ({helper})" in run.stderr

    def test_a_helper_only_a_unit_test_imports_runs_neither(self, repo: Path) -> None:
        """Flips if any changed module under ``tests/`` runs YugabyteDB, not only one an integration test loads.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        helper = "packages/scheduled-jobs/tests/unit_support.py"
        (repo / "packages/scheduled-jobs/tests/test_unit.py").write_text("from .unit_support import x\n")
        _branch(repo, [helper], unmarked=(helper,))
        run = _yugabyte_run(repo, ["--dry-run"])
        assert run.returncode == 0, run.stderr
        assert _suites_sent(run) == ["integration", "integration_timing"]


def _changed_since(run: _Run) -> list[list[str]]:
    """Each printed command's ``--changed-since`` and its ref (empty when the command has none), in print order.

    :param run: a dry run's result
    :ptype run: _Run
    :return: one entry per command
    :rtype: list[list[str]]
    """
    found: list[list[str]] = []
    for line in run.stdout.splitlines():
        words = shlex.split(line.split(": ", 1)[1])
        at = words.index("--changed-since") if "--changed-since" in words else -1
        found.append(words[at : at + 2] if at >= 0 else [])
    return found


#: a ``testament`` stand-in that records each call as ``_RECORDER`` does, says as testament does that the change
#: selects no area of the suite it is sent, and exits 5 (nothing run)
_NO_AREA = (
    "#!/bin/sh\n"
    + _RECORD_CALL
    + 'echo "testament: --changed-since origin/develop (merge-base 0123456789): 1 changed files; suite x: no area '
    'selected (every changed path ignored); nothing to run" >&2\n'
    "exit 5\n"
)


class TestTheIntegrationAreasAChangeReaches:
    """a whole run on the pool sends ``--changed-since`` the nearest long-lived branch to every suite, so testament runs
    only the areas the branch's changes reach; the boundary, ``--all`` and a named selection run every area, and a
    change no area reaches is a pass that says so."""

    def test_the_per_merge_run_reads_the_changes_against_the_nearest_branch(self, repo: Path) -> None:
        """Flips if a whole run sends any suite without ``--changed-since``, or against another base than the one the
        YugabyteDB answer reads (``scripts/gate_scope.py``), or says nothing of it.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _branch(repo, ["packages/core/src/threetears/core/ddl/evals_line.py"])
        _git(repo, "update-ref", "refs/remotes/origin/evals/main", "HEAD")
        (repo / _DOCS).parent.mkdir(parents=True, exist_ok=True)
        (repo / _DOCS).write_text("a change on a branch cut from evals/main\n")
        run = _yugabyte_run(repo, ["--dry-run", "-rs"])
        assert run.returncode == 0, run.stderr
        assert _suites_sent(run) == ["integration", "integration_timing"]
        assert _changed_since(run) == [["--changed-since", "origin/evals/main"]] * 2
        assert "only the integration areas this branch's changes since origin/evals/main reach run" in run.stderr

    def test_the_flag_reaches_testament_ahead_of_the_paths(self, repo: Path) -> None:
        """Flips if test.sh hands ``--changed-since`` to pytest rather than testament, or drops it.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _branch(repo, [_DOCS])
        (repo / ".testament.toml").write_text(_MANIFEST)  # the integration suite alone, so testament is called once
        run = _run(repo, ["-rs"])
        assert run.returncode == 0, run.stderr
        assert run.call("testament") == [
            "run",
            "--suite",
            "integration",
            "--changed-since",
            "origin/develop",
            "--",
            _SUITE_FILE,
            _SUITE_DIR,
            "-rs",
        ]

    @pytest.mark.parametrize(
        ("args", "env", "why"),
        [
            pytest.param(["--all"], {}, "--all", id="all"),
            pytest.param([], {"THREETEARS_GATE": "boundary"}, "THREETEARS_GATE=boundary", id="the-boundary"),
        ],
    )
    def test_the_boundary_and_all_run_every_area(
        self, repo: Path, args: list[str], env: dict[str, str], why: str
    ) -> None:
        """Flips if ``--all`` or the boundary gate narrows any suite to the areas a change reaches, or does not say so.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param args: the script's arguments besides ``--dry-run``
        :ptype args: list[str]
        :param env: extra environment
        :ptype env: dict[str, str]
        :param why: the reason the script gives
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        _branch(repo, [_DOCS])
        run = _yugabyte_run(repo, [*args, "--dry-run"], env=env)
        assert run.returncode == 0, run.stderr
        assert _changed_since(run) and not any(_changed_since(run))
        assert f"every integration area runs: {why}" in run.stderr

    def test_with_no_long_lived_branch_every_area_runs(self, repo: Path) -> None:
        """Flips if a clone the script cannot read a base from narrows the suites on a guess.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        run = _yugabyte_run(repo, ["--dry-run"])
        assert not any(_changed_since(run))
        assert "every integration area runs: scripts/gate_scope.py found no base: no long-lived branch" in run.stderr

    @pytest.mark.parametrize(
        "named", [pytest.param(["scheduled-jobs"], id="a-package"), pytest.param([_SUITE_FILE], id="a-path")]
    )
    def test_a_named_selection_runs_as_named(self, repo: Path, named: list[str]) -> None:
        """Flips if a package or a path someone asked for is narrowed again by what the branch changed.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param named: the package or path named
        :ptype named: list[str]
        :return: nothing
        :rtype: None
        """
        _branch(repo, [_DOCS])
        run = _yugabyte_run(repo, [*named, "--dry-run"])
        assert run.returncode == 0, run.stderr
        assert _changed_since(run) and not any(_changed_since(run))

    @pytest.mark.parametrize(
        ("stand_in", "status"),
        [
            pytest.param(_NO_AREA, 0, id="no-area-selected"),
            pytest.param(
                _PER_SUITE_RECORDER.format(calls="{calls}", suite=5, timing=5, yugabyte=5, yugabyte_timing=5),
                5,
                id="nothing-collected-otherwise",
            ),
        ],
    )
    def test_a_change_no_area_reaches_is_a_pass_that_says_so(self, repo: Path, stand_in: str, status: int) -> None:
        """Flips if a docs-only change ends the gate on testament's exit 5 when no area was selected, or if a 5 that
        testament did not explain as "no area selected" (an area that collected nothing) reads as that pass.

        :param repo: the miniature repo root
        :ptype repo: Path
        :param stand_in: the ``testament`` stand-in's script, ``{calls}`` left to fill in
        :ptype stand_in: str
        :param status: the run's expected exit
        :ptype status: int
        :return: nothing
        :rtype: None
        """
        _branch(repo, [_DOCS])
        _timing_run(repo, ["--dry-run"])  # stages the timing manifest and the stand-ins
        bin_dir = repo.parent / "bin"
        calls = repo.parent / "calls.txt"
        (bin_dir / "testament").write_text(stand_in.replace("{calls}", str(calls)))
        result = subprocess.run(
            ["bash", str(repo / "scripts" / "test-integration.sh")],
            cwd=repo,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        sent = [line.split("\t") for line in calls.read_text().splitlines()]
        assert sorted(call[3] for call in sent) == ["integration", "integration_timing"]
        assert all(call[4:6] == ["--changed-since", "origin/develop"] for call in sent), sent
        assert result.returncode == status, result.stderr
        said = "no integration area reaches this change (since origin/develop): nothing to run, which is a pass"
        assert (said in result.stderr) == (status == 0), result.stderr


#: a ``testament`` stand-in under which the suites pass only when sent together: the integration suite's run waits
#: (up to ten seconds) for the timing suite's to start, and fails if it never does, as it never would were the
#: timing suite sent after it
_TOGETHER = (
    "#!/bin/sh\n"
    'case " $* " in *" integration_timing "*) : > "{marker}"; echo "timing ran"; exit 0 ;; esac\n'
    "waited=0\n"
    'while [ ! -e "{marker}" ]; do\n'
    "  waited=$((waited + 1)); [ $waited -gt 100 ] && exit 1; sleep 0.1\n"
    "done\n"
    'echo "suite ran"\n'
    "exit 0\n"
)

#: a ``testament`` stand-in that records its pid, then sleeps as a long pool run would
_LONG_RUN = '#!/bin/sh\necho $$ >> "{pids}"\nexec sleep 60\n'


def _alive(pid: int) -> bool:
    """Whether process ``pid`` still runs (a zombie, ended and waiting to be reaped, does not).

    :param pid: the process id
    :ptype pid: int
    :return: True while it runs
    :rtype: bool
    """
    try:
        os.kill(pid, 0)
    except ProcessLookupError:
        return False
    stat = Path(f"/proc/{pid}/stat")
    return not (stat.exists() and stat.read_text().rsplit(")", 1)[1].split()[0] == "Z")


class TestTheSuitesAreSentAtOnce:
    """the suites wait on the pool's runners, not this machine, so they are sent together; each one's output is
    printed whole, and none outlives the script."""

    def test_the_suites_run_together_and_each_one_s_output_reads_whole(self, repo: Path) -> None:
        """Flips if the suites run one after another again, or a suite's output is lost.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _timing_run(repo, ["--dry-run"])  # stages the timing manifest and the stand-ins
        bin_dir = repo.parent / "bin"
        (bin_dir / "testament").write_text(_TOGETHER.format(marker=repo.parent / "timing-started"))
        result = subprocess.run(
            ["bash", str(repo / "scripts" / "test-integration.sh")],
            cwd=repo,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
            capture_output=True,
            text=True,
            timeout=30,
            check=False,
        )
        assert result.returncode == 0, result.stderr
        suite = result.stderr.index("=== test-integration.sh: suite integration (exit 0) ===")
        timing = result.stderr.index("=== test-integration.sh: suite integration_timing (exit 0) ===")
        assert suite < result.stderr.index("suite ran") < timing < result.stderr.index("timing ran")

    def test_an_ended_script_leaves_no_pool_run_behind(self, repo: Path) -> None:
        """Flips if stopping the script leaves a suite's testament client running, which would hold its pool run.

        :param repo: the miniature repo root
        :ptype repo: Path
        :return: nothing
        :rtype: None
        """
        _timing_run(repo, ["--dry-run"])
        bin_dir = repo.parent / "bin"
        pids = repo.parent / "pids.txt"
        (bin_dir / "testament").write_text(_LONG_RUN.format(pids=pids))
        script = subprocess.Popen(
            ["bash", str(repo / "scripts" / "test-integration.sh")],
            cwd=repo,
            env={"PATH": f"{bin_dir}:/usr/bin:/bin"},
            stdout=subprocess.DEVNULL,
            stderr=subprocess.DEVNULL,
        )
        started: list[int] = []
        for _ in range(200):
            started = [int(line) for line in pids.read_text().split()] if pids.exists() else []
            if len(started) == 2:
                break
            time.sleep(0.05)
        assert len(started) == 2, "both suites' runs should have started"
        script.send_signal(signal.SIGTERM)
        assert script.wait(timeout=10) != 0
        for _ in range(100):
            if not any(_alive(pid) for pid in started):
                break
            time.sleep(0.05)
        assert not [pid for pid in started if _alive(pid)], "a suite's run outlived the script"
