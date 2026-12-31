"""What a cost is per: the count a report input's money is stated against, read from what the input states.

A cost is money per something: per reply, per 1,000 conversations, per 1,000,000 turns. A page that prints one
cost "per 1,000 replies" when the campaign measured it per 1,000 conversations states a different figure, and the
digit rule then refuses the prose that would put it right. So every phrase a page prints a cost's count with
(``per 1,000 conversations``) is written here, from the input, and never assumed.

**What the input states.** A money measure declares its unit (``usd``, ``usd_per_1k``, ``usd_per_1m``) and a label:

- money per one thing, a ``usd`` measure, and the scoreboard's ``reply_cost_usd``, is per reply: the input contract
  states ``usd`` as dollars per reply, and the package counts one trial as one reply
  (:data:`~threetears.evals.analysis.report.figures.PER_THOUSAND_REPLIES`);
- money per 1,000 or per 1,000,000 of something, a ``usd_per_1k`` or ``usd_per_1m`` measure, is per what its label
  says it counts: the words after the count in the label (``Cost per 1k conversations``: ``conversations``; the
  count written ``1k``, ``1,000``, ``1000`` or ``thousand``, ``1m``, ``1,000,000`` or ``million``, the count its unit
  states). A label that names no count, or a count other than its unit's, states nothing, and the count stays
  unstated.

*(inferred: the label is the only place a reference input states the count today; reading it is reading the input,
and a label in another language that writes the count as digits reads the same.)*

**Unstated is said, not filled in.** Where the input does not state what a cost is per, the phrase is neutral
(``per 1,000 (unit not stated)``) and :func:`per_noun` returns empty, so a caller that raises
caveats sees that the cost's count is unstated (``CostBasis.stated`` in
:func:`~threetears.evals.analysis.report.figure_keys.cost_basis`).

Nothing here refuses: a label that does not read is a count unstated.
"""

from __future__ import annotations

import math
import re
from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import NamedTuple

from threetears.evals.kernel.numbers import CENT, TEN_CENTS, format_number, group_thousands, spell_dollars
from threetears.evals.analysis.costs import COUNT_SPELLINGS, REPLIES, per_noun
from threetears.evals.analysis.report_input import ReportInput, ScoreboardRow
from threetears.evals.analysis.report_margins import aspect_board

__all__ = [
    "PRICED_SHARE_TEMPLATE",
    "PRICED_TRIALS_TEMPLATE",
    "MoneyRuler",
    "MoneySet",
    "money_ruler",
    "REPLIES",
    "CostBasis",
    "per_count",
    "per_noun",
    "per_one",
    "priced_in_part",
    "priced_words",
    "typed_after",
    "typed_counts",
]

#: What a count reads where the input does not say what a cost counts.
_UNSTATED = "(unit not stated)"

#: How a count of what a cost is per reads: ``per 1,000 conversations``.
_PER_TEMPLATE = "per {count} {noun}"


@dataclass(frozen=True)
class CostBasis:
    """What a page's cost (``cost_per_1k.<arm>``) is per, and where it is read from.

    :ivar noun: What one of the count is, as a plural noun (``conversations``); empty where the input does not say.
    :ivar source: The measure the cost is read from, or ``scoreboard``; empty where the input states no cost.
    """

    noun: str
    source: str

    @property
    def stated(self) -> bool:
        """Whether the input says what its cost is per."""
        return bool(self.noun)


#: How many of the calls an arm's cost counts were priced, said beside an amount priced over only part of them: a
#: smaller total, which no page states bare.
PRICED_SHARE_TEMPLATE = "{priced} of {calls} calls priced"

#: The words beside a run's total where only part of its trials' spend was priced, which counts trials, not calls.
PRICED_TRIALS_TEMPLATE = "{priced} of {trials} trials priced"


def priced_in_part(report_input: ReportInput, arm: str, aspect: str | None = None) -> str | None:
    """Whether an arm's cost counts only part of its calls, as its pricing says (``ScoreboardRow.pricing``): the words
    every surface states beside such an amount (``850 of 897 calls priced``); None where all were priced, or the input
    does not say.

    :param report_input: The report input.
    :param arm: The arm, by id.
    :param aspect: The aspect whose scoreboard says (:func:`~threetears.evals.analysis.report_margins.aspect_board`);
        None for the lead aspect's, the input's own.
    :return: The words, or None.
    """
    return priced_words(aspect_board(report_input, aspect).get(arm))


def priced_words(row: ScoreboardRow | None) -> str | None:
    """What a scoreboard row says of a cost that counts only part of its arm's calls (:func:`priced_in_part`), for a
    surface that holds the row the cost is read off.

    :param row: The row; None for an arm with none.
    :return: The words, or None.
    """
    pricing = row.pricing if row is not None else None
    if (
        pricing is None
        or pricing.calls is None
        or pricing.priced_calls is None
        or pricing.priced_calls >= pricing.calls
    ):
        return None
    return PRICED_SHARE_TEMPLATE.format(priced=pricing.priced_calls, calls=pricing.calls)


#: The most of what money counts a ruler states it per: a set cents say too little of even per 1,000,000 reads there.
_MOST_COUNTED = 1_000_000

#: The least change or range end that prints as an amount: half a cent, which rounds to one. Under it a change reads
#: ``under $0.01``.
_LEAST_PRINTED = CENT / 2

#: The costs a small change is told apart beside: only where every one is under a dollar does a change move the ruler,
#: so a change that is negligible beside dollars stays ``under $0.01`` and never turns $4.82 into $4,820.
_ONE_DOLLAR = 1.0

#: How far under a line an amount must be to count as under it, as a part of the line: two surfaces that work one
#: amount out in two orders differ in its last bits, and must not take two rulers.
_UNDER = 1 - 1e-9


class MoneySet(NamedTuple):
    """The money a page prints of one measure, from which :func:`money_ruler` picks its one scale.

    :ivar amounts: The costs, as stored.
    :ivar beside: The changes between them and the ends of their ranges, as stored.
    """

    amounts: tuple[float, ...]
    beside: tuple[float, ...] = ()

    def times(self, factor: float) -> MoneySet:
        """The set in another unit of its money."""
        return MoneySet(tuple(one * factor for one in self.amounts), tuple(one * factor for one in self.beside))


@dataclass(frozen=True)
class MoneyRuler:
    """How a set of money amounts is stated (#993), from :func:`money_ruler`, the one owner of money's scale: what an
    amount is multiplied by to be drawn, and how many of what it counts each drawn amount is per. How an amount is then
    written is one rule for all money (:func:`~threetears.evals.kernel.numbers.spell_dollars`).

    :ivar scale: What an amount as stored is multiplied by to be drawn (1000 for money per reply drawn per 1,000
        replies; 1 for a total, which is never scaled).
    :ivar counted: How many of what the money counts each drawn amount is per; 0 for a total (a run's cost, a month's),
        which counts nothing.
    """

    scale: float
    counted: int

    def drawn(self, value: float) -> float:
        """An amount as stored, as drawn."""
        return value * self.scale

    def spell(self, value: float, *, signed: bool = False) -> str:
        """An amount as stored, spelled as drawn."""
        return spell_dollars(value * self.scale, signed=signed)

    def words(self, noun: str) -> str:
        """The words a drawn amount is per (``per 1,000,000 calls``); empty for a total."""
        return per_count(noun, self.counted) if self.counted else ""

    def label(self, label: str, noun: str, own: int) -> str:
        """A label naming the money (a measure's name, a column's head) with the drawn count in it: the count the
        label states for its own unit (``own``: 1,000 in ``Cost per 1k calls``) replaced by the drawn one (``Cost per
        1,000,000 calls``), or, where the label states none (money per reply, whose label names no count), the drawn
        count's words after it (``Cost per reply, per 1,000 replies``). Never two counts, and one spelling of a count
        on every page: where the drawn count is the label's own it is written as a page writes it (``Cost per 1,000
        calls``, never ``1k``); a label that states no count reads as it is there, as does a total.

        :param label: The label as the input or the page writes it.
        :param noun: What the money counts, as a plural noun.
        :param own: The count the money's own unit is per (1 for money per reply, 1,000 for a price per 1,000).
        :return: The label with the drawn count.
        """
        if not self.counted:
            return label
        if own == 1 and noun and self.counted != own:
            # Money per one of what it counts states its count as ``per reply``: the drawn count replaces it.
            single = re.search(rf"(?<!\w){re.escape(per_one(noun))}(?!\w)", label, re.I)
            if single is not None:
                return label[: single.start()] + self.words(noun) + label[single.end() :]
        spellings = COUNT_SPELLINGS.get(own)
        if spellings is not None:
            found = (
                re.search(rf"(?<!\w)(?:per\s+)?(?:{spellings})\s+{re.escape(noun)}(?!\w)", label, re.I)
                if noun
                else None
            )
            if found is not None:
                return label[: found.start()] + self.words(noun) + label[found.end() :]
        if self.counted == own:
            return label
        return f"{label}, {self.words(noun)}"


def money_ruler(
    amounts: Iterable[float | None], *, per: int, start: int = 0, beside: Iterable[float | None] = ()
) -> MoneyRuler:
    """The one owner of how a set of money amounts is scaled (:class:`MoneyRuler`): every chart, table and figure key
    reads its scale and its count from here, so no surface chooses its own.

    An amount that counts something (money per reply, per 1,000 or per 1,000,000 of what it counts) is drawn per
    ``start`` of it, and the whole set per a thousand times more, up to 1,000,000, where cents would say too little:

    - where any of its amounts is under a cent, which cents cannot print; or
    - where all of them are under ten cents, so that a cent is more than a tenth of each ($0.045 and $0.044 per 1,000
      read ``$45.00`` and ``$44.00`` per 1,000,000, never ``$0.05`` and ``$0.04``). One of $0.03 beside one of $3.48
      stays: a cent tells those apart; or
    - where every amount is under a dollar and a change or a range's end printed beside them (``beside``) would read
      ``under $0.01``. Beside costs of dollars such a change is negligible, and reads so.

    The ruler moves, never the amount alone, and the count is said in the header or the axis that carries it ("Cost per
    1,000 replies"), never as a mark on the amount. An amount too small for cents even per 1,000,000 reads ``under
    $0.01``. A total (``per`` 0: a run's cost, a month's) counts nothing and is never scaled.

    :param amounts: Every amount the set holds, as stored.
    :param per: How many of what it counts one stored amount is per: 1 for money per reply, 1,000 or 1,000,000 for a
        price per that many; 0 for a total.
    :param start: The least count to state it per (a chart states money per reply per 1,000 replies); ``per`` where
        unset.
    :param beside: The changes and range ends printed on the set's ruler, as stored; none for a surface that prints its
        amounts alone.
    :return: The ruler.
    """
    if per == 0:
        return MoneyRuler(scale=1.0, counted=0)
    costs, near = _sizes(amounts), _sizes(beside)
    count = max(start, per)
    while count < _MOST_COUNTED and _too_small(costs, near, count / per, _MOST_COUNTED / per):
        count *= 1000
    return MoneyRuler(scale=count / per, counted=count)


def _sizes(amounts: Iterable[float | None]) -> list[float]:
    """The size of each amount stated and not zero."""
    return [abs(amount) for amount in amounts if amount is not None and math.isfinite(amount) and amount != 0]


def _too_small(costs: Sequence[float], near: Sequence[float], scale: float, most: float) -> bool:
    """Whether cents say too little of a set drawn at ``scale`` (:func:`money_ruler`'s three cases). A change too small to
    print at any scale (``most``) moves nothing: it would read the same there."""
    if not costs:
        return False
    if min(costs) * scale < CENT * _UNDER or max(costs) * scale < TEN_CENTS * _UNDER:
        return True
    if max(costs) * scale >= _ONE_DOLLAR * _UNDER:
        return False
    return any(one * scale < _LEAST_PRINTED * _UNDER and one * most >= _LEAST_PRINTED for one in near)


def per_one(noun: str) -> str:
    """The words a cost per one of ``noun`` is printed with: ``per reply``, ``per conversation``.

    :param noun: What the cost counts, as a plural noun (:func:`per_noun`); empty where the input does not say.
    :return: ``per`` and the noun made singular (``replies`` to ``reply``, ``calls`` to ``call``); ``per`` and
        ``(unit not stated)`` where the noun is empty.
    """
    if not noun:
        return f"per {_UNSTATED}"
    *rest, last = noun.split(" ")
    if last.endswith("ies"):
        last = last[:-3] + "y"
    elif last.endswith("s") and not last.endswith("ss"):
        last = last[:-1]
    return "per " + " ".join([*rest, last])


def per_count(noun: str, count: int = 1_000) -> str:
    """The words a cost per ``count`` of ``noun`` is printed with: ``per 1,000 conversations``.

    :param noun: What one of the count is, as :func:`per_noun` reads it; empty where the input does not say.
    :param count: How many of it the cost is per.
    :return: The phrase; the count with ``(unit not stated)`` where the noun is empty.
    """
    return _PER_TEMPLATE.format(count=group_thousands(format_number(float(count))), noun=noun or _UNSTATED)


#: One part of a quantity as prose types it: digits with any separators, or a number's word. An alternative that ends in
#: ``?`` comes last in these two patterns: ``?|`` is Postgres's any-key operator to the gate that reads SQL literals.
_QUANTITY_PART = (
    r"(?:(?:one|two|three|four|five|six|seven|eight|nine|ten|twenty|thirty|forty|fifty|sixty|seventy|eighty|ninety|half|"
    r"dozen|hundred|thousand|million|billion|an?)(?!\w)|\d(?:[,.'’\s]?\d)*(?:\s?[km](?!\w))?)"
)
#: A whole quantity a cost may be per, behind what opens it (``per 1k``, ``a thousand``, ``/1k``, ``per ten thousand``).
#: It is read whole or not at all (the group is atomic), so no part of a longer number passes for the number.
_TYPED = (
    rf"(?:(?:per|every|each|for\s+every|an?)\s+|/\s?)(?P<quantity>(?>{_QUANTITY_PART}(?:[\s-]+{_QUANTITY_PART})*"
    r"(?:\s+and\s+a\s+half)?))(?!\w|[^\w\s]\d)"
)
#: What prose may write between an amount and its count: ``more per thousand``, ``a point per 1,000``.
_BETWEEN = r"\s*(?:(?:more|less|a\s+point|per\s+point)\s+)*"


def typed_after(text: str, noun: str) -> int | None:
    """The count prose states right after an amount, in its own words: ``per 1k calls``, ``a thousand replies``, ``more
    per 1,000``, ``a reply``.

    :param text: The prose after the amount.
    :param noun: What the cost counts, as a plural noun (:func:`per_noun`).
    :return: The count; None where the prose states none there, or one that is no count a cost is written on.
    """
    if (found := re.match(_BETWEEN + _TYPED, text, re.IGNORECASE)) is not None:
        return _count_typed(found.group("quantity"))
    one = re.escape(per_one(noun).removeprefix("per "))
    return 1 if re.match(rf"{_BETWEEN}(?:per|an?|each|every)\s+{one}(?!\w)", text, re.IGNORECASE) else None


def typed_counts(sentence: str, noun: str) -> frozenset[int | None]:
    """Every count a sentence states of what a cost counts, wherever each stands (``Per thousand calls they cost``).

    :param sentence: The sentence, a mark standing for each figure key.
    :param noun: What the cost counts, as a plural noun.
    :return: The counts, None among them for one that is no count a cost is written on (``per ten thousand calls``).
    """
    stated = re.finditer(rf"(?<!\w){_TYPED}\s+{re.escape(noun)}(?!\w)", sentence, re.IGNORECASE)
    return frozenset(_count_typed(found.group("quantity")) for found in stated)


def _count_typed(quantity: str) -> int | None:
    """The count a whole typed quantity is, of those a cost is written on; None for any other."""
    for count, spelled in COUNT_SPELLINGS.items():
        if re.fullmatch(rf"(?:(?:one|an?)\s+)?(?:{spelled})", quantity, re.IGNORECASE):
            return count
    return None
