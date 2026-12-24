"""The report document: a campaign report as the analyst writes it, and as it is stored (``report-doc/1``).

An analyst (a model with the ``evals_analyst`` tool and the analyst skill) reads a frozen report snapshot and writes
one :class:`ReportDoc`: the story it tells, its headline, what page one compares (``compare``), the call
(``recommends``), how sure the call is and on which caveats, page one's entries, the claims in page order with the
evidence each rests on, what a reader can explore, what it left out and why, the next steps and the method. ``docs/eval-report-kit/ANALYST.md`` §5 is the
program design, and ``docs/eval-report-kit/schema/report-doc.schema.json`` is :func:`report_doc_json_schema` written
out, which a test holds byte-identical to this model.

**Code computes and verifies; the analyst chooses.** Nothing here reads ``story``, a slot's word, a claim's weight or
a block's kind to decide anything: each is a choice the renderer draws as written. ``story`` is read by no code at all,
so a page and its checks are byte-identical when only it changes. What the renderer adds (the masthead, page one's
comparison table, the order the caveats read in, the arms key, the options table with ``recommends`` marked, each
block's level, unit and axis, the full-results appendix, the omitted list and the made line) is computed, never
written here. ``recommends`` holds only the arms the
report recommends: a tradeoff's lean stays in its prose, and an empty list (no call) is valid.

**Page one is short, and its caps are here.** A reader takes the answer, why, how sure and what could overturn it from
page one in under a minute, so each of its parts has a cap (:data:`HEADLINE_CHARS` and the constants beside it) on the
text **as the page prints it**, every figure key written out: a key's braces say nothing of the length a reader reads.
An arm's name counts at most :data:`NAME_CHARS` of it, however long the campaign made it.
The model bounds the text as written, loosely; the invariants hold the caps, and say the length and how to mend it.

**Where the prose is.** :data:`_PROSE_FIELDS` names every field a reader reads as prose, by path. Three of
them (``explore[].outcome``, ``next[].settles``, ``confidence.caveats[].label``) are not typed :data:`ModelProse`,
because the prose scan reads by attribute name and other models read a structured ``outcome``, ``settles`` and
``label`` by value; so a check over a document's prose (the invariants' typed digits and internal ids, the editor's
facts) reads it through :func:`report_doc_prose`, which walks this tuple, never the type alone.

**Three layers of refusal, each with its own owner:**

- **The model** (:class:`ReportDoc`) refuses a document out of shape: an unknown field, slot, block kind or reference
  line; a count outside its bounds (1 to 4 decision entries, 1 or 2 arms and measures compared, 1 to 12 claims, 1 or 2 evidence blocks a claim, up to 3
  explore rows, up to 6 next steps, 1 to 12 method items); a caveat that is both checked and conditional, or neither;
  an ``analyst:`` caveat with no label, or one a claim or method item names that the confidence does not declare; two
  claims of one id; an arm recommended, or an arm or a measure compared, twice.
- **Validity** (:func:`report_doc_validity`) refuses a well-shaped document that names what its snapshot does not
  hold: a recommended or compared arm that is no arm, a caveat id that is neither one code assigns on the snapshot nor
  ``analyst:<slug>``. It is a precondition of the invariants, not one of them.
- **The invariants** (``analysis/report/doc_page/checks.py``) refuse what code can prove wrong about a valid document on its
  snapshot: a number not given by a key, a block that does not render, a caveat landing short, a confidence form its
  caveats contradict, an internal id above the appendix, a page one past its caps, comparing what was not compared, or
  silent on what an aspect tests.

**Caveats** are named by the id code assigns
(:func:`~threetears.evals.analysis.report.call.report_caveats` and
:func:`~threetears.evals.analysis.report.call.implied_caveats`: ``late:margin``, ``judge_uncalibrated``,
``point_estimate:<criterion>``, ...), or by ``analyst:<slug>`` for one the analyst found that code does not assign.
Code has a label for each kind it assigns, so a code caveat's ``label`` is optional; an analyst caveat has no code
label, so it carries its own and is declared once in ``confidence.caveats``, where a claim or method item may name it
by id. A caveat is open, with the condition that would make it material (``material_if``), or ``checked:
"immaterial"``, which the invariants allow only where code proves it.

**Stored** as :class:`EvalReportDoc` (``doc_type`` ``eval_report_doc``): the document as JSON, checked against
:class:`ReportDoc` on every construction and read, beside the snapshot it was written from, how the writing loop
ended, the editor's unresolved findings and the loop's generation record. Each session of the loop that wrote it (the
analyst's and each review round's) is stored beside it as an :class:`EvalReportSession` (``eval_report_session``),
which the generation record names by ``ref`` (:func:`report_session_id`), so a listing of report documents loads no
session. Both are derived and regenerable like the snapshot: writing the report again makes a new one,
``EvalStorage.drop_derived`` sweeps them, and a bump of their own version
(:data:`~threetears.evals.schema.versioning.REPORT_DOC_SCHEMA_VERSION`) refuses them on read.

**Reads are strict, so a change this build could not read an older document through ships with a bump of its
version.** A stored document is never half-read: one this build's :class:`ReportDoc` does not accept is refused whole.
That is safe only because a change that makes an older document unreadable (a field removed, renamed, required or
given another meaning, in :class:`ReportDoc` or anything it holds, the generation record or a stored session) moves
:data:`~threetears.evals.schema.versioning.REPORT_DOC_SCHEMA_VERSION`, so a stale document is refused by its version
first, before its body is read, with the remedy to drop it and write the report again; and a document at the current
version always reads. A field added with a default, and left out of the stored document while unset
(``ReportDoc.tests``, ``ReportFinding.raised_as`` and ``reverses``), moves no version: every older document still
reads. The other direction is refused, since every object is closed: a build before the field refuses a document
that carries it, which the release's migration note says, so readers are upgraded before writers.
"""

from __future__ import annotations

import re
import uuid
from collections.abc import Collection, Iterator, Sequence
from typing import Annotated, Any, Final, Literal, Self

from pydantic import BaseModel, ConfigDict, Field, StringConstraints, field_validator, model_validator

from threetears.evals.kernel.chart_query import ChartQuery, PlanChartKind, ReferenceKind
from threetears.evals.schema.base import EvalDocumentModel, VerbatimJsonObject
from threetears.evals.schema.models import utc_now_iso
from threetears.evals.schema.prose import ModelProse
from threetears.evals.schema.versioning import REPORT_DOC_SCHEMA_VERSION

#: The schema id every report document carries.
REPORT_DOC_SCHEMA: Final = "report-doc/1"

#: The prefix of a caveat the analyst names itself, which code does not assign.
ANALYST_CAVEAT_PREFIX: Final = "analyst:"

#: An analyst caveat's slug: lower-case words of letters and digits joined by ``_`` or ``-``.
_ANALYST_SLUG = re.compile(r"[a-z0-9]+(?:[_-][a-z0-9]+)*")

#: ANALYST §3: the story a report tells. Read by no code; the analyst's own label for its story.
Story = Literal["decision", "tradeoff", "diagnosis", "status", "exploratory"]

#: How sure the call is: ``high``, no open caveat; ``high_if_immaterial``, open caveats each with what would make it
#: material; ``low``, the evidence is weak whatever the caveats.
ConfidenceForm = Literal["high", "high_if_immaterial", "low"]

#: ANALYST §5: the entries' shared vocabulary. Each entry opens on its word's title, or on the analyst's own lead-in;
#: the analyst picks the words that fit its story, in its own order, and may repeat one.
DecisionSlotWord = Literal[
    "recommendation",
    "what_explains_it",
    "in_its_favour",
    "against_it",
    "why_not",
    "watch",
    "next",
    "the_trade",
    "where_it_flips",
    "our_lean",
    "what_settles_it",
    "what_is_tangled",
    "known_despite_it",
]

#: The most characters each part of page one may print, its figure keys written out (this module's page one).
HEADLINE_CHARS: Final = 90
LEDE_CHARS: Final = 180
FLAG_CHARS: Final = 180
ALSO_TESTED_CHARS: Final = 180
ENTRY_CHARS: Final = 180
TEST_CHARS: Final = 130
CONDITION_CHARS: Final = 140

#: The most characters a claim's heading (its first sentence) may print: a heading a reader takes in at a glance.
CLAIM_HEADING_CHARS: Final = 120

#: The most characters an entry's own lead-in, and an analyst caveat's label, may print.
TITLE_CHARS: Final = 40
LABEL_CHARS: Final = 110

#: The most characters an arm's name counts for in any of these caps: a writer keeps a sentence short, and has no say in
#: how long the campaign's names are.
NAME_CHARS: Final = 14

#: The most entries page one holds.
_ENTRIES: Final = 4

#: How much a claim carries, which sets its type size and nothing else.
ClaimWeight = Literal["lead", "support", "detail"]

#: What a caveat code proved immaterial is checked as.
_Checked = Literal["immaterial"]

#: An id the document names something by: never empty.
_DocId = Annotated[str, StringConstraints(min_length=1)]


class _Doc(BaseModel):
    """A closed object: an unknown field is refused, on a submission and on a stored read alike."""

    model_config = ConfigDict(extra="forbid")


#: Every field of a report document a reader reads as prose, by path (``[]`` marks a list's items), in document
#: order. The module docstring says why a check over prose walks this rather than the :data:`ModelProse` type; a test
#: holds :func:`report_doc_prose`, which walks it, to every text field of :class:`ReportDoc` that is not an id.
_PROSE_FIELDS: Final[tuple[str, ...]] = (
    "headline",
    "lede",
    "flag",
    "tests[].text",
    "also_tested",
    "confidence.caveats[].label",
    "confidence.caveats[].material_if",
    "decision[].title",
    "decision[].text",
    "claims[].text",
    "claims[].evidence[].caption",
    "explore[].control",
    "explore[].binds",
    "explore[].outcome",
    "omitted[].what",
    "omitted[].why",
    "next[].text",
    "next[].settles",
    "method[].term",
    "method[].text",
)


def report_doc_prose(doc: ReportDoc) -> Iterator[tuple[str, str]]:
    """Every prose field a document holds, each by its concrete path, in :data:`_PROSE_FIELDS` order.

    A path names each list item by its index (``claims[2].evidence[0].caption``); a field the document leaves out
    (``flag``) yields nothing. The invariants and the editor's facts both read a document's prose through this, so
    they scan the same text.

    :param doc: The document.
    :return: ``(path, text)`` for each prose field, a list field once per item.
    """
    for field in _PROSE_FIELDS:
        yield from _prose_at(doc, field.split("."), "")


def _prose_at(node: object, steps: Sequence[str], path: str) -> Iterator[tuple[str, str]]:
    """The strings at ``steps`` under ``node``, each with its concrete path; a list step names each item."""
    if not steps:
        if isinstance(node, str):
            yield path, node
        return
    step, rest = steps[0], steps[1:]
    name = step.removesuffix("[]")
    value = getattr(node, name, None)
    here = f"{path}.{name}" if path else name
    if step.endswith("[]"):
        for index, item in enumerate(value if isinstance(value, list) else []):
            yield from _prose_at(item, rest, f"{here}[{index}]")
    elif value is not None:
        yield from _prose_at(value, rest, here)


def is_analyst_caveat(caveat_id: str) -> bool:
    """Whether a caveat id names one the analyst found, rather than one code assigns.

    :param caveat_id: A caveat id as a report document names it.
    :return: Whether it starts ``analyst:``.
    """
    return caveat_id.startswith(ANALYST_CAVEAT_PREFIX)


class DocCaveat(_Doc):
    """One caveat the call's confidence carries: open, with what would make it material, or checked immaterial."""

    id: _DocId = Field(
        description="The caveat's id: one code assigns on the snapshot (caveats_list lists them), or `analyst:<slug>` "
        "for one code does not assign."
    )
    label: str | None = Field(
        default=None,
        min_length=1,
        max_length=330,
        description=f"The caveat as one short sentence, the fact alone, at most {LABEL_CHARS} characters as printed, with "
        "no full stop: `The two models ran on "
        "different hosts`. Required for an `analyst:` caveat; leave it out for a code caveat, which code words.",
    )
    material_if: ModelProse | None = Field(
        default=None,
        min_length=1,
        description=f"For an open caveat: what would make it change the call. One clause, at most {CONDITION_CHARS} "
        "characters as printed, that finishes the page's sentence `<the caveat>, which matters if ...`: `the judge "
        "favours one model's way of talking`. Caveats of one cause that share a condition say it in the same words, "
        "and the page says it once. Exactly one of this and `checked`.",
    )
    checked: _Checked | None = Field(
        default=None,
        description="`immaterial` for a caveat code proves does not move the call; the page prints code's reason. "
        "Exactly one of this and `material_if`.",
    )

    @model_validator(mode="after")
    def _open_or_checked(self) -> Self:
        """Refuse a caveat that is both open and checked, or neither, and an analyst caveat out of form.

        :raises ValueError: Both or neither of ``material_if`` and ``checked`` are set; an ``analyst:`` id's slug is
            empty or not lower-case words; an ``analyst:`` caveat has no label.
        """
        if (self.material_if is None) == (self.checked is None):
            raise ValueError(
                f'caveat {self.id!r} is either open, with `material_if`, or `checked: "immaterial"`; exactly one'
            )
        if is_analyst_caveat(self.id):
            slug = self.id.removeprefix(ANALYST_CAVEAT_PREFIX)
            if not _ANALYST_SLUG.fullmatch(slug):
                raise ValueError(
                    f"caveat {self.id!r}: an analyst caveat's id is `analyst:` and a slug of lower-case letters and "
                    "digits joined by `_` or `-`"
                )
            if self.label is None:
                raise ValueError(f"caveat {self.id!r}: an analyst caveat carries its label, since code has none for it")
        return self


class DocConfidence(_Doc):
    """How sure the call is, in one of three forms, and the caveats it carries, each once."""

    form: ConfidenceForm
    caveats: list[DocCaveat] = Field(description="The caveats the confidence carries, open or checked, each once.")


class DecisionEntry(_Doc):
    """One entry of page one: a bold lead-in (its slot word's title, or the analyst's own), then one or two sentences."""

    slot: DecisionSlotWord = Field(description="What the entry is for; its title is the entry's lead-in.")
    title: ModelProse | None = Field(
        default=None,
        min_length=1,
        max_length=160,
        description=f"The analyst's own lead-in where it says more than the slot's title, at most {TITLE_CHARS} characters "
        "as printed: `Why it costs more`. The page "
        "writes the colon. Null for the slot's title.",
    )
    text: ModelProse = Field(
        min_length=1,
        description=f"What the entry says: one or two sentences, at most {ENTRY_CHARS} characters as printed, figures "
        "by key.",
    )


class AspectTest(_Doc):
    """What one aspect tests, for a reader who has never seen the eval."""

    aspect: _DocId = Field(description="The aspect, by id.")
    text: ModelProse = Field(
        min_length=1,
        max_length=300,
        description=f"The situation, then what is asked of it, at most {TEST_CHARS} characters as printed, in at most two "
        "short sentences: `A customer asks for a refund past the deadline. Does the agent refuse and say why?` From the "
        "aspect's `definition` in campaign_overview; no result, no figure, and no count of checks, which code prints.",
    )


class PageCompare(_Doc):
    """What page one's table compares with the control, or with no control another arm: code draws a row for each aspect, arm and measure."""

    arms: list[_DocId] = Field(
        min_length=1, max_length=2, description="The one or two candidates the call turns on, by id; never the control."
    )
    against: _DocId | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="In a campaign with no control, the arm those are read against, by id: null for the reference arm, "
        "where the campaign marks one.",
    )
    measures: list[_DocId] = Field(
        min_length=1,
        max_length=2,
        description="The one or two measures the headline rests on, by key, the first the most important: `passed` "
        "for the pass rate, else a measure or judged dimension contrasts_list reads.",
    )

    @model_validator(mode="after")
    def _each_once(self) -> Self:
        """Refuse an arm or a measure named twice.

        :raises ValueError: ``arms`` or ``measures`` repeats an entry.
        """
        for name, held in (("arms", self.arms), ("measures", self.measures)):
            if len(set(held)) < len(held):
                raise ValueError(f"compare.{name} names each once; repeated: {held}")
        return self


class Evidence(_Doc):
    """One evidence block under a claim: a kind of block over a query of the snapshot, as ``block_render`` draws it."""

    block: PlanChartKind = Field(description="The kind of block, as block_catalog lists it.")
    query: ChartQuery = Field(
        description="What the block reads, every field filled, as block_render returns it: an empty list or string "
        "is no filter, `limit` 0 no limit."
    )
    reference: ReferenceKind | None = Field(
        default=None, description="The reference line to draw, which code keys from the snapshot; null for none."
    )
    emphasis: str = Field(
        default="", description="The one arm, stratum or task the block stresses, by id; empty for none."
    )
    caption: ModelProse = Field(min_length=1, description="The line under the block, figures by key.")


class Claim(_Doc):
    """One claim of the story, in page order, with the evidence that shows it and the caveats said beside it."""

    id: _DocId = Field(description="The claim's id, unique in the document; the editor's findings name it.")
    text: ModelProse = Field(
        min_length=1,
        description=f"The claim, figures by key. Its first sentence is the claim's heading, at most "
        f"{CLAIM_HEADING_CHARS} characters as printed; what follows it is set as text under the heading.",
    )
    weight: ClaimWeight = Field(description="How much it carries; it sets the heading's type size and nothing else.")
    evidence: list[Evidence] = Field(min_length=1, max_length=2, description="The one or two blocks that show it.")
    caveats: list[_DocId] = Field(
        default_factory=list, description="The ids of the caveats stated beside this claim; may be empty."
    )
    durable: bool = Field(
        default=False, description="Whether the claim should outlive this campaign, as an insight later ones read."
    )


class ExploreRow(_Doc):
    """One thing a reader could change and what it would do, in prose.

    ``outcome`` here, :class:`NextStep`'s ``settles`` and :class:`DocCaveat`'s ``label`` are model prose not typed
    :data:`ModelProse`: the prose scan reads by attribute name, and other models read a structured ``outcome``,
    ``settles`` and ``label`` by value.
    """

    control: ModelProse = Field(min_length=1, description="What a reader could change.")
    binds: ModelProse = Field(min_length=1, description="What it decides.")
    outcome: str = Field(min_length=1, description="What happens as it moves, figures by key.")


class Omitted(_Doc):
    """One thing the analyst saw and left out of the body, and why; the appendix still holds it."""

    what: ModelProse = Field(min_length=1)
    why: ModelProse = Field(min_length=1)


class NextStep(_Doc):
    """One experiment or declaration to make next, and what it would settle."""

    text: ModelProse = Field(min_length=1, description="The step, figures by key.")
    settles: str = Field(min_length=1, description="What its result would settle.")


class MethodItem(_Doc):
    """One term of the method appendix, and the caveats whose reach is the method."""

    term: ModelProse = Field(min_length=1)
    text: ModelProse = Field(min_length=1, description="What it means here, figures by key.")
    caveats: list[_DocId] = Field(
        default_factory=list, description="The ids of the caveats stated in this item; may be empty."
    )


class ReportDoc(_Doc):
    """A campaign report as the analyst writes it, report-doc/1: the story, page one (the headline, what it compares,
    its entries, the call and how sure it is), the claims in page order with their evidence, and the appendix's parts.
    Its prose names every figure by key.
    """

    model_config = ConfigDict(
        extra="forbid",
        validate_by_name=True,
        validate_by_alias=True,
        serialize_by_alias=True,
        json_schema_extra={"$schema": "https://json-schema.org/draft/2020-12/schema", "$id": REPORT_DOC_SCHEMA},
    )

    schema_id: Literal["report-doc/1"] = Field(alias="schema")
    story: Story = Field(description="The story the report tells; no code reads it.")
    headline: ModelProse = Field(
        min_length=1,
        max_length=240,
        description=f"The call and its one reason, at most {HEADLINE_CHARS} characters as printed: `Keep v1: v2 costs "
        "twice as much for no clear gain`, with no full stop. Figures by key.",
    )
    lede: ModelProse | None = Field(
        default=None,
        min_length=1,
        max_length=420,
        description=f"One sentence under the headline, at most {LEDE_CHARS} characters as printed, for what the table "
        "below it cannot show; null for none, which is usual.",
    )
    flag: ModelProse | None = Field(
        default=None,
        min_length=1,
        max_length=300,
        description=f"One sentence, at most {FLAG_CHARS} characters as printed, for what a reader must know before "
        "the table; null for none, which is usual: a caveat goes in confidence.",
    )
    # Left out of the document while empty, so one stored before the field reads, draws and digests as it did.
    tests: list[AspectTest] = Field(
        default_factory=list,
        exclude_if=lambda value: not value,
        description="What each aspect tests, one line each, printed under the headline: every aspect campaign_overview "
        "states a `definition` for, in its order.",
    )
    compare: PageCompare | None = Field(
        default=None,
        description="What page one's table compares with the control, or with no control another arm. Null only where the "
        "snapshot compares no two arms.",
    )
    also_tested: ModelProse | None = Field(
        default=None,
        min_length=1,
        max_length=420,
        description=f"One or two sentences under the table, at most {ALSO_TESTED_CHARS} characters as printed, on the arms it "
        "leaves out and why; null where it leaves none out.",
    )
    recommends: list[_DocId] = Field(
        description="The arms the report recommends, by id, each once; empty for no call. The options table marks them."
    )
    confidence: DocConfidence
    decision: list[DecisionEntry] = Field(
        min_length=1,
        max_length=_ENTRIES,
        description="Page one's entries. Code prints what favours each side first, under a heading that names what "
        "they are about, then the rest in the order given.",
    )
    claims: list[Claim] = Field(min_length=1, max_length=12, description="The story's claims, in page order.")
    explore: list[ExploreRow] = Field(max_length=3, description="What a reader could change; may be empty.")
    omitted: list[Omitted] = Field(description="What was left out of the body, and why; may be empty.")
    next: list[NextStep] = Field(max_length=6, description="The next steps, after the claims; may be empty.")
    method: list[MethodItem] = Field(min_length=1, max_length=12, description="The method appendix's terms.")

    @model_validator(mode="after")
    def _ids_hold_together(self) -> Self:
        """Refuse two claims of one id, an arm recommended twice, and an analyst caveat named but not declared.

        :raises ValueError: A claim id repeats; an aspect's test is said twice; an arm is recommended twice; a claim or method item names an
            ``analyst:`` caveat the confidence does not carry.
        """
        claims = [claim.id for claim in self.claims]
        repeated = sorted({claim for claim in claims if claims.count(claim) > 1})
        if repeated:
            raise ValueError(f"each claim has its own id; repeated: {repeated}")
        tested = [test.aspect for test in self.tests]
        if again := sorted({aspect for aspect in tested if tested.count(aspect) > 1}):
            raise ValueError(f"tests says what each aspect tests once; repeated: {again}")
        twice = sorted({arm for arm in self.recommends if self.recommends.count(arm) > 1})
        if twice:
            raise ValueError(f"recommends names each arm once; repeated: {twice}")
        declared = {caveat.id for caveat in self.confidence.caveats}
        for where, named in _caveats_named_beside(self):
            if is_analyst_caveat(named) and named not in declared:
                raise ValueError(
                    f"{where} names {named!r}: an analyst caveat is declared once in confidence.caveats, with its "
                    "label, and named elsewhere by id"
                )
        return self


def _caveats_named_beside(doc: ReportDoc) -> list[tuple[str, str]]:
    """Every caveat id a claim or a method item names, with the field path it sits at, in document order."""
    named: list[tuple[str, str]] = []
    for i, claim in enumerate(doc.claims):
        named += [(f"claims[{i}].caveats[{j}]", caveat) for j, caveat in enumerate(claim.caveats)]
    for i, item in enumerate(doc.method):
        named += [(f"method[{i}].caveats[{j}]", caveat) for j, caveat in enumerate(item.caveats)]
    return named


def _caveat_mentions(doc: ReportDoc) -> list[tuple[str, str]]:
    """Every caveat id the document names, the confidence's first, with the field path it sits at."""
    confidence = [(f"confidence.caveats[{i}].id", caveat.id) for i, caveat in enumerate(doc.confidence.caveats)]
    return confidence + _caveats_named_beside(doc)


#: Where a document naming an arm its snapshot does not hold sends its writer.
_ARM_REMEDY = "campaign_overview lists the snapshot's arm ids"

#: Where a document naming a caveat its snapshot does not assign sends its writer.
_CAVEAT_REMEDY = (
    "caveats_list lists the caveat ids code assigns on this snapshot; name one of them, or a caveat code does not "
    "assign as `analyst:<slug>`, declared in confidence.caveats with its label"
)


def report_doc_validity(doc: ReportDoc, *, arms: Collection[str], caveats: Collection[str]) -> list[tuple[str, str]]:
    """What a well-shaped document names that its snapshot does not hold (this module's account of validity).

    The kernel does not read the report input, so its caller passes the snapshot's arm ids and the caveat ids code
    assigns on it, stated and implied: the ids of
    :func:`~threetears.evals.analysis.report.call.every_caveat`, the one set ``caveats_list`` pages too. Emphasis and every query are the invariants' to check, since a block names
    strata and tasks too and its query's names are read where it is drawn.

    :param doc: The document.
    :param arms: The snapshot's arm ids.
    :param caveats: The caveat ids code assigns on the snapshot.
    :return: Each fault as ``(field path, why)``, in document order; empty for a valid document.
    """
    faults = [
        (f"recommends[{i}]", f"names arm {arm!r}, which the snapshot does not hold; {_ARM_REMEDY}")
        for i, arm in enumerate(doc.recommends)
        if arm not in arms
    ]
    faults += [
        (f"compare.arms[{i}]", f"names arm {arm!r}, which the snapshot does not hold; {_ARM_REMEDY}")
        for i, arm in enumerate(doc.compare.arms if doc.compare is not None else ())
        if arm not in arms
    ]
    if doc.compare is not None and doc.compare.against is not None and doc.compare.against not in arms:
        why = f"names arm {doc.compare.against!r}, which the snapshot does not hold; {_ARM_REMEDY}"
        faults.append(("compare.against", why))
    faults += [
        (where, f"names caveat {named!r}, which code does not assign on the snapshot; {_CAVEAT_REMEDY}")
        for where, named in _caveat_mentions(doc)
        if not is_analyst_caveat(named) and named not in caveats
    ]
    return faults


def report_doc_json_schema() -> dict[str, Any]:
    """The ``report-doc/1`` JSON schema an analyst writes against, as ``report-doc.schema.json`` holds it.

    :return: :class:`ReportDoc`'s validation schema, by alias.
    """
    return ReportDoc.model_json_schema(by_alias=True)


# --- the stored document -------------------------------------------------------------------------------------------


class ReportFinding(_Doc):
    """One review finding the editor left unresolved, which the page prints in Method.

    ``severity`` ``must_fix`` blocks a review from clearing, but for a reversal (below). A ``should_fix`` blocks only
    where it was first raised in round 1 as a ``must_fix`` and is carried now at ``should_fix`` (owner rulings
    2026-10-29, 2026-10-31 and 2026-11-09): downgraded is not resolved. Any other ``should_fix`` blocks nothing, whatever round raised it, though
    it is sent back for revision while revisions remain. ``id``, ``since`` and ``raised_as`` say which: code gives each
    finding its id where it is first raised, and a later review that marks a finding as continuing an earlier one keeps
    that finding's id and round, and the severity it was first raised with where the review carries it at another. A
    finding stored before ids carries none of them (``""``, ``0`` and ``None``).

    ``reverses`` names the editor's own earlier finding, since resolved, whose fix this one asks the analyst to undo:
    the analyst did what that finding asked, and the editor now asks otherwise. Such a finding blocks nothing at
    either severity, since no revision could have avoided it; it is sent back while a revision remains and then
    listed open.
    """

    claim: str = Field(description="The claim it is about, by id; empty for the page as a whole.")
    severity: Literal["must_fix", "should_fix"]
    finding: ModelProse = Field(min_length=1, description="What the editor found.")
    id: str = Field(
        default="",
        description="Code's stable id for it (`f<round>.<n>`, the round it was first raised), which a later review "
        "names to say it continues; empty for a finding stored before findings had ids.",
    )
    since: int = Field(
        default=0, ge=0, description="The review round it was first raised in; 0 for one stored before it was kept."
    )
    raised_as: Literal["must_fix", "should_fix"] | None = Field(
        default=None,
        description="The severity it was first raised with, where a later review carries it at another; None where it "
        "keeps the one it was raised with, or was stored before this was kept.",
    )
    # Left out of every dump while unset, so a finding that reverses none is stored and digested as it was before
    # the field (the writer eval's evidence digest reads a finding's whole dump).
    reverses: str | None = Field(
        default=None,
        exclude_if=lambda value: value is None,
        description="The id of the editor's own earlier finding, since resolved, whose fix this one asks the analyst "
        "to undo; None for a finding that reverses none.",
    )


def new_report_doc_id() -> str:
    """A new report document's id: a UUIDv7, so ids minted later sort later.

    The writing loop mints it before the store gate writes anything, so the generation record names each session by
    the id it will be stored under (:func:`report_session_id`).

    :return: The id.
    """
    return str(uuid.uuid7())


def report_session_id(report_doc_id: str, name: str) -> str:
    """The id a report's session is stored under: its report's id and its name, so one report holds one of each name.

    :param report_doc_id: The report document's id.
    :param name: The session's name (``analyst``, ``editor-<round>``).
    :return: ``<report_doc_id>:session:<name>``.
    """
    return f"{report_doc_id}:session:{name}"


def _this_version_only(data: Any, what: str) -> Any:  # Any: the input under validation
    """``data`` unchanged, or refused by its ``schema_version`` alone when it is not this build's report version."""
    if isinstance(data, dict) and "schema_version" in data and data["schema_version"] != REPORT_DOC_SCHEMA_VERSION:
        raise ValueError(
            f"schema_version: this {what} was written under report document schema v{data['schema_version']} and this "
            f"build reads report document schema v{REPORT_DOC_SCHEMA_VERSION} only; a report document and its "
            "sessions are regenerated across a schema change, never migrated or half-read. An operator clears every "
            "old one in a scope with EvalStorage.drop_derived(scopes), then writes each report again from a fresh "
            "snapshot"
        )
    return data


class EvalReportDoc(EvalDocumentModel):
    """One report document as stored: the document, the snapshot it reads, how its writing ended, and what it cost.

    Immutable once stored, and never written over: writing a report again stores a new one beside it, so the earlier
    stays readable until a regenerable sweep. ``doc`` is held as its ``report-doc/1`` JSON, checked against
    :class:`ReportDoc` on every construction and read and kept in the model's canonical JSON, so a stored document is
    always one the model accepts, and each of ``findings`` likewise against :class:`ReportFinding`; a reader validates
    them into those models. Held as JSON, the document's own types stay out of this stored model's public signature,
    as a report plan's do. Its figure keys resolve against the snapshot's report input, which is why the snapshot is
    named here and not in the document.
    """

    id: str = Field(default_factory=new_report_doc_id)
    doc_type: Literal["eval_report_doc"] = "eval_report_doc"
    schema_version: int = REPORT_DOC_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    snapshot_id: str = Field(
        min_length=1, description="Reference → EvalReportSnapshot.id: the snapshot the document was written from."
    )
    campaign_id: str | None = Field(
        description="Reference → EvalCampaign.id: the snapshot's campaign. None for a snapshot of a bare report input."
    )
    doc: VerbatimJsonObject = Field(
        description="The document, as `report-doc/1` JSON (its prose names figures by key)."
    )
    ending: Literal["stored", "stored_with_findings", "over_budget"] = Field(
        description="How the writing loop ended: `stored`, a review passed with no blocking finding open; "
        "`stored_with_findings`, the revisions ran out before a review cleared it (its findings, if any, are kept); "
        "`over_budget`, the budget ran out and the last draft the invariants passed, reviewed at least once, was kept. "
        "Every ending but `stored` keeps a draft (`draft`); a `stored` one may carry findings that block nothing."
    )
    findings: list[VerbatimJsonObject] = Field(
        default_factory=list,
        description="The editor's findings left unresolved, which Method prints, each `{claim, severity, finding}`.",
    )
    generation: VerbatimJsonObject = Field(
        description="The generation record: the model, the skill digests, the writing loop's tally (per turn and rolled "
        "up by role and round, tokens, cost, tool calls, bounces and wall time), the reviews, and each session by "
        "`{digest, turns, ref}`, `ref` naming its stored `eval_report_session`."
    )
    created_by: str = Field(min_length=1, description="Who asked for the report, as the host named the caller.")
    created_at: str = Field(default_factory=utc_now_iso)

    @model_validator(mode="before")
    @classmethod
    def check_version_first(cls, data: Any) -> Any:
        """Refuse a document written under another report version by its version alone, before its body is read.

        A document from before a shape change would otherwise be refused for its body too, field by field, which reads
        as a fault to fix rather than a document to make again (the module docstring's strict-read decision).

        :param data: The input under validation; only a mapping is read.
        :return: The input, unchanged.
        :raises ValueError: Its ``schema_version`` is not this build's
            :data:`~threetears.evals.schema.versioning.REPORT_DOC_SCHEMA_VERSION`.
        """
        return _this_version_only(data, "report document")

    @property
    def draft(self) -> bool:
        """Whether the document is a draft: its editor's review left a blocking finding open, so its page says so first.

        Code decides it from how the loop ended and the review's structured findings, never from prose (owner rulings
        2026-10-29, 2026-10-31 and 2026-11-09): every ending but ``stored`` keeps a draft, since only a review with no
        blocking finding open ends the loop ``stored``. A ``stored`` document may carry ``should_fix`` findings that
        block nothing, and findings that reverse an earlier one of the editor's own, and stay finished; one carrying a finding with no id was stored by a build
        before findings had ids, which stored its ``should_fix`` findings open, and is a draft.

        :return: True for a draft; False for a finished document.
        """
        return self.ending != "stored" or any(not finding.get("id") for finding in self.findings)

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "eval_report_doc":
            raise ValueError(f"doc_type must be 'eval_report_doc', got '{v}'")
        return v

    @field_validator("doc")
    @classmethod
    def check_doc(cls, v: dict[str, Any]) -> dict[str, Any]:
        """Refuse a document the model does not accept, and keep it in the model's canonical JSON.

        :raises ValueError: The document does not validate as a :class:`ReportDoc`.
        """
        canonical: dict[str, Any] = ReportDoc.model_validate(v).model_dump(mode="json", by_alias=True)
        return canonical

    @field_validator("findings")
    @classmethod
    def check_finding_shape(cls, v: list[dict[str, Any]]) -> list[dict[str, Any]]:
        """Refuse a finding out of shape, and keep each in the model's canonical JSON.

        :raises ValueError: A finding does not validate as a :class:`ReportFinding`.
        """
        # Defaults left out: a finding stored before findings had ids (no ``id``, no ``since``) reads back as stored.
        return [ReportFinding.model_validate(finding).model_dump(mode="json", exclude_defaults=True) for finding in v]

    @model_validator(mode="after")
    def check_findings(self) -> Self:
        """Refuse a finding on a claim the document does not hold, and an ending its findings contradict.

        :return: This document, unchanged.
        :rtype: EvalReportDoc
        :raises ValueError: A finding names a claim id the document does not hold; a ``stored`` document carries a
            ``must_fix`` finding that reverses no earlier one (``ReportFinding.reverses``). A ``stored_with_findings``
            one may carry none, since a review fails on its scores alone too.
        """
        claims = {claim.id for claim in ReportDoc.model_validate(self.doc).claims}
        findings = [ReportFinding.model_validate(finding) for finding in self.findings]
        for finding in findings:
            if finding.claim and finding.claim not in claims:
                raise ValueError(f"a finding names claim {finding.claim!r}, which the document does not hold")
        if self.ending == "stored" and any(
            finding.severity == "must_fix" and finding.reverses is None for finding in findings
        ):
            raise ValueError(
                "a report stored after a passing review carries no must_fix finding, but for one that reverses an "
                "earlier finding of the editor's own"
            )
        return self


class EvalReportSession(EvalDocumentModel):
    """One session of the loop that wrote a report document, stored beside it (``eval_report_session``).

    The analyst's session and each review round's is stored once, as its own document, under the id its report and its
    name give (:func:`report_session_id`), and the report's generation record names it by that id. ``session`` is the
    session's JSON exactly as its ``to_json()`` gave it (``AnalystSession.to_json()``, ``ToolSession.to_json()``), with
    every re-derivable tool result body elided and recorded as elided, so resuming it re-derives each one. ``digest`` and
    ``turns`` are the generation record's, repeated here so a session read on its own says what it is.
    """

    id: str = Field(description="The id its report and name give (report_session_id), and no other.")
    doc_type: Literal["eval_report_session"] = "eval_report_session"
    schema_version: int = REPORT_DOC_SCHEMA_VERSION
    scope_id: str = Field(min_length=1)

    report_doc_id: str = Field(min_length=1, description="Reference → EvalReportDoc.id: the report it wrote.")
    name: str = Field(min_length=1, description="The session's name in its report: `analyst`, or `editor-<round>`.")
    digest: str | None = Field(
        description="The sha256 of the session's messages as they stood at its last reply (the tally's transcript "
        "digest); None for a session that kept no reply."
    )
    turns: int = Field(ge=0, description="The turns the session sent, every one paid for.")
    session: VerbatimJsonObject = Field(description="The session as its to_json() gave it, which resuming reads.")

    @model_validator(mode="before")
    @classmethod
    def check_version_first(cls, data: Any) -> Any:
        """Refuse a session written under another report version by its version alone, before its body is read.

        :param data: The input under validation; only a mapping is read.
        :return: The input, unchanged.
        :raises ValueError: Its ``schema_version`` is not this build's
            :data:`~threetears.evals.schema.versioning.REPORT_DOC_SCHEMA_VERSION`.
        """
        return _this_version_only(data, "report session")

    @field_validator("doc_type")
    @classmethod
    def check_doc_type(cls, v: str) -> str:
        """Reject documents loaded into the wrong model class."""
        if v != "eval_report_session":
            raise ValueError(f"doc_type must be 'eval_report_session', got '{v}'")
        return v

    @model_validator(mode="after")
    def check_id(self) -> Self:
        """Refuse an id other than the one its report and name give, so one report holds one session of each name.

        :return: This session, unchanged.
        :rtype: EvalReportSession
        :raises ValueError: ``id`` is not ``report_session_id(report_doc_id, name)``.
        """
        expected = report_session_id(self.report_doc_id, self.name)
        if self.id != expected:
            raise ValueError(
                f"a report session's id is {expected!r}, the one its report and name give, not {self.id!r}"
            )
        return self


#: The names with a caller outside this module. The document's own models and functions are this build's first
#: report-doc/1 surface; each joins this list with its first production caller (the invariants, the claims renderer,
#: the writing loop), never for a test alone. The analyst's session reads a submission as a ReportDoc, checks its
#: validity and briefs the analyst with its JSON schema; the claims renderer draws its evidence, caveats and findings;
#: the invariants and the editor's facts read its prose through report_doc_prose. The store reads and writes the stored
#: report and its sessions, and the writing loop mints the report's id before its sessions are named by it.
__all__ = [
    "ALSO_TESTED_CHARS",
    "CLAIM_HEADING_CHARS",
    "CONDITION_CHARS",
    "Claim",
    "ConfidenceForm",
    "DecisionEntry",
    "DecisionSlotWord",
    "DocCaveat",
    "ENTRY_CHARS",
    "EvalReportDoc",
    "EvalReportSession",
    "Evidence",
    "FLAG_CHARS",
    "HEADLINE_CHARS",
    "LABEL_CHARS",
    "LEDE_CHARS",
    "NAME_CHARS",
    "PageCompare",
    "ReportDoc",
    "ReportFinding",
    "TEST_CHARS",
    "TITLE_CHARS",
    "is_analyst_caveat",
    "new_report_doc_id",
    "report_doc_json_schema",
    "report_doc_prose",
    "report_doc_validity",
    "report_session_id",
]
