"""The page tests' fixture campaigns, and how a test reads a campaign's page.

Two real runs read as one campaign of two aspects: on billing the candidate regresses (it passes six of twenty cases
to production's eighteen) and breaks the 10-point floor declared there; on tone it improves (nineteen to six). Steady
holds within a 20-point floor and margin, and late improves on a question asked only after its runs. The other kinds
are read off alpha and beta (a choice) and alpha alone (a measurement). Each aspect is measured once per process.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping
from typing import Any

from threetears.evals import Result
from threetears.evals.analysis import (
    AnalysisContextBundle,
    CampaignReadings,
    CampaignReport,
    build_code_only_report,
    campaign_readings,
    campaign_report,
    campaign_report_html,
    create_campaign,
)
from threetears.evals.analysis.report.campaign.page import build_campaign_report
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.report.build import build_code_only_report_in_forms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.model import (
    DisclosureBlock,
    TableBlock,
)
from threetears.evals.analysis.report.words import campaign_arm_tags
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.candidate_kind import QUICK_PATH_FILER
from threetears.evals.kernel.declaration import CampaignCall, RateDrop
from threetears.evals.storage import InMemoryDocumentStore

from packages.evals.tests.fixtures.report_inputs.dataset import kairo_bundle
from packages.evals.tests.report_shapes_support import COST_BAR
from packages.evals.tests.campaign_support import (
    ASSEMBLED_AT,
    MeasuredAspect,
    MeasuredKind,
    arms_of,
    called_as_one,
    joined,
    measured_aspect,
    measured_kind,
)


_MEASURED: dict[str, MeasuredAspect] = {}

#: Where every fixture aspect of a change is stored, so a campaign of several is assembled as one.
_CHANGES = InMemoryDocumentStore()


#: When the late aspect was asked, its margin set and its control named: long after its readings were visible.
_ASKED_LATE = "2099-01-01T00:00:00+00:00"


async def aspect_fixture(label: str) -> MeasuredAspect:
    """Each fixture aspect, measured once for the module: billing regresses past its floor, tone improves, steady
    holds within a 20-point floor and margin (both arms pass every case, which on twenty cases bounds the drop at 19
    points), and late improves on a question asked only after its runs."""
    if label not in _MEASURED:
        if label == "billing":
            _MEASURED[label] = await measured_aspect(
                "billing", production=18, candidate=6, floors=(RateDrop(max_points=10),), store=_CHANGES
            )
        elif label == "tone":
            _MEASURED[label] = await measured_aspect("tone", production=6, candidate=19, store=_CHANGES)
        elif label == "steady":
            _MEASURED[label] = await measured_aspect(
                "steady", production=20, candidate=20, margin=20, floors=(RateDrop(max_points=20),), store=_CHANGES
            )
        else:
            _MEASURED[label] = await measured_aspect(
                label, production=6, candidate=19, asked_at=_ASKED_LATE, store=_CHANGES
            )
    return _MEASURED[label]


async def campaign_fixture(
    *labels: str, margins: dict[str, float | None] | None = None, planned: int | None = None, **changes: Any
) -> tuple[EvalCampaign, list[MeasuredAspect]]:
    """One campaign holding the fixture aspects named, billing's campaign carrying every one and every floor, with
    ``changes`` to its fields. ``planned`` is how many looks each aspect's design plans."""
    measured = [await aspect_fixture(label) for label in labels]
    aspects = [
        aspect.model_copy(
            update={
                "margin": (margins or {}).get(aspect.label, aspect.margin),
                "design": aspect.design and aspect.design.model_copy(update={"planned_looks": planned}),
            }
        )
        for one in measured
        for aspect in one.campaign.aspects
    ]
    floors = [floor for one in measured for floor in one.campaign.floors]
    first = measured[0].campaign
    campaign = first.model_copy(update={"aspects": aspects, "floors": floors, "name": "support queue", **changes})
    return campaign, measured


async def page_of(
    *labels: str,
    call: CampaignCall | None = None,
    margins: dict[str, float | None] | None = None,
    planned: int | None = None,
    bundle: Callable[[AnalysisContextBundle], AnalysisContextBundle] = lambda bundle: bundle,
    readings: Callable[[CampaignReadings], CampaignReadings] = lambda readings: readings,
    **changes: Any,
) -> CampaignReport:
    """The page over the fixture aspects named, each aspect's page built as a host builds it, with its arms named by
    the campaign's labels; ``planned`` is how many looks each design plans, ``bundle`` and ``readings`` change what is
    read, ``changes`` the campaign."""
    campaign, measured = await campaign_fixture(*labels, margins=margins, planned=planned, **changes)
    bundles = {label: bundle(evidence) for label, evidence in called_as_one(campaign, measured).items()}
    read = readings(campaign_readings(campaign, bundles, arms=arms_of(measured[0])))
    tags = campaign_arm_tags(bundles.values(), read.control)
    reports = {
        label: build_code_only_report(
            evidence, assembled_at=ASSEMBLED_AT, campaign_name="support", arm_labels=read.arm_labels(), arm_tags=tags
        )
        for label, evidence in bundles.items()
    }
    return build_campaign_report(campaign, read, reports, call=call)


def kairo_page() -> CampaignReport:
    """Kairo round 2's campaign page over its committed bundle, as the campaign declared itself then: three arms on one
    aspect, read code-only."""
    bundle = kairo_bundle()
    declared = bundle.declaration
    campaign = EvalCampaign.model_validate(
        {
            "id": bundle.campaign_id,
            "scope_id": bundle.scope_id,
            "name": bundle.name,
            "subject_id": bundle.subject_id,
            "subject_kind": bundle.subject_kind,
            "behavior": bundle.behavior,
            "created_by": declared.declared_by or "unknown",
            "question": declared.question,
            "declared_at": declared.declared_at,
            "declared_by": declared.declared_by or "",
            "arms": list(declared.arms),
            "aspects": list(declared.aspects),
            "floors": list(declared.floors),
        }
    )
    labels = bundle.readings.arm_labels()
    # Each fold in its campaign's forms, as the service builds a campaign's page: a measure reads at the campaign's
    # set of it, the code page's readings too, so a fold's outcome note reads the pass rate as the scorecard does.
    forms = PageForms.of_aspects(bundle.aspects, bundle.readings)
    reports = {
        aspect.aspect: build_code_only_report_in_forms(
            aspect, assembled_at="2026-10-31T00:00:00+00:00", arm_labels=labels, forms=forms[aspect.aspect]
        )
        for aspect in bundle.aspects
    }
    return build_campaign_report(campaign, bundle.readings, reports)


def opening(page: CampaignReport) -> list[tuple[str, str]]:
    """What the page says up to its first table, less its warnings, its question and the arms line under it: each line
    by its source and text."""
    said: list[tuple[str, str]] = []
    for block in page.blocks:
        if isinstance(block, TableBlock):
            break
        if isinstance(block, DisclosureBlock) and block.source not in {"bar", "floor", "guardrails", "basis", "arms"}:
            said.append((block.source, block.text))
    return said


def first_screen_markdown(page: CampaignReport) -> str:
    """The Markdown above the first section heading: the first screen."""
    return campaign_report_markdown(page).split("\n## ", 1)[0]


def header_html(page: CampaignReport) -> str:
    html = campaign_report_html(page)
    return html[html.index("<header>") : html.index("</header>")]


_KINDS: dict[str, MeasuredKind] = {}

#: Where every fixture aspect of the other two kinds is stored.
_CHOICES = InMemoryDocumentStore()


async def kind_fixture(label: str) -> MeasuredKind:
    """Each fixture aspect of the other two kinds, measured once: on tone alpha passes nineteen cases to beta's six,
    on billing ten to nine, on refunds ten to ten; solo is alpha alone."""
    if label not in _KINDS:
        shapes: dict[str, tuple[dict[str, int], bool]] = {
            "tone": ({"alpha": 19, "beta": 6}, False),
            "billing": ({"alpha": 10, "beta": 9}, False),
            "refunds": ({"alpha": 10, "beta": 10}, False),
            "solo": ({"alpha": 15}, True),
        }
        arms, control = shapes[label]
        _KINDS[label] = await measured_kind(
            label, arms, control=control, bars=[COST_BAR], costs={"beta": 0.0005}, store=_CHOICES
        )
    return _KINDS[label]


async def kind_page_of(
    *labels: str,
    bundle: Callable[[AnalysisContextBundle], AnalysisContextBundle] = lambda bundle: bundle,
) -> CampaignReport:
    measured = [await kind_fixture(label) for label in labels]
    campaign = joined(measured)
    bundles = {label: bundle(evidence) for label, evidence in called_as_one(campaign, measured).items()}
    read = campaign_readings(campaign, bundles, arms=measured[0].arms())
    tags = campaign_arm_tags(bundles.values(), read.control)
    reports = {
        label: build_code_only_report(
            evidence, assembled_at=ASSEMBLED_AT, campaign_name="support", arm_labels=read.arm_labels(), arm_tags=tags
        )
        for label, evidence in bundles.items()
    }
    return build_campaign_report(campaign, read, reports)


__all__ = [
    "aspect_fixture",
    "campaign_fixture",
    "first_screen_markdown",
    "header_html",
    "joined_comparisons",
    "kind_fixture",
    "kind_page_of",
    "opening",
    "page_of",
]


def joined_comparisons(results: Mapping[str, Result]) -> CampaignReport:
    """One page of several quick comparisons of ``v1`` and ``v2`` kept in one store and one scope, each an aspect of it under
    its name, with what each asked and when. It reads the store, so a test calls it off its event loop."""
    held = list(results.values())
    host, scope_id = held[0].host, held[0].scope_id
    arms = [
        {"label": arm, "role": role, "from_run_ids": [result.arms[arm].run_id for result in held]}
        for arm, role in (("v1", "control"), ("v2", "candidate"))
    ]
    campaign = create_campaign(
        host.storage,
        {"name": "both", "subject_id": "both", "behavior": "both", "arms": arms},
        aspects_from=[{"campaign_id": result.campaign_id, "label": name} for name, result in results.items()],
        scope_id=scope_id,
        created_by=QUICK_PATH_FILER,
        profile=host.profile,
    )
    return campaign_report(host, campaign.id, scope_id)
