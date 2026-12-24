"""The switch that asks for recordings to be made again, or completed: its name, spelled here alone, and its readings.

``THREETEARS_EVALS_RECORD=1`` records a recording afresh rather than replaying it, for every recorder the package
ships: the completion client's (:class:`~threetears.evals.providers.Model`), a world's tool answers
(:class:`~threetears.evals.quick.tools.ToolRecording`) and the on-ramp's. ``THREETEARS_EVALS_RECORD=missing`` replays
what a recording holds and records only what it lacks, for the first two. Each asks :func:`rerecording` or
:func:`recording_missing` rather than reading the environment, and a script or test that sets or clears the switch imports :data:`RECORD_ENV`, so a rename
moves every reader. It sits in the kernel, which both the engine and the client reach (the client through the
kernel root).
"""

from __future__ import annotations

import os
from typing import Final

__all__ = ["RECORD_ENV", "record_asked", "recording_missing", "rerecording"]

#: The environment variable that asks for a recording to be made again rather than replayed, set to ``1``,
#: or completed, set to ``missing``.
RECORD_ENV: Final = "THREETEARS_EVALS_RECORD"


def rerecording() -> bool:
    """Whether this run records every recording again (``THREETEARS_EVALS_RECORD=1``), read when asked.

    :return: Whether the switch is set to ``1``.
    """
    return os.environ.get(RECORD_ENV) == "1"


def recording_missing() -> bool:
    """Whether this run replays what each recording holds and records only what it lacks
    (``THREETEARS_EVALS_RECORD=missing``), read when asked.

    :return: Whether the switch is set to ``missing``.
    """
    return os.environ.get(RECORD_ENV) == "missing"


def record_asked() -> bool:
    """Whether the switch is set to anything, so a surface that says how answers were come by claims no plain replay.

    :return: Whether the switch holds any text.
    """
    return bool(os.environ.get(RECORD_ENV))
