"""The checkpoint serializer imports without langchain's ``allowed_objects`` deprecation warning.

``langgraph.checkpoint.serde.jsonplus`` builds a langchain ``Reviver`` when it loads. Before
``langgraph-checkpoint`` 4.2.0 it built one without ``allowed_objects``, and langchain-core warns on
that at every import of :mod:`threetears.langgraph.serde`, in every host. 3tears-langgraph requires
4.2.0, and this holds the import quiet. The warning fires once, at import, before pytest's filters
apply, so the import runs in a fresh interpreter that records every warning it raises.
"""

from __future__ import annotations

import subprocess
import sys
import textwrap


def test_the_serializer_imports_without_an_allowed_objects_warning() -> None:
    body = textwrap.dedent(
        """
        import warnings

        with warnings.catch_warnings(record=True) as caught:
            warnings.simplefilter("always")
            import threetears.langgraph.serde  # noqa: F401
        for warning in caught:
            if "allowed_objects" in str(warning.message):
                print(f"{warning.filename}:{warning.lineno}: {warning.message}")
        """
    )
    result = subprocess.run(
        [sys.executable, "-c", body],
        capture_output=True,
        text=True,
        check=False,
        timeout=120,
    )

    assert result.returncode == 0, result.stderr
    assert result.stdout.strip() == "", result.stdout
