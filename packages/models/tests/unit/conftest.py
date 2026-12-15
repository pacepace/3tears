"""models' unit tests read no Anthropic configuration of the machine they run on.

The Anthropic SDK resolves a profile when a client is built: it reads ``<config dir>/active_config``, the config
directory defaulting to ``~/.config/anthropic``. A unit test's outcome must not depend on whether the person or runner
running it keeps a profile there, and a read outside the tree keeps testament from reusing the result. Each test points
``ANTHROPIC_CONFIG_DIR`` at a directory of its own that holds nothing, so the SDK finds no pointer there. The SDK counts a
set ``ANTHROPIC_CONFIG_DIR`` as an explicit profile choice, so a client built here with no key raises "config file not
found" where a clean machine would find no credentials: every unit test passes its key, and one that means to test the
no-key path unsets the variable itself. The live tests keep the machine's configuration: they are the ones meant to use
it.
"""

from __future__ import annotations

from pathlib import Path

import pytest


@pytest.fixture(autouse=True)
def no_machine_anthropic_config(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """point the Anthropic SDK's config directory at an empty one of this test's own.

    :param tmp_path: the test's temporary directory
    :ptype tmp_path: Path
    :param monkeypatch: pytest's monkeypatch
    :ptype monkeypatch: pytest.MonkeyPatch
    :return: nothing
    :rtype: None
    """
    monkeypatch.setenv("ANTHROPIC_CONFIG_DIR", str(tmp_path / "anthropic-config"))
