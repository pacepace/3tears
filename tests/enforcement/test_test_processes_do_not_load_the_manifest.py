"""enforcement: what every test process loads before its first test does not include the startup loader's module.

``threetears.core.collections.manifest`` imports each package's collection modules by name. The test pool reuses a
passing result while the test's inputs are unchanged, and counts as an input everything the root ``conftest.py`` and
its plugins load, with every file those modules have imported by name in any run it has seen. So once the manifest is
loaded there, every package's collection modules, and all they import, are inputs of every test in the repository, and
a change to one re-runs them all. It was, through a re-export in ``threetears.core.collections``.

A fresh interpreter imports what the root ``conftest.py`` does and reports whether the manifest came with it: this
test's own process may hold it from another test. It then asks whether ``threetears.core.collections`` serves any of the
manifest's names. A lazy re-export would leave the first answer unchanged, and the pool would still learn that the
package imports the manifest from the first test to read the name.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

import pytest

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: ``pytester`` is pytest's own short name for a plugin it ships; every other plugin is named by its module
_SCRIPT = """
import importlib
import sys

import conftest

for plugin in conftest.pytest_plugins:
    importlib.import_module("_pytest.pytester" if plugin == "pytester" else plugin)
collections = sys.modules.get("threetears.core.collections")
loaded = "threetears.core.collections.manifest" in sys.modules
names = importlib.import_module("threetears.core.collections.manifest").__all__
print(collections is not None, loaded, ",".join(name for name in names if hasattr(collections, name)) or "none")
"""


@pytest.mark.uncacheable("a fresh interpreter is the point: this test process may hold the module already")
def test_the_root_conftest_and_its_plugins_do_not_load_the_manifest() -> None:
    result = subprocess.run(
        [sys.executable, "-c", _SCRIPT], cwd=_REPO_ROOT, capture_output=True, text=True, check=False
    )
    assert result.returncode == 0, f"stdout={result.stdout!r} stderr={result.stderr!r}"
    collections, manifest, served = result.stdout.strip().splitlines()[-1].split()
    assert collections == "True", "non-vacuity: the root conftest no longer loads threetears.core.collections"
    assert manifest == "False", (
        "the root conftest or one of its plugins loads threetears.core.collections.manifest, which makes every "
        "package's collection modules an input of every test; import the loader only where a process starts"
    )
    assert served == "none", (
        f"threetears.core.collections serves {served}, which belongs to its manifest module: even a lazy re-export "
        "makes every package's collection modules an input of every test"
    )
