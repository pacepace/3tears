"""The fixed forms: a figure as decided (:class:`Printed`), the ledger's entry, and the forms of the figures that are
no measurement (:class:`FixedForms`), which need no page and no input.

:class:`~threetears.evals.analysis.report.forms.PageForms` is one, so a page asks its own forms for these too and its
ledger holds them. What a page's forms are built from (the charts, the figure keys) cannot load it, and says a luck
figure or a text's length by these: this module reads only the number policy.
"""

from __future__ import annotations

import math
from collections.abc import Collection
from dataclasses import dataclass

from threetears.evals.analysis.quantities import PERCENT
from threetears.evals.analysis.report.number_forms.kinds import Role, _MeasureKind
from threetears.evals.analysis.report.number_forms.policy import _ABSENT_TEXT, policy_effect, policy_level, policy_p
from threetears.evals.kernel.numbers import spell_at, spell_count, spell_multiple, spell_share

__all__ = ["FixedForms", "Printed"]


@dataclass(frozen=True)
class Printed:
    """One figure as decided: its value and its text, with the parts a renderer may lay out apart.

    :ivar value: The figure as given (as stored, before any scale); None for an absent one.
    :ivar text: The whole text, as every surface prints it.
    :ivar digits: The number with its sign, never its unit: money's without its ``$`` (``-0.30`` of ``-$0.30``), so a
        cell under a head that names the unit prints it alone.
    :ivar unit: The unit written beside it (``usd`` for money); empty for none.
    :ivar held: On a code page, the number a table's cell holds for the figure beside its text, which a program sorts
        by: scaled into the unit it is printed in and rounded to the precision it reads at; None for an absent figure,
        and on a written page.
    """

    value: float | None
    text: str
    digits: str
    unit: str
    held: float | None = None


@dataclass(frozen=True)
class _Issued:
    """One text a page's forms handed out: what the ledger holds.

    :ivar measure: The measure's key; empty for a figure that is no measurement.
    :ivar kind: The measure's kind; empty for a figure that is no measurement.
    :ivar role: What the figure is to its measure, or its fixed form.
    :ivar value: The figure, or an interval's two ends, as given.
    :ivar text: Its text.
    """

    measure: str
    kind: _MeasureKind
    role: Role
    value: float | tuple[float, float] | None
    text: str


class FixedForms:
    """The forms that belong to no measure, each the same on every page and off one, and the ledger of every text handed
    out."""

    def __init__(self) -> None:
        self._issued: list[_Issued] = []

    def told_apart(self, level: float) -> float:
        """An interval's level, held as a share, to the precision :meth:`confidence_share` prints it at, for a decision
        that compares levels (whether two read alike, or one reads as the nominal level) and prints nothing, so nothing
        is issued. It belongs to no measure, as :meth:`confidence_share`'s level does not.

        :param level: The level, as a share.
        :return: The level as its text states it (:func:`policy_level`), as a share.
        """
        return float(policy_level(100 * level).removesuffix(PERCENT)) / 100

    def count(self, count: int) -> Printed:
        """A count: whole, its thousands grouped (``2,969``).

        :param count: The count.
        :return: The count.
        """
        text = spell_count(count)
        return self._issue("", "", "count", float(count), text, text, "")

    def p(self, value: float | None) -> Printed:
        """A p-value as APA writes it (:func:`policy_p`): ``< 0.001`` under a thousandth, three decimals below 0.1, two
        from it up (``0.50``, ``1.00``). It is no measurement, so no measure's decimals reach it.

        :param value: The p-value; None for none.
        :return: The p-value.
        """
        text = policy_p(value)
        return self._issue("", "", "p", value, text, text, "")

    def effect(self, value: float | None) -> Printed:
        """An effect size or a correlation at two decimals, its sign kept (:func:`policy_effect`): ``0.08``, ``0.12``.

        :param value: The effect; None for none.
        :return: The effect.
        """
        text = policy_effect(value)
        return self._issue("", "", "effect", value, text, text, "")

    def drawn_confidence(self, level: float) -> Printed:
        """An interval's level as a written page's chart states it in its head (``95%``, ``99.7% computed``): a share
        (``0.95``) or a percent (``95``) alike, in percent by the lone figure rule. It belongs to no measure, as
        :meth:`confidence`'s does not.

        :param level: The level, as a share (at most 1) or in percent.
        :return: The level.
        """
        text = policy_level(level * 100 if level <= 1 else level)
        return self._issue("", "", "confidence", level, text, text.removesuffix(PERCENT), PERCENT)

    def confidence_share(self, level: float) -> Printed:
        """An interval's level held as a share (``0.95``, ``0.99688``), as a code page states it: in percent, its distance
        from 100% to two significant figures (:func:`policy_level`: ``99.69%``). Its ``held`` is the level to that
        precision, as a share,
        which is how the page tells whether two levels read alike or one is the nominal level. It belongs to no
        measure: a level is how a family's intervals were read, the same for every measure the family holds, as
        :meth:`confidence`'s is.

        :param level: The level, as a share.
        :return: The level.
        """
        text = policy_level(100 * level)
        return self._issue(
            "", "", "confidence", level, text, text.removesuffix(PERCENT), PERCENT, held=self.told_apart(level)
        )

    def share(self, value: float | None) -> Printed:
        """A share of a whole (0 to 1) in whole percent (``37%``): a different sentence from a measured rate, "37% of
        it", at its own fixed precision.

        :param value: The share; None for none.
        :return: The share.
        """
        if value is None or not math.isfinite(value):
            return self._issue("", "", "share", value, _ABSENT_TEXT, _ABSENT_TEXT, "")
        text = spell_share(value)
        return self._issue("", "", "share", value, text, text.removesuffix(PERCENT), PERCENT, held=round(100 * value))

    def banded_share(self, share: float, *, under: Collection[float], over: Collection[float]) -> Printed:
        """A share in whole percent, in tenths below 1% (``0.4%``) and ``under 0.1%`` below those, held on its own side
        of each edge a band beside it turns on: ``0.996%`` is ``0.9%`` where the band is "under 1%", since a reader sees
        the rounded figure beside the word the unrounded one chose.

        :param share: The share, 0 to 1.
        :param under: The edges a share below prints below, as shares.
        :param over: The edges a share above prints above.
        :return: The share.
        """
        if share < 0.001:
            return self._issue("", "", "share", share, "under 0.1%", "under 0.1", PERCENT)
        places = 1 if share < 0.01 else 0
        steps = 100 * 10**places
        size = math.floor(share * steps + 0.5)
        size = max([size, *(round(edge * steps) + 1 for edge in over if share > edge)])
        size = min([size, *(round(edge * steps) - 1 for edge in under if share < edge)])
        digits = spell_at(size / 10**places, places)
        return self._issue("", "", "share", share, digits + PERCENT, digits, PERCENT)

    def bound_share(self, share: float) -> Printed:
        """The most a share could be, in the form :meth:`banded_share` prints and rounded up, so no printed bound is under
        the one computed: ``1.2%`` is ``2%``, and ``0.75%`` is ``0.8%``.

        :param share: The bound, 0 to 1.
        :return: The bound.
        """
        steps = 1000 if share <= 0.009 else 100
        # What the scaling adds in floating point is no part of the bound, and would round a whole percent up.
        return self.banded_share(math.ceil(round(share * steps, 9)) / steps, under=(), over=())

    def one_in(self, share: float) -> Printed:
        """How many there are to each one a small share counts, whole: the ``20`` of "1 campaign in 20" for a share of
        0.05. The words around it are the caller's.

        :param share: The share, over 0 and at most 1.
        :return: The count.
        """
        text = spell_count(round(1 / share))
        return self._issue("", "", "count", 1 / share, text, text, "")

    def multiple(self, ratio: float) -> Printed:
        """A ratio read as a multiple (:func:`~threetears.evals.kernel.numbers.spell_multiple`); the unit word is the
        caller's.

        :param ratio: The multiple.
        :return: The multiple.
        """
        text = spell_multiple(ratio)
        return self._issue("", "", "multiple", ratio, text, text, "")

    def _issue(
        self,
        key: str,
        kind: _MeasureKind,
        role: Role,
        value: float | None,
        text: str,
        digits: str,
        unit: str,
        *,
        held: float | None = None,
    ) -> Printed:
        self._issued.append(_Issued(key, kind, role, value, text))
        return Printed(value=value, text=text, digits=digits, unit=unit, held=held)
