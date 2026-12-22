"""the suites of ``.testament.toml`` that start the integration services decline caching whole, and only the suites whose
subject is outside the tree do.

A suite whose ``env`` sets ``THREETEARS_TEST_SERVICES`` starts its database, NATS and S3 as child processes in each test
process (``threetears.core.testing.services``) and talks to them over sockets: a child process is opaque to testament's
recorder, so none of its results can be reused, and a cause list over it only points at what will never change. Such a
suite says so once (``uncacheable = "<why>"``). The converse holds the line from the other side: a suite that neither
starts the services nor measures the host (``exclusive``) must not decline whole, since that would hide tests that could
be reused instead of fixing what they read.
"""

from __future__ import annotations

import tomllib
from pathlib import Path
from typing import Any

_MANIFEST = Path(__file__).resolve().parents[2] / ".testament.toml"


def _suites() -> dict[str, dict[str, Any]]:
    """the manifest's suites, by name."""
    suites: dict[str, dict[str, Any]] = tomllib.loads(_MANIFEST.read_text())["suites"]
    return suites


def _starts_services(suite: dict[str, Any]) -> bool:
    """whether the suite's tests start the integration services (its ``env`` names how they start)."""
    return "THREETEARS_TEST_SERVICES" in suite.get("env", {})


def _declines_whole(suite: dict[str, Any]) -> bool:
    """whether the suite declines caching whole, with a reason."""
    why = suite.get("uncacheable")
    return isinstance(why, str) and bool(why.strip())


def test_every_suite_that_starts_the_services_declines_caching_whole() -> None:
    """Flips if ``[suites.integration]`` or ``[suites.integration_yugabyte]`` (or any later suite starting the services)
    loses its ``uncacheable`` reason."""
    undeclared = [name for name, suite in _suites().items() if _starts_services(suite) and not _declines_whole(suite)]
    assert not undeclared, "suites that start the integration services but do not decline caching whole: " + ", ".join(
        undeclared
    )


def test_only_service_and_exclusive_suites_decline_caching_whole() -> None:
    """Flips if the unit suite (``default``) or ``release`` gains a whole-suite ``uncacheable``: their tests read only
    what the tree and the pin give them, so a declined test there is one to fix or to decline by its own reason."""
    hidden = [
        name
        for name, suite in _suites().items()
        if _declines_whole(suite) and not (_starts_services(suite) or suite.get("exclusive"))
    ]
    assert not hidden, "suites declining caching whole whose subject is inside the tree: " + ", ".join(hidden)
