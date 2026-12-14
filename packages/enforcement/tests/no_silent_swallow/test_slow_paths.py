"""tests for the slow-path rule of the no-silent-swallow domain: in a data-path module a fallback to a slow path
calls ``slow_path``, and a ``# NOSILENT`` marker alone is refused there."""

from __future__ import annotations

from pathlib import Path

import pytest

from threetears.enforcement.no_silent_swallow import (
    NoSilentSwallowConfig,
    find_uncounted_slow_paths,
    run_no_silent_swallow_enforcement,
)

_MARKED_ONLY = """\
import pyarrow as pa

def column(values):
    try:
        return pa.array(values)
    except pa.ArrowInvalid:
        return None  # NOSILENT: the caller stores the column value by value
"""

_COUNTED = """\
import pyarrow as pa
from threetears.observe import slow_path

def column(values):
    try:
        return pa.array(values)
    except pa.ArrowInvalid:
        # the caller stores the column value by value
        slow_path("synthetic.column", len(values), "arrow refused the values")
        return None
"""

_HANDLER_RUNS_IT = """\
def column(values):
    try:
        return fast(values)
    except ValueError:  # NOSILENT: the rows as Python
        return values.to_pylist()
"""

_NONE_BRANCH = """\
async def save(store, rows):
    plan = store.plan(rows)
    if plan is None:
        return await store.save_rows(rows.to_pylist())
    return await store.save_arrow(rows, plan)
"""

_NONE_BRANCH_COUNTED = """\
from threetears.observe import slow_path

async def save(store, rows):
    plan = store.plan(rows)
    if plan is None:
        slow_path("synthetic.save", rows.num_rows, "no plan")
        return await store.save_rows(rows.to_pylist())
    return await store.save_arrow(rows, plan)
"""

_NOT_A_FALLBACK = """\
def read(path):
    try:
        return open(path).read()
    except FileNotFoundError:  # NOSILENT: an absent file is an empty one
        return ""
"""


def _repo(tmp_path: Path, source: str, name: str = "data/mod.py") -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    src = repo / "src"
    module = src / name
    module.parent.mkdir(parents=True)
    module.write_text(source)
    (repo / "pyproject.toml").write_text('[project]\nname = "synthetic"\n')
    return repo, src


def _found(
    tmp_path: Path, source: str, *, allow: tuple[tuple[str, str], ...] = (), name: str = "data/mod.py"
) -> list[str]:
    repo, src = _repo(tmp_path, source, name)
    config = NoSilentSwallowConfig(repo_root=repo)
    found = find_uncounted_slow_paths(
        (src,), repo, ("src/data/*",), config.slow_calls, config.slow_path_counters, allow
    )
    return [f"{v.category}:{v.symbol}" for v in found]


class TestSlowPaths:
    def test_a_marker_alone_on_a_value_by_value_fallback_is_refused(self, tmp_path: Path) -> None:
        assert _found(tmp_path, _MARKED_ONLY) == ["no_silent_swallow.slow_path:except"]

    def test_the_fallback_that_calls_slow_path_passes(self, tmp_path: Path) -> None:
        assert _found(tmp_path, _COUNTED) == []

    def test_a_handler_that_runs_a_slow_call_is_refused(self, tmp_path: Path) -> None:
        assert _found(tmp_path, _HANDLER_RUNS_IT) == ["no_silent_swallow.slow_path:except"]

    def test_a_fast_paths_none_branch_running_save_rows_is_refused_until_counted(self, tmp_path: Path) -> None:
        assert _found(tmp_path, _NONE_BRANCH) == ["no_silent_swallow.slow_path:if"]
        assert _found(tmp_path / "counted", _NONE_BRANCH_COUNTED) == []

    def test_a_handler_that_is_no_fallback_passes(self, tmp_path: Path) -> None:
        assert _found(tmp_path, _NOT_A_FALLBACK) == []

    def test_a_module_outside_the_data_path_is_not_checked(self, tmp_path: Path) -> None:
        assert _found(tmp_path, _MARKED_ONLY, name="other/mod.py") == []

    def test_an_allowlisted_path_passes_and_a_stale_entry_is_reported(self, tmp_path: Path) -> None:
        allow = (("src/data/mod.py:column", "slow by design: a test's reason"),)
        assert _found(tmp_path, _MARKED_ONLY, allow=allow) == []
        assert _found(tmp_path / "stale", _COUNTED, allow=allow) == [
            "no_silent_swallow.slow_path_allowlist:src/data/mod.py:column"
        ]

    def test_an_allowlist_entry_without_a_reason_is_reported(self, tmp_path: Path) -> None:
        found = _found(tmp_path, _MARKED_ONLY, allow=(("src/data/mod.py:column", " "),))
        assert "no_silent_swallow.slow_path_allowlist:src/data/mod.py:column" in found

    def test_the_runner_fails_on_a_marked_only_fallback_and_passes_once_counted(self, tmp_path: Path) -> None:
        repo, src = _repo(tmp_path, _MARKED_ONLY)
        config = NoSilentSwallowConfig(
            repo_root=repo, src_roots=(src,), mode_env_var="NSS_SLOW_TEST_MODE", data_path_modules=("src/data/*",)
        )
        with pytest.raises(pytest.fail.Exception, match="slow_path"):
            run_no_silent_swallow_enforcement(config)
        (src / "data" / "mod.py").write_text(_COUNTED)
        run_no_silent_swallow_enforcement(config)
