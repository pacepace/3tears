"""What each stored document type is: where it comes from, whether it is kept, and what it suppresses.

The engine stores every document type it keeps through one :class:`~threetears.evals.schema.store_port.DocumentStore`,
and three questions about each one decide how it may be kept: **where it comes from** (an input a run reads as given,
a record of what happened, or a document computed from other stored documents), **whether a later release reads it**
(kept, until a core baseline reset deletes it; durable, read forever and upgraded across durable versions; or
regenerable, refused after a change to its format and made again), and, for a tombstone, **which type it
suppresses**. :data:`DOC_TYPE_FACTS` answers them, one entry per type, and every list of types the engine keeps is
derived from it: :data:`~threetears.evals.schema.models.EVAL_DOC_TYPES` (what the operator wipe sweeps) is its keys,
:data:`~threetears.evals.schema.versioning.CORE_DOC_TYPES` (the evidence core) its ``kept`` entries and
:data:`~threetears.evals.schema.versioning.DURABLE_DOC_TYPES` (what people author) its ``durable`` ones. Hand-kept
lists could disagree; one registry and its derivations cannot. ``tests/test_doc_type_facts.py`` ties it to the model
graph, so a stored model whose ``doc_type`` is not registered exactly once goes red.

**The facts are what a host partitions its storage by.** A host that keeps its evidence in one database and what it
can remake in a cheaper one routes by ``lifecycle``; a host that versions what people author apart from what runs
record routes by ``origin``. :class:`~threetears.evals.storage.RoutedDocumentStore` takes such a rule over these facts
and never over a type's name, so a type added later is placed by what it is, without the host naming it.

**Origin is about the document, not its author.** An ``input`` is what a run reads as given — a template, a judge
config, a case set — whether a person typed it or a proposer drafted it; a campaign's declared design is an input
because it states what the campaign set out to learn before anything ran. A ``record`` says what happened: a run, its
results and traces, a rating someone gave, what a sweep or an analysis attempt came to, what a tool answered while a
capture ran. A ``derived`` document is computed from other stored documents, and computing it again gives the same
reading.

**Lifecycle follows from whether the document can be made again, and from who made it**, not from its origin. A
``derived`` document is always regenerable. What a person authored — a template, a rubric dim, a judge config and
their tombstones, a case set, a test case, a calibration rating, a unit rating, a campaign — is ``durable``: nothing can make it again, and it
must outlive every core baseline reset. So is an analyst's gap note (``eval_analyst_gap``), which a model said in a paid
session or code saw during one, and which no later read can make again. Neither kind's version space ever resets
(:mod:`threetears.evals.schema.versioning`). Every other input or record is kept unless the engine can make it
again without loss: the one record that is regenerable is the cassette, whose replacement is a fresh capture under a
new corpus. Because that capture calls the third-party tools again, the cassette's format has a version of its own
(:data:`~threetears.evals.schema.versioning.CASSETTE_SCHEMA_VERSION`); a report document and its sessions, written by a
paid analyst loop, have theirs (:data:`~threetears.evals.schema.versioning.REPORT_DOC_SCHEMA_VERSION`); and every other
regenerable type is governed by :data:`~threetears.evals.schema.versioning.REGENERABLE_SCHEMA_VERSION`: an analysis
shape change refuses analyses, never a corpus or a report. All three are the ``regenerable`` lifecycle, so a host
routing by it places them together. A campaign's
generation slot is kept though nothing is lost without it: a build that could not read it would either block every
generation of the campaign or, reading it as free, start a second beside a live one (see
:mod:`threetears.evals.schema.versioning`). A result's re-grade guard is kept for the same reason: a build that could
not read it would refuse every re-grade of the result, and one reading it as free would apply beside a live holder.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Final, Literal, get_args

#: Where a stored document comes from: ``input`` — what runs read as given, whoever wrote it; ``record`` — what
#: happened; ``derived`` — computed from other stored documents.
DocOrigin = Literal["input", "record", "derived"]

#: Whether a later release reads a stored document: ``kept`` — in the evidence core, read from the core baseline on
#: and deleted by a core baseline reset; ``durable`` — what people author, read from the durable baseline forever,
#: upgraded across durable versions and never touched by a core baseline reset; ``regenerable`` — refused on read
#: after a change to its format, and made again (the cassette's format is
#: :data:`~threetears.evals.schema.versioning.CASSETTE_SCHEMA_VERSION`, a report document's and its sessions'
#: :data:`~threetears.evals.schema.versioning.REPORT_DOC_SCHEMA_VERSION`, every other regenerable type's
#: :data:`~threetears.evals.schema.versioning.REGENERABLE_SCHEMA_VERSION`).
DocLifecycle = Literal["kept", "durable", "regenerable"]


@dataclass(frozen=True)
class DocTypeFacts:
    """The facts of one stored document type.

    :ivar origin: Where a document of this type comes from.
    :ivar lifecycle: Whether a later release reads it until a core baseline reset (``kept``), forever (``durable``),
        or it is made again (``regenerable``).
    :ivar suppresses: For a tombstone, the ``doc_type`` it suppresses: the definition whose slot it holds so a seed
        does not write a deleted key back. ``None`` for every other type. A tombstone and the type it
        suppresses are read together, so they share their origin and lifecycle (``tests/test_doc_type_facts.py``)
        and whatever separates documents by facts must keep them in one place.
    """

    origin: DocOrigin
    lifecycle: DocLifecycle
    suppresses: str | None = None

    def __post_init__(self) -> None:
        """Refuse a value outside the vocabulary, and a derived document that claims to be kept or durable.

        :raises ValueError: ``origin`` or ``lifecycle`` is not one of its values, or a ``derived`` type is ``kept`` or
            ``durable``: what is computed from stored documents is computed again, never migrated.
        """
        if self.origin not in get_args(DocOrigin):
            raise ValueError(f"origin is one of {get_args(DocOrigin)}, not {self.origin!r}")
        if self.lifecycle not in get_args(DocLifecycle):
            raise ValueError(f"lifecycle is one of {get_args(DocLifecycle)}, not {self.lifecycle!r}")
        if self.origin == "derived" and self.lifecycle != "regenerable":
            raise ValueError("a derived document is computed again from what it was derived from, so it is regenerable")


#: Every ``doc_type`` the engine stores, and its facts. The one list: :data:`EVAL_DOC_TYPES`, :data:`CORE_DOC_TYPES`
#: and :data:`DURABLE_DOC_TYPES` are derived from it, and a stored model whose type is missing here fails
#: ``tests/test_doc_type_facts.py``. The order is the order :data:`EVAL_DOC_TYPES` sweeps in.
DOC_TYPE_FACTS: Final[Mapping[str, DocTypeFacts]] = MappingProxyType(
    {
        # What runs read as given.
        "eval_template": DocTypeFacts(origin="input", lifecycle="durable"),
        "judge_config": DocTypeFacts(origin="input", lifecycle="durable"),
        "rubric_dim": DocTypeFacts(origin="input", lifecycle="durable"),
        "rubric_dim_tombstone": DocTypeFacts(origin="input", lifecycle="durable", suppresses="rubric_dim"),
        "judge_config_tombstone": DocTypeFacts(origin="input", lifecycle="durable", suppresses="judge_config"),
        "case_set": DocTypeFacts(origin="input", lifecycle="durable"),
        "eval_test_case": DocTypeFacts(origin="input", lifecycle="durable"),
        "eval_campaign": DocTypeFacts(origin="input", lifecycle="durable"),
        # A schedule: the launch a host's trigger re-runs, which a person declared and versions.
        "eval_schedule": DocTypeFacts(origin="input", lifecycle="durable"),
        # What happened.
        "eval_run": DocTypeFacts(origin="record", lifecycle="kept"),
        "eval_result": DocTypeFacts(origin="record", lifecycle="kept"),
        "eval_trace": DocTypeFacts(origin="record", lifecycle="kept"),
        "calibration_rating": DocTypeFacts(origin="record", lifecycle="durable"),
        # A person's label of one unit of a result, as a unit dimension's judge read it. Authored, like a rating.
        "unit_rating": DocTypeFacts(origin="record", lifecycle="durable"),
        # A blind read: the drawn order and what people (and a declared model) answered of it. Authored, like a rating.
        "blind_read": DocTypeFacts(origin="record", lifecycle="durable"),
        # A claim read: one claim criterion's graded claims drawn by stratum, and what people answered of them.
        "claim_read": DocTypeFacts(origin="record", lifecycle="durable"),
        "eval_out_of_run_spend": DocTypeFacts(origin="record", lifecycle="kept"),
        "eval_sweep": DocTypeFacts(origin="record", lifecycle="kept"),
        "eval_analysis_attempt": DocTypeFacts(origin="record", lifecycle="kept"),
        # Re-captured, not migrated, under its own CASSETTE_SCHEMA_VERSION: an analysis bump leaves corpora readable.
        "eval_cassette": DocTypeFacts(origin="record", lifecycle="regenerable"),
        "eval_generation_slot": DocTypeFacts(origin="record", lifecycle="kept"),
        # Which re-grade is applying to a result now; kept, as the generation slot is, so no build reads it as free.
        "eval_regrade_guard": DocTypeFacts(origin="record", lifecycle="kept"),
        "eval_launch": DocTypeFacts(origin="record", lifecycle="kept"),
        "eval_second_judge_pass": DocTypeFacts(origin="record", lifecycle="kept"),
        "eval_judge_temperature_check": DocTypeFacts(origin="record", lifecycle="kept"),
        "eval_action_job": DocTypeFacts(origin="record", lifecycle="kept"),
        # What one tick decided for one slot of a schedule, and how its launch ended.
        "eval_schedule_fire": DocTypeFacts(origin="record", lifecycle="kept"),
        # What an analyst said it lacked, or code noticed, while a report was written: nothing makes it again, so it
        # outlives every reset and drop_derived never sweeps it.
        "eval_analyst_gap": DocTypeFacts(origin="record", lifecycle="durable"),
        # Computed from the documents above.
        "eval_analysis": DocTypeFacts(origin="derived", lifecycle="regenerable"),
        # An analysis larger than one stored row holds, in parts beside its head (kernel/stored_parts.py).
        "eval_analysis_part": DocTypeFacts(origin="derived", lifecycle="regenerable"),
        "eval_insight": DocTypeFacts(origin="derived", lifecycle="regenerable"),
        "eval_report_plan": DocTypeFacts(origin="derived", lifecycle="regenerable"),
        "eval_report_snapshot": DocTypeFacts(origin="derived", lifecycle="regenerable"),
        # A snapshot larger than one stored row holds, in parts beside its head, as an analysis's are.
        "eval_report_snapshot_part": DocTypeFacts(origin="derived", lifecycle="regenerable"),
        # Written from a snapshot by the analyst loop; writing the report again makes another.
        "eval_report_doc": DocTypeFacts(origin="derived", lifecycle="regenerable"),
        # One session of the loop that wrote a report document, stored beside it and swept with it.
        "eval_report_session": DocTypeFacts(origin="derived", lifecycle="regenerable"),
        "eval_judge_profile": DocTypeFacts(origin="derived", lifecycle="regenerable"),
    }
)


__all__ = ["DOC_TYPE_FACTS", "DocLifecycle", "DocOrigin", "DocTypeFacts"]
