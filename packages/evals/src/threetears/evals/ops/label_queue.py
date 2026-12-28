"""A host's door onto the label queue: the items a person should label next, and the person's label of one.

Two operations, one page. :func:`label_queue_list` serves what a blind page shows, a page at a time;
:func:`label_queue_rate` records what the person answered, by the item's opaque handle. Both name the same source, so a
host's page passes back what it was served:

- **Judged outputs** (``campaign_id``, or ``run_ids``): every output its judges read, one item per output and criterion,
  ranked by how much the judges' readings disagree (:mod:`threetears.evals.analysis.label_queue`). A label is a
  :class:`~threetears.evals.schema.CalibrationRating`, written as soon as it is given. On a unit dimension
  (``EvalTemplate.unit_rubric``) an item is one unit, shown as its judge read it, and its label a
  :class:`~threetears.evals.schema.UnitRating`; the same two operations serve it, under the same names.
- **A blind read** (``read_id``): the read's items in its drawn order, a single output or a pair, which asks which of
  the two is better. A label is the person's answer to the read (:func:`~threetears.evals.ops.blind_reads.blind_read_answer`),
  which its close writes as ratings and reads the preference from. The order is the read's own: a prefix of it is a
  random sample, which a ranking would undo.

**An item shows nothing that unblinds.** The case material and the output(s) as the judge read them, the criteria as
worded, and what is asked. No judge score, no arm, run, result or case id, no fingerprint, no count of who answered
what. The handle is a digest (or, on a read, the read's own opaque item id), and the page hands it back unread.

**Who labels.** A person's label is recorded as theirs only when the host attests the caller relaying it for that
person (``EvalHost.attests_person``, :func:`~threetears.evals.ops.runs.attested_person`), asked before anything is read;
otherwise it is refused, 403, and nothing is written. A label a model drafted and the person confirmed (``draft_by``)
is its own kind: stored as an agent's rating under the person's name, carrying who drafted it
(:class:`~threetears.evals.schema.ConfirmedDraft`), and never counted as a person's. A blind read takes no confirmed
draft: its answers are a person's or its declared model's.

These are the catalogue's operations (``label_queue_list``, ``label_queue_rate``): the catalogue calls them by name,
and a host's own route calls them from :mod:`threetears.evals.ops`, where they and their result shapes are exported.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import ClassVar, Final, Literal, TypedDict

from pydantic import Field

from threetears.evals.analysis.blind_read import SHEET_INSTRUCTIONS, blind_sheet, sheet_criterion
from threetears.evals.analysis.label_queue import LabelPopulation, QueuedOutput, label_handle, label_population
from threetears.evals.kernel.errors import ConflictError, NotFoundError, ValidationFailedError
from threetears.evals.kernel.host.eval_host import EvalHost, PersonOperation
from threetears.evals.kernel.remedies import FIND_CAMPAIGN
from threetears.evals.kernel.run_pages import VERBATIM_RESULT_FIELDS
from threetears.evals.kernel.unit_rubric import unit_score
from threetears.evals.ops.blind_reads import FIND_BLIND_READ, record_blind_answer
from threetears.evals.ops.runs import attested_person
from threetears.evals.run.blind_review import answer_score
from threetears.evals.run.ratings import rate_result, rate_unit
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.blind_read import (
    BlindPreferenceAnswer,
    BlindRead,
    SheetAsk,
    SheetCriterion,
    SheetOutput,
)
from threetears.evals.schema.logs import get_logger
from threetears.evals.schema.models import (
    RESERVED_DIM_IDS,
    CalibrationRating,
    ConfirmedDraft,
    EvalResult,
    EvalRun,
    LabelledBy,
    RubricDim,
    UnitRating,
)

log = get_logger(__name__)

#: The catalogue action that records a person's label of a queue item: its ``Action`` name, and the
#: ``operation`` the host's ``attests_person`` check is asked about.
LABEL_QUEUE_RATE_ACTION: Final[PersonOperation] = "label_queue_rate"

#: What a page tells the person labelling judged outputs, in one paragraph.
LABEL_INSTRUCTIONS: Final = (
    "Read the case and the output, and answer the criterion from what is on the page. The items come in the order "
    "they are most worth a person's answer; answer any of them, in any order, and stop anywhere. Nothing shown says "
    "how anyone else answered."
)

#: What a label given on the queue says in place of the person's words, when they gave none.
_NO_REASON: Final = "given on the label queue"

#: What a caller relaying a person's label does when the host vouches for no one.
_UNCHECKED_REMEDY: Final = "a host that relays people's labels is built with attests_person=<its check>"

#: What a caller relaying a person's label does when the host does not attest it for that person.
_REFUSED_REMEDY: Final = "relay the label as a caller the host attests for that person"

#: Where a caller finds an item's handle.
_FIND_ITEM: Final = "label_queue_list names the queue's items by handle; an item labelled since has left the queue"


# --- what the door hands back ----------------------------------------------------------------------------------


class LabelItem(EvalBaseModel):
    """One item as a blind page shows it: what to read, what to answer, and the handle to answer it by."""

    handle: str = Field(description="The item, opaque: hand it back to label_queue_rate unread.")
    kind: Literal["single", "pair"] = Field(
        description="single: one output, or one unit of one on a unit dimension, answered per criterion. pair: two outputs in slots A and B, in a random "
        "order, each answered per criterion, and which is better asked."
    )
    case_material: str = Field(description="What the output answers: the case, as the judge read it.")
    outputs: list[SheetOutput] = Field(
        description="The output (on a unit dimension, the one unit asked about), or the two in slots A then B, as the "
        "judge read them."
    )
    criteria: list[SheetCriterion] = Field(description="The criteria asked, as worded, with the answers each admits.")
    ask: SheetAsk = Field(
        description="What the item asks: a verdict per output on these criteria, and of a pair, which is better."
    )


class LabelQueue(EvalBaseModel):
    """A page of the label queue: the items, in order, and how much of the queue the page holds."""

    source: Literal["judged", "blind_read"] = Field(
        description="judged: a campaign's or runs' judged outputs. blind_read: a blind read's items."
    )
    order: Literal["judge_disagreement", "drawn_order"] = Field(
        description="judge_disagreement: the outputs the judges' readings disagree on most come first (an output "
        "read once comes after every one read twice or more). drawn_order: a blind read's own random order, of "
        "which a person who answers from the top of their own queue (rater) answers a random sample."
    )
    instructions: str = Field(description="What the page tells the person, in one paragraph.")
    items: list[LabelItem]
    total: int = Field(ge=0, description="The items still to label, this page's included.")
    offset: int = Field(ge=0, description="The first item this page holds.")
    next_offset: int | None = Field(description="The offset of the next page; None on the last.")
    measured: int | None = Field(
        description="judged: how many of the items still to label were read by more than one judge reading, so "
        "their disagreement is measured. None on a blind read."
    )
    labelled: dict[LabelledBy, int] = Field(
        description="The items that left the queue because a person labelled them, by who: person (their own "
        "label) or confirmed_draft (a model's draft they confirmed)."
    )
    excluded: dict[str, int] = Field(
        description="judged: the outputs left out, by why (judged on other wording of a criterion, no stored "
        "evidence, stored evidence that is not what was judged, no label key). Empty on a blind read."
    )
    #: What its total counts, one and many: its page says how much of the queue it holds.
    page_unit: ClassVar[tuple[str, str]] = ("item", "items")


class LabelRecorded(EvalBaseModel):
    """What a label given on the queue was recorded as."""

    handle: str = Field(description="The item labelled.")
    labelled_by: LabelledBy = Field(
        description="person: the person's own label. confirmed_draft: a model's draft the person confirmed, kept "
        "apart and never counted as a person's."
    )
    recorded: Literal["rating", "blind_read_answer"] = Field(
        description="rating: written now as a rating of the output. blind_read_answer: kept on the blind read, and "
        "written as ratings when the read closes."
    )
    rater: str = Field(
        description="Whose label it is, by the host's own name for them: what a blind read's answers hold, and what "
        "label_queue_list takes as rater for this person's queue."
    )
    replaced: bool | None = Field(
        description="rating: whether it replaced the same person's earlier label of the same output, of the same "
        "kind. None on a blind read's answer, which replaces the person's earlier answer to the item, if any."
    )


# --- the source --------------------------------------------------------------------------------------------------


# Each rule below is over the arguments alone, so the label queue's actions hold their parameters to it too
# (:func:`~threetears.evals.actions.params.refused_as_input`), and a call the queue would refuse is refused before it runs.


def refuse_not_one_source(campaign_id: str | None, run_ids: Sequence[str] | None, read_id: str | None) -> None:
    """:raises ValidationFailedError: Not exactly one of the three names the source."""
    if sum(source is not None for source in (campaign_id, run_ids, read_id)) != 1:
        raise ValidationFailedError(
            "the label queue is over one source: a campaign (campaign_id), runs (run_ids) or a blind read (read_id)",
            remedy="name exactly one of campaign_id, run_ids and read_id, the same on label_queue_rate as on the list",
        )


def refuse_criteria_of_a_read(read_id: str | None, criteria: Sequence[str] | None) -> None:
    """:raises ValidationFailedError: Criteria are named of a blind read's queue, which asks the read's own."""
    if read_id is not None and criteria is not None:
        raise ValidationFailedError(
            "a blind read asks the criteria it was drawn with", remedy="leave criteria out of a blind read's queue"
        )


def refuse_a_rater_of_outputs(read_id: str | None, rater: str | None) -> None:
    """:raises ValidationFailedError: A rater is named of judged outputs, whose queue is everyone's."""
    if read_id is None and rater is not None:
        raise ValidationFailedError(
            "a judged output takes one person's label, and then leaves the queue for everyone",
            remedy="leave rater out of a judged queue; it names whose queue of a blind read to serve",
        )


def refuse_a_draft_of_a_read(read_id: str | None, draft_by: str | None) -> None:
    """:raises ValidationFailedError: A confirmed draft is named of a blind read's item, which takes none."""
    if read_id is not None and draft_by is not None:
        raise ValidationFailedError(
            "a blind read's answers are a person's or its declared model's, so it takes no confirmed draft",
            remedy="give the person's own answer, or label the output on a judged queue (campaign_id, run_ids)",
        )


def refuse_a_preference_of_an_output(read_id: str | None, prefer: str | None, skipped: bool) -> None:
    """:raises ValidationFailedError: A preference or a skip is given of a judged output, which takes its verdict."""
    if read_id is None and (prefer is not None or skipped):
        raise ValidationFailedError(
            "a judged output is one output, labelled by its verdict: it asks no preference and takes no skip",
            remedy="give the verdict, or leave the item and read the next page",
        )


def _source_runs(
    host: EvalHost, scope_id: str, campaign_id: str | None, run_ids: Sequence[str] | None
) -> list[EvalRun]:
    """The runs a judged source holds.

    :raises NotFoundError: No such campaign, or a run named is not stored.
    """
    if campaign_id is not None:
        campaign = host.storage.load_campaign(campaign_id, scope_id)
        if campaign is None:
            raise NotFoundError("campaign", campaign_id, remedy=FIND_CAMPAIGN)
        named: Sequence[str] = campaign.run_ids
    else:
        named = run_ids or ()
    runs: list[EvalRun] = []
    for run_id in dict.fromkeys(named):
        run = host.storage.load_eval_run(run_id, scope_id)
        if run is None:
            raise NotFoundError("run", run_id, remedy="runs_list names this scope's runs")
        runs.append(run)
    return runs


def _criteria(
    host: EvalHost, scope_id: str, runs: Sequence[EvalRun], results: Sequence[EvalResult], named: Sequence[str] | None
) -> dict[str, dict[str, RubricDim]]:
    """Each run's criteria by name, its unit dimensions among them, as its template words them now, else as the scope's
    catalogue does.

    :raises ValidationFailedError: A criterion named is worded for none of the runs.
    """
    judged = {score.dim for result in results for score in result.rubric_scores if score.dim not in RESERVED_DIM_IDS}
    judged |= {dim for result in results for dim in result.unit_scores}
    wanted = set(named) if named is not None else judged
    catalogued: dict[str, RubricDim | None] = {}

    def from_catalogue(name: str) -> RubricDim | None:
        if name not in catalogued:
            found = host.storage.load_active_rubric_dim(name, scope_id)
            catalogued[name] = None if found is None else found.dim
        return catalogued[name]

    templates: dict[str, dict[str, RubricDim]] = {}
    by_run: dict[str, dict[str, RubricDim]] = {}
    for run in runs:
        rubric: dict[str, RubricDim] = {}
        if run.template_id:
            if run.template_id not in templates:
                template = host.storage.load_template(run.template_id, scope_id)
                worded_there = () if template is None else (*template.rubric, *template.unit_rubric)
                templates[run.template_id] = {dim.name: dim for dim in worded_there}
            rubric = templates[run.template_id]
        worded = {name: rubric.get(name) or from_catalogue(name) for name in wanted}
        by_run[run.id] = {name: dim for name, dim in worded.items() if dim is not None}
    unworded = sorted(set(named or ()) - {name for criteria in by_run.values() for name in criteria})
    if unworded:
        raise ValidationFailedError(
            f"neither the runs' templates nor the scope's criteria word {unworded}, so a person has no question",
            remedy=f"name criteria the runs were judged on: {sorted(judged)}",
        )
    return by_run


def _read(host: EvalHost, read_id: str, scope_id: str) -> BlindRead:
    """:raises NotFoundError: No such read. :raises ConflictError: It is closed."""
    read, _ = host.storage.load_blind_read_with_etag(read_id, scope_id)
    if read is None:
        raise NotFoundError("blind read", read_id, remedy=FIND_BLIND_READ)
    if read.closed_at is not None:
        raise ConflictError(
            f"blind read {read_id} was closed at {read.closed_at}, and takes no more answers",
            remedy="draw another read for more labels (blind_read_create)",
        )
    return read


# --- the list ----------------------------------------------------------------------------------------------------


def _judged_population(
    host: EvalHost,
    scope_id: str,
    campaign_id: str | None,
    run_ids: Sequence[str] | None,
    criteria: Sequence[str] | None,
) -> LabelPopulation:
    runs = _source_runs(host, scope_id, campaign_id, run_ids)
    results = host.storage.query_eval_results_by_runs([run.id for run in runs], scope_id, elide=VERBATIM_RESULT_FIELDS)
    by_run = _criteria(host, scope_id, runs, results, criteria)
    evidence = host.storage.load_judge_evidence([result.id for result in results if result.rubric_scores], scope_id)
    # Read only where a unit was judged, so a queue with no unit dimension makes the reads it always made.
    in_units = [result.id for result in results if any(held.units for held in result.unit_scores.values())]
    return label_population(
        results,
        lambda result: by_run.get(result.eval_run_id, {}),
        evidence,
        host.storage.query_calibration_ratings(scope_id),
        scope_id=scope_id,
        unit_evidence=host.storage.load_unit_evidence(in_units, scope_id),
        unit_ratings=host.storage.query_unit_ratings(scope_id) if in_units else (),
    )


def _judged_item(queued: QueuedOutput) -> LabelItem:
    return LabelItem(
        handle=queued.handle,
        kind="single",
        case_material=queued.evidence.case_material,
        outputs=[SheetOutput(slot="A", text=queued.evidence.artifact)],
        criteria=[sheet_criterion(queued.criterion)],
        ask=SheetAsk(verdicts=[queued.criterion.name]),
    )


def label_queue_list(
    host: EvalHost,
    scope_id: str,
    *,
    campaign_id: str | None = None,
    run_ids: Sequence[str] | None = None,
    read_id: str | None = None,
    rater: str | None = None,
    criteria: Sequence[str] | None = None,
    limit: int = 20,
    offset: int = 0,
) -> LabelQueue:
    """A page of the items a person should label next, from one source, each as a blind page shows it.

    :param host: The host whose store holds the source.
    :param scope_id: The caller's scope.
    :param campaign_id: A campaign, whose runs' judged outputs are queued; or None.
    :param run_ids: Runs, whose judged outputs are queued; or None.
    :param read_id: A blind read, whose items are queued in its drawn order; or None.
    :param rater: Of a blind read, whose queue to serve, as their answers name them (``LabelRecorded.rater``): only the items they answered have
        left it, so each person works down the whole drawn order and their answers are a random sample of it. None
        leaves out what anyone answered: with one person labelling it is their own queue, and with several it shares the
        items out, so only the first person's answers are a random sample.
    :param criteria: Of judged outputs, only these criteria, by name; None for every criterion they were judged on.
    :param limit: The most items the page holds.
    :param offset: The first item it holds. A labelled item leaves the queue, so a session reads the first page again
        after each label rather than walking offsets.
    :return: The page.
    :raises ValidationFailedError: Not exactly one source; criteria named of a blind read, or worded for no run; a
        rater named of judged outputs.
    :raises NotFoundError: The campaign, a run or the read is not stored.
    :raises ConflictError: The read is closed.
    """
    refuse_not_one_source(campaign_id, run_ids, read_id)
    refuse_criteria_of_a_read(read_id, criteria)
    if read_id is not None:
        read = _read(host, read_id, scope_id)
        answered = {
            answer.item for answer in read.answers if answer.made_by == "person" and rater in (None, answer.rater)
        }
        sheet = blind_sheet(read, label_keys=False)
        items = [
            LabelItem(
                handle=item.item,
                kind="pair" if len(item.outputs) == 2 else "single",
                case_material=item.case_material,
                outputs=item.outputs,
                criteria=[criterion for criterion in sheet.criteria if criterion.dim in item.ask.verdicts],
                ask=item.ask,
            )
            for item in sheet.items
            if item.item not in answered
        ]
        return _page(
            items,
            limit,
            offset,
            source="blind_read",
            order="drawn_order",
            instructions=SHEET_INSTRUCTIONS,
            measured=None,
            labelled={"person": len(answered)} if answered else {},
            excluded={},
        )
    refuse_a_rater_of_outputs(read_id, rater)
    population = _judged_population(host, scope_id, campaign_id, run_ids, criteria)
    return _page(
        [_judged_item(queued) for queued in population.items],
        limit,
        offset,
        source="judged",
        order="judge_disagreement",
        instructions=LABEL_INSTRUCTIONS,
        measured=sum(1 for queued in population.items if queued.disagreement is not None),
        labelled=population.labelled,
        excluded=population.excluded,
    )


def _page(
    items: Sequence[LabelItem],
    limit: int,
    offset: int,
    *,
    source: Literal["judged", "blind_read"],
    order: Literal["judge_disagreement", "drawn_order"],
    instructions: str,
    measured: int | None,
    labelled: Mapping[LabelledBy, int],
    excluded: Mapping[str, int],
) -> LabelQueue:
    """The page of ``items`` from ``offset``, at most ``limit`` long."""
    shown = list(items[offset : offset + limit])
    following = offset + len(shown)
    return LabelQueue(
        source=source,
        order=order,
        instructions=instructions,
        items=shown,
        total=len(items),
        offset=offset,
        next_offset=following if following < len(items) else None,
        measured=measured,
        labelled=dict(labelled),
        excluded=dict(excluded),
    )


# --- a person's label ----------------------------------------------------------------------------------------------


def _resolved(
    host: EvalHost, scope_id: str, handle: str, campaign_id: str | None, run_ids: Sequence[str] | None
) -> tuple[EvalResult, str, int | None]:
    """The result and criterion a judged item's handle names, within its source, and the unit where it names one.

    :raises ValidationFailedError: The handle is not one the queue gives.
    :raises NotFoundError: The source, or the item within it, is not found.
    """
    _, slash, named = handle.partition("/")
    if not (slash and named):
        raise ValidationFailedError(f"{handle!r} is not a label queue item's handle", remedy=_FIND_ITEM)
    # What the handle may name, whole output first: the name may itself hold a slash or end in a number, so each is
    # settled by the handle the queue would make of it, never by how it reads.
    asked: list[tuple[str, int | None]] = [(named, None)]
    per_unit, of_unit, index = named.rpartition("/")
    # Nine digits at most: no cut holds more units, and a longer run of digits is a caller's noise, never read.
    if of_unit and len(index) < 10 and index.isascii() and index.isdecimal():
        asked.append((per_unit, int(index)))
    runs = _source_runs(host, scope_id, campaign_id, run_ids)
    keys = host.storage.query_eval_result_keys_by_runs([run.id for run in runs], scope_id)
    result_id, dim, unit = next(
        (
            (key.id, dim, unit)
            for dim, unit in asked
            for held in keys.values()
            for key in held
            if label_handle(scope_id, key.id, dim, unit) == handle
        ),
        (None, named, None),
    )
    result = None if result_id is None else host.storage.load_eval_result(result_id, scope_id)
    if result is None:
        raise NotFoundError("label queue item", handle, remedy=_FIND_ITEM)
    return result, dim, unit


def _verdict(result: EvalResult, dim: str, unit: int | None, verdicts: Mapping[str, str]) -> int:
    """The person's score of a single item: its one verdict, ``A/<criterion>``, on the criterion's scale.

    :raises ValidationFailedError: Not exactly that verdict, or an answer its scale does not hold.
    """
    judged = result.judge_score(dim) if unit is None else unit_score(result.unit_scores, dim, unit)
    if set(verdicts) != {f"A/{dim}"} or judged is None:
        raise ValidationFailedError(
            f"this item asks one verdict, keyed 'A/{dim}', and the answer gives {sorted(verdicts) or 'none'}",
            remedy=f"answer verdicts={{'A/{dim}': <answer>}} as the criterion's levels word it",
        )
    score = answer_score(str(verdicts[f"A/{dim}"]).strip().lower(), judged.scale)
    if score is None:
        raise ValidationFailedError(
            f"{verdicts[f'A/{dim}']!r} is not an answer the {judged.scale} scale of {dim!r} holds",
            remedy="answer pass or fail on a pass/fail criterion, 1 to 5 on a 1-5 one",
        )
    return score


class _Label(TypedDict):
    """What a person's label is written with, whichever kind of item it is of."""

    result_id: str
    scope_id: str
    rubric_dim: str
    rater: str
    rater_kind: Literal["person", "agent"]
    score: int
    reason: str
    source: str | None
    collected_by: str | None
    confirmed_draft: ConfirmedDraft | None


def label_queue_rate(
    host: EvalHost,
    scope_id: str,
    *,
    collected_by: str,
    person: str,
    handle: str,
    campaign_id: str | None = None,
    run_ids: Sequence[str] | None = None,
    read_id: str | None = None,
    verdicts: Mapping[str, str] | None = None,
    prefer: BlindPreferenceAnswer | None = None,
    skipped: bool = False,
    reason: str = "",
    draft_by: str | None = None,
) -> LabelRecorded:
    """Record a person's label of one queue item, relayed by a caller the host attests for them.

    :param host: The host whose store holds the source, and whose check attests the person.
    :param scope_id: The caller's scope.
    :param collected_by: The calling identity relaying the label, as the host resolved it.
    :param person: Whose label it is, in the caller's spelling.
    :param handle: The item, as the queue named it.
    :param campaign_id: The source, as the queue was read with it: a campaign; or None.
    :param run_ids: Or runs; or None.
    :param read_id: Or a blind read; or None.
    :param verdicts: A verdict per output and criterion the item asks, keyed ``<slot>/<criterion>``, each as the
        criterion's levels word it.
    :param prefer: Of a pair: the better slot, or tie.
    :param skipped: Of a blind read's item: the person passes on it, which is an answer.
    :param reason: The person's own words, where given.
    :param draft_by: Of a judged output: the model whose drafted label the person confirmed, which records it as a
        confirmed draft, never a person's own label; None for the person's own.
    :return: What it was recorded as.
    :raises EvalServiceError: Status 403: the host supplies no ``attests_person``, or does not attest this caller for
        this person. Nothing is read or written.
    :raises ValidationFailedError: Not exactly one source; the handle is not a queue item's; the answer is not what
        the item asks; a preference, a skip or a confirmed draft where the item takes none.
    :raises NotFoundError: The source, or the item in it, is not found.
    :raises ConflictError: The read is closed; or an agent's rating stands where the confirmed draft would go.
    """
    refuse_not_one_source(campaign_id, run_ids, read_id)
    refuse_a_draft_of_a_read(read_id, draft_by)
    if read_id is not None:
        canonical, _ = record_blind_answer(
            host,
            read_id,
            scope_id,
            collected_by=collected_by,
            person=person,
            item=handle,
            verdicts=verdicts,
            prefer=prefer,
            skipped=skipped,
            reason=reason,
            operation=LABEL_QUEUE_RATE_ACTION,
        )
        log.info("eval.label_queue_rate read=%s item=%s collected_by=%s", read_id, handle, collected_by)
        return LabelRecorded(
            handle=handle, labelled_by="person", recorded="blind_read_answer", rater=canonical, replaced=None
        )
    canonical = attested_person(
        host,
        scope_id=scope_id,
        collected_by=collected_by,
        person=person,
        operation=LABEL_QUEUE_RATE_ACTION,
        what="label",
        unchecked_remedy=_UNCHECKED_REMEDY,
        refused_remedy=_REFUSED_REMEDY,
    )
    refuse_a_preference_of_an_output(read_id, prefer, skipped)
    result, dim, unit = _resolved(host, scope_id, handle, campaign_id, run_ids)
    score = _verdict(result, dim, unit, verdicts or {})
    source = f"label_queue:{campaign_id}" if campaign_id is not None else "label_queue:runs"
    kind: Literal["person", "agent"] = "person" if draft_by is None else "agent"
    label = _Label(
        result_id=result.id,
        scope_id=scope_id,
        rubric_dim=dim,
        rater=canonical,
        rater_kind=kind,
        score=score,
        reason=reason.strip() or _NO_REASON,
        source=source if draft_by is None else None,
        collected_by=collected_by if draft_by is None else None,
        confirmed_draft=(
            None if draft_by is None else ConfirmedDraft(drafted_by=draft_by, collected_by=collected_by, source=source)
        ),
    )
    given = (dim, canonical, kind)
    rating: CalibrationRating | UnitRating
    if unit is None:
        prior = any(
            (held.rubric_dim, held.rater, held.rater_kind) == given
            for held in host.storage.query_calibration_ratings(scope_id, result_id=result.id)
        )
        rating = rate_result(host.storage, **label)
    else:
        prior = any(
            (held.rubric_dim, held.rater, held.rater_kind) == given and held.unit == unit
            for held in host.storage.query_unit_ratings(scope_id, result_id=result.id)
        )
        rating = rate_unit(host.storage, unit=unit, **label)
    return LabelRecorded(
        handle=handle, labelled_by=rating.labelled_by, recorded="rating", rater=canonical, replaced=prior
    )


__all__ = [
    "LABEL_QUEUE_RATE_ACTION",
    "LabelItem",
    "LabelQueue",
    "LabelRecorded",
    "label_queue_list",
    "label_queue_rate",
]
