"""How a report says how likely luck is: the bands, the short tag, the figure in words, and the one line that explains them.

The figure is :func:`~threetears.evals.analysis.stats.luck_p`: how often two identical arms would differ by at least
what was observed. It is said as that and nothing more: "luck alone would do this 6% of the time", never "a 6% chance
this is a coincidence", which is a different claim the figure does not measure. Every page, table, chart note and
figure-key filter reads its words here, so one luck never reads as two bands.

The owner's three bands (2026-12-22): under 1% is clear, 1% to 10% is likely, over 10% could easily be chance. A high
luck is never "the same": the evidence shows no sign of a difference, which is not evidence that there is none.
"""

from __future__ import annotations

import math
import re
from typing import Final, Literal

__all__ = [
    "HOW_TO_READ_LUCK",
    "LUCK_HEADER",
    "LUCK_TAGS",
    "LUCK_UNKNOWN",
    "RETIRED_UNDECIDED",
    "LuckBand",
    "luck_band",
    "luck_said",
    "luck_share",
    "luck_verdict",
]

LuckBand = Literal["clear", "likely", "chance"]

#: Below this a difference is clear; up to and including :data:`_LIKELY`, likely; past it, it could easily be chance.
_CLEAR: Final = 0.01
_LIKELY: Final = 0.10

#: From here up, chance does as much at least as often as not, so a direction is not worth naming.
_NO_SIGN: Final = 0.50

#: From here up the figure is said as "almost always".
_ALWAYS: Final = 0.95

#: The short tag a later mention carries in parentheses: ``10 points lower (likely)``.
LUCK_TAGS: Final[dict[LuckBand, str]] = {"clear": "clear", "likely": "likely", "chance": "could be chance"}

#: The head of the column that prints the figure.
LUCK_HEADER: Final = "Luck alone would do this"

#: What a cell prints where the arms were not paired case by case, so there is no figure.
LUCK_UNKNOWN: Final = "not measured"

#: The one line that explains the figure and its bands, near the top of a page, once.
HOW_TO_READ_LUCK: Final = (
    "How to read this: “luck” is how often two identical arms would differ this much. Under 1% is clear, 1–10% is "
    "likely, and over 10% could easily be chance. With many comparisons, a few will look unlikely by luck alone."
)

#: The undecided wordings a written report no longer uses: each says less than the luck figure does, and a reader takes
#: most of them for "the same".
RETIRED_UNDECIDED: Final = re.compile(
    r"(?:cannot|can['’]t|could not|couldn['’]t) (?:be )?t(?:ell|old)\b(?:[^.;:]{0,120}?\s)?apart\b"
    r"|\bnot (?:be )?told apart\b|\bnone is told apart\b|\b(?:not|nothing) separated\b|\bseparated from zero\b",
    re.IGNORECASE,
)


def luck_band(luck: float) -> LuckBand:
    """The band a luck figure falls in.

    :param luck: The share, 0 to 1.
    :return: ``clear`` under 1%, ``likely`` from 1% to 10%, ``chance`` past it.
    """
    if luck < _CLEAR:
        return "clear"
    return "likely" if luck <= _LIKELY else "chance"


def luck_share(luck: float) -> str:
    """The figure as a percentage that never reads as another band than its own.

    A share just under a band's edge would round onto it ("1%", clear), so one under 1% is cut to a tenth of a percent,
    and one past 10% is rounded up.

    :param luck: The share, 0 to 1.
    :return: ``under 0.1%``, ``0.4%``, ``6%``, ``17%``.
    """
    percent = luck * 100.0
    if percent < 0.1:
        return "under 0.1%"
    if luck < _CLEAR:
        return f"{math.floor(percent * 10 + 1e-9) / 10:.1f}%"
    if luck <= _LIKELY:
        return f"{round(percent)}%"
    return f"{max(math.floor(percent + 0.5), math.floor(100 * _LIKELY) + 1)}%"


def luck_said(luck: float) -> str:
    """The figure as the phrase that completes "luck alone would do this".

    :param luck: The share, 0 to 1.
    :return: ``6% of the time``, ``under 0.1% of the time``, or ``almost always``.
    """
    return "almost always" if luck >= _ALWAYS else f"{luck_share(luck)} of the time"


def luck_verdict(luck: float, arm: str, *, better: bool | None, up: bool) -> str:
    """What a gap comes to for one arm, in a cell: its direction, as strongly as its luck supports.

    :param luck: The share, 0 to 1.
    :param arm: The arm compared, as the reader knows it.
    :param better: Whether the gap is in the arm's favour; None where the measure has no better direction.
    :param up: Whether the arm reads higher than the control, which says the direction where ``better`` is None.
    :return: ``1214 clearly worse``, ``1214 likely worse``, ``1214 maybe better``, or ``no sign of a difference``.
    """
    if luck >= _NO_SIGN:
        return "no sign of a difference"
    way = ("higher" if up else "lower") if better is None else ("better" if better else "worse")
    strength: dict[LuckBand, str] = {"clear": "clearly", "likely": "likely", "chance": "maybe"}
    return f"{arm} {strength[luck_band(luck)]} {way}"
