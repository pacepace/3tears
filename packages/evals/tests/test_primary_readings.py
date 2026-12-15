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
- ``_names_a_primary``: matching the pass rate whether or not ``passed`` is named.
- ``late_criteria``: leaving the primary readings untimed.
- ``reading_scope``: labelling only off-axis readings exploratory.
- ``_refuse_unread_primary_readings``: dropping the call from the gate, or the axis-scope filter.
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import datetime, timedelta

import pytest
from pydantic import ValidationError

from threetears.evals.analysis import AnalysisContextBundle, ComparisonFamily, assemble_context_bundle
from threetears.evals.analysis.report.aspect.contrasts import contrast_rows
from threetears.evals.analysis.report.blocks import DisclosureBlock, TableBlock
from threetears.evals.analysis.report.build import build_code_only_report
from threetears.evals.kernel import CampaignArm
from threetears.evals.kernel.declaration import DesignRefused, refuse_an_undeclarable_design
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.metrics import MeritAxis
from threetears.evals.schema import EvalResult, RubricScore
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

#: Per-case score differences over twelve cases with a raw paired p of about 0.026: a separation tested alone, and not
#: once nine more readings and the pass rate share its family.
BORDERLINE = (1, 1, 1, 1, 1, 1, 0, 0, -1, 1, 0, 0)

#: A clear improvement, which survives a correction across ten readings.
CLEAR = (1, 1, 1, 1, 1, 1, 1, 1, 1, 1, 0, 1)

#: No difference in mean, with spread.
NOISE = (1, -1) * 6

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
) -> AnalysisContextBundle:
    """A control and one contrast over twelve cases, scored on one capability dimension per entry of ``differences``
    (the control 3 everywhere, the contrast 3 plus the difference), under the question "is the contrast better?" asked
    before the runs (a day after the last, with ``asked_after_runs``), its design declaring ``primary``."""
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
                goal_state_outcomes=[],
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
        design=minimal_aspect_design(merit_axes=merit_axes or ["quality"], primary_readings=list(primary)),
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
    return assemble_context_bundle(campaign, storage=ToyhostStorage(runs, results), profile=toyhost_profile())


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
