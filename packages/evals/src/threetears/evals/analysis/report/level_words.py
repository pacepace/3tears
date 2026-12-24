"""A setting's level: one a run did not set, one it set to nothing, and one told from another.

The two placeholders a stored level is displayed at (:mod:`~threetears.evals.kernel.host.kinds`) are told apart here and
nowhere else. Below :mod:`~threetears.evals.analysis.report.words`, which spells an arm's name from its levels, and
:mod:`~threetears.evals.analysis.report.setting_words`, which says a whole setting.
"""

from __future__ import annotations

from threetears.evals.analysis.arms import ELISION
from threetears.evals.analysis.report_input import Arm, SettingValue
from threetears.evals.kernel.host.kinds import EMPTY_VALUE_DISPLAY, NO_VALUE_DISPLAY

__all__ = ["EMPTY", "NOT_CHANGED", "is_empty", "is_unset", "level_of", "unset_said"]

#: How a level a run did not set is said: the run left it as it was. Never ``none``, which says it was taken away.
NOT_CHANGED = "not changed"

#: What stays in place under an unset level where the host does not say.
_ITS_OWN = "its own"

#: How a level a run set to nothing is said.
EMPTY = "empty"

#: A list with nothing in it, as a level stores it.
_NO_ITEMS = "[]"


def is_unset(value: object) -> bool:
    """Whether a level is one its run did not set, so what the subject or its provider already had applied.

    :param value: The level, as it is stored or displayed.
    :return: Whether it is unset; False for one set to nothing.
    """
    return value is None or str(value).strip() == NO_VALUE_DISPLAY


def is_empty(value: object) -> bool:
    """Whether a level is one its run set to nothing.

    :param value: The level, as it is stored or displayed.
    :return: Whether it is empty; False for one that was not set.
    """
    return value is not None and str(value).strip() in ("", EMPTY_VALUE_DISPLAY, _NO_ITEMS)


def unset_said(means: str | None = None) -> str:
    """A level its run did not set: ``not changed (the subject's own directives)``.

    :param means: What stayed in place, as the host says; None where it does not.
    :return: The words.
    """
    return f"{NOT_CHANGED} ({means or _ITS_OWN})"


def level_of(arm: Arm, setting: str) -> SettingValue:
    """An arm's level of a setting as it is told from another arm's: whole where the input holds it whole, else as it is
    stored. A stored text cut short, with nothing whole beside it, is the arm's own: an arm states a setting because it
    differs, and what was cut is where it may, so two texts cut alike are never taken for one.

    :param arm: The arm.
    :param setting: The setting, one the arm states.
    :return: The level, for comparing and never for printing.
    """
    value = arm.settings[setting]
    if setting in arm.setting_texts:
        return arm.setting_texts[setting]
    return f"{value} [{arm.id}]" if isinstance(value, str) and value.endswith(ELISION) else value
