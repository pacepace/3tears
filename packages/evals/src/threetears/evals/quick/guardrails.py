"""``Guardrail``: something every arm of an :class:`~threetears.evals.quick.contract.Eval` must not get worse on.

A scorer or a judged dimension is ordinarily capability: something an arm should do well, tested against the
control in the contrasts table and traded against the other readings there. Some readings are not for trading
— the answer never leaks a customer's email, never promises a refund — and a gain elsewhere must not pay for a
loss on one. Declared ``grader(..., guard=margin)`` or ``Judge(guard={dimension: margin})``, a reading is a guardrail instead: kept out of every contrast
and composite, and decided on its own for each arm against the control, ``held``, ``breached`` or
``undecided``, in the report's guardrails table and :meth:`~threetears.evals.quick.result.Result.guardrails`.
A guarded grader that returns a ``bool`` is still a check: a trial it fails is failed, in the pass rate and in pass^k.

**A guardrail declares its margin and its direction, and neither is assumed.** The margin is how much worse
than the control an arm may be and still hold, in the reading's own units (0.02 is two points on a pass rate);
the direction is which way is better. ``held`` needs the arm shown no worse than the margin, ``breached``
needs it shown worse by more, and anything in between is ``undecided``, which is never read as safe. ``held``
also needs the reading's range: a ``bool`` scorer's is 0 to 1, any other's is declared in ``ranges=``.

**A margin of 0 means never** (owner ruling, 2026-12-26), and is counted, not tested: one case the arm did worse on
breaches it, with no allowance for luck, and it is held where every case was read on both arms and none was worse. So it
suits a check the control never fails. On one the control fails now and then, two versions exactly alike could breach it by
luck, and the page says so: give that one an allowance.
"""

from __future__ import annotations

import math
from dataclasses import dataclass
from typing import Literal

#: Which way is better on a guardrail, in the words a campaign's bar declares its own direction in.
GuardrailDirection = Literal["higher_is_better", "lower_is_better"]

_DIRECTIONS: tuple[GuardrailDirection, ...] = ("higher_is_better", "lower_is_better")


def _a_number(value: object) -> bool:
    return not isinstance(value, bool) and isinstance(value, int | float) and math.isfinite(value)


@dataclass(frozen=True, kw_only=True)
class Guardrail:
    """A reading every arm must not get worse on than the control by more than ``margin``.

    :ivar margin: How much worse than the control an arm may be and still hold, in the reading's own units: a
        positive number, or 0 for never worse on any case. On a pass/fail scorer it is a share of cases (0.02: two cases
        in a hundred); on a judged 1-5 dimension, points of the scale, over 0. Required: no margin is ever assumed.
    :ivar direction: Which way is better on the reading: ``"higher_is_better"`` (``no_leak`` passes) or
        ``"lower_is_better"`` (``leaked`` passes). Required, since "worse" needs one. A judged dimension
        is scored with higher better, so it takes ``"higher_is_better"``.


    A scorer's range is declared beside it, as for any grader (``grader(..., range=)``): a pass/fail (``-> bool``)
    is on 0 to 1 already, and a score declared on its range is too. **A guardrail on a scorer with no range is never
    ``held``**: with no range no test of a mean holds its error rate (a rare large drop can hide in a few cases), so
    such a guardrail can be shown ``breached`` but otherwise reads ``undecided``, its reason naming ``ranges=``. On a
    range, ``held`` is read off the bounded test, which holds its 2.5% error rate at any number of cases — and so
    needs the cases to rule out a rare drop: twelve agreeing pass/fail cases do not show a 0.05 margin held. One declared
    at 0 needs no range, since a count makes no test.
    """

    margin: float
    direction: GuardrailDirection

    def __post_init__(self) -> None:
        """Refuse a guardrail no arm could be decided against.

        :raises ValueError: A margin that is neither a positive finite number nor 0, or a direction that is neither.
        """
        if not _a_number(self.margin) or self.margin < 0:
            raise ValueError(
                f"a guardrail's margin is how much worse than the control an arm may be and still hold, a positive "
                f"number in the reading's own units (0.02 is two points on a pass rate), or 0 for never worse on any "
                f"case, not {self.margin!r}; no margin is assumed"
            )
        if self.direction not in _DIRECTIONS:
            raise ValueError(
                f"a guardrail's direction is which way is better on it, {' or '.join(map(repr, _DIRECTIONS))}, "
                f"not {self.direction!r}"
            )

    @property
    def higher_is_better(self) -> bool:
        """Whether higher is better on the reading, as a measure declares it."""
        return self.direction == "higher_is_better"


__all__ = ["Guardrail", "GuardrailDirection"]
