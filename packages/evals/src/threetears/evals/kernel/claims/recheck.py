"""Re-checking a stored grade's unverifiable claims on the web: a reading of its own, beside the grade, never over it.

A run's web budget leaves claims unchecked (``skipped_cap``), and a check can find nothing either way. Such a claim
reads unverifiable, so a per-unit false rate is a floor set by how far the budget reached. A re-check asks the web
again about those claims, after the run, under a judge and a web budget the caller names, and reads what moved:

- **What is re-checked** (:func:`recheckable`): every world claim that restates nothing and reads ``unverifiable`` in
  the stored grade, whatever its web state, except a claim case evidence both supports and contradicts
  (``evidence_conflict``): the web never overrules case evidence, so the re-check does not either. A restatement
  shares its original's outcome, as in a grade, so only originals are re-checked and counted.
- **The claims are the stored grade's, as listed.** Nothing is extracted or verified again; only the web step runs
  (:meth:`~threetears.evals.kernel.claims.web.WebChecker.check`), so the budget is spread across the cell's units as a
  run's is.
- **What it reads** (:func:`recheck_outcome`): a page stating the claim true moves it to supported (a grade reads that
  ``true_ungrounded``), one stating it false to contradicted; an inconclusive check, a claim the budget or the cap
  left unchecked, and one the step lost before deciding it stay unverifiable, each counted apart.

The stored grade is read only. What a re-check found is its own reading; nothing on the result or the trace moves.

Engine-internal: nothing here is exported.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import Final, Literal

from threetears.evals.kernel.claims.extraction import ExtractedClaim
from threetears.evals.kernel.claims.verification import Nominator
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.kernel.numbers import round_half_even
from threetears.evals.kernel.claims.web import Search, WebCheck, WebChecker
from threetears.evals.kernel.usage_capture import RoleUsageLedger
from threetears.evals.schema.claims import Segment
from threetears.evals.schema.models import ClaimGrade

type RecheckOutcome = Literal["supported", "contradicted", "inconclusive", "skipped", "lost"]

#: What each web outcome a re-check can leave reads as: the page's word, or why the claim stays unverifiable.
_READS: Final[dict[str, RecheckOutcome]] = {
    "true": "supported",
    "false": "contradicted",
    "inconclusive": "inconclusive",
    "skipped_cap": "skipped",
    "skipped_unstored": "skipped",
    "lost": "lost",
}


def recheckable(grade: ClaimGrade) -> list[int]:
    """The positions of the claims a re-check of ``grade`` asks the web about, in claim order: world claims that
    restate nothing, read unverifiable, and carry no conflict of case evidence.

    :param grade: The stored grade.
    :return: The positions.
    """
    return [
        position
        for position, claim in enumerate(grade.claims)
        # prose-canary: allow — `scope` is the closed Literal world/session the extractor checked, not free text
        if claim.scope == "world"
        and claim.restates is None
        and claim.verdict == "unverifiable"
        and not claim.evidence_conflict
    ]


def recheck_ceiling(
    checker: WebChecker, segments: Sequence[Segment], claims: int, *, query_usd: float | None
) -> float | None:
    """The most re-checking ``claims`` claims of a cell whose text is ``segments`` can cost: the web step's worst case
    (:meth:`~threetears.evals.kernel.claims.web.WebChecker.price_ceiling`), its checks no more than the claims there
    are to check.

    :param checker: The re-check's web step.
    :param segments: The cell's segments.
    :param claims: How many of its claims are re-checked.
    :param query_usd: What one search costs, at most; None when it cannot be said.
    :return: The ceiling in dollars (0 for no claim), or None when a search or a call cannot be priced.
    """
    if claims == 0:
        return 0.0
    budget = checker.budget.model_copy(
        update={"max_checked_per_cell": min(checker.budget.max_checked_per_cell, claims)}
    )
    held = WebChecker(checker.client, budget=budget, repairs=checker.repairs, guidance=checker.guidance)
    return held.price_ceiling(segments, query_usd=query_usd)


def refuse_recheck_above_host_cap(max_usd: float, host_cap_usd: float | None) -> None:
    """Refuse a re-check whose own cap is above the host's out-of-run cap.

    :param max_usd: The most the re-check may spend.
    :param host_cap_usd: The host's out-of-run cap; None where it enforces none, and nothing is refused.
    :raises ValidationFailedError: ``max_usd`` is above ``host_cap_usd``.
    """
    if host_cap_usd is not None and max_usd > host_cap_usd:
        raise ValidationFailedError(
            f"max_recheck_cost_usd ${max_usd} is above the host's out-of-run cap ${round_half_even(host_cap_usd, 2)}",
            remedy="name a max_recheck_cost_usd at or below the host's out-of-run cap",
        )


def refuse_recheck_past_max(ceilings: Sequence[float | None], max_usd: float, *, what: str, port: str) -> None:
    """Refuse, before any call or search, a re-check a cell's worst case cannot be priced for, or whose cells' worst
    cases together pass its own cap: unknown is not $0.

    :param ceilings: Each cell's worst case (:func:`recheck_ceiling`); None where it could not be priced.
    :param max_usd: The most the re-check may spend.
    :param what: The re-check, as a refusal names it.
    :param port: The search port's identity.
    :raises ValidationFailedError: An unpriced cell, or ceilings past ``max_usd``.
    """
    if None in ceilings:
        raise ValidationFailedError(
            f"{what} cannot be priced before it is made: the judge's client cannot bound what a call costs, or the "
            f"search port {port!r} what a search does. Nothing was called",
            remedy="give the host's client a rate for the judge's model and the port a price ceiling",
        )
    worst = math.fsum(c for c in ceilings if c is not None)
    if worst > max_usd:
        raise ValidationFailedError(
            f"{what} is priced at up to ${round_half_even(worst, 4)} under the web budget named, above "
            f"max_recheck_cost_usd ${max_usd}. Nothing was called",
            remedy="a smaller web budget, a cheaper judge, fewer runs, or a larger max_recheck_cost_usd",
        )


async def recheck_cell(checker: WebChecker, grade: ClaimGrade, positions: Sequence[int], *, search: Search) -> WebCheck:
    """Ask the web about ``positions`` of ``grade``'s claims, as listed, within the checker's budget.

    :param checker: The re-check's web step: the named judge's client and web budget, the criterion's repair budget
        and guidance.
    :param grade: The stored grade, read only.
    :param positions: The claims to re-check (:func:`recheckable`).
    :param search: The search, billed and bounded by the caller.
    :return: What the web step left: each position's outcome, its records and calls, and its loss if it failed.
    :raises ApparatusError: The rig could not serve a call or a search (a replay's miss).
    :raises CompletionProtocolDefect: A web call's completion breaks the protocol.
    """
    fields = set(ExtractedClaim.model_fields)
    claims = tuple(ExtractedClaim.model_validate(claim.model_dump(include=fields)) for claim in grade.claims)
    # The re-check asks every claim it names alike, as one tier spread across the units: no claim goes first for who
    # nominated it in the grade.
    asked: dict[int, Nominator] = dict.fromkeys(positions, "judge")
    return await checker.check(claims, asked, search=search, ledger=RoleUsageLedger(role="judge"), calls_before=0)


def recheck_outcome(check: WebCheck, position: int) -> RecheckOutcome:
    """What a re-check read of one claim it asked about: ``supported`` or ``contradicted`` where a page decided it,
    else why it stays unverifiable (``inconclusive``, ``skipped`` by the budget or the cap, ``lost``).

    :param check: The re-check's web step for the cell.
    :param position: One of the positions it was asked about.
    :return: The outcome.
    :raises KeyError: The step was not asked about ``position``.
    """
    return _READS[check.outcomes[position].outcome]


__all__: list[str] = []
