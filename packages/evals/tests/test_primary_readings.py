"""Primary readings: a design declares the readings its question is decided on, and only those decide it.

An aspect's question is otherwise decided on every reading on its asked axes and the pass rate, all corrected as one
Holm family, so two arms over many readings correct across dozens of comparisons and a pre-registered single reading
that would separate does not. ``AspectDesign.primary_readings`` names the decision family; every other reading the
question's axes cover is read in an exploratory family of its own (``MultipleComparisons.exploratory``), corrected by
Holm on its own, and never in the decision. Declared with the question, they are timed as its bars are, and named as a
late criterion where set after the first result. With none declared nothing moves.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``multiple_comparisons``: building the decision family from every reading (``tested_on(readings)``) whatever is
  declared; folding the exploratory readings into ``families``; correcting the exploratory family with the decision's.
- ``_names_a_primary``: matching the pass rate whether or not ``passed`` is named; dropping the ``goal_check_of``
  branch, so a check declared by its text falls to the exploratory family.
- ``MultipleComparisons.stated_families``: returning ``families`` alone, so the page's forms never meet a lead.
- ``late_criteria``: leaving the primary readings untimed.
- ``reading_scope``: labelling only off-axis readings exploratory (dimensions or measures).
- ``_refuse_unread_primary_readings``: dropping the call from the gate, or the axis-scope filter.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta
from typing import Any

import pytest
from pydantic import ValidationError

from threetears.evals.analysis import AnalysisContextBundle, ComparisonFamily, assemble_context_bundle
from threetears.evals.analysis.report.aspect.contrasts import contrast_rows
from threetears.evals.analysis.report.blocks import DisclosureBlock, TableBlock
from threetears.evals.analysis.report.build import build_code_only_report
from threetears.evals.analysis.bundle.confounds import confound_catalog
from threetears.evals.analysis.campaign_readings import campaign_readings
from threetears.evals.analysis.bundle.schema import Confound
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.actions import ActionOutcome, MountedTool, eval_catalogue, standard_tools
from threetears.evals.analysis.campaigns import add_runs_to_campaign, create_campaign, set_campaign_control
from threetears.evals.kernel import CampaignArm, EvalCampaign
from threetears.evals.kernel.declaration import DesignRefused, refuse_an_undeclarable_design
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import MeritAxis, goal_check_measure
from threetears.evals.schema import EvalResult, GoalStateOutcome, RubricScore
from packages.evals.tests.factories import (
    fixture_variant_key,
    make_aspect_campaign,
    make_eval_result,
    make_eval_run,
    minimal_aspect_design,
)
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.fixtures.toyhost.run import EVERY_FIELD_EMITTED, toyhost_template
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SUBJECT, OpsFixture, ops_fixture
from threetears.evals.schema.models import utc_now_iso

#: Per-case score differences over twelve cases with a raw paired p of about 0.026: a separation tested alone, and not
#: once nine more readings and the pass rate share its family.
BORDERLINE = (1, 1, 1, 1, 1, 1, 0, 0, -1, 1, 0, 0)

#: A clear improvement, which survives a correction across ten readings.
CLEAR = (1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 1)

#: No difference in mean, with spread.
NOISE = (1, -1) * 6

#: The cases the control passes the goal-state check on, under ``graded``; the contrast passes every one.
CHECK_PASSES = (0, 1, 2)

CONTROL = "control-model"
CONTRAST = "contrast-model"


def _dim(index: int) -> str:
    return f"extraction.d{index}"


def _bundle(
    differences: Sequence[Sequence[int]],
    *,
    primary: Sequence[str] = (),
    merit_axes: list[MeritAxis] | None = None,
    asked_after_runs: bool = False,
    graded: bool = False,
    planned_looks: int | None = None,
) -> AnalysisContextBundle:
    """A control and one contrast over twelve cases, scored on one capability dimension per entry of ``differences``
    (the control 3 everywhere, the contrast 3 plus the difference), under the question "is the contrast better?" asked
    before the runs (a day after the last, with ``asked_after_runs``), its design declaring ``primary``.

    ``graded`` gives each result the toy host's goal-state check and code-graded measures too: the contrast passes the
    check on every case and the control on three (:data:`CHECK_PASSES`), field accuracy spreads widely by case and
    moves by under a point on the contrast, and the contrast costs a cent less a document; only the control's results
    carry a manual review rate; the 95th-percentile extraction time is 3.0 ms on every control case and 3.5 on every
    contrast case. ``planned_looks`` is the design's plan of looks."""
    return _declared_bundle(
        differences,
        primary=primary,
        merit_axes=merit_axes,
        asked_after_runs=asked_after_runs,
        graded=graded,
        planned_looks=planned_looks,
    )[1]


def _declared_bundle(
    differences: Sequence[Sequence[int]],
    *,
    primary: Sequence[str] = (),
    merit_axes: list[MeritAxis] | None = None,
    asked_after_runs: bool = False,
    graded: bool = False,
    planned_looks: int | None = None,
) -> tuple[EvalCampaign, AnalysisContextBundle]:
    """:func:`_bundle`'s campaign, and its bundle."""
    runs = []
    results: dict[str, list[EvalResult]] = {}
    for model in (CONTROL, CONTRAST):
        run = make_eval_run(status="completed", candidate_model=model)
        runs.append(run)
        results[run.id] = [
            make_eval_result(
                id=f"{model}-{case}",
                eval_run_id=run.id,
                scope_id=run.scope_id,
                model=model,
                test_case_id=f"tc-{case:02d}",
                goal_state_outcomes=(
                    [GoalStateOutcome(expression=EVERY_FIELD_EMITTED, passed=model == CONTRAST or case in CHECK_PASSES)]
                    if graded
                    else []
                ),
                host_measures=(
                    {
                        # Levels spread wide and a change held narrow, so the change's own interval sets its places.
                        "field_accuracy": 0.5
                        + 0.3 * NOISE[case]
                        + (0.004 + 0.001 * (case % 3 - 1)) * (model == CONTRAST),
                        "cost_per_document_usd": (0.0475 - 0.01 * (model == CONTRAST))
                        * (1 + 0.04 * NOISE[case] * (model == CONTRAST)),
                        # The same on every case of an arm: intervals of no width, so places come from figures.
                        "p95_extract_ms": 3.5 if model == CONTRAST else 3.0,
                        **({"manual_review_rate": 0.1 + 0.05 * NOISE[case]} if model == CONTROL else {}),
                    }
                    if graded
                    else {}
                ),
                rubric_scores=[
                    RubricScore(
                        dim=_dim(index),
                        score=3 + (diffs[case] if model == CONTRAST else 0),
                        scale="ordinal",
                        axis="capability",
                        judge_temperature=0.0,
                    )
                    for index, diffs in enumerate(differences)
                ],
            )
            for case in range(12)
        ]
    asked = min(run.created_at for run in runs)
    if asked_after_runs:
        asked = (datetime.fromisoformat(max(run.created_at for run in runs)) + timedelta(days=1)).isoformat()
    campaign = make_aspect_campaign(
        label="b",
        run_ids=[run.id for run in runs],
        design=minimal_aspect_design(
            merit_axes=merit_axes or ["quality"], primary_readings=list(primary), planned_looks=planned_looks
        ),
        question="is the contrast better?",
        asked_at=asked,
        control=CampaignArm(
            label="control",
            role="control",
            variant_key=fixture_variant_key(CONTROL),
            identity_version=IDENTITY_VERSION,
            named_at=asked,
        ),
        scope_id=runs[0].scope_id,
        name="primary readings",
        subject_id=runs[0].subject_snapshot.subject_id,
        subject_kind="s",
    )
    return campaign, assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=toyhost_profile())


def _decision(bundle: AnalysisContextBundle) -> ComparisonFamily:
    (family,) = bundle.multiple_comparisons.families
    return family


def _readings(family: ComparisonFamily) -> list[str]:
    return [comparison.name for comparison in family.comparisons]


def _verdict(family: ComparisonFamily, name: str) -> str:
    (comparison,) = [comparison for comparison in family.comparisons if comparison.name == name]
    return comparison.verdict


_TEN = [BORDERLINE, *([NOISE] * 9)]


class TestNoneDeclared:
    def test_a_design_declaring_none_stores_and_reads_as_before(self) -> None:
        """The field is left out of the stored design and of the bundle while empty, and the decision family is every
        asked reading and the pass rate, as before the field."""
        assert "primary_readings" not in minimal_aspect_design().to_dict()
        bundle = _bundle(_TEN)

        dumped = bundle.model_dump(mode="json")
        assert "exploratory" not in dumped["multiple_comparisons"]
        assert "primary_readings" not in dumped["multiple_comparisons"]["families"][0]
        assert bundle.multiple_comparisons.exploratory is None
        family = _decision(bundle)
        assert sorted(_readings(family)) == sorted(["passed", *(_dim(index) for index in range(10))])
        assert _verdict(family, _dim(0)) == "not_separated", "corrected across eleven, the borderline reading is lost"


class TestTheDecisionFamily:
    def test_the_declared_reading_is_the_whole_decision_family_and_separates_alone(self) -> None:
        bundle = _bundle(_TEN, primary=[_dim(0)])

        family = _decision(bundle)
        assert _readings(family) == [_dim(0)], "the pass rate is not named, so it is not in the decision family"
        assert family.primary_readings == [_dim(0)]
        assert family.family_size == 1
        assert _verdict(family, _dim(0)) == "improved"
        assert family.disclosure.startswith(
            f"The question is decided on the primary readings its design declared ({_dim(0)})"
        )

    def test_every_other_reading_is_an_exploratory_family_corrected_on_its_own(self) -> None:
        """The leads are corrected among themselves, apart from the decision: a clear lead separates in them, and none
        of them is in the decision family any reader of ``families`` reads."""
        bundle = _bundle([BORDERLINE, CLEAR, *([NOISE] * 8)], primary=[_dim(0)])

        exploratory = bundle.multiple_comparisons.exploratory
        assert exploratory is not None
        assert sorted(_readings(exploratory)) == sorted(["passed", *(_dim(index) for index in range(1, 10))])
        assert exploratory.family_size == 10, "the leads' own m: nine dimensions and the pass rate"
        assert exploratory.correction == "holm"
        assert _verdict(exploratory, _dim(1)) == "improved"
        assert exploratory.disclosure.startswith("Exploratory:")
        assert exploratory.aspect == "b"
        assert exploratory.primary_readings == []
        # Every reader of the decision reads `families` (or the rows built from it): no lead is there.
        assert len(contrast_rows(bundle)) == 1, "the contrast verdicts read the one primary contrast, no lead"

    def test_the_pass_rate_joins_the_decision_family_when_named(self) -> None:
        family = _decision(_bundle(_TEN, primary=[_dim(0), "passed"]))

        assert sorted(_readings(family)) == sorted([_dim(0), "passed"])
        assert family.family_size == 2

    def test_a_declared_reading_no_contrast_carried_is_named_in_the_disclosure(self) -> None:
        family = _decision(_bundle(_TEN, primary=[_dim(0), "extraction.unscored"]))

        assert _readings(family) == [_dim(0)]
        assert family.disclosure.endswith(
            "extraction.unscored was declared primary and no contrast carried it, so the question is decided without it."
        )

    def test_a_goal_state_check_declared_by_its_text_is_the_decision_and_a_measure_a_lead(self) -> None:
        """The check is declared as the gate offers it, by its verbatim text, and read under its measure key; field
        accuracy, on the asked axis and not declared, is read and labelled exploratory."""
        bundle = _bundle([], primary=[EVERY_FIELD_EMITTED], graded=True)

        family = _decision(bundle)
        assert _readings(family) == [goal_check_measure(EVERY_FIELD_EMITTED)]
        assert _verdict(family, goal_check_measure(EVERY_FIELD_EMITTED)) == "improved"
        exploratory = bundle.multiple_comparisons.exploratory
        assert exploratory is not None and "field_accuracy" in _readings(exploratory)
        assert "field_accuracy" in bundle.reading_scope.exploratory_measures
        assert goal_check_measure(EVERY_FIELD_EMITTED) not in bundle.reading_scope.exploratory_measures

    def test_the_readings_outside_the_primary_ones_are_labelled_exploratory(self) -> None:
        scope = _bundle(_TEN, primary=[_dim(0)]).reading_scope

        assert scope.exploratory_dimensions == sorted(_dim(index) for index in range(1, 10))
        assert _bundle(_TEN).reading_scope.exploratory_dimensions == [], "with none declared, as before"


class TestThePage:
    def test_the_leads_are_a_table_of_their_own_after_the_decision_s(self) -> None:
        """The decision table holds the primary contrast alone; the leads follow, titled exploratory, their family's
        disclosure said after them."""
        report = build_code_only_report(_bundle(_TEN, primary=[_dim(0)]), assembled_at="2026-12-15T00:00:00Z")
        tables = {block.name: block for block in report.blocks if isinstance(block, TableBlock)}

        assert len(tables["comparisons"].rows) == 1
        leads = tables["exploratory_comparisons"]
        assert leads.title.startswith("Exploratory readings against")
        assert len(leads.rows) == 10
        assert {row["question"].value for row in tables["exploratory_comparison_statistics"].rows} == {"exploratory"}
        notes = [block.text for block in report.blocks if isinstance(block, DisclosureBlock)]
        assert any(text.startswith("Exploratory:") for text in notes)

    def test_with_none_declared_the_page_holds_no_exploratory_table(self) -> None:
        report = build_code_only_report(_bundle(_TEN), assembled_at="2026-12-15T00:00:00Z")

        assert not [block for block in report.blocks if isinstance(block, TableBlock) and "exploratory" in block.name]

    def test_a_lead_is_stated_in_the_page_s_forms_as_a_decision_contrast_is(self) -> None:
        """The page's forms are built over the leads too: a lead's cost change has the money measure's one change form,
        and field accuracy's change its places set from its interval, where a reading the forms never met would fall
        back to bare places."""
        bundle = _bundle([], primary=["passed"], merit_axes=["quality", "cost"], graded=True)
        exploratory = bundle.multiple_comparisons.exploratory
        assert exploratory is not None and "cost_per_document_usd" in _readings(exploratory)

        forms = PageForms.of_bundle(bundle)
        assert forms.change_money("cost_per_document_usd", "measure") is not None
        places = forms.contrast_places("field_accuracy", "measure")
        assert places is not None and places.change is not None

    def test_a_lead_s_places_are_the_ones_it_would_read_at_were_it_primary(self) -> None:
        """Its own interval joins its reading's set as a decision contrast's does, so declaring it primary or not moves
        none of its figures' places. A judged reading's set holds only its changes' widths, so a narrow lead read
        without its own would fall back to places read off its figures."""
        narrow = (1,) + (0,) * 11
        as_lead = PageForms.of_bundle(_bundle([BORDERLINE, narrow], primary=[_dim(0)]))
        as_primary = PageForms.of_bundle(_bundle([BORDERLINE, narrow], primary=[_dim(0), _dim(1)]))

        assert as_lead.contrast_places(_dim(1), "judged") == as_primary.contrast_places(_dim(1), "judged")

    def test_the_page_says_a_lead_s_equivalence_went_untested(self) -> None:
        """The notes explaining the contrasts tables read the leads' table too: a lead cost with a margin and no range
        is named as untested for equivalence, as a decision contrast is."""
        bundle = _bundle([], primary=["passed"], merit_axes=["quality", "cost"], graded=True)
        report = build_code_only_report(bundle, assembled_at="2026-12-15T00:00:00Z")

        notes = [block.text for block in report.blocks if isinstance(block, DisclosureBlock)]
        assert any(text.startswith("Equivalence untested on Cost per document") for text in notes), notes

    def test_the_page_lists_a_lead_with_no_margin_and_one_no_trial_of_an_arm_carried(self) -> None:
        """The leads are counted where the decision's contrasts are: field accuracy, tested with no margin, is in the
        no-margin table, and the manual review rate, which the contrast never carried, in the methods' readings not
        shown."""
        bundle = _bundle([], primary=["passed"], merit_axes=["quality", "cost", "reliability"], graded=True)
        report = build_code_only_report(bundle, assembled_at="2026-12-15T00:00:00Z")
        tables = {block.name: block for block in report.blocks if isinstance(block, TableBlock)}

        assert "Field accuracy" in {row["reading"].value for row in tables["no_margin"].rows}
        methods = {row["item"].value: row["value"].value for row in tables["methods"].rows}
        assert methods["Readings not shown"] == "1 carried by no trial: Manual review rate"

    def test_a_plan_of_looks_the_leads_went_past_is_stated_for_them(self) -> None:
        """The leads' intervals hold at their own family's level, so where their plan of looks is not kept the page
        says so for them, naming them, as it does for the decision's."""
        bundle = _bundle(_TEN, primary=[_dim(0)], planned_looks=2)
        assert bundle.reading_scope.looks is not None
        past = bundle.reading_scope.looks.model_copy(update={"taken": 3, "recorded": True, "evidence_changes": None})
        bundle = bundle.model_copy(update={"reading_scope": bundle.reading_scope.model_copy(update={"looks": past})})
        report = build_code_only_report(bundle, assembled_at="2026-12-15T00:00:00Z")

        notes = [block.text for block in report.blocks if isinstance(block, DisclosureBlock)]
        (leads,) = [text for text in notes if text.startswith("95% (adjusted for 10 comparisons) is the level")]
        assert "extraction d9 (judged) and Pass rate had is 3, past the plan" in leads

    def test_the_campaign_code_page_reads_a_lead_at_the_aspect_page_s_places(self) -> None:
        """A lead's change is among the figures the code page sets its places from, as the aspect page's is: the
        extraction time, the same on every case of an arm, has intervals of no width, so its places come from its
        figures, and its change (0.5 ms) needs a decimal its levels (3.0 and 3.5 ms) do not."""
        campaign, bundle = _declared_bundle([], primary=["passed"], merit_axes=["quality", "latency"], graded=True)
        reports = {bundle.aspect: build_code_only_report(bundle, assembled_at="2026-12-15T00:00:00Z")}
        readings = campaign_readings(campaign, {bundle.aspect: bundle}, arms=campaign.arms)

        code = PageForms.of_campaign(readings, reports).contrast_places("p95_extract_ms", "measure")
        aspect = PageForms.of_bundle(bundle).contrast_places("p95_extract_ms", "measure")
        assert code is not None and code == aspect

    def test_a_confound_only_a_lead_carries_is_in_the_catalog(self) -> None:
        bundle = _bundle([], primary=["passed"], graded=True)
        leads = bundle.multiple_comparisons.exploratory
        assert leads is not None
        confounded = [
            comparison.model_copy(
                update={"mechanism_confounds": [Confound(dimension="served_model:judge", kind="served_model")]}
            )
            for comparison in leads.comparisons
        ]
        marked = bundle.model_copy(
            update={
                "multiple_comparisons": bundle.multiple_comparisons.model_copy(
                    update={"exploratory": leads.model_copy(update={"comparisons": confounded})}
                )
            }
        )

        assert "served_model:judge" in confound_catalog(marked, profile=toyhost_profile())


class TestTiming:
    def test_declared_before_the_first_result_it_is_no_late_criterion(self) -> None:
        late = _bundle(_TEN, primary=[_dim(0)]).reading_scope.late_criteria

        assert not [criterion for criterion in late if criterion.criterion == "primary_reading"]

    def test_declared_after_the_first_result_it_is_named_as_set_late_and_still_decides(self) -> None:
        """Timed at the aspect's question, as its bars are; disclosed, never enforced."""
        bundle = _bundle(_TEN, primary=[_dim(0)], asked_after_runs=True)

        late = [
            criterion for criterion in bundle.reading_scope.late_criteria if criterion.criterion == "primary_reading"
        ]
        assert [criterion.name for criterion in late] == [_dim(0)]
        assert late[0].set_at is not None
        assert _readings(_decision(bundle)) == [_dim(0)]


class TestTheDeclaration:
    def test_a_blank_or_repeated_reading_is_refused(self) -> None:
        with pytest.raises(ValidationError, match="names a blank reading"):
            minimal_aspect_design(merit_axes=["quality"], primary_readings=[" "])
        with pytest.raises(ValidationError, match="names passed more than once"):
            minimal_aspect_design(merit_axes=["quality"], primary_readings=["passed", "passed"])

    def test_it_is_stored_in_the_order_declared(self) -> None:
        design = minimal_aspect_design(merit_axes=["quality"], primary_readings=["passed", "field_accuracy"])

        assert design.to_dict()["primary_readings"] == ["passed", "field_accuracy"]

    @pytest.mark.parametrize(
        ("axes", "readings"),
        [
            (["quality"], ["passed", "field_accuracy", EVERY_FIELD_EMITTED]),
            (["quality", "cost"], ["cost_per_document_usd"]),
            ([], ["cost_per_document_usd", "passed"]),
        ],
    )
    def test_a_reading_the_question_s_family_could_hold_is_admitted(
        self, axes: list[MeritAxis], readings: list[str]
    ) -> None:
        refuse_an_undeclarable_design(
            minimal_aspect_design(merit_axes=axes, primary_readings=readings),
            behavior="b",
            template=toyhost_template(),
            profile=toyhost_profile(),
        )

    @pytest.mark.parametrize(
        ("axes", "reading"),
        [
            (["quality"], "cost_per_document_usd"),
            (["quality"], "field_acuracy"),
        ],
    )
    def test_a_reading_no_family_on_the_asked_axes_holds_is_refused_naming_what_is_offered(
        self, axes: list[MeritAxis], reading: str
    ) -> None:
        with pytest.raises(DesignRefused, match=f"primary_readings names '{reading}'") as refused:
            refuse_an_undeclarable_design(
                minimal_aspect_design(merit_axes=axes, primary_readings=[reading]),
                behavior="b",
                template=toyhost_template(),
                profile=toyhost_profile(),
            )
        assert "'field_accuracy'" in refused.value.remedy and "'passed'" in refused.value.remedy

    def test_it_is_refused_where_the_campaign_asks_no_question(self) -> None:
        with pytest.raises(DesignRefused, match="the campaign asks none"):
            refuse_an_undeclarable_design(
                minimal_aspect_design(primary_readings=["passed"]),
                behavior="b",
                template=toyhost_template(),
                profile=toyhost_profile(),
            )


# --- through campaign_create, the two routes a host takes ---------------------------------------------------------


def _toy_design(fixture: OpsFixture, **changes: Any) -> dict[str, Any]:
    """The toy host's aspect design as an author sends it, asking about every axis."""
    (aspect,) = fixture.campaign.aspects
    assert aspect.design is not None
    design = aspect.design.model_dump(mode="json", exclude={"merit_axes"})
    design.update(changes)
    return design


async def _outcome(fixture: OpsFixture, **arguments: Any) -> ActionOutcome:
    """``campaign_create`` over the toy host, through the door every transport takes."""
    tool: MountedTool = eval_catalogue().mount_all(standard_tools())[0]
    outcome = await tool.call(
        {
            "action": "campaign_create",
            "name": "primary readings",
            "subject_id": TOYHOST_SUBJECT.subject_id,
            "behavior": fixture.campaign.behavior,
            **arguments,
        },
        host=fixture.host,
        caller=CALLER,
    )
    assert isinstance(outcome, ActionOutcome)
    return outcome


async def _create(fixture: OpsFixture, **arguments: Any) -> dict[str, Any]:
    """The campaign line ``campaign_create`` answers with, where it creates one."""
    outcome = await _outcome(fixture, **arguments)
    assert outcome.refusal is None and outcome.structured is not None, outcome.text
    return outcome.structured


async def _refused(fixture: OpsFixture, **arguments: Any) -> str:
    """What ``campaign_create`` says in refusing, where it refuses as invalid."""
    outcome = await _outcome(fixture, **arguments)
    assert outcome.refusal is not None and outcome.refusal.kind == "validation_failed", outcome.text
    return outcome.text


def _launched(fixture: OpsFixture, campaign_id: str) -> EvalCampaign:
    """The documented workflow over a campaign declared with no runs: its arms' runs added, the control named, and
    then the results landing, so everything it declared came before its first result."""
    host = fixture.host.eval_host
    scope = fixture.campaign.scope_id
    corpus = {run_id: host.storage.load_eval_run(run_id, scope) for run_id in fixture.campaign.run_ids}
    fresh = {run_id: f"launched-{run_id}" for run_id in corpus}
    for run_id, run in corpus.items():
        assert run is not None
        host.storage.save_eval_run(run.model_copy(update={"id": fresh[run_id], "created_at": utc_now_iso()}))
    add_runs_to_campaign(host.storage, campaign_id, scope, list(fresh.values()), profile=host.profile)
    controlled = set_campaign_control(
        host.storage, campaign_id, scope, next(iter(fresh.values())), set_by="op", profile=host.profile
    )
    for run_id in corpus:
        for result in host.storage.query_eval_results_by_run(run_id, scope):
            host.storage.save_eval_result(
                result.model_copy(
                    update={"id": f"launched-{result.id}", "eval_run_id": fresh[run_id], "scored_at": utc_now_iso()}
                )
            )
    return controlled


def _declared_and_run(fixture: OpsFixture, **design: Any) -> EvalCampaign:
    """A campaign declared before any run (asking the toy question, its design as given) and then run to its
    results: what a host's finished round is."""
    host = fixture.host.eval_host
    declared = create_campaign(
        host.storage,
        {
            "name": "finished round",
            "subject_id": fixture.campaign.subject_id,
            "behavior": fixture.campaign.behavior,
            "question": fixture.campaign.question,
            "aspects": [{"label": fixture.campaign.behavior, "design": _toy_design(fixture, **design)}],
        },
        scope_id=fixture.campaign.scope_id,
        created_by="op",
        profile=host.profile,
    )
    return _launched(fixture, declared.id)


def _bundle_of(fixture: OpsFixture, campaign_id: str) -> AnalysisContextBundle:
    host = fixture.host.eval_host
    campaign = host.storage.load_campaign(campaign_id, fixture.campaign.scope_id)
    assert campaign is not None
    return assemble_context_bundle(campaign, storage=host.storage, profile=host.profile)


#: The reading the toy question is decided on in these tests: the field-accuracy measure every toy result carries.
_PRIMARY = "field_accuracy"


class TestDeclaredBeforeAnyRun:
    async def test_declared_with_the_aspect_nothing_reads_late_and_the_family_narrows(self) -> None:
        """A plain create before any run, its design naming the primary reading: the decision family is that reading
        alone, every other reading is a lead, and nothing is named late."""
        fixture = off_loop(ops_fixture)
        created = await _create(
            fixture,
            question=fixture.campaign.question,
            aspects=[{"label": fixture.campaign.behavior, "design": _toy_design(fixture, primary_readings=[_PRIMARY])}],
        )
        off_loop(_launched, fixture, created["id"])

        bundle = off_loop(_bundle_of, fixture, created["id"])
        family = _decision(bundle)
        assert _readings(family) == [_PRIMARY] and family.primary_readings == [_PRIMARY]
        assert bundle.multiple_comparisons.exploratory is not None
        assert _PRIMARY not in _readings(bundle.multiple_comparisons.exploratory)
        assert bundle.reading_scope.late_criteria == []

    async def test_a_reading_outside_the_aspect_is_refused_listing_the_offered(self) -> None:
        fixture = off_loop(ops_fixture)
        said = await _refused(
            fixture,
            question=fixture.campaign.question,
            aspects=[
                {"label": fixture.campaign.behavior, "design": _toy_design(fixture, primary_readings=["field_acuracy"])}
            ],
        )
        assert "primary_readings names 'field_acuracy'" in said and "'field_accuracy'" in said


class TestSetOnAFinishedRound:
    """A campaign already declared, its runs finished and their results stored, adopted by a create that sets its
    primary readings (``aspects_from`` with ``primary_readings``): only the primary readings are dated now."""

    async def test_only_the_primary_readings_read_late_and_the_adopted_aspect_keeps_its_time(self) -> None:
        fixture = off_loop(ops_fixture)
        round_a = off_loop(_declared_and_run, fixture)
        before = off_loop(_bundle_of, fixture, round_a.id)
        assert before.reading_scope.late_criteria == [], "the finished round was declared before its results"
        assert _PRIMARY in _readings(_decision(before)) and len(_readings(_decision(before))) > 1

        created = await _create(
            fixture, aspects_from=[round_a.id], primary_readings={fixture.campaign.behavior: [_PRIMARY]}
        )

        bundle = off_loop(_bundle_of, fixture, created["id"])
        (late,) = bundle.reading_scope.late_criteria
        assert (late.criterion, late.name) == ("primary_reading", _PRIMARY)
        assert bundle.declared is not None and bundle.declared.asked_at == round_a.aspects[0].asked_at
        assert bundle.declared.primary_readings_declared_at == late.set_at
        family = _decision(bundle)
        assert _readings(family) == [_PRIMARY] and family.primary_readings == [_PRIMARY]
        assert bundle.multiple_comparisons.exploratory is not None
        assert set(_readings(bundle.multiple_comparisons.exploratory)) == set(_readings(_decision(before))) - {_PRIMARY}

        report = build_code_only_report(bundle, assembled_at=utc_now_iso())
        timing = [
            block.text for block in report.blocks if isinstance(block, DisclosureBlock) and block.source == "timing"
        ]
        assert timing == [
            f"The primary reading on {fixture.campaign.behavior} was set after the results there existed, so it was "
            "not fixed in advance."
        ]

    async def test_the_source_campaign_is_left_as_it_was(self) -> None:
        fixture = off_loop(ops_fixture)
        round_a = off_loop(_declared_and_run, fixture)
        await _create(fixture, aspects_from=[round_a.id], primary_readings={fixture.campaign.behavior: [_PRIMARY]})

        source = off_loop(fixture.host.eval_host.storage.load_campaign, round_a.id, round_a.scope_id)
        assert source is not None and source.aspects == round_a.aspects

    @pytest.mark.parametrize(
        ("given", "fault"),
        [
            ({"extract_invoice_fields": ["field_acuracy"]}, "primary_readings names 'field_acuracy'"),
            ({"no-such-aspect": [_PRIMARY]}, "primary_readings names 'no-such-aspect', which is no adopted aspect"),
            ({"extract_invoice_fields": [_PRIMARY, _PRIMARY]}, "more than once"),
        ],
        ids=["outside-the-aspect", "no-adopted-aspect", "repeated"],
    )
    async def test_readings_the_adopted_aspect_cannot_decide_on_are_refused(
        self, given: dict[str, list[str]], fault: str
    ) -> None:
        fixture = off_loop(ops_fixture)
        round_a = off_loop(_declared_and_run, fixture)
        assert fixture.campaign.behavior == "extract_invoice_fields"

        said = await _refused(fixture, aspects_from=[round_a.id], primary_readings=given)
        assert fault in said
