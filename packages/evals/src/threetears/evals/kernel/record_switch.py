"""The switch that asks for every recording to be made again: its name, spelled here alone, and its one reading.

``THREETEARS_EVALS_RECORD=1`` records a recording afresh rather than replaying it, for every recorder the package
ships: the completion client's (:class:`~threetears.evals.providers.Model`), a world's tool answers
(:class:`~threetears.evals.quick.tools.ToolRecording`) and the on-ramp's. Each asks :func:`rerecording` rather than
reading the environment, and a script or test that sets or clears the switch imports :data:`RECORD_ENV`, so a rename
moves every reader. It sits in the kernel, which both the engine and the client reach (the client through the
kernel root).
"""

from __future__ import annotations

import os
from typing import Final

__all__ = ["RECORD_ENV", "rerecording"]

#: The environment variable that asks for a recording to be made again rather than replayed, set to ``1``.
RECORD_ENV: Final = "THREETEARS_EVALS_RECORD"


def rerecording() -> bool:
    """Whether this run records every recording again (``THREETEARS_EVALS_RECORD=1``), read when asked.

    :return: Whether the switch is set to ``1``.
    """
    return os.environ.get(RECORD_ENV) == "1"
