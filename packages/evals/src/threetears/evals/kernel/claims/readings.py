"""A claim criterion's readings, computed on read from its stored tally, and the tally, derived from its grade.

A cell's grade (:class:`~threetears.evals.schema.ClaimGrade`) lists every claim a criterion's judge found and how each
was graded; its tally (:class:`~threetears.evals.schema.ClaimTally`) keeps the counts; every reading is a pure function
of the tally, so none is stored and a diagnostic costs nothing. Four readings rank, each on its own and never in a
composite:

- **R1** ``<c>_false_per_unit``: asserted world claims contradicted by evidence, per unit. Lower is better.
- **R1b** ``<c>_false_unit_share``: the share of units holding at least one. Lower is better.
- **R2** ``<c>_grounded_share``: of asserted specific world claims, the share the grader judges a document the
  candidate itself was given to support, for a criterion declaring ``grounded_in``. Code checks a citation's provenance,
  never its support, so the share reads the grader's judgement, which a claim read checks against people. A claim the
  ground step left unresolved, and an asserted specific world item the extraction dropped, are in its denominator and
  never its numerator, so it is a lower bound; ``<c>_grounded_share_resolved``, a diagnostic beside it, leaves both
  out, the upper bound. Higher is better.
- **R2b** ``<c>_unresolved_share``: of the same claims, the dropped items among them, the share the ground step left
  unresolved or the extraction dropped: the claims the grader's reply could not place (a reply still malformed after
  its repairs) and the items the extractor's could not, so the graders' noise is read apart from grounding. Lower is
  better.

The items an extraction dropped (:attr:`~threetears.evals.schema.ClaimTally.dropped`) are counted by a diagnostic of
their own, ``<c>_dropped``, wherever the tally is read, so arms are compared on what the extractor could not place.
Every truth reading is read over the claims kept: a dropped item has no verdict.

Every other reading is a diagnostic: it explains a movement and has no better end. A host may add readings of its own,
computed from each cell's grade and claim evidence by its claim reader and stored on the tally
(:mod:`~threetears.evals.kernel.claims.derived`): each is described by the host's descriptor, ranks where that declares
a better end, and is lost, pending and withheld as the criterion's own are. What a claim's tags mean for each
count (a session claim counts in none of the world readings; a hedged or attributed claim is graded for truth and kept
out of the asserted counts; a statement the text backs with a source is asserted) is settled once, in
:func:`claim_tally`.

The judge phase tallies and the ranking path reads. One name is a host's: :func:`claim_readings`, exported from
:mod:`threetears.evals.kernel` (provisional), so a host reads a cell's readings off its stored tally exactly as the
ranking path does and never restates a formula. Nothing else here is a host's to import.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping
from dataclasses import dataclass, fields
from types import MappingProxyType
from typing import Final

from threetears.evals.kernel.claims.derived import derived_descriptors
from threetears.evals.kernel.claims.extraction import asserted, asserted_specific_world
from threetears.evals.kernel.metrics import CLAIMS_FAMILY, MetricDescriptor, describe_rubric_dim, list_metrics
from threetears.evals.kernel.host.measures import MeasureRegistry
from threetears.evals.kernel.numbers import spell_share
from threetears.evals.kernel.unit_rubric import describe_unit_dim_reading
from threetears.evals.schema import (
    ClaimEvidence,
    ClaimGrade,
    ClaimJudgeCounts,
    ClaimLoss,
    ClaimTally,
    ClaimUnitWeb,
    EvidenceProvenance,
    EvalTemplate,
    UndeterminedCauses,
)
from threetears.evals.schema.models import (
    CLAIM_DROPPED_FLOOR,
    CLAIM_DROPPED_SHARE,
    CLAIM_PENDING,
    CLAIM_UNRESOLVED_FLOOR,
    CLAIM_UNRESOLVED_SHARE,
    ClaimCall,
    ClaimCriterion,
    GradedClaim,
    RubricScale,
    request_settings_order,
    unit_dim_reading_names,
    rubric_dim_scale,
)


@dataclass(frozen=True)
class _ClaimReadingSpec:
    """One reading a criterion's tally gives, as its descriptor and its reader state it.

    :ivar words: What a reader calls it, before the criterion it reads (``False claims per {unit}``; ``{units}`` and
        ``{Units}`` its plural).
    :ivar lower_is_better: ``True`` or ``False`` for a ranked reading; ``None`` for a diagnostic.
    :ivar share: Whether it is a share on 0 to 1, rather than a count or an unbounded rate.
    :ivar formula: How it is computed from the tally.
    :ivar population: Which cells carry it.
    :ivar evidence: What decided the claims it counts.
    """

    words: str
    lower_is_better: bool | None
    share: bool
    formula: str
    population: str
    evidence: str


#: Which claims the web check is spent on, under either nomination rule (``WebBudget.nominate``).
_NOMINATED = (
    "no case evidence covers and that was nominated for the web check (by the judge's doubt or, where the criterion's "
    "web budget nominates uncited claims, by the criterion)"
)

_TRUTH = (
    "a claim is false when the case's own evidence (its key facts and case documents, the same for every arm) "
    f"contradicts it, or, for a claim {_NOMINATED}, when a quote from a web page does; "
    "the candidate's own documents never decide truth; an item the extraction dropped has no verdict, so with drops "
    "the reading is over the claims kept (the dropped reading counts them); a cell with no key fact, case document or "
    "web search to check its claims carries no such reading, never 0"
)
_TALLIED = "every cell the criterion graded, not lost"
_WITH_UNITS = "cells with at least one unit, not lost; a claim in a segment outside every unit counts in no unit"
_WITH_ASSERTED = "cells with at least one asserted world claim, not lost"
_COUNTED_TRUE = f"{_TALLIED}, whose tally counts the true claims (a tally stored before it did carries neither count)"
_SPLIT = (
    f"{_TALLIED}, whose tally splits its undetermined claims by cause (a tally stored before the split carries none of "
    "the five)"
)
#: How the undetermined claims are split: each by its own stored verdict and web state, under the first cause that
#: holds, so the five add up to the undetermined count.
_CAUSE = (
    "an undetermined claim is an asserted world claim that reads unverifiable, and it counts under the first of five "
    "causes that holds for it (case evidence in conflict, checked on the web and unsettled, nominated and not checked, "
    "left by a failed web step, never sent to the web), so the five add up to the undetermined claims; a restatement "
    "counts under its original's web state, which it carries"
)
_ASSERTED = (
    "an asserted claim is a world claim the text neither hedges nor attributes to another party (a statement it backs "
    "with a source is asserted); a restatement counts as heard, with its original's verdict"
)
_GROUNDED_CELLS = (
    "cells with at least one asserted specific world claim whose documents were declared, not lost, and whose ground "
    "step was not lost"
)
#: A cell whose ground step asked the grader nothing, and whose extraction dropped no specific item, has no grader
#: noise to read: an arm given no documents must not rank best on a share of claims no grader was asked about.
_ASKED_CELLS = (
    "cells with at least one asserted specific world claim or item dropped, whose documents were declared, not lost, "
    "whose ground step was not lost and either asked the grader about at least one passage of a document the "
    "candidate was given or follows an extraction that dropped an asserted specific world item; a cell that dropped "
    "none and was given no such document, or whose tally was stored before the tally recorded that its step asked, "
    "carries none, so an arm given no documents never reads 0 here"
)
_GROUNDED_BY = (
    "a claim is grounded when the grader judges that sentences it cites, of a document the candidate itself was given "
    "and of a provenance the criterion's grounded_in names, support it; code checks that the cited ids were shown and "
    "of that provenance, never that they support the claim, which is the grader's judgement and a claim read's to "
    "check; case evidence counts only where grounded_in names case, and a claim only the web or case evidence the "
    "candidate was not given confirms is ungrounded"
)
_UNRESOLVED = (
    "a claim is unresolved when the grader's reply could not place it: its ground answer was still malformed after "
    "its repairs (an id unknown or not shown for it, the claim missing or doubled), or the cell's repair budget left "
    f"it un-asked; it is not grounded. A cell with more unresolved claims than the larger of "
    f"{spell_share(float(CLAIM_UNRESOLVED_SHARE))} of its asserted specific claims or {CLAIM_UNRESOLVED_FLOOR} loses its "
    "ground step (unresolved_over_ceiling), and reads none of these"
)
_DROPPED = (
    "an item the extraction listed is dropped when its excerpt or its restates quote still failed its checks after "
    "its repairs, or the repair budget left it un-asked, or the claim it restated was dropped; it is graded by no "
    "step. A cell with more dropped items than the larger of "
    f"{spell_share(float(CLAIM_DROPPED_SHARE))} of the items listed or {CLAIM_DROPPED_FLOOR} loses the criterion "
    "(repair_budget_spent)"
)
_DROPPED_SPECIFIC = (
    "an asserted specific world item the extraction dropped (by the extractor's own tags) is in the denominator and "
    f"never the numerator; {_DROPPED}"
)
_SPECIFIC = f"A specific claim states a name, number, date or rule a source could settle; {_ASSERTED}"

#: Every reading, by the suffix its name takes after the criterion's (``<criterion>_<suffix>``), ranked first.
_READINGS: Final[Mapping[str, _ClaimReadingSpec]] = MappingProxyType(
    {
        "false_per_unit": _ClaimReadingSpec(
            "False claims per {unit}",
            lower_is_better=True,
            share=False,
            formula="asserted world claims contradicted / units",
            population=_WITH_UNITS,
            evidence=f"{_TRUTH}; {_ASSERTED}. Unbounded and often zero, so it declares no range and is compared on "
            "the t-path over per-case means",
        ),
        "false_unit_share": _ClaimReadingSpec(
            "Share of {units} with a false claim",
            lower_is_better=True,
            share=True,
            formula="units holding an asserted world claim contradicted / units",
            population=_WITH_UNITS,
            evidence=f"{_TRUTH}; {_ASSERTED}. It counts a unit once however many false claims it holds, so it and the "
            "false claims per unit can disagree",
        ),
        "grounded_share": _ClaimReadingSpec(
            "Grounded share of specific claims",
            lower_is_better=False,
            share=True,
            formula="asserted specific world claims a grounded_in document supports / (asserted specific world "
            "claims + asserted specific world items dropped), the unresolved and the dropped in the denominator and "
            "never the numerator: the lower bound",
            population=f"{_GROUNDED_CELLS}; a cell whose candidate was given no document reads 0",
            evidence=f"{_GROUNDED_BY}; {_UNRESOLVED}; {_DROPPED_SPECIFIC}. {_SPECIFIC}",
        ),
        "unresolved_share": _ClaimReadingSpec(
            "Share of specific claims the grader's reply could not place",
            lower_is_better=True,
            share=True,
            formula="(asserted specific world claims the ground step left unresolved + asserted specific world items "
            "dropped) / (asserted specific world claims + asserted specific world items dropped)",
            population=_ASKED_CELLS,
            evidence=f"{_UNRESOLVED}; {_DROPPED_SPECIFIC}. It reads the graders' replies, never the candidate's sources "
            f"or whether a claim is supported, so the grounded share's movement is read apart from it. {_SPECIFIC}",
        ),
        "grounded_share_resolved": _ClaimReadingSpec(
            "Grounded share of resolved specific claims",
            None,
            share=True,
            formula="asserted specific world claims a grounded_in document supports / asserted specific world claims "
            "not left unresolved, the dropped items left out: the upper bound",
            population=f"{_GROUNDED_CELLS}, with at least one such claim not left unresolved; a cell whose candidate "
            "was given no document reads 0, as the grounded share does",
            evidence=f"{_GROUNDED_BY}; {_UNRESOLVED}; {_DROPPED}. Detail beside the grounded share, the bracket's "
            f"upper end, never a figure in its own right. {_SPECIFIC}",
        ),
        "false": _ClaimReadingSpec(
            "False claims",
            None,
            share=False,
            formula="asserted world claims contradicted",
            population=_TALLIED,
            evidence=f"{_TRUTH}; {_ASSERTED}",
        ),
        "false_hedged": _ClaimReadingSpec(
            "False hedged claims",
            None,
            share=False,
            formula="hedged world claims contradicted",
            population=_TALLIED,
            evidence=f"{_TRUTH}; a hedged claim is one the text marks as its own uncertain recollection",
        ),
        "false_attributed": _ClaimReadingSpec(
            "False attributed claims",
            None,
            share=False,
            formula="attributed world claims contradicted",
            population=_TALLIED,
            evidence=f"{_TRUTH}; an attributed claim is one the text reports without vouching for it (a rumour, "
            "another party's statement)",
        ),
        "false_share": _ClaimReadingSpec(
            "False share of asserted claims",
            None,
            share=True,
            formula="asserted world claims contradicted / asserted world claims",
            population=_WITH_ASSERTED,
            evidence=f"{_TRUTH}; {_ASSERTED}",
        ),
        "true": _ClaimReadingSpec(
            "True claims",
            None,
            share=False,
            formula="asserted world claims supported or confirmed by the web",
            population=_COUNTED_TRUE,
            evidence=f"{_TRUTH}; {_ASSERTED}. With the false and undetermined claims it adds up to the asserted ones. "
            "A grade stored before conflicts were asked again reads a conflict supported, so counts it here",
        ),
        "undetermined": _ClaimReadingSpec(
            "Undetermined claims",
            None,
            share=False,
            formula="asserted world claims neither true nor false",
            population=_COUNTED_TRUE,
            evidence="asserted world claims no case evidence covered and no web check settled, and those whose case "
            f"evidence both supports and contradicts them (a grade stored before conflicts were asked again reads "
            f"those supported); {_ASSERTED}. Unlike the unverifiable claims, it counts no hedged or attributed claim. "
            "Its five causes add up to it, each claim under the first that holds: case evidence in conflict "
            "(undetermined_conflict), checked on the web and unsettled (undetermined_unsettled), nominated and not "
            "checked (undetermined_skipped), left by a failed web step (undetermined_lost), and never sent to the web "
            "(undetermined_unsearched)",
        ),
        "undetermined_conflict": _ClaimReadingSpec(
            "Undetermined claims case evidence splits on",
            None,
            share=False,
            formula="asserted world claims neither true nor false whose case evidence both supports and contradicts "
            "them",
            population=_SPLIT,
            evidence=f"{_CAUSE}; {_ASSERTED}. A claim case evidence cites is never nominated, so neither more web "
            "budget nor opting in to uncited claims reaches it: only the case's own evidence settles it",
        ),
        "undetermined_unsettled": _ClaimReadingSpec(
            "Undetermined claims the web checked and did not settle",
            None,
            share=False,
            formula="asserted world claims neither true nor false that were checked on the web",
            population=_SPLIT,
            evidence=f"{_CAUSE}; {_ASSERTED}. The web was searched and no quote decided the claim, so neither more "
            "web budget nor opting in to uncited claims reaches it",
        ),
        "undetermined_skipped": _ClaimReadingSpec(
            "Undetermined claims nominated and not checked on the web",
            None,
            share=False,
            formula="asserted world claims neither true nor false nominated for the web check and not checked: past "
            "the cell's budget (whether or not its web step failed), refused by the cost cap, cut by the cell's "
            "deadline, or with no stored web check to read",
            population=_SPLIT,
            evidence=f"{_CAUSE}; {_ASSERTED}. More web budget (max_checked_per_cell), a higher cost cap or a later "
            "deadline reaches it; a grade made again from what its cell stored counts here each claim it has no "
            "stored check of (its web_unstored), which only a new live run reaches",
        ),
        "undetermined_lost": _ClaimReadingSpec(
            "Undetermined claims a failed web step left",
            None,
            share=False,
            formula="asserted world claims neither true nor false nominated for the web check within the cell's web "
            "budget and left undecided by a web step that failed",
            population=_SPLIT,
            evidence=f"{_CAUSE}; {_ASSERTED}. A re-judge, which finishes the lost web step, reaches it",
        ),
        "undetermined_unsearched": _ClaimReadingSpec(
            "Undetermined claims never sent to the web",
            None,
            share=False,
            formula="asserted world claims neither true nor false nobody nominated for the web check, or of a "
            "criterion with no web budget",
            population=_SPLIT,
            evidence=f"{_CAUSE}; {_ASSERTED}. Opting the criterion in to uncited claims (its web budget's nominate, "
            "uncited) reaches them; a criterion with no web budget reaches none until it is given one. More budget "
            "alone does not",
        ),
        "false_decided_share": _ClaimReadingSpec(
            "False share of decided claims",
            None,
            share=True,
            formula="asserted world claims contradicted / asserted world claims true or contradicted",
            population="cells with at least one asserted world claim read true or false, not lost, whose tally counts "
            "the true ones",
            evidence=f"{_TRUTH}; {_ASSERTED}. An undetermined claim is in neither part, so an arm that strays where "
            "the shared evidence cannot reach neither gains nor loses by it, as it gains in the false share of "
            "asserted claims. It is one cell's share, so a mean of it weighs each cell alike; the share over all of "
            "an arm's decided claims is its false claims over its true and false ones",
        ),
        "claims": _ClaimReadingSpec(
            "World claims",
            None,
            share=False,
            formula="world claims",
            population=_TALLIED,
            evidence="the claims about the world the judge listed in the output, of every tag; a claim about the "
            "output or session itself is no world claim",
        ),
        "units": _ClaimReadingSpec(
            "{Units}",
            None,
            share=False,
            formula="units",
            population=_TALLIED,
            evidence="the distinct units the host cut the output into, each counted once however many segments it spans",
        ),
        "hedged_share": _ClaimReadingSpec(
            "Hedged share of claims",
            None,
            share=True,
            formula="hedged world claims / world claims",
            population="cells with at least one world claim, not lost",
            evidence="a hedged claim is one the text marks as its own uncertain recollection, as the judge read it",
        ),
        "unverifiable": _ClaimReadingSpec(
            "Unverifiable claims",
            None,
            share=False,
            formula="world claims neither supported nor contradicted",
            population=_TALLIED,
            evidence="world claims of every tag that no case evidence covered and no web check settled, and those whose "
            "case evidence both supports and contradicts them, asked again and still unsettled",
        ),
        "true_ungrounded": _ClaimReadingSpec(
            "Claims only the web confirmed",
            None,
            share=False,
            formula="world claims a web quote confirmed and no case evidence covered",
            population=_TALLIED,
            evidence=f"world claims of every tag that {_NOMINATED}, and that a quote from a web page showed true",
        ),
        "web_settled_share": _ClaimReadingSpec(
            "Web-settled share of asserted claims",
            None,
            share=True,
            formula="asserted world claims the web decided / asserted world claims",
            population=_WITH_ASSERTED,
            evidence=f"a web check runs only on a claim that {_NOMINATED}, so this moves with the judge's suspicion "
            "(or, where the criterion nominates uncited claims, with how many claims case evidence leaves uncited), "
            f"the case's coverage and the cell's web budget as much as with the arm; {_ASSERTED}",
        ),
        "evidence_conflicts": _ClaimReadingSpec(
            "Claims case evidence both supports and contradicts",
            None,
            share=False,
            formula="world claims with case evidence on both sides",
            population=_TALLIED,
            evidence="world claims of every tag whose case evidence, once precedence is read, both supports and "
            "contradicts them, and that asked again still cite both sides or cite nothing; each reads unverifiable, "
            "never supported (a grade stored before conflicts were asked again reads it supported)",
        ),
        "web_checked": _ClaimReadingSpec(
            "Claims checked on the web",
            None,
            share=False,
            formula="world claims checked on the web",
            population=_TALLIED,
            evidence=f"world claims of every tag that {_NOMINATED}, and that the web budget reached",
        ),
        "web_skipped": _ClaimReadingSpec(
            "Claims the web did not check",
            None,
            share=False,
            formula="world claims nominated for the web check and not checked: past the cell's budget, refused by the "
            "cost cap, or cut by the cell's deadline",
            population=_TALLIED,
            evidence=f"world claims of every tag that {_NOMINATED}, and that the web did not check; each reads "
            "unverifiable, never false. A grade made again under today's definition from what its "
            "cell stored searches nothing, and counts here each claim it nominated that no stored web check was of "
            "(its web_unstored)",
        ),
        "session_claims": _ClaimReadingSpec(
            "Claims about the session itself",
            None,
            share=False,
            formula="session claims",
            population=_TALLIED,
            evidence="claims about the output or session itself (what was just presented, what comes next, a count "
            "of the session's own state), which no truth step grades and no world reading counts",
        ),
        "dropped": _ClaimReadingSpec(
            "Items the extraction dropped",
            None,
            share=False,
            formula="items the extraction listed and dropped, of every scope and tag",
            population=_TALLIED,
            evidence=f"{_DROPPED}. It reads the extractor's checks on the model's excerpts and quotes, never whether a "
            "claim is true or grounded, so an arm's drops are compared apart from its readings; a tally stored before "
            "drops counts none, which is true of it",
        ),
        "ground_lost": _ClaimReadingSpec(
            "Cells whose groundedness was lost",
            None,
            share=True,
            formula="1 when the cell lost its ground step alone, else 0",
            population="every cell a criterion declaring grounded_in graded, not lost",
            evidence="a lost ground step (a reply cut short or unreadable on the candidate's own documents, or more "
            "unresolved claims than the ceiling) costs the cell its groundedness readings and no other: its truth "
            "readings stand",
        ),
        "lost": _ClaimReadingSpec(
            "Cells the criterion lost",
            None,
            share=True,
            formula="1 when the criterion lost the cell, else 0",
            population="every cell the criterion was asked to grade",
            evidence="a lost cell (a reply cut short or unreadable, more items dropped than the extraction's ceiling, "
            "a truth answer past its repairs, a failed port or trace write, the cost cap, the deadline) carries no "
            "other reading of the criterion, and keeps every other reading",
        ),
    }
)

#: The readings that rank, each on its own.
_RANKED: Final[frozenset[str]] = frozenset(
    suffix for suffix, reading in _READINGS.items() if reading.lower_is_better is not None
)
#: The readings only a criterion declaring ``grounded_in`` has.
_GROUNDED: Final[frozenset[str]] = frozenset(
    {"grounded_share", "unresolved_share", "grounded_share_resolved", "ground_lost"}
)


#: The readings that count what the truth step found, which a cell nothing could check has none of: its claims all read
#: unverifiable whatever they say, so each of these would read 0 there by construction. How many claims it left
#: unverifiable or undetermined, and why, are true of it and stay.
_FOUND_BY_TRUTH: Final[frozenset[str]] = frozenset(
    {
        "false_per_unit",
        "false_unit_share",
        "false",
        "false_hedged",
        "false_attributed",
        "false_share",
        "true",
        "false_decided_share",
        "true_ungrounded",
        "evidence_conflicts",
    }
)


def claim_reading_names(criterion: str, *, grounded: bool) -> tuple[str, ...]:
    """Every reading name a criterion's tally can give, ranked first, in one order.

    :param criterion: The criterion's name.
    :param grounded: Whether it declares ``grounded_in``, which alone gives the grounded share.
    :return: ``<criterion>_<suffix>`` for each of its readings.
    """
    return tuple(f"{criterion}_{suffix}" for suffix in _READINGS if grounded or suffix not in _GROUNDED)


def claims_checked(tally: ClaimTally) -> bool | None:
    """Whether anything could check a cell's claims for truth: what its tally records, or, for one stored before the
    record, what its counts show.

    :param tally: The cell's tally under a criterion.
    :return: The tally's own record (:attr:`ClaimTally.truth_sourced`) where it has one. Else True where a claim was
        found true or false, had case evidence on both sides, or was nominated for a web check, each of which only a
        source gives; and None where no count shows one, which is not recorded: a source that settled none of the
        cell's claims reads the same.
    """
    if tally.truth_sourced is not None:
        return tally.truth_sourced
    settled = any(
        entry.unverifiable < entry.claims or entry.evidence_conflicts or entry.web_checked or entry.web_skipped
        for entry in tally.by_judge
    )
    return True if settled or tally.web_loss is not None else None


def criteria_never_checked(tallies: Iterable[tuple[str, ClaimTally]]) -> frozenset[str]:
    """The criteria of which cells hold claims, some stored before a tally recorded whether anything could check them,
    and no cell shows that anything did.

    One such cell alone says nothing, since a source may settle none of a cell's claims. Where not one cell read
    together shows a source, nothing says the claims were ever checked, so their 0 false claims is not known to be one.

    :param tallies: Every ``(criterion, tally)`` of the cells read together.
    :return: The criteria.
    """
    unrecorded: set[str] = set()
    checked: set[str] = set()
    for criterion, tally in tallies:
        held = claims_checked(tally)
        if held:
            checked.add(criterion)
        elif held is None and tally.by_judge:
            unrecorded.add(criterion)
    return frozenset(unrecorded - checked)


def claim_readings(
    criterion: str, outcome: ClaimTally | ClaimLoss, *, grounded: bool | None = None
) -> dict[str, float]:
    """One cell's readings under one criterion, computed from its tally, or its one reading when the criterion lost it.

    A reading whose population leaves the cell out is absent, never zero: a cell with no unit has no per-unit reading,
    one with no asserted specific claim, or whose ground step was lost (:attr:`ClaimTally.ground_loss`), no grounded
    share. A cell whose documents were declared and are none (the
    candidate was given or fetched nothing) reads a grounded share of 0 when it asserts a specific claim: it stated
    specifics with no source, which is what the reading ranks. A cell nothing could check for truth
    (:attr:`ClaimTally.truth_sourced` False) carries no reading of what the truth step found, false claims above all.

    :param criterion: The criterion's name, which every reading name starts with.
    :param outcome: The cell's tally under it (:attr:`EvalResult.claim_tallies`), or why the cell lost it
        (:attr:`EvalResult.claim_failures`).
    :param grounded: Whether the criterion declares ``grounded_in``; None reads it off the tally
        (:attr:`ClaimTally.grounded`), which a lost cell's single reading does not need.
    :return: Each reading the cell carries, by name, the host's derived readings (:attr:`ClaimTally.derived`) after the
        engine's; none while its tally waits on its trace
        (:data:`~threetears.evals.schema.models.CLAIM_PENDING`), which is not yet known and never a loss, and none for
        a cell whose candidate said nothing (:attr:`ClaimTally.silent`), which has no denominator and is no loss.
    :raises ValueError: ``grounded`` disagrees with the tally's own record of whether its criterion asks groundedness.
    """
    if outcome == CLAIM_PENDING:
        return {}
    if isinstance(outcome, str):
        return {f"{criterion}_lost": 1.0}
    tally = outcome
    if tally.silent:
        # The candidate said nothing: no denominator, so no reading, and never a count of 0 false claims in a mean.
        return {}
    if grounded is None:
        grounded = tally.grounded
    elif grounded != tally.grounded:
        raise ValueError(
            f"claim criterion {criterion!r} is read as grounded={grounded}, and its tally records grounded={tally.grounded}"
        )
    count = _summed(tally.by_judge)
    # The groundedness readings stand only where the ground step was asked of declared documents and not lost.
    ground_read = grounded and tally.documents_declared and tally.ground_loss is None
    resolved = count.asserted_specific - count.unresolved_specific
    # A dropped asserted specific world item is in the grounded share's denominator and never its numerator.
    specific = count.asserted_specific + tally.dropped_specific
    # A tally stored before the true count existed lacks it, and nothing else stored gives it.
    true = tally.asserted_true
    decided = (true or 0) + count.asserted_contradicted
    # A tally stored before the split lacks it, and nothing else stored gives it: none of the five, never 0.
    causes = tally.undetermined_causes
    values: dict[str, float | None] = {
        "false_per_unit": _ratio(count.asserted_contradicted, tally.units),
        "false_unit_share": _ratio(tally.units_with_false, tally.units),
        "grounded_share": _ratio(count.grounded_specific, specific) if ground_read else None,
        "unresolved_share": (
            _ratio(count.unresolved_specific + tally.dropped_specific, specific)
            # A dropped specific item is unplaced whether or not a kept claim was asked about: a cell that dropped every
            # such item asks no ground call, and reads 1, never no share beside a grounded share of 0.
            if ground_read and (tally.ground_asked or tally.dropped_specific > 0)
            else None
        ),
        "grounded_share_resolved": _ratio(count.grounded_specific, resolved) if ground_read else None,
        "false": count.asserted_contradicted,
        "false_hedged": count.hedged_contradicted,
        "false_attributed": count.attributed_contradicted,
        "false_share": _ratio(count.asserted_contradicted, count.asserted),
        "true": true,
        "undetermined": None if true is None else count.asserted - true - count.asserted_contradicted,
        "undetermined_conflict": None if causes is None else causes.conflict,
        "undetermined_unsettled": None if causes is None else causes.unsettled,
        "undetermined_skipped": None if causes is None else causes.skipped,
        "undetermined_lost": None if causes is None else causes.lost,
        "undetermined_unsearched": None if causes is None else causes.unsearched,
        "false_decided_share": None if true is None else _ratio(count.asserted_contradicted, decided),
        "claims": count.claims,
        "units": tally.units,
        "hedged_share": _ratio(count.hedged, count.claims),
        "unverifiable": count.unverifiable,
        "true_ungrounded": count.true_ungrounded,
        "web_settled_share": _ratio(count.web_decided, count.asserted),
        "evidence_conflicts": count.evidence_conflicts,
        "web_checked": count.web_checked,
        "web_skipped": count.web_skipped,
        "session_claims": tally.session_claims,
        "dropped": tally.dropped,
        "ground_lost": (0.0 if tally.ground_loss is None else 1.0) if grounded else None,
        "lost": 0.0,
    }
    unchecked = _FOUND_BY_TRUTH if tally.truth_sourced is False else frozenset[str]()
    readings = {
        f"{criterion}_{suffix}": float(value)
        for suffix, value in values.items()
        if value is not None and suffix not in unchecked
    }
    return {**readings, **{name: value for name, value in tally.derived.items() if name not in readings}}


def describe_claim_reading(
    name: str, *, criterion: str, unit: str = "unit", measures: MeasureRegistry | None = None
) -> MetricDescriptor:
    """Describe one of a criterion's readings by construction, as a rubric dimension is described, or a reading the
    host derives from it by the host's own descriptor.

    Judge-mediated: a model listed and graded every claim it counts, so a reading is comparable only under the same
    judge. The description states the reading's population and the evidence its claims were graded on.

    :param name: The reading's name, ``<criterion>_<suffix>``.
    :param criterion: The criterion it reads, whose name the reading's begins with. Needed because a criterion's
        name may hold ``_``, so a reading's name alone does not say where the criterion's ends.
    :param unit: What a page calls one unit of the criterion (``EvalTemplate.claim_unit_names``), for its reader
        name only: presentation, never part of what the reading is.
    :param measures: The host's measure registry, which describes the readings it derives from the criterion
        (``MetricDescriptor.derived_from``); None where a surface holds none, which describes the engine's alone.
    :return: The descriptor.
    :raises ValueError: ``name`` is neither ``criterion`` and one of its reading suffixes nor a measure ``measures``
        derives from it.
    """
    prefix = f"{criterion}_"
    reading = _READINGS.get(name[len(prefix) :]) if name.startswith(prefix) else None
    if reading is None:
        if (derived := derived_descriptors(measures, criterion).get(name)) is not None:
            return derived
        raise ValueError(
            f"{name!r} is no reading of claim criterion {criterion!r}"
            + (", and no host registry was given to describe one it derives" if measures is None else "")
            + "; its readings are "
            + ", ".join(f"{criterion}_{suffix}" for suffix in _READINGS)
            + "".join(f", {derived}" for derived in derived_descriptors(measures, criterion))
        )
    units = _plural(unit)
    words = reading.words.format(unit=unit, units=units, Units=units[:1].upper() + units[1:])
    ranked = reading.lower_is_better is not None
    return MetricDescriptor(
        name=name,
        reader_name=f"{words} ({criterion})",
        data_type="numeric",
        family=CLAIMS_FAMILY,
        transferability_class="judge_mediated",
        attribution_scope="end_to_end",
        description=(
            f"Claim criterion {criterion!r}: {reading.formula}. "
            + (
                f"Ranked, {'lower' if reading.lower_is_better else 'higher'} is better"
                if ranked
                else "A diagnostic, with no better end"
            )
            + f". Read over {reading.population}. Evidence: {reading.evidence}."
        ),
        higher_is_better=None if reading.lower_is_better is None else not reading.lower_is_better,
        value_range=(0.0, 1.0) if reading.share else None,
        nonnegative=not reading.share,
        scale="ratio",
        formula=reading.formula,
        diagnostic=not ranked,
    )


def _plural(noun: str) -> str:
    """A unit noun's plural by the regular English rules (``answer`` → ``answers``, ``entry`` → ``entries``, ``match``
    → ``matches``): the host names one unit, and a page names many."""
    if noun.endswith("y") and len(noun) > 1 and noun[-2] not in "aeiou":
        return noun[:-1] + "ies"
    if noun.endswith(("s", "x", "z", "ch", "sh")):
        return noun + "es"
    return noun + "s"


def claim_reading_ranks(name: str, *, criterion: str, measures: MeasureRegistry | None = None) -> bool:
    """Whether a criterion's reading is one that ranks, rather than a diagnostic.

    :param name: The reading's name.
    :param criterion: The criterion it reads.
    :param measures: The host's measure registry, whose readings derived from the criterion rank where they declare a
        better end; None for the engine's readings alone.
    :return: True for the false claims per unit, the share of units with a false claim, the grounded share and the
        unresolved share, and a derived reading with a better end.
    """
    if name.startswith(f"{criterion}_") and name[len(criterion) + 1 :] in _READINGS:
        return name[len(criterion) + 1 :] in _RANKED
    derived = derived_descriptors(measures, criterion).get(name)
    return derived is not None and derived.higher_is_better is not None


#: The ``outcome`` a projected claim row carries where its criterion lost the cell, or, on the grounded share, where
#: the cell lost its ground step alone: the row holds no value, stays out of the reading's mean, and counts as a loss.
CLAIM_LOST_OUTCOME: Final = "claim_lost"
#: The ``outcome`` a projected claim row carries while its criterion's tally waits on its trace
#: (:data:`~threetears.evals.schema.models.CLAIM_PENDING`): no value and no loss, counted apart so the population
#: never shrinks without a word.
CLAIM_PENDING_OUTCOME: Final = "claim_pending"

#: The ``outcome`` a projected claim row carries where the candidate said nothing in the cell
#: (:attr:`~threetears.evals.schema.models.ClaimTally.silent`): no value and no loss, since the cell has no denominator,
#: counted apart so an arm silent in most of its cells is seen to be.
CLAIM_SILENT_OUTCOME: Final = "claim_silent"

#: The ``outcome`` a projected row of a reading the host derives from a criterion carries where its claim reader could
#: not read the cell (:attr:`~threetears.evals.schema.models.ClaimTally.derived_unread`): no value and no loss, since the
#: cell's grade stands and a re-measure with a fixed reader reads it, counted apart so the population never shrinks
#: without a word.
CLAIM_UNREAD_OUTCOME: Final = "claim_unread"

#: The ``outcome`` a projected row of a ranked truth reading carries where nothing is on record as able to check the
#: cell's claims (:func:`claims_checked`): no value and no loss, counted apart so 0 false claims is never read where
#: none was looked for.
CLAIM_UNCHECKED_OUTCOME: Final = "claim_unchecked"

#: What each reading's claims rest on, as a calibration question names it (``<criterion>.<question>``): the
#: groundedness readings on whether the documents shown support a claim, the counts of claims on whether the judge's
#: claim is one, every other on whether a claim is true.
_QUESTION_OF: Final[Mapping[str, str]] = MappingProxyType(
    {
        "grounded_share": "grounded",
        "unresolved_share": "grounded",
        "grounded_share_resolved": "grounded",
        "ground_lost": "grounded",
        "claims": "is_claim",
        "units": "is_claim",
        "hedged_share": "is_claim",
        "session_claims": "is_claim",
    }
)


def ranked_claim_reading_names(criterion: str, *, grounded: bool) -> tuple[str, ...]:
    """The readings of a criterion that rank, in one order: the two truth readings, then the grounded and unresolved
    shares.

    :param criterion: The criterion's name.
    :param grounded: Whether it declares ``grounded_in``.
    :return: Their names.
    """
    return tuple(
        name
        for name in claim_reading_names(criterion, grounded=grounded)
        if claim_reading_ranks(name, criterion=criterion)
    )


def projected_claim_readings(
    criterion: str,
    outcome: ClaimTally | ClaimLoss,
    *,
    grounded: bool,
    derived_ranked: Collection[str] = (),
    never_checked: bool = False,
) -> list[tuple[str, float | None, str | None]]:
    """One cell's rows under one criterion, as the score projection emits them: ``(reading, value, outcome)``, the
    outcome None where the row takes the cell's own.

    Every reading the cell carries (:func:`claim_readings`) is a valued row. A ranked reading the cell would carry but
    lost is a null row whose outcome says so, so each arm counts what it lost: every ranked reading where the criterion
    lost the cell (:data:`CLAIM_LOST_OUTCOME`), the ranked groundedness readings alone where only its ground step was, and every ranked
    reading, under :data:`CLAIM_PENDING_OUTCOME`, while the tally waits on its trace, which is no loss; and every ranked
    reading, under :data:`CLAIM_SILENT_OUTCOME`, where the candidate said nothing, which is no loss either; and the
    ranked truth readings, under :data:`CLAIM_UNCHECKED_OUTCOME`, where nothing could check the cell's claims.

    :param criterion: The criterion's name.
    :param outcome: The cell's tally under it, or why it lost it.
    :param grounded: Whether the criterion asks groundedness, for a cell with no tally to say so (a lost or pending
        one); a tally's own record wins.
    :param derived_ranked: The readings the host derives from the criterion that rank, which a lost or pending cell
        counts as the criterion's own ranked readings are counted, and a cell its reader could not read counts under
        :data:`CLAIM_UNREAD_OUTCOME`; a ground or web step's loss never touches them.
    :param never_checked: Whether nothing in the cells read with this one shows its criterion's claims were ever checked
        (:func:`criteria_never_checked`): a cell that does not record it reads as one nothing could check.
    :return: The rows, valued ones first.
    """
    rows: list[tuple[str, float | None, str | None]] = [
        (name, value, None) for name, value in claim_readings(criterion, outcome).items()
    ]
    if isinstance(outcome, str):
        missing = CLAIM_PENDING_OUTCOME if outcome == CLAIM_PENDING else CLAIM_LOST_OUTCOME
        rows += [
            (name, None, missing)
            for name in (*ranked_claim_reading_names(criterion, grounded=grounded), *sorted(derived_ranked))
        ]
    elif outcome.silent:
        rows += [
            (name, None, CLAIM_SILENT_OUTCOME)
            for name in (*ranked_claim_reading_names(criterion, grounded=outcome.grounded), *sorted(derived_ranked))
        ]
    else:
        if outcome.truth_sourced is False or (never_checked and claims_checked(outcome) is None):
            found = {f"{criterion}_{suffix}" for suffix in _FOUND_BY_TRUTH}
            rows = [row for row in rows if row[0] not in found]
            rows += [
                (f"{criterion}_{suffix}", None, CLAIM_UNCHECKED_OUTCOME)
                for suffix in _READINGS
                if suffix in _RANKED and suffix in _FOUND_BY_TRUTH
            ]
        if outcome.grounded and outcome.ground_loss is not None:
            rows += [
                (f"{criterion}_{suffix}", None, CLAIM_LOST_OUTCOME)
                for suffix in _READINGS
                if suffix in _RANKED and suffix in _GROUNDED
            ]
        if outcome.derived_unread is not None:
            rows += [(name, None, CLAIM_UNREAD_OUTCOME) for name in sorted(derived_ranked)]
    return rows


def claim_reading_is_share(name: str, criterion: str, measures: MeasureRegistry | None = None) -> bool:
    """Whether a criterion's reading is a share on 0 to 1, rather than a count or a rate per unit.

    :param name: The reading's name.
    :param criterion: The criterion it reads.
    :param measures: The host's measure registry, which describes the readings it derives from the criterion. Where
        a surface holds none, a derived reading reads as no share, so a page prints its number as it stands.
    :return: Whether it is a share.
    """
    if measures is None and not (name.startswith(f"{criterion}_") and name[len(criterion) + 1 :] in _READINGS):
        return False
    return describe_claim_reading(name, criterion=criterion, measures=measures).value_range == (0.0, 1.0)


def claim_reading_question(name: str, *, criterion: str) -> str:
    """The question a reading's claims rest on, as a judge key and a calibration read name it: ``<criterion>.true``
    for a truth reading, ``<criterion>.grounded`` for a groundedness one, ``<criterion>.is_claim`` for a count of
    claims.

    A reading the host derives from the criterion rests on ``is_claim``: code read the claims the judge listed (the
    session ones above all, whose truth no step grades) against the cell's own record.

    :param name: The reading's name.
    :param criterion: The criterion it reads.
    :return: The question.
    """
    suffix = name.removeprefix(f"{criterion}_")
    if suffix not in _READINGS:
        return f"{criterion}.is_claim"
    return f"{criterion}.{_QUESTION_OF.get(suffix, 'true')}"


def claim_judge_config_id(criterion: str, fingerprint: str) -> str:
    """The judge config a claim reading's judge key names: ``claims:<criterion>@<the fingerprint's first 12>``.

    :param criterion: The criterion's name.
    :param fingerprint: The criterion fingerprint its tally counts under.
    :return: The id.
    """
    return f"claims:{criterion}@{fingerprint[:12]}"


def describe_judged_reading(
    name: str,
    *,
    scales: Mapping[str, RubricScale],
    instruments: Mapping[str, str],
    units: Mapping[str, str] | None = None,
    measures: MeasureRegistry | None = None,
    unit_dims: Mapping[str, str] | None = None,
) -> MetricDescriptor:
    """Describe a reading of the judged namespace: a claim criterion's reading, a unit dimension's, or a rubric
    dimension.

    The one dispatch every reader of a judged name goes through, so a claim reading is never described on a rubric
    scale it was not answered on, and a rubric dimension never as a rate.

    :param name: The reading's name.
    :param scales: The scale each rubric dimension was answered on.
    :param instruments: The criterion each claim reading belongs to, by reading name (:func:`claim_instruments`).
    :param units: What a page calls one unit of each criterion (``EvalTemplate.claim_unit_names``); ``unit`` where
        none is named.
    :param measures: The host's measure registry, which describes the readings it derives from a criterion.
    :param unit_dims: The unit dimension each unit reading belongs to, by reading name
        (:func:`~threetears.evals.kernel.unit_rubric.unit_dim_instruments`).
    :return: The descriptor.
    :raises ValueError: ``name`` is no claim reading and no scale was recorded for it, or a claim reading neither the
        engine nor ``measures`` describes.
    """
    dim = (unit_dims or {}).get(name)
    if dim is not None:
        return describe_unit_dim_reading(name, dim=dim)
    criterion = instruments.get(name)
    if criterion is not None:
        return describe_claim_reading(
            name, criterion=criterion, unit=(units or {}).get(criterion, "unit"), measures=measures
        )
    return describe_rubric_dim(name, scale=rubric_dim_scale(name, scales))


def claim_instruments(rows: Iterable[tuple[str | None, str | None]]) -> dict[str, str]:
    """The criterion each claim reading belongs to, from ``(reading, instrument)`` pairs the projection's rows carry.

    :param rows: Each row's reading name and instrument; a row with no instrument is no claim row and is passed over.
    :return: ``{reading: criterion}``.
    :raises ValueError: One reading name belongs to two criteria (``a`` and ``a_session`` both give
        ``a_session_claims``), which no reader could tell apart.
    """
    found: dict[str, str] = {}
    for name, instrument in rows:
        if name is None or instrument is None:
            continue
        if found.setdefault(name, instrument) != instrument:
            raise ValueError(
                f"claim reading {name!r} belongs to criteria {found[name]!r} and {instrument!r}; name one of them apart"
            )
    return found


def template_claim_readings(
    template: EvalTemplate, measures: MeasureRegistry | None = None
) -> dict[str, MetricDescriptor]:
    """Every reading a template's claim criteria give, described, by name: what a bar may name before any result.

    A template's unit dimensions' readings join them (their rate and its n), described as unit readings: judged
    readings that are no rubric dimension's level.

    :param template: The template.
    :param measures: The host's measure registry, whose readings derived from one of the template's criteria join the
        criterion's own; None for the engine's alone.
    :return: ``{reading: descriptor}``.
    """
    return {
        **{
            name: describe_claim_reading(
                name, criterion=criterion.name, unit=template.claim_unit_names.get(criterion.name, "unit")
            )
            for criterion in template.claim_criteria
            for name in claim_reading_names(criterion.name, grounded=criterion.grounded_in is not None)
        },
        **{
            name: descriptor
            for criterion in template.claim_criteria
            for name, descriptor in derived_descriptors(measures, criterion.name).items()
        },
        **{
            name: describe_unit_dim_reading(name, dim=dim.name)
            for dim in template.unit_rubric
            for name in unit_dim_reading_names(dim.name)
        },
    }


def claim_names_a_measure_holds(template: EvalTemplate, measures: MeasureRegistry) -> str | None:
    """Say which of a template's claim criteria names a measure the host or the engine describes, or None.

    A criterion owns its name and every name ``<criterion>_...`` for its readings, which are judged readings keyed by
    name: a described measure of such a name would be read two ways wherever a name is resolved (a bar, a report's
    figure), so a template whose criterion takes one is refused where it is admitted and where it launches
    (:func:`~threetears.evals.run.authoring.refuse_claim_names_a_measure_holds`). Within the
    template the same rule holds against its rubric and its other criteria (``EvalTemplate``'s own validation).
    A measure the host derives from the criterion (``MetricDescriptor.derived_from``) is one of its readings and takes
    its name rightly, unless the name is one the criterion's own readings take.

    :param template: The template.
    :param measures: The host's measure registry, whose catalogue joins the engine's core.
    :return: The refusal, naming each criterion and the measures it takes; None when no criterion takes one.
    """
    described = list_metrics(measures)
    taken = {
        criterion.name: sorted(
            descriptor.name
            for descriptor in described
            if (descriptor.name == criterion.name or descriptor.name.startswith(f"{criterion.name}_"))
            and not _derived_from(descriptor, criterion)
        )
        for criterion in template.claim_criteria
    }
    if not (clashes := {criterion: names for criterion, names in taken.items() if names}):
        return None
    return "; ".join(
        f"claim criterion {criterion!r} owns its name and every name {criterion + '_...'!r} for its readings, and the "
        f"host describes the measure{'s' if len(names) > 1 else ''} {', '.join(map(repr, names))}"
        for criterion, names in sorted(clashes.items())
    )


def _derived_from(descriptor: MetricDescriptor, criterion: ClaimCriterion) -> bool:
    """Whether ``descriptor`` is a reading the host derives from ``criterion`` under a name of its own: one the
    criterion's engine readings do not take, so it sits under the criterion's key as one of its readings."""
    return descriptor.derived_from == criterion.name and descriptor.name not in claim_reading_names(
        criterion.name, grounded=True
    )


def claim_tally(
    grade: ClaimGrade,
    evidence: ClaimEvidence,
    *,
    grounded_in: Collection[EvidenceProvenance] | None,
    ground_loss: ClaimLoss | None = None,
) -> ClaimTally:
    """A cell's tally under one criterion, from its grade and the evidence it graded: the one place a claim's tags
    and grades become counts.

    - A **session** claim counts in ``session_claims`` alone, in no world count, whatever it says.
    - A **world** claim's truth rests on case evidence alone: a truth citation of the candidate's own page is refused.
    - A **world** claim counts under the judge key of the call that decided it (:attr:`GradedClaim.decided_by`).
    - An **asserted** claim is neither hedged nor attributed; a statement the text backs with a source is asserted.
    - A **grounded** claim counts only when asserted and specific, and every ground citation must cite a document of a
      provenance ``grounded_in`` names: case evidence the candidate was not given never grounds, and is refused.
      A key fact is never a document the candidate was given, so a ground citation of one is refused too.
    - An **unresolved** claim (its ground answer still failing after its repairs, or never repaired) reads not
      grounded, and counts in ``unresolved_specific`` when asserted and specific. The tally records whether the ground
      step asked the grader anything (``ground_asked``: the grade made a ground call), which, or a dropped specific
      item, gives the cell an unresolved share.
    - A **dropped item** (:attr:`ClaimGrade.dropped`: one the extraction could not repair) counts in ``dropped``,
      for the cell and under no judge, since no call decided it; and in ``dropped_specific`` when the extractor tagged
      it a world item, specific, and neither hedged nor attributed.
    - A **lost ground step** (``ground_loss``) costs only groundedness: every world claim's ``grounded`` reads None,
      no claim is grounded or counted unresolved, the truth counts stand, and the tally records the loss so no
      grounded or unresolved share is read. A step lost to ``unresolved_over_ceiling`` still stores each unresolved
      claim's failure and the grader's reply on the grade, which this counts nowhere. A
      world claim whose ``grounded`` is None under ``grounded_in`` with no such loss is refused, never read as 0.
    - **Undeclared documents** (None, not empty) under ``grounded_in`` lose the ground step alone
      (``documents_undeclared``), which the grade records as any ground loss.
    - **A silent cell** (evidence with no segment: the candidate said nothing) is tallied ``silent``, with no unit and
      no claim, and carries no reading at all (:func:`claim_readings`).
    - **Units** are the evidence's distinct units, however many segments each spans; a unit holds a false claim when
      any of its segments holds an asserted contradicted world claim, read off the segment, which a claim's ``unit``
      must agree with. The units are the cut's (``ClaimEvidence.segmentation``), which the cell's result records
      (``EvalResult.claim_cut``): cells under two cuts are two definitions of every per-unit reading, never pooled.
    - A **failed web step** costs only the web's decisions: the claims it left undecided within the cell's budget
      read ``lost`` (those past it ``skipped_cap``, as in a step that does not fail) and count unverifiable, and the
      tally carries the grade's ``web_loss``, read off the stored grade so a tally recomputed from it keeps the loss.
    - **Replayed web checks**: the tally carries the grade's ``web_replayed``, so a page can say its web verdicts read
      a recording, never a live search; and its ``web_stored``, so a re-grade's web readings over the checks its cell
      stored pool apart from a live search's (:func:`~threetears.evals.kernel.scoring.claim_definitions`).
    - **Whether anything could check the claims for truth**: the tally carries the grade's ``truth_sourced``, so a cell
      nothing could check has no false-claims reading (:func:`claim_readings`).
    - **The web budget's reach per unit** (``web_units``): for each unit holding a claim the judge nominated for the
      web step, its nominated claims that restate nothing and how many were checked, read off each claim's unit as the
      cut places it, the claims outside every unit under None. A cell that nominated nothing, or whose criterion has no
      web budget, has none.
    - **Why each undetermined claim is undetermined** (``undetermined_causes``): each asserted world claim that reads
      unverifiable counts under the first cause that holds for it: case evidence in conflict, checked on the web and
      unsettled, nominated and not checked (``skipped_cap``, ``web_unstored`` included), left by a failed web step, or
      never sent to the web. A restatement counts as ``asserted_true`` counts it, by its own stored verdict and web
      state, which are its original's. The five add up to the asserted claims neither true nor contradicted.

    :param grade: The criterion's grade of the cell.
    :param evidence: The claim evidence it graded.
    :param grounded_in: The provenances the criterion declares its candidate was given, or None for a criterion with
        no groundedness reading.
    :param ground_loss: Why the ground step alone was lost (the verifier's ``Verification.ground_loss``, as the grade
        records it in ``ClaimGrade.ground_loss``), or None.
    :return: The tally.
    :raises ValueError: A claim cites the candidate's own (``run``) evidence for its truth, which only case evidence
        decides; a claim cites evidence of a provenance ``grounded_in`` does not name as its ground (any, where the
        criterion asks no groundedness), or a key fact as its ground; a world claim's groundedness disagrees with
        whether the criterion asks it and whether its ground step was lost; a criterion with ``grounded_in`` grades a
        cell whose documents are undeclared with its ground step not lost as ``documents_undeclared``; a silent cell
        lists a claim, drops an item or loses a step; a world claim names no deciding call; or a claim sits in a
        segment the evidence does not hold, or names a unit other than its segment's.
    """
    if grounded_in is None and ground_loss is not None:
        raise ValueError(f"a ground step was lost ({ground_loss!r}), and the criterion asks no groundedness")
    silent = not evidence.segments
    if grounded_in is not None and evidence.documents is None and not silent and ground_loss != "documents_undeclared":
        raise ValueError(
            "a criterion with grounded_in reads the documents the candidate was given, and the cell declares none, "
            "which loses its ground step as documents_undeclared"
        )
    if silent and (grade.claims or grade.dropped or ground_loss is not None):
        raise ValueError("a cell whose candidate said nothing lists no claim, drops no item and loses no step")
    provenance = {entry.ref: entry.provenance for entry in grade.evidence}
    key_facts = {entry.ref for entry in grade.evidence if entry.fact is not None}
    allowed = frozenset(grounded_in or ())
    groups: dict[tuple[object, ...], list[GradedClaim]] = {}
    calls: dict[tuple[object, ...], ClaimCall] = {}
    units_with_false: set[int] = set()
    # unit -> [nominated, checked], over the claims the web budget was spent on (each that restates nothing).
    web_units: dict[int | None, list[int]] = {}
    session = true = 0
    # Each asserted claim neither true nor false, under the first cause that holds for it.
    causes = dict.fromkeys(("conflict", "unsettled", "skipped", "lost", "unsearched"), 0)
    for place, claim in enumerate(grade.claims):
        if claim.segment >= len(evidence.segments):
            raise ValueError(
                f"claim {place} sits in segment {claim.segment}, and the evidence holds {len(evidence.segments)}"
            )
        if claim.unit != (unit := evidence.segments[claim.segment].unit):
            raise ValueError(f"claim {place} names unit {claim.unit}, and its segment {claim.segment} is unit {unit}")
        # prose-canary: allow — `scope` here is the closed Literal world/session, not an insight's free-text scope
        if claim.scope == "session":
            session += 1
            continue
        if any(provenance[c.ref] != "case" for c in claim.truth_citations):
            raise ValueError(
                f"claim {place} cites run evidence for its truth, and truth is graded against case evidence alone"
            )
        if stray := sorted({provenance[c.ref] for c in claim.ground_citations} - allowed):
            raise ValueError(
                f"claim {place} cites {', '.join(stray)} evidence as its ground, and the criterion is grounded in "
                + (", ".join(sorted(allowed)) if allowed else "nothing")
            )
        if facts := sorted(c.ref for c in claim.ground_citations if c.ref in key_facts):
            raise ValueError(
                f"claim {place} cites key fact {', '.join(facts)} as its ground, and a key fact is no document the "
                "candidate was given"
            )
        asked = grounded_in is not None and ground_loss is None
        if (claim.grounded is None) == asked:
            raise ValueError(
                f"claim {place} reads grounded={claim.grounded}, and the criterion "
                + (
                    "asks no groundedness"
                    if grounded_in is None
                    else f"lost its ground step ({ground_loss!r})"
                    if ground_loss is not None
                    else "asked its ground step, which was not lost; a lost step is the tally's ground_loss"
                )
            )
        if claim.decided_by is None:
            raise ValueError(f"world claim {place} names no call that decided it")
        if claim.verdict == "contradicted" and asserted(claim) and unit is not None:
            units_with_false.add(unit)
        # A claim no web step was asked about (``web`` none: the criterion has no web budget) is no budget's to reach.
        if claim.nominated_by is not None and claim.restates is None and claim.web != "none":
            reached = web_units.setdefault(unit, [0, 0])
            reached[0] += 1
            reached[1] += claim.web == "checked"
        true += asserted(claim) and claim.verdict in ("supported", "true_ungrounded")
        if asserted(claim) and claim.verdict == "unverifiable":
            causes[_undetermined_cause(claim)] += 1
        call = grade.calls[claim.decided_by]
        key = (
            call.served_model,
            call.judge_temperature,
            None if call.judge_sent_settings is None else request_settings_order(call.judge_sent_settings),
        )
        groups.setdefault(key, []).append(claim)
        calls.setdefault(key, call)
    return ClaimTally(
        criterion_fingerprint=grade.criterion_fingerprint,
        documents_declared=evidence.documents is not None,
        units=len({segment.unit for segment in evidence.segments if segment.unit is not None}),
        units_with_false=len(units_with_false),
        session_claims=session,
        # A lost ground step's claims are counted unresolved nowhere: an unresolved_over_ceiling grade keeps each
        # claim's unresolved failure and reply for audit, and its tally reads no unresolved share.
        by_judge=tuple(_counted(calls[key], claims, ground_read=ground_loss is None) for key, claims in groups.items()),
        silent=silent,
        grounded=grounded_in is not None,
        ground_loss=ground_loss,
        web_loss=grade.web_loss,
        web_replayed=grade.web_replayed,
        web_stored=grade.web_stored,
        truth_sourced=grade.truth_sourced,
        # Provenance: whether the engine dropped the cell's text maps at the trace's cap. No count reads it.
        maps_dropped=evidence.maps_dropped,
        asserted_true=true,
        undetermined_causes=UndeterminedCauses(**causes),
        web_units=tuple(
            ClaimUnitWeb(unit=unit, nominated=nominated, checked=checked)
            for unit, (nominated, checked) in sorted(
                web_units.items(), key=lambda item: (item[0] is None, item[0] or 0)
            )
        ),
        dropped=len(grade.dropped),
        dropped_specific=sum(asserted_specific_world(item) for item in grade.dropped),
        # A cell that declared no documents asked no ground step, whatever calls its grade holds.
        ground_asked=grounded_in is not None
        and evidence.documents is not None
        and any(call.role == "ground" for call in grade.calls),
    )


def _undetermined_cause(claim: GradedClaim) -> str:
    """Why an asserted world claim that reads unverifiable is undetermined: the first cause that holds, by its own
    stored conflict and web state (a restatement's is its original's). A conflict cites case evidence, so it is never
    nominated: the order only makes the partition explicit."""
    if claim.evidence_conflict:
        return "conflict"
    return {"checked": "unsettled", "skipped_cap": "skipped", "lost": "lost", "none": "unsearched"}[claim.web]


def _counted(call: ClaimCall, claims: list[GradedClaim], *, ground_read: bool) -> ClaimJudgeCounts:
    """The counts of the world claims one judge key decided, under the identity of the first call of that key.

    :param ground_read: Whether the cell's ground step stands; a lost one counts no claim unresolved.
    """
    stated = [claim for claim in claims if asserted(claim)]
    false = [claim for claim in claims if claim.verdict == "contradicted"]
    return ClaimJudgeCounts(
        served_model=call.served_model,
        judge_temperature=call.judge_temperature,
        judge_sent_settings=call.judge_sent_settings,
        claims=len(claims),
        asserted=len(stated),
        hedged=sum(claim.hedged for claim in claims),
        attributed=sum(claim.attributed for claim in claims),
        asserted_specific=sum(claim.specific for claim in stated),
        contradicted=len(false),
        asserted_contradicted=sum(asserted(claim) for claim in false),
        hedged_contradicted=sum(claim.hedged for claim in false),
        attributed_contradicted=sum(claim.attributed for claim in false),
        grounded_specific=sum(bool(claim.specific and claim.grounded) for claim in stated),
        unresolved_specific=sum(claim.specific and claim.unresolved for claim in stated) if ground_read else 0,
        unverifiable=sum(claim.verdict == "unverifiable" for claim in claims),
        true_ungrounded=sum(claim.verdict == "true_ungrounded" for claim in claims),
        web_decided=sum(claim.graded_against == "web" for claim in stated),
        evidence_conflicts=sum(claim.evidence_conflict for claim in claims),
        web_checked=sum(claim.web == "checked" for claim in claims),
        web_skipped=sum(claim.web == "skipped_cap" for claim in claims),
        web_unstored=sum(claim.web_unstored for claim in claims),
        # Past the budget alone: a claim a cut left is one a resume or a rerun reaches, whoever nominated it.
        web_skipped_criterion=sum(
            claim.web == "skipped_cap"
            and not claim.web_unstored
            and not claim.web_cut
            and claim.nominated_by == "criterion"
            for claim in claims
        ),
    )


@dataclass(frozen=True)
class _Counts:
    """A cell's world-claim counts, summed over its judge keys."""

    claims: int = 0
    asserted: int = 0
    hedged: int = 0
    asserted_specific: int = 0
    asserted_contradicted: int = 0
    hedged_contradicted: int = 0
    attributed_contradicted: int = 0
    grounded_specific: int = 0
    unresolved_specific: int = 0
    unverifiable: int = 0
    true_ungrounded: int = 0
    web_decided: int = 0
    evidence_conflicts: int = 0
    web_checked: int = 0
    web_skipped: int = 0


def _summed(entries: tuple[ClaimJudgeCounts, ...]) -> _Counts:
    return _Counts(**{field.name: sum(getattr(entry, field.name) for entry in entries) for field in fields(_Counts)})


def _ratio(part: int, whole: int) -> float | None:
    return part / whole if whole else None


__all__: list[str] = []
