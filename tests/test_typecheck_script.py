"""behavioural tests for where ``scripts/typecheck.sh`` keeps mypy's cache, and how a new checkout's is seeded.

The script points mypy at a per-checkout directory under ``${XDG_CACHE_HOME:-$HOME/.cache}/3tears/mypy`` and
seeds a new one by copying the main worktree's (or its own legacy ``.mypy_cache``). Self-contained: the script
is staged in a throwaway git repository under ``tmp_path`` beside a stand-in ``.venv/bin/mypy`` that records
its ``MYPY_CACHE_DIR`` and arguments and exits 0, with ``HOME`` pointed into ``tmp_path``. No real mypy runs.

    ./scripts/test.sh tests/test_typecheck_script.py
"""

from __future__ import annotations

import os
import re
import shutil
import sqlite3
import subprocess
import time
from dataclasses import dataclass
from pathlib import Path

import pytest

_REPO = Path(__file__).resolve().parents[1]
_SCRIPTS = ("typecheck.sh", "_tool.sh")

pytestmark = pytest.mark.skipif(
    shutil.which("bash") is None or shutil.which("git") is None or shutil.which("python3") is None,
    reason="typecheck.sh is bash and seeds through git and python3; one is missing on this host",
)

_MYPY_STANDIN = """#!/usr/bin/env bash
printf '%s|%s\\n' "${MYPY_CACHE_DIR:-}" "$*" >>"$RECORD"
"""


@dataclass(frozen=True)
class _Run:
    """what one invocation of the staged script did.

    :param returncode: its exit status
    :ptype returncode: int
    :param stderr: its standard error
    :ptype stderr: str
    :param cache_dirs: the ``MYPY_CACHE_DIR`` each stand-in mypy call saw ("" when unset)
    :ptype cache_dirs: list[str]
    :param args: the arguments each stand-in mypy call got
    :ptype args: list[str]
    """

    returncode: int
    stderr: str
    cache_dirs: list[str]
    args: list[str]


def _stage(root: Path, *, repo: bool = True) -> Path:
    """Stage the script, its helper and a stand-in mypy in ``root``, as a git repository when asked.

    :param root: the checkout directory to create
    :ptype root: Path
    :param repo: whether to make it a git repository with the scripts committed
    :ptype repo: bool
    :return: ``root``
    :rtype: Path
    """
    (root / "scripts").mkdir(parents=True)
    for name in _SCRIPTS:
        shutil.copy(_REPO / "scripts" / name, root / "scripts" / name)
    _standin(root)
    if repo:
        for args in (["init", "-q"], ["add", "scripts"], ["commit", "-q", "-m", "x"]):
            subprocess.run(
                ["git", "-c", "user.name=t", "-c", "user.email=t@example.com", "-c", "commit.gpgsign=false", *args],
                cwd=root,
                check=True,
                capture_output=True,
            )
    return root


def _standin(root: Path) -> None:
    """Put the recording stand-in mypy in ``root/.venv/bin``.

    :param root: a checkout directory
    :ptype root: Path
    """
    binary = root / ".venv" / "bin"
    binary.mkdir(parents=True, exist_ok=True)
    (binary / "mypy").write_text(_MYPY_STANDIN)
    (binary / "mypy").chmod(0o755)


def _env(home: Path, record: Path, extra: dict[str, str] | None = None, path: str | None = None) -> dict[str, str]:
    """The environment a run gets: no inherited cache settings, ``HOME`` in ``tmp_path``.

    :param home: the ``HOME`` to use
    :ptype home: Path
    :param record: the file the stand-in mypy appends to
    :ptype record: Path
    :param extra: variables to add
    :ptype extra: dict[str, str] | None
    :param path: a replacement ``PATH``
    :ptype path: str | None
    :return: the environment
    :rtype: dict[str, str]
    """
    env = {k: v for k, v in os.environ.items() if k not in {"MYPY_CACHE_DIR", "XDG_CACHE_HOME", "VIRTUAL_ENV"}}
    env["HOME"] = str(home)
    env["RECORD"] = str(record)
    if path is not None:
        env["PATH"] = path
    env.update(extra or {})
    return env


def _run(root: Path, home: Path, *args: str, extra: dict[str, str] | None = None, path: str | None = None) -> _Run:
    """Run the staged ``typecheck.sh --src`` in ``root``.

    :param root: the staged checkout
    :ptype root: Path
    :param home: the ``HOME`` to use
    :ptype home: Path
    :param args: extra arguments after ``--src``
    :ptype args: str
    :param extra: environment variables to add
    :ptype extra: dict[str, str] | None
    :param path: a replacement ``PATH``
    :ptype path: str | None
    :return: what the run did
    :rtype: _Run
    """
    record = root / "record.txt"
    record.unlink(missing_ok=True)
    proc = subprocess.run(
        ["bash", str(root / "scripts" / "typecheck.sh"), "--src", *args],
        cwd=root,
        env=_env(home, record, extra, path),
        capture_output=True,
        text=True,
        timeout=120,
        check=False,
    )
    calls = [line.split("|", 1) for line in record.read_text().splitlines()] if record.exists() else []
    return _Run(proc.returncode, proc.stderr, [c[0] for c in calls], [c[1] for c in calls])


def _base(home: Path) -> Path:
    """The default base directory under ``home``.

    :param home: the ``HOME`` used
    :ptype home: Path
    :return: where per-checkout caches go
    :rtype: Path
    """
    return home / ".cache" / "3tears" / "mypy"


def _write_cache(cache: Path, value: str = "seed") -> None:
    """Make a minimal mypy cache holding one sqlite db and one plain file.

    :param cache: the cache directory to create
    :ptype cache: Path
    :param value: the row stored in the db
    :ptype value: str
    """
    (cache / "3.14").mkdir(parents=True)
    (cache / "CACHEDIR.TAG").write_text("tag")
    conn = sqlite3.connect(cache / "3.14" / "cache.0.db")
    conn.execute("CREATE TABLE t (v TEXT)")
    conn.execute("INSERT INTO t VALUES (?)", (value,))
    conn.commit()
    conn.close()


def _rows(db: Path) -> list[str]:
    """The rows of table ``t`` in ``db``, after an integrity check.

    :param db: a sqlite file
    :ptype db: Path
    :return: the stored values
    :rtype: list[str]
    """
    conn = sqlite3.connect(db)
    try:
        assert conn.execute("PRAGMA integrity_check").fetchone() == ("ok",)
        return [row[0] for row in conn.execute("SELECT v FROM t")]
    finally:
        conn.close()


def _seeded(run: _Run) -> bool:
    """Whether the run printed its seeding line.

    :param run: a run
    :ptype run: _Run
    :return: True if it did
    :rtype: bool
    """
    return "seeded the mypy cache" in run.stderr


def test_the_key_is_stable_for_a_checkout_and_distinct_between_two(tmp_path: Path) -> None:
    home = tmp_path / "home"
    one = _stage(tmp_path / "one")
    two = _stage(tmp_path / "two")
    first = _run(one, home)
    again = _run(one, home)
    other = _run(two, home)
    assert first.returncode == 0
    assert first.cache_dirs[0] == again.cache_dirs[0] != other.cache_dirs[0]
    assert re.fullmatch(re.escape(str(_base(home))) + r"/one-[0-9a-f]{8}", first.cache_dirs[0])
    assert set(first.cache_dirs) == {first.cache_dirs[0]}, "every mypy call uses the one directory"


def test_xdg_cache_home_wins_over_home(tmp_path: Path) -> None:
    xdg = tmp_path / "xdg"
    run = _run(_stage(tmp_path / "c"), tmp_path / "home", extra={"XDG_CACHE_HOME": str(xdg)})
    assert run.cache_dirs[0].startswith(str(xdg / "3tears" / "mypy"))


def test_an_explicit_mypy_cache_dir_turns_the_default_and_seeding_off(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    _write_cache(root / ".mypy_cache")
    run = _run(root, home, extra={"MYPY_CACHE_DIR": str(tmp_path / "mine")})
    assert run.cache_dirs[0] == str(tmp_path / "mine")
    assert not _seeded(run)
    assert not _base(home).exists()


@pytest.mark.parametrize("spelling", ["separate", "equals"])
def test_an_explicit_cache_dir_argument_turns_the_default_and_seeding_off(tmp_path: Path, spelling: str) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    _write_cache(root / ".mypy_cache")
    given = ["--cache-dir", str(tmp_path / "mine")] if spelling == "separate" else [f"--cache-dir={tmp_path / 'mine'}"]
    run = _run(root, home, *given)
    assert run.returncode == 0
    assert run.cache_dirs[0] == ""
    assert str(tmp_path / "mine") in run.args[0]
    assert not _seeded(run)
    assert not _base(home).exists()


def test_a_new_checkout_is_seeded_once_from_its_legacy_cache(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    _write_cache(root / ".mypy_cache", "legacy")
    first = _run(root, home)
    cache = Path(first.cache_dirs[0])
    assert _seeded(first)
    assert str(root / ".mypy_cache") in first.stderr
    assert _rows(cache / "3.14" / "cache.0.db") == ["legacy"]
    assert (cache / "CACHEDIR.TAG").read_text() == "tag"
    assert (cache / ".checkout-path").read_text().strip() == str(root)
    assert (root / ".mypy_cache").is_dir(), "the legacy cache is left alone"
    second = _run(root, home)
    assert second.returncode == 0
    assert not _seeded(second)


def test_a_linked_worktree_is_seeded_from_the_main_worktrees_directory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    main = _stage((tmp_path / "main").resolve())
    _write_cache(main / ".mypy_cache", "from-main")
    main_cache = Path(_run(main, home).cache_dirs[0])
    linked = (tmp_path / "linked").resolve()
    subprocess.run(["git", "worktree", "add", "-q", "-b", "wt", str(linked)], cwd=main, check=True, capture_output=True)
    _standin(linked)
    # a legacy cache of the worktree's own must lose to the main worktree's directory
    _write_cache(linked / ".mypy_cache", "from-legacy")
    run = _run(linked, home)
    cache = Path(run.cache_dirs[0])
    assert cache != main_cache
    assert _seeded(run)
    assert f"from {main_cache}" in run.stderr
    assert _rows(cache / "3.14" / "cache.0.db") == ["from-main"]
    assert (cache / ".checkout-path").read_text().strip() == str(linked)


def test_a_failed_seed_warns_and_still_runs_mypy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    (root / ".mypy_cache" / "3.14").mkdir(parents=True)
    (root / ".mypy_cache" / "3.14" / "cache.0.db").write_text("this is not a sqlite database" * 100)
    run = _run(root, home)
    assert run.returncode == 0
    assert "could not seed the mypy cache" in run.stderr
    assert not _seeded(run)
    assert run.cache_dirs, "mypy still ran"
    assert not list(_base(home).glob("*.seeding.*")), "the half copy is removed"


def test_a_wal_mode_source_is_copied_as_one_consistent_database(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    cache = root / ".mypy_cache"
    _write_cache(cache, "first")
    db = cache / "3.14" / "cache.0.db"
    writer = sqlite3.connect(db, isolation_level=None)
    try:
        writer.execute("PRAGMA journal_mode=WAL")
        writer.execute("PRAGMA wal_autocheckpoint=0")
        writer.execute("INSERT INTO t VALUES ('in-the-wal')")
        assert (cache / "3.14" / "cache.0.db-wal").exists(), "a mypy writer leaves a -wal beside the db"
        # a stale -shm and -journal beside it must not travel either
        (cache / "3.14" / "cache.1.db-journal").write_text("junk")
        run = _run(root, home)
    finally:
        writer.close()
    copy = Path(run.cache_dirs[0]) / "3.14"
    assert _seeded(run)
    assert sorted(_rows(copy / "cache.0.db")) == ["first", "in-the-wal"]
    assert not [p for p in copy.iterdir() if p.name.endswith(("-wal", "-shm", "-journal"))]


def test_a_racing_first_run_uses_the_existing_cache_and_does_not_nest_its_copy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    _write_cache(root / ".mypy_cache")
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    real = shutil.which("python3")
    # the other run wins the race: its directory appears just before this run renames its copy into place
    (shim_dir / "python3").write_text(f'#!/usr/bin/env bash\nmkdir -p "$4" && touch "$4/winner"\nexec {real} "$@"\n')
    (shim_dir / "python3").chmod(0o755)
    run = _run(root, home, path=f"{shim_dir}:{os.environ['PATH']}")
    cache = Path(run.cache_dirs[0])
    assert run.returncode == 0
    assert not _seeded(run)
    assert [p.name for p in cache.iterdir()] == ["winner"], "nothing was nested into the winner's directory"
    assert not list(_base(home).glob("*.seeding.*"))


def test_an_interrupted_seed_leaves_no_temporary_copy(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    _write_cache(root / ".mypy_cache")
    shim_dir = tmp_path / "shim"
    shim_dir.mkdir()
    (shim_dir / "python3").write_text("#!/usr/bin/env bash\nkill -TERM $PPID\nsleep 3\n")
    (shim_dir / "python3").chmod(0o755)
    run = _run(root, home, path=f"{shim_dir}:{os.environ['PATH']}")
    assert run.returncode != 0
    assert not list(_base(home).glob("*.seeding.*"))


def test_stale_temporary_copies_are_swept_when_seeding_and_fresh_ones_are_not(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    _write_cache(root / ".mypy_cache")
    base = _base(home)
    stale, fresh = base / "old-1.seeding.AAAAAA", base / "new-1.seeding.BBBBBB"
    for leftover in (stale, fresh):
        leftover.mkdir(parents=True)
    two_hours_ago = time.time() - 7200
    os.utime(stale, (two_hours_ago, two_hours_ago))
    run = _run(root, home)
    assert _seeded(run)
    assert not stale.exists()
    assert fresh.exists()


@pytest.mark.parametrize("how", ["file-for-home", "missing-parent"])
def test_an_uncreatable_base_leaves_mypys_default_and_warns(tmp_path: Path, how: str) -> None:
    blocker = tmp_path / "blocker"
    blocker.write_text("a file, not a directory")
    home = blocker if how == "file-for-home" else blocker / "home"
    run = _run(_stage(tmp_path / "c"), home)
    assert run.returncode == 0
    assert run.cache_dirs and set(run.cache_dirs) == {""}, "MYPY_CACHE_DIR stays unset"
    assert "cannot create" in run.stderr


def test_a_run_with_nothing_to_seed_from_marks_its_directory(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    run = _run(root, home)
    assert (Path(run.cache_dirs[0]) / ".checkout-path").read_text().strip() == str(root)
    assert not _seeded(run)


def test_seeding_prunes_caches_whose_checkout_is_gone_and_never_one_without_a_marker(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    _write_cache(root / ".mypy_cache")
    base = _base(home)
    gone, alive, unmarked = base / "gone-11111111", base / "alive-22222222", base / "unmarked-33333333"
    for directory in (gone, alive, unmarked):
        directory.mkdir(parents=True)
    (gone / ".checkout-path").write_text(str(tmp_path / "deleted-worktree") + "\n")
    (alive / ".checkout-path").write_text(str(tmp_path) + "\n")
    (unmarked / "3.14").mkdir()
    run = _run(root, home)
    assert _seeded(run)
    assert not gone.exists()
    assert alive.exists()
    assert (unmarked / "3.14").is_dir(), "a directory without a marker is never touched"


def test_pruning_happens_only_when_seeding(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    first = _run(root, home)
    gone = _base(home) / "gone-11111111"
    gone.mkdir()
    (gone / ".checkout-path").write_text(str(tmp_path / "deleted-worktree") + "\n")
    again = _run(root, home)
    assert again.cache_dirs == first.cache_dirs
    assert gone.exists()


@pytest.mark.skipif(os.geteuid() == 0, reason="root can write a read-only directory, so there is nothing to refuse")
def test_an_existing_unwritable_base_leaves_mypys_default_and_warns(tmp_path: Path) -> None:
    home = tmp_path / "home"
    base = _base(home)
    base.mkdir(parents=True)
    base.chmod(0o555)
    try:
        run = _run(_stage(tmp_path / "c"), home)
    finally:
        base.chmod(0o755)
    assert run.returncode == 0
    assert run.cache_dirs and set(run.cache_dirs) == {""}, "MYPY_CACHE_DIR stays unset"
    assert "cannot create or write" in run.stderr


def _add_worktree(main: Path, linked: Path) -> None:
    """Add a linked worktree of ``main`` at ``linked`` and give it the stand-in mypy.

    :param main: the main worktree
    :ptype main: Path
    :param linked: where the linked worktree goes
    :ptype linked: Path
    """
    subprocess.run(["git", "worktree", "add", "-q", "-b", "wt", str(linked)], cwd=main, check=True, capture_output=True)
    _standin(linked)


def test_a_checkout_reached_through_a_symlink_is_keyed_by_its_resolved_path(tmp_path: Path) -> None:
    home = tmp_path / "home"
    real = _stage((tmp_path / "real-main").resolve())
    link = tmp_path / "link-main"
    link.symlink_to(real)
    _write_cache(real / ".mypy_cache", "from-main")
    via_link = _run(link, home)
    main_cache = Path(via_link.cache_dirs[0])
    assert main_cache.name.startswith("real-main-"), "the key follows the resolved path, not the symlink's"
    assert (main_cache / ".checkout-path").read_text().strip() == str(real)
    assert _run(real, home).cache_dirs[0] == str(main_cache), "the same checkout, the same directory"
    linked = (tmp_path / "linked").resolve()
    _add_worktree(real, linked)
    run = _run(linked, home)
    assert f"from {main_cache}" in run.stderr
    assert _rows(Path(run.cache_dirs[0]) / "3.14" / "cache.0.db") == ["from-main"]


def test_a_worktree_run_through_a_symlink_still_seeds_from_main(tmp_path: Path) -> None:
    home = tmp_path / "home"
    main = _stage((tmp_path / "main").resolve())
    _write_cache(main / ".mypy_cache", "from-main")
    main_cache = Path(_run(main, home).cache_dirs[0])
    linked = (tmp_path / "linked").resolve()
    _add_worktree(main, linked)
    link = tmp_path / "linked-link"
    link.symlink_to(linked)
    run = _run(link, home)
    assert f"from {main_cache}" in run.stderr
    assert Path(run.cache_dirs[0]).name.startswith("linked-")


def test_a_failed_seed_still_marks_the_directory_so_it_can_be_pruned(tmp_path: Path) -> None:
    home = tmp_path / "home"
    root = _stage(tmp_path / "c")
    (root / ".mypy_cache" / "3.14").mkdir(parents=True)
    (root / ".mypy_cache" / "3.14" / "cache.0.db").write_text("this is not a sqlite database" * 100)
    run = _run(root, home)
    assert "could not seed the mypy cache" in run.stderr
    assert (Path(run.cache_dirs[0]) / ".checkout-path").read_text().strip() == str(root)
