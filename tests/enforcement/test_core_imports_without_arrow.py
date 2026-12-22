"""enforcement: 3tears core imports without pyarrow and NumPy, except the modules listed here as Arrow's.

**The ruling** (Pace 2026-11-15): pyarrow stays an optional extra of core (``3tears[arrow]``, or ``[snapshot]`` with
DuckDB). 26dabec04 made it a base dependency by accident: ``core.collections.change_notes`` imported the restore's
Arrow fold (``core.change_note_fold``) at module top, so every process following the epoch log needed pyarrow, and the
SDK's unit suite failed 111 tests on ``ModuleNotFoundError: pyarrow``. The keeper, an importer of the fold, lives in
``core.collections.log_keeper`` (``change_note_keeper`` until the ring retired); this gate keeps the rest of core free
of Arrow.

**How.** ``uv export --frozen`` names, from ``uv.lock``, the distributions core and the epoch package install with
every core extra but the Arrow ones. A fresh venv (stdlib ``venv``, no pip) gets exactly those: each one's installed
files (its ``RECORD``) linked from this environment, which ``uv sync --frozen`` built from the same lock, so the
versions are the lock's (checked). A child interpreter there imports every module of ``threetears.core`` and
``threetears.epoch`` (the epoch follow, the change notes' writers and readers among them) and reports each that fails.
The venv must hold neither pyarrow nor NumPy (else the check proves nothing), and exactly the modules in
:data:`_ARROW_MODULES` may fail, each on pyarrow or NumPy: one listed that imports cleanly is stale and goes.

**Why a venv, not a blocked import in this interpreter:** it holds only what the lock gives core without the extras,
so a module reaching pyarrow through a distribution core does not declare fails too. **Why linked, not ``uv pip
install``:** the pool's runners have no package cache to install from offline (measured 2026-11-15: ``uv pip install
--offline`` found none of the lock's wheels), and a gate that downloads would fail with the network, not the code.
"""

from __future__ import annotations

import json
import re
import shutil
import subprocess
import textwrap
import tomllib
import venv
from importlib.metadata import PackageNotFoundError, distribution
from pathlib import Path
from typing import TypedDict, cast

import pytest
from packaging.markers import Marker

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: the Arrow extras, which the venv does not get
_ARROW_EXTRAS = frozenset({"arrow", "snapshot"})

#: what the Arrow extras bring: a module failing on another name is a real failure
_ARROW_DISTRIBUTIONS = frozenset({"pyarrow", "numpy"})

#: the modules that import pyarrow or NumPy at module top, each with its reason. Everything else in core and epoch
#: imports without them.
_ARROW_MODULES: dict[str, str] = {
    "threetears.core.collections.moved_keys": (
        "the first file-set stage: each delta file's keys read and filed by cut in Arrow and NumPy, in a worker as "
        "shared Arrow"
    ),
    "threetears.core.collections.moved_rows": (
        "the second file-set stage: the moved keys' rows taken from the copy's Arrow parts by key (arrow_keys, "
        "shared_copy)"
    ),
    "threetears.core.collections.cut_updates": (
        "the fourth file-set stage: the moved keys and rows written as a cut's file; built on moved_keys and "
        "moved_rows, its segments Arrow tables"
    ),
    "threetears.core.collections.cut_fulls": (
        "a cut's full read from the copy's Arrow parts of its scope (pyarrow, NumPy), in a worker as shared Arrow; "
        "file_sets imports it only where the arrow extra is installed, as it does arrow_keys"
    ),
    "threetears.core.collections.cut_update_costs": (
        "a files update's cost meter: runs moved_keys' and shared_copy's Arrow jobs on its pool"
    ),
    "threetears.core.testing.change_costs": (
        "test support: a file-set change's cost bounds, measured with an Arrow yardstick job on SharedArrowPool"
    ),
    "threetears.core.collections.quiet_cleanup": (
        "quiet-time cleanup of versioned tables: works out what a page of versions supersedes in Arrow; run by the "
        "process that owns the tables' writes, which installs the arrow extra"
    ),
    "threetears.core.collections.log_keeper": (
        "the change log's keeper: its window floor is quiet_cleanup's (Arrow); run by the hub and identity-core alone"
    ),
    "threetears.core.arrow_keys": (
        "Arrow rows matched by a key in Arrow's hash kernels (never Acero): Arrow tables in, NumPy row numbers out"
    ),
    "threetears.core.collections.copy_parts": (
        "a copied table's parts: its rows split by its scope column in Arrow, its locator an Arrow table"
    ),
    "threetears.core.collections.keyed_parts": (
        "a keyed read of a copy's parts: Arrow parts mapped and searched by key, the rows taken as Arrow"
    ),
    "threetears.core.collections.full_newest": (
        "a full's per-state newest index: an Arrow table renewed from a change's rows in Arrow and NumPy"
    ),
    "threetears.core.collections.full_pieces": (
        "a full's piece cut: which run-range pieces a fold rewrites, planned over Arrow and NumPy arrays"
    ),
    "threetears.core.collections.run_pieces": (
        "the shared planner of per-run parts (copy and writer): routing, cuts and merges over Arrow and NumPy arrays"
    ),
    "threetears.core.collections.shared_copy": (
        "the copy's apply in its worker process: a change's parts rewritten in Arrow and published as shared Arrow"
    ),
    "threetears.core.collections.copy_lane": (
        "the copy's apply lane: a change's Arrow pages queued in order for shared_copy's apply worker"
    ),
    "threetears.core.collections.copy_reload": (
        "the copy's reload lane: a reload's Arrow pages staged in shared_copy's reload worker, published in order"
    ),
    "threetears.core.collections.copy_queries": (
        "queries over the copy in worker processes: each answer written by its worker as shared Arrow, mapped back"
    ),
    "threetears.core.collections.copy_reads": (
        "the copy follower's own reads: keyed reads and a pinned checkpoint's parts as Arrow from its query workers"
    ),
    "threetears.core.collections.copy_follower": (
        "a pod's whole copy in a DuckDB L1 (the snapshot extra): its reads through copy_reads, Arrow end to end"
    ),
    "threetears.core.collections.copy_stages": (
        "the copy follower's stages on shared_copy's worker backend: its changes handed over as Arrow pages"
    ),
    "threetears.core.collections.delta_fold": (
        "the writer's fold of delta files into the full: Arrow rows, and the copy's FollowedTable and typed_text"
    ),
    "threetears.core.collections.keep_fill": (
        "the kept-rows fill: a state's pages reduced to runs and decided as Arrow in worker processes"
    ),
    "threetears.core.collections.keep_record": (
        "the kept-rows record of a table: its runs, decisions and cover rows as Arrow tables"
    ),
    "threetears.core.keyed.prefix_bounds": (
        "the prefix-bounded reads of a versioned table: each chunk's answer joined into one Arrow table"
    ),
    "threetears.core.collections.delta_drift": (
        "drift checks of the full against L3: the copy's FollowedTable, its parts read as Arrow"
    ),
    "threetears.core.collections.delta_recreate": (
        "the writer's recreation of a missing delta file: the copy's FollowedTable and delta_fold's typed texts"
    ),
    "threetears.core.collections.stamped_cleanup": (
        "quiet-time cleanup of stamped tables' gone rows: pages read as Arrow; run under quiet_cleanup"
    ),
    "threetears.core.testing.published_copy": (
        "test support: a published copy built through shared_copy and copy_stages, its parts written as Arrow IPC"
    ),
}

#: a requirement line of ``uv export``: ``name==version`` (with a marker), or ``-e ./packages/<dir>``
_PINNED = re.compile(r"^(?P<name>[A-Za-z0-9_.-]+)==(?P<version>[^ ;]+)(?: ; (?P<marker>.+))?$")
_EDITABLE = re.compile(r"^-e \./(?P<path>\S+)$")

#: the child's probe: import every module under the roots, report the failures and what the venv holds
_PROBE = textwrap.dedent(
    """
    import importlib
    import importlib.util
    import json
    import pkgutil
    import sys

    failed = {}
    imported = []
    for root_name in sys.argv[1:]:
        root = importlib.import_module(root_name)
        names = [root_name] + [
            info.name
            for info in pkgutil.walk_packages(root.__path__, root_name + ".", onerror=lambda name: None)
        ]
        for name in names:
            try:
                importlib.import_module(name)
            except ImportError as exc:
                failed[name] = getattr(exc, "name", None) or repr(exc)
            else:
                imported.append(name)
    print(json.dumps({
        "failed": failed,
        "imported": imported,
        "has": {each: importlib.util.find_spec(each) is not None for each in ("pyarrow", "numpy")},
    }))
    """
)

#: the child's purelib
_PATHS = "import json, sys, sysconfig; print(json.dumps(sysconfig.get_paths()['purelib']))"


class _Probe(TypedDict):
    """the child's report."""

    #: each module that failed to import, to the module its ImportError names
    failed: dict[str, str]
    #: each module imported
    imported: list[str]
    #: whether pyarrow / NumPy are installed in the venv
    has: dict[str, bool]


def _core_extras() -> list[str]:
    """every extra core declares but the Arrow ones."""
    declared = tomllib.loads((_REPO_ROOT / "packages/core/pyproject.toml").read_text(encoding="utf-8"))
    return sorted(set(declared["project"]["optional-dependencies"]) - _ARROW_EXTRAS)


def _run(*argv: str, cwd: Path = _REPO_ROOT) -> str:
    done = subprocess.run(argv, cwd=cwd, capture_output=True, text=True, check=False)
    assert done.returncode == 0, f"{' '.join(argv)} failed ({done.returncode}):\n{done.stdout}\n{done.stderr}"
    return done.stdout


def _locked() -> dict[str, str | None]:
    """each distribution the lock installs for core + epoch without the Arrow extras, to its pinned version (``None``
    for a workspace member, installed editable). A line whose marker does not hold here is left out."""
    uv = shutil.which("uv")
    assert uv is not None, "uv is not on PATH: the gate reads the lock with it"
    extras = [arg for extra in _core_extras() for arg in ("--extra", extra)]
    text = _run(
        uv, "export", "--frozen", "--package", "3tears", "--package", "3tears-epoch", "--no-dev", "--no-hashes", *extras
    )
    locked: dict[str, str | None] = {}
    for line in text.splitlines():
        line = line.strip()
        if editable := _EDITABLE.match(line):
            project = tomllib.loads((_REPO_ROOT / editable["path"] / "pyproject.toml").read_text(encoding="utf-8"))
            locked[project["project"]["name"]] = None
        elif pinned := _PINNED.match(line):
            if pinned["marker"] and not Marker(pinned["marker"]).evaluate():
                continue
            locked[pinned["name"]] = pinned["version"]
    return locked


def _link(name: str, version: str | None, site: Path) -> None:
    """``name``'s installed files, linked into ``site`` as installing it would place them."""
    try:
        installed = distribution(name)
    except PackageNotFoundError:
        pytest.fail(f"{name} is in the lock's list but not installed here: run uv sync --frozen")
    if version is not None:
        assert installed.version == version, f"{name} is {installed.version} here, the lock pins {version}"
    files = installed.files
    assert files, f"{name} names no installed files (no RECORD)"
    for each in files:
        if each.parts[0] == ".." or "__pycache__" in each.parts:
            continue
        target = site / each
        source = Path(str(installed.locate_file(each)))
        if not source.exists() or target.exists():
            continue
        target.parent.mkdir(parents=True, exist_ok=True)
        target.symlink_to(source)


@pytest.fixture(scope="module")
def probe(tmp_path_factory: pytest.TempPathFactory) -> _Probe:
    work = tmp_path_factory.mktemp("no-arrow")
    home = work / "venv"
    venv.EnvBuilder(with_pip=False, symlinks=True).create(home)
    python = home / "bin" / "python"
    site = Path(json.loads(_run(str(python), "-c", _PATHS, cwd=work)))
    for name, version in _locked().items():
        assert name not in _ARROW_DISTRIBUTIONS, f"the lock gives core {name} without the Arrow extras"
        _link(name, version, site)
    out = _run(str(python), "-c", _PROBE, "threetears.core", "threetears.epoch", cwd=work)
    return cast(_Probe, json.loads(out))


def test_the_venv_holds_no_arrow(probe: _Probe) -> None:
    """non-vacuity: with pyarrow or NumPy installed, every import below would pass."""
    assert probe["has"] == {"pyarrow": False, "numpy": False}, probe["has"]
    assert len(probe["imported"]) > 200, f"only {len(probe['imported'])} modules imported; discovery has collapsed"


def test_only_the_arrow_modules_need_arrow(probe: _Probe) -> None:
    """exactly the listed modules fail, each on pyarrow or NumPy."""
    failed = probe["failed"]
    unexpected = {name: missing for name, missing in failed.items() if name not in _ARROW_MODULES}
    assert not unexpected, (
        "these core/epoch modules fail to import without the Arrow extras; keep Arrow out of them (move the Arrow "
        f"part to a module of its own) or, if the module IS Arrow's, list it in _ARROW_MODULES with why: {unexpected}"
    )
    stale = sorted(set(_ARROW_MODULES) - set(failed))
    assert not stale, f"listed as Arrow's but import without it; drop them from _ARROW_MODULES: {stale}"
    wrong = {name: failed[name] for name in _ARROW_MODULES if failed[name] not in _ARROW_DISTRIBUTIONS}
    assert not wrong, f"listed Arrow modules failing on something else: {wrong}"
