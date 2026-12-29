"""Agent-tools test configuration.

Shared helpers (``testing_utils``, ``unit/tools/pod_auth``) are imported by their repo-root
name -- ``from packages.agent.tools.tests.testing_utils import ...`` -- the same name pytest
gives every test module. This directory is deliberately NOT put on ``sys.path``: its
``unit`` / ``integration`` / ``enforcement`` directories would then be importable as
top-level packages, and the workspace suite has packages of the same names, so whichever
suite a combined run imported first shadowed the other's.
"""

from __future__ import annotations

import base64

import pytest
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from threetears.core.security.jwks_trust import HUB_JWKS_ROOT_PUBLIC_KEY_ENV


@pytest.fixture(autouse=True)
def the_hubs_pinned_root(monkeypatch: pytest.MonkeyPatch) -> None:
    """a pod's environment holds the hub's root key, as a deployed pod's does: a tool server refuses to start without it."""
    pin = Ed25519PrivateKey.generate().public_key().public_bytes_raw()
    monkeypatch.setenv(HUB_JWKS_ROOT_PUBLIC_KEY_ENV, base64.b64encode(pin).decode("ascii"))
