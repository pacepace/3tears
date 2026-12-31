"""What a listing says of a stored analysis, worked out once from its frozen evidence and kept beside it.

An analysis holds every aspect's frozen bundle: megabytes, which only grow with the campaign. A listing's line says a few
words of it: its title, code's verdict and caveats, what the evidence shows, how many arms it cannot describe. Those
words are computed over the whole evidence, so no projection of the stored document gives them, and an analysis stored in
parts (:mod:`~threetears.evals.kernel.stored_parts`) holds its evidence as text no store can project into. Reading them
back meant reading every listed analysis whole: seconds of JSON decoding and validation that hold the interpreter's lock,
so a host's event loop stood still while a listing ran (#1385).

So the words are worked out once, when an analysis is generated, and kept in the stored analysis's own row
(:data:`~threetears.evals.kernel.stored_parts.LISTED_FIELD`), which a listing reads with the evidence left out. An
analysis stored without them (by a build from before they were kept) is read whole by the first listing that reaches it,
which keeps them: nobody runs a migration, and each such analysis is read whole once. One that does not read has no
words to keep: every listing says so again, off its head where its version alone says it, else by reading it.

**What is kept cannot go stale.** The evidence is frozen and never written again, and so is the report document. What can
change is worked out on every read instead: whether the analysis is archived, whether its document and snapshot are still
stored, whether its campaign's runs have moved, whether this build reads evidence of its shape. What the code would say
differently in a later build is the one thing left, and :data:`LISTED_VERSION` is how that build says so.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any, Final, Literal

from pydantic import Field, ValidationError

from threetears.evals.analysis.report.build import refuse_an_analysis_of_another_shape
from threetears.evals.kernel.campaign import EvalAnalysis
from threetears.evals.kernel.declaration import ArmRole
from threetears.evals.kernel.errors import RefusedInput
from threetears.evals.kernel.stored_parts import LISTED_FIELD, MANIFEST_FIELD
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.versioning import REGENERABLE_SCHEMA_VERSION

#: The version of what is kept. Raise it when this build would work out something a reader must see from evidence already
#: listed (a verdict that was wrong, a new field): every analysis kept under another version is then read whole once more,
#: by the first listing that reaches it. A change of wording alone does not raise it: an analysis is listed in the words
#: it was generated with.
LISTED_VERSION: Final[int] = 1

#: Every field a stored analysis's row may hold: its model's, and the two the storage keeps beside them.
_ROW_FIELDS: Final = frozenset(EvalAnalysis.model_fields) | {LISTED_FIELD, MANIFEST_FIELD}


@dataclass(frozen=True, slots=True)
class AnalysisHead:
    """A stored analysis without its frozen evidence: what a listing orders, filters and names it by.

    Read off the stored document as it is (:meth:`~threetears.evals.kernel.EvalStorage.list_analysis_heads_page`), never through the analysis's
    model, so reading one costs nothing its evidence weighs.

    :ivar id: The analysis.
    :ivar scope_id: The scope it lives in.
    :ivar campaign_id: Its campaign.
    :ivar schema_version: The version it was written under, which decides whether this build reads it.
    :ivar report_plan_id: The report plan a retired writer wrote it as, or None.
    :ivar report_doc_id: The report document it links, or None.
    :ivar recommended_variant_key: The arm it recommends, or None.
    :ivar generator_model: The model that wrote it.
    :ivar generated_at: When it was generated.
    :ivar archived: Whether it is archived.
    :ivar listed: What a listing says of it, as kept with it (:data:`~threetears.evals.kernel.stored_parts.LISTED_FIELD`);
        None for one stored without it.
    :ivar knows_every_field: Whether the row holds only fields this build's analysis has. One that does not is read whole,
        so the model decides, whatever was kept with it.
    """

    id: str
    scope_id: str
    campaign_id: str
    schema_version: Any
    report_plan_id: str | None
    report_doc_id: str | None
    recommended_variant_key: str | None
    generator_model: str
    generated_at: str
    archived: bool
    listed: dict[str, Any] | None
    knows_every_field: bool

    @classmethod
    def of_row(cls, row: Mapping[str, Any]) -> AnalysisHead:
        """The head of a stored analysis's row, read whole or with its heavy fields left out."""
        generation = row.get("generation") or {}
        return cls(
            id=str(row["id"]),
            scope_id=str(row["scope_id"]),
            campaign_id=str(row.get("campaign_id")),
            schema_version=row.get("schema_version"),
            report_plan_id=row.get("report_plan_id"),
            report_doc_id=row.get("report_doc_id"),
            recommended_variant_key=row.get("recommended_variant_key"),
            generator_model=str(generation.get("generator_model", "")),
            generated_at=str(generation.get("generated_at", "")),
            archived=row.get("archived") is True,
            listed=row.get(LISTED_FIELD),
            knows_every_field=row.keys() <= _ROW_FIELDS,
        )

    @property
    def basis(self) -> Literal["memo", "plan", "doc"]:
        """What wrote the analysis, as :attr:`~threetears.evals.kernel.campaign.EvalAnalysis.basis` reads it: exactly
        one of a memo, a plan and a report document is set, so one naming neither of the last two is a memo."""
        if self.report_doc_id is not None:
            return "doc"
        return "plan" if self.report_plan_id is not None else "memo"

    @property
    def another_version(self) -> bool:
        """Whether the analysis states a version this build refuses, which its head alone says."""
        return self.schema_version is not None and self.schema_version != REGENERABLE_SCHEMA_VERSION


class ListedArm(EvalBaseModel):
    """One arm of the evidence, as a listing names it."""

    label: str = Field(description="Its label, as a page prints it.")
    role: ArmRole
    said: str = Field(description="Its name as a title says it.")
    keys: list[str] = Field(description="Every variant key that names it.")


class ListedEvidence(EvalBaseModel):
    """What the frozen evidence says, in the few words a listing shows."""

    title: str
    verdict: str = Field(description="Code's verdict alone (`AnalysisLead.verdict`); empty where `refused` is set.")
    caveats: list[str]
    stopped: bool = Field(description="Whether a run of the evidence did not finish (`AnalysisLead.stopped`).")
    refused: str | None = Field(description="Why code writes no verdict over it, and what to do; None when it does.")
    outcome: str = Field(description="What its readings show (`CampaignLine.outcome_short`).")
    arms: list[ListedArm]
    lever_names: dict[str, str] = Field(description="What a page calls each lever, by id.")
    runs_held: list[str] = Field(description="Every run the campaign held when the report was written.")
    runs_unfinished: list[str] = Field(description="Those of them that had not finished.")


class ListedReportDoc(EvalBaseModel):
    """What a report document that reads says of itself."""

    snapshot_id: str
    findings: int = Field(ge=0, description="How many claims it holds.")
    draft: bool
    headline: str | None = Field(description="Its headline, every figure key written out; None where it does not read.")
    headline_unread: str | None = Field(description="Why its headline does not read; None when it does.")


class ListedAnalysis(EvalBaseModel):
    """What a listing says of one stored analysis (this module's account)."""

    version: int = LISTED_VERSION
    bundle_shapes: list[int | None] = Field(description="Each aspect's frozen bundle's shape, in order.")
    campaign_shape: int | None = Field(description="The frozen campaign bundle's shape.")
    campaign_reads: bool = Field(description="Whether that is a campaign bundle at all: it holds readings.")
    evidence: ListedEvidence | None = Field(description="None where the evidence does not read.")
    corrupt: str | None = Field(
        description="Why evidence of a shape this build reads does not read back, and what to do; None when it does."
    )
    arms: int = Field(ge=0, description="The arms its aspects index.")
    undescribable_arms: int = Field(ge=0, description="Those whose levels could not be described.")
    undescribable_reasons: list[str] = Field(description="Each distinct reason they give, sorted.")
    doc: ListedReportDoc | None = Field(
        description="Its report document; None where it links none, or one that did not read."
    )

    def another_shape(self, analysis_id: str) -> str | None:
        """Why this build does not read evidence of this shape, and what to do; None when it reads it.

        :param analysis_id: The analysis, as the words name it.
        :return: The words, as reading the whole analysis would refuse it.
        """
        frame: dict[str, Any] = {"schema_version": self.campaign_shape}
        try:
            refuse_an_analysis_of_another_shape(
                analysis_id,
                bundles=[{"schema_version": shape} for shape in self.bundle_shapes],
                frame={**frame, "readings": None} if self.campaign_reads else frame,
            )
        except RefusedInput as refused:
            return regenerate_words(refused)
        return None


#: What a listing says of the evidence of an analysis that does not read: nothing. Its line says why instead.
NOTHING_LISTED: Final = ListedAnalysis(
    bundle_shapes=[],
    campaign_shape=None,
    campaign_reads=False,
    evidence=None,
    corrupt=None,
    arms=0,
    undescribable_arms=0,
    undescribable_reasons=[],
    doc=None,
)


def regenerate_words(refused: RefusedInput) -> str:
    """A refusal of frozen evidence as a listing line says it: what is wrong, then what to do."""
    return f"{refused.fault}; {refused.remedy}" if refused.remedy else refused.fault


def kept_listed(head: AnalysisHead) -> ListedAnalysis | None:
    """What was kept of an analysis, or None where it has to be read whole: nothing was kept, another version was, the
    analysis was written under a version this build refuses or holds a field it does not know, what was kept does not
    read, or the build that kept it read no evidence of a shape this one reads.

    What was kept is believed without reading the evidence it was worked out from, so a fault in the evidence alone (a
    missing part, a field inside it this build does not know) is found by the report's read and not by a listing.

    :param head: The analysis's head.
    :return: What a listing says of it, or None.
    """
    if (
        head.listed is None
        or head.listed.get("version") != LISTED_VERSION
        or head.schema_version != REGENERABLE_SCHEMA_VERSION
        or not head.knows_every_field
    ):
        return None
    try:
        listed = ListedAnalysis.model_validate(head.listed)
    except ValidationError:
        # NOSILENT: the analysis is read whole instead, and says for itself whether it reads.
        return None
    if listed.evidence is None and listed.corrupt is None and listed.another_shape(head.id) is None:
        return None
    return listed


__all__ = [
    "NOTHING_LISTED",
    "ListedAnalysis",
    "ListedArm",
    "ListedEvidence",
    "ListedReportDoc",
    "kept_listed",
    "regenerate_words",
]
