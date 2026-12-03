"""the workspace's Hypothesis profile: no wall-clock bound on a property test.

Hypothesis bounds each example's run (``deadline``) and the time it takes to draw inputs (the ``too_slow``
health check) by wall clock. On the testament pool a test shares its runner with other batches, so either bound
fails a test whose property holds, on the runner's load alone. The root conftest loads a profile with both off;
these tests pin it, and that no test or module sets either back. The profile also keeps no example database, so no
run replays what an earlier one found, which is pinned here too.
"""

from __future__ import annotations

import re
from pathlib import Path

import pytest
from hypothesis import HealthCheck, given, settings
from hypothesis import strategies as st

_REPO_ROOT = Path(__file__).resolve().parents[1]


def test_the_workspace_profile_is_loaded() -> None:
    """the profile every test runs under sets no deadline, skips the too_slow check and keeps no example database."""
    current = settings()  # the loaded profile; ``settings.default`` is typed optional
    assert current.deadline is None
    assert HealthCheck.too_slow in current.suppress_health_check
    assert current.database is None


@given(st.lists(st.integers(), max_size=200))
def test_a_property_test_runs_under_it(values: list[int]) -> None:
    """a ``@given`` test with no settings of its own runs under the loaded profile: no deadline to miss, and nothing
    saved for a later run to replay."""
    assert settings().deadline is None
    assert settings().database is None
    assert sorted(sorted(values)) == sorted(values)


@settings(suppress_health_check=[HealthCheck.too_slow, HealthCheck.function_scoped_fixture])
@given(st.integers())
def test_a_property_test_is_declared_uncacheable(request: pytest.FixtureRequest, value: int) -> None:
    """the root conftest marks every Hypothesis test ``uncacheable`` with why: Hypothesis reads the clock on every run.

    ``request`` is the same for every example, which is all this reads of it.
    """
    del value
    marker = request.node.get_closest_marker("uncacheable")
    assert marker is not None and "Hypothesis reads the wall clock" in marker.args[0]


def test_a_test_without_hypothesis_is_not_declared(request: pytest.FixtureRequest) -> None:
    assert request.node.get_closest_marker("uncacheable") is None


def test_no_test_sets_a_wall_clock_bound_back() -> None:
    """a ``deadline=`` or a ``settings(`` that names one, or a ``database=`` that names one, in a Hypothesis test file
    would undo the profile."""
    offenders = []
    for path in sorted([*(_REPO_ROOT / "packages").glob("**/tests/**/*.py"), *(_REPO_ROOT / "tests").glob("**/*.py")]):
        if ".venv" in path.parts:
            continue
        text = path.read_text(encoding="utf-8")
        if "hypothesis" not in text or path == Path(__file__).resolve():
            continue
        if re.search(r"@settings\([^)]*(deadline|database)\s*=\s*(?!None)", text) or "HealthCheck.all()" in text:
            offenders.append(str(path.relative_to(_REPO_ROOT)))
    assert offenders == [], f"a Hypothesis test sets a wall-clock bound back: {offenders}"
