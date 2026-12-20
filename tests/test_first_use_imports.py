"""The session's start imports what the HTTP libraries would otherwise import on a test's event loop.

``httpx`` and ``httpx2`` import their transport at the first client made, and uvicorn its protocols at its first start: each
~40 modules, in one turn of whichever test's loop got there first. The root conftest imports them before any test runs;
this fails when a release of one of them moves that import to a module the conftest does not name.
"""

from __future__ import annotations

import subprocess
import sys
from pathlib import Path

_ROOT = Path(__file__).resolve().parents[1]

#: in a process of its own: in this one an earlier test may already have made the first client
_FIRST_USE = """
import sys
import httpx, httpx2, uvicorn
import conftest

conftest._import_what_first_use_would()
before = set(sys.modules)
httpx.AsyncClient()
httpx2.AsyncClient()
uvicorn.Config(lambda scope, receive, send: None, log_config=None, lifespan="on").load()
print(sorted(name for name in set(sys.modules) - before if name.split(".")[0] not in sys.stdlib_module_names))
"""


def test_the_first_client_and_server_of_a_process_import_no_library_module() -> None:
    """Flips if a first ``AsyncClient`` or a first uvicorn start imports a library's module the session's start did not.

    The standard library's are left out: ``certifi`` loads two small ones of ``importlib`` to find its file.
    """
    ran = subprocess.run(  # noqa: S603 - this interpreter, on the text above
        [sys.executable, "-c", _FIRST_USE], cwd=_ROOT, capture_output=True, text=True, check=False, timeout=120
    )
    assert ran.returncode == 0, ran.stderr
    assert ran.stdout.strip() == "[]", f"imported at first use, on a test's loop: {ran.stdout}"
