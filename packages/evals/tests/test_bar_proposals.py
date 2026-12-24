"""Bar proposals: a baseline campaign's incumbent is measured, and each measure with a better end gets a proposed bar.

:func:`~threetears.evals.analysis.propose_bars` is the ratchet's caller. It reads the baseline
campaign's one cell the way an analysis does, proposes a bar per declared directional measure, flags a
seed nothing could fail, and registers nothing.

Mutations that turn this file red (each run against a saved copy and restored from it):

- ``propose_bars``: removing the not-found raise; removing the one-cell refusal (a two-cell campaign
  then proposes from whichever cell came first); proposing on a directionless measure; reading the
  threshold off the cell's mean, median or interval end rather than the mean moved √2 − 1 of its
  permissive half-width; proposing
  on a measure observed once, which has no interval.
- ``BarRegistry._vacuity``: removing the permissive-end branch (a flat baseline then reads as a
  discriminating bar).
- A judged dimension: putting it back in ``not_proposed``; seeding it off the cell's judged mean with no interval, or
  off an interval other than its bar adjudication's; reading its vacuity against a measure's range or no range rather
  than its scale's (a seed of 0.8 on 1-5 then discriminates); skipping the registered-bar check; proposing one a host
  measure is named after.
"""

from __future__ import annotations

import math
from collections.abc import Callable, Sequence
from dataclasses import replace

import pytest

from threetears.evals.analysis import BaselineBarProposals, assemble_context_bundle, propose_bars
from threetears.evals.kernel import NotFoundError, ValidationFailedError
from threetears.evals.schema import EvalResult, EvalRun, RubricScale, RubricScore
from threetears.evals.kernel import MetricDescriptor
from threetears.evals.kernel.host import EvalHost, MeasureRegistry
from threetears.evals.analysis.stats import bar_seed, mean_interval
from threetears.evals.kernel.analysis_measures import BarVerdict
from threetears.evals.kernel.host.bars import Bar, BarProposal, BarRegistrationError, BarRegistry
from packages.evals.tests.factories import memory_storage, make_campaign
from packages.evals.tests.fixtures.toyhost.corpus import (
    TOYHOST_JUDGED_DIMENSION,
    TOYHOST_SCOPE,
    toyhost_batch,
    toyhost_measurements,
)
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.fixtures.toyhost.profile import (
    FIELD_COUNT_ERROR,
    TOYHOST_EXTRACTION_FAMILY,
    TOYHOST_MEASURES,
    toyhost_profile,
)

BEHAVIOR = "extract_invoice_fields"


def _batch(chunk_tokens: int) -> EvalRun:
    return toyhost_batch(
        chunk_tokens=chunk_tokens,
        retriever_top_k=3,
        extraction_schema="v1",
        ocr_engine_version="tess-5.3.1",
        reviewer_pool="pool-a",
        grader_version="grade-2.1.0",
    )


def _host(
    batches: Sequence[tuple[EvalRun, list[EvalResult]]],
    campaign_id: str = "baseline",
    *,
    extra_measures: Sequence[MetricDescriptor] = (),
    extra_bars: Sequence[Bar] = (),
) -> EvalHost:
    storage, _ = memory_storage()
    for run, results in batches:
        storage.save_eval_run(run)
        for result in results:
            storage.save_eval_result(result)
    storage.save_campaign(
        make_campaign(
            id=campaign_id,
            scope_id=TOYHOST_SCOPE,
            name="incumbent baseline",
            subject_id=batches[0][0].subject_snapshot.subject_id,
            subject_kind="extractor_config",
            behavior=BEHAVIOR,
            run_ids=[run.id for run, _ in batches],
            created_by="test:fixture",
        )
    )
    profile = toyhost_profile()
    if extra_measures:
        profile = replace(profile, measures=_measures(*extra_measures))
    if extra_bars:
        profile = replace(profile, bars=BarRegistry((*profile.bars.bars, *extra_bars)))
    return toyhost_host(storage=storage, profile=profile)


def _measures(*extra: MetricDescriptor) -> MeasureRegistry:
    """The toy host's measures plus ``extra``."""
    return MeasureRegistry((*TOYHOST_MEASURES, *extra), families=(TOYHOST_EXTRACTION_FAMILY,))


def _review_spend() -> MetricDescriptor:
    """A host spend: lower is better, never below zero, so the interval on its mean is the skewed one."""
    return MetricDescriptor.model_validate(
        {
            "name": "review_spend",
            "reader_name": "Review spend",
            "data_type": "numeric",
            "family": TOYHOST_EXTRACTION_FAMILY.name,
            "transferability_class": "mechanical",
            "attribution_scope": "subsystem",
            "description": "What the review of one extraction cost.",
            "higher_is_better": False,
            "unit": "usd",
            "nonnegative": True,
        }
    )


def _directionless(name: str, data_type: str | None, *, diagnostic: bool = False) -> MetricDescriptor:
    """A code-graded measure with no better end, of ``data_type``."""
    return MetricDescriptor.model_validate(
        {
            "name": name,
            "reader_name": name.replace("_", " ").capitalize(),
            "data_type": data_type,
            "family": TOYHOST_EXTRACTION_FAMILY.name,
            "transferability_class": "mechanical",
            "attribution_scope": "subsystem",
            "description": f"A {data_type} measure with no better end.",
            "diagnostic": diagnostic,
        }
    )


def _measured(chunk_tokens: int, *, field_accuracy: float) -> tuple[EvalRun, list[EvalResult]]:
    batch = _batch(chunk_tokens)
    return batch, toyhost_measurements(
        batch, profile=toyhost_profile(), cost_usd=0.02, total_ms=900.0, field_accuracy=field_accuracy
    )


def _flat(chunk_tokens: int) -> tuple[EvalRun, list[EvalResult]]:
    """A baseline whose quality measure sat at zero on every observation — bottomed out."""
    batch, results = _measured(chunk_tokens, field_accuracy=0.5)
    return batch, [
        result.model_copy(update={"host_measures": {**result.host_measures, "field_accuracy": 0.0}})
        for result in results
    ]


def _proposals(host: EvalHost) -> BaselineBarProposals:
    return propose_bars(host, "baseline", scope_id=TOYHOST_SCOPE)


class TestAFlatBaselineIsFlaggedVacuous:
    """Done when: a proposal against a flat baseline is flagged vacuous."""

    def test_a_quality_measure_bottomed_out_at_its_floor_proposes_a_bar_nothing_can_fail(self) -> None:
        result = _proposals(_host([_flat(256)]))

        accuracy = next(p for p in result.proposals if p.bar.measure == "field_accuracy")
        assert accuracy.bar.threshold == 0.0
        assert accuracy.vacuous and accuracy.bar.vacuous_seed
        assert "cleared by every value" in accuracy.reason
        assert accuracy in result.vacuous

    def test_a_baseline_that_discriminates_is_not_flagged(self) -> None:
        # 0.95 tightens the registered 0.92, and sits well off the measure's floor.
        result = _proposals(_host([_measured(256, field_accuracy=0.95)]))

        accuracy = next(p for p in result.proposals if p.bar.measure == "field_accuracy")
        assert accuracy.bar.threshold == pytest.approx(0.95, abs=0.02)
        assert not accuracy.vacuous and accuracy.reason == ""
        assert accuracy.bar.behavior == BEHAVIOR and accuracy.bar.higher_is_better


class TestWhatAProposalReads:
    def test_the_threshold_is_the_cells_mean_moved_by_its_own_error_and_the_rationale_says_where_it_came_from(
        self,
    ) -> None:
        """Anchored at the mean, moved √2 − 1 of the permissive half-width, so its own error misses it at the nominal rate (#593)."""
        run, results = _measured(256, field_accuracy=0.8)
        # Skewed on purpose — one observation far below the rest — so the mean, the median and the
        # interval's low end all differ and a threshold read off the wrong statistic cannot pass by
        # coincidence.
        values = [0.0, *[0.9] * (len(results) - 1)]
        results = [
            result.model_copy(update={"host_measures": {**result.host_measures, "field_accuracy": value}})
            for result, value in zip(results, values, strict=True)
        ]
        host = _host([(run, results)])
        # The interval the cell's own summary states — read, not recomputed, so the seed is checked
        # against whatever rule the summary's interval follows.
        campaign = host.storage.load_campaign("baseline", TOYHOST_SCOPE)
        assert campaign is not None
        (cell,) = assemble_context_bundle(campaign, storage=host.storage, profile=host.profile).cell_measures
        (summary,) = [summary for summary in cell.measures.measures if summary.name == "field_accuracy"]
        assert summary.mean is not None and summary.ci_low is not None

        accuracy = next(p for p in _proposals(host).proposals if p.bar.measure == "field_accuracy")

        # A share that is no yes/no rate states an interval reaching further below than the t interval does. The seed
        # is placed from the clustered t interval, clipped to the range, as a spend's is: a seed moved toward the
        # further end sits lower and catches fewer real falls.
        assert summary.sem is not None
        t_interval = mean_interval(summary.mean, summary.sem, summary.n_independent, value_range=(0.0, 1.0))
        assert t_interval is not None and summary.ci_low < t_interval[0], "the stated interval is the wider one"
        expected = summary.mean - (math.sqrt(2) - 1) * (summary.mean - t_interval[0])
        assert accuracy.bar.threshold == pytest.approx(expected)
        assert accuracy.bar.threshold > summary.mean - (math.sqrt(2) - 1) * (summary.mean - summary.ci_low)
        assert t_interval[0] < accuracy.bar.threshold < summary.mean, "neither end: the mean, moved by its own error"
        assert accuracy.bar.threshold != pytest.approx(0.9), "the median would be 0.9"
        assert "baseline" in accuracy.bar.rationale and f"{len(values)} observations" in accuracy.bar.rationale
        assert (
            "√2 − 1 of the way to the low end of its 95% clustered t interval over the cases" in accuracy.bar.rationale
        )
        assert "the interval a bar on it is read on is widened for skew" in accuracy.bar.rationale
        assert "nominal rate" not in accuracy.bar.rationale, "no miss rate is claimed where the bar reads a wider end"

    def test_a_measure_observed_once_has_no_interval_and_is_not_proposed(self) -> None:
        """One value vouches for no interval, so no bar is seeded on it rather than one at the value."""
        run, results = _measured(256, field_accuracy=0.95)
        host = _host([(run, results[:1])])

        result = _proposals(host)

        assert "field_accuracy" not in {proposal.bar.measure for proposal in result.proposals}
        assert "no interval" in result.not_proposed["field_accuracy"]

    def test_a_spend_on_four_cases_is_not_proposed_and_the_reason_is_the_case_count(self) -> None:
        """Twelve observations of four cases state a standard error and no interval (a spend or a time has none
        under five cases above zero), so the reason is that, with what would give one, never "a single observation"."""
        run, results = _measured(256, field_accuracy=0.95)
        four = sorted({result.test_case_id for result in results})[:4]
        kept = [
            result.model_copy(
                update={
                    "host_measures": {
                        **result.host_measures,
                        "review_spend": 0.01 * (1 + four.index(result.test_case_id)),
                    }
                }
            )
            for result in results
            if result.test_case_id in four
        ]
        result = _proposals(_host([(run, kept)], extra_measures=[_review_spend()]))

        assert len(kept) > 4, "several observations of each case"
        assert result.not_proposed["review_spend"] == (
            "no interval: a spend or a time states one from 5 cases above zero, and this has fewer (4 cases), so "
            "nothing would account for the seed's own error"
        )
        assert "field_accuracy" in {proposal.bar.measure for proposal in result.proposals}

    def test_a_spend_is_seeded_from_the_t_interval_not_the_wider_skewed_one(self) -> None:
        """The interval a skewed spend states reaches many times its mean, so a seed moved toward that end is a bar
        no regression breaks. The seed moves toward the clustered t interval's end and the rationale says which."""
        run, results = _measured(256, field_accuracy=0.95)
        five = sorted({result.test_case_id for result in results})[:5]
        dear = {five[4]: 2.0}
        kept = [
            result.model_copy(
                update={"host_measures": {**result.host_measures, "review_spend": dear.get(result.test_case_id, 0.002)}}
            )
            for result in results
            if result.test_case_id in five
        ]
        host = _host([(run, kept)], extra_measures=[_review_spend()])
        campaign = host.storage.load_campaign("baseline", TOYHOST_SCOPE)
        assert campaign is not None
        (cell,) = assemble_context_bundle(campaign, storage=host.storage, profile=host.profile).cell_measures
        (summary,) = [summary for summary in cell.measures.measures if summary.name == "review_spend"]
        assert summary.mean is not None and summary.sem is not None and summary.ci_high is not None
        t_interval = mean_interval(summary.mean, summary.sem, summary.n_independent, floor=0.0)
        assert t_interval is not None
        assert summary.ci_high > 10 * summary.mean, "the fixture reaches the widened upper end"

        spend = next(p for p in _proposals(host).proposals if p.bar.measure == "review_spend")

        assert spend.bar.threshold == pytest.approx(bar_seed(summary.mean, t_interval, higher_is_better=False))
        assert summary.mean < spend.bar.threshold < 2.2 * summary.mean, "1 + (√2 − 1) · t on 4 degrees of freedom"
        assert "high end of its 95% clustered t interval" in spend.bar.rationale
        assert "nominal rate" not in spend.bar.rationale, "no miss rate is established on skewed values"

    def test_a_baseline_below_the_registered_bar_is_flagged_as_loosening_it(self) -> None:
        result = _proposals(_host([_measured(256, field_accuracy=0.8)]))

        accuracy = next(p for p in result.proposals if p.bar.measure == "field_accuracy")
        assert accuracy.vacuous and "does not tighten it" in accuracy.reason

    def test_measures_no_bar_could_be_proposed_on_are_named_with_why(self) -> None:
        run, results = _measured(256, field_accuracy=0.95)
        # A declared diagnostic: carried onto the cell, and with no better end a bar could clear.
        results = [
            result.model_copy(update={"host_measures": {**result.host_measures, FIELD_COUNT_ERROR: 1.0}})
            for result in results
        ]
        result = _proposals(_host([(run, results)]))

        proposed = {proposal.bar.measure for proposal in result.proposals}
        assert proposed, "the incumbent was measured on declared measures; a proposal set must not be empty"
        assert not proposed & set(result.not_proposed), "a measure is either proposed or named, never both"
        assert "cost_usd" in result.not_proposed, "an engine-core measure this host does not declare"
        assert "does not declare" in result.not_proposed["cost_usd"]
        assert FIELD_COUNT_ERROR in result.not_proposed, "the directionless measure the cell carries"
        assert "a diagnostic" in result.not_proposed[FIELD_COUNT_ERROR]
        assert result.behavior == BEHAVIOR and result.campaign_id == "baseline"

    def test_nothing_is_registered(self) -> None:
        host = _host([_flat(256)])
        before = host.profile.bars.bars
        _proposals(host)
        assert host.profile.bars.bars == before


class TestEachDirectionlessKindIsNamedForWhatItIs:
    """A directionless measure is described by its declared kind — a text measure is not "a raw count"."""

    @pytest.mark.parametrize(
        ("data_type", "diagnostic", "what"),
        [
            ("numeric", False, "a raw count"),
            ("numeric", True, "a diagnostic"),
            ("text", False, "a text measure"),
            ("categorical", False, "a categorical measure"),
            ("boolean", False, "a boolean condition"),
            (None, False, "an undescribed measure"),
        ],
    )
    def test_the_ratchet_names_the_measure_s_kind(self, data_type: str | None, diagnostic: bool, what: str) -> None:
        measure = _directionless("reviewer_note", data_type, diagnostic=diagnostic)
        with pytest.raises(BarRegistrationError, match=f"declares no better direction — {what}"):
            toyhost_profile().bars.propose(
                behavior=BEHAVIOR,
                measure=measure.name,
                observed=1.0,
                measures=_measures(measure),
                rationale="no such thing as clearing this",
            )

    def test_a_text_measure_the_cell_carries_is_named_a_text_measure_by_the_proposer(self) -> None:
        """End to end: the measure reaches the cell as text, and the not-proposed reason says so."""
        note = _directionless("reviewer_note", "text")
        run, results = _measured(256, field_accuracy=0.95)
        results = [
            result.model_copy(update={"host_measures": {**result.host_measures, note.name: "looks fine"}})
            for result in results
        ]

        result = _proposals(_host([(run, results)], extra_measures=(note,)))

        assert result.not_proposed[note.name] == "it is a text measure, with no better end to clear"


def _judged() -> tuple[EvalRun, list[EvalResult]]:
    """A baseline the reviewer pool scored on layout fidelity, 1-5, beside the same host measures :func:`_measured`
    gives at 0.95: 2, 3 or 4 by document, and a point higher on each document's third repeat, a mean of 3 1/3.

    The documents differ on purpose. Scores that differ only between repeats leave every case at one mean, and an
    interval over cases with no spread between them has no width to seed from."""
    batch = _batch(256)
    results = toyhost_measurements(
        batch, profile=toyhost_profile(), cost_usd=0.02, total_ms=900.0, field_accuracy=0.95, layout_fidelity=3
    )
    return _rescored(
        (batch, results),
        lambda result: 2 + int(result.test_case_id.removeprefix("doc-")) % 3 + int(result.k_iteration == 3),
        scale="ordinal",
    )


def _rescored(
    baseline: tuple[EvalRun, list[EvalResult]], score: Callable[[EvalResult], int], *, scale: RubricScale
) -> tuple[EvalRun, list[EvalResult]]:
    """``baseline`` with every result's judged dimension scored ``score(result)`` on ``scale``."""
    run, results = baseline
    return run, [
        result.model_copy(
            update={
                "rubric_scores": [
                    RubricScore(dim=TOYHOST_JUDGED_DIMENSION, score=score(result), scale=scale, axis="capability")
                ]
            }
        )
        for result in results
    ]


def _judged_bar(threshold: float) -> Bar:
    """A registered bar on the toy host's judged dimension."""
    return Bar(
        behavior=BEHAVIOR,
        measure=TOYHOST_JUDGED_DIMENSION,
        threshold=threshold,
        higher_is_better=True,
        rationale="below this the reviewers rebuild the line items by hand",
        judged=True,
    )


def _verdict(baseline: tuple[EvalRun, list[EvalResult]]) -> BarVerdict:
    """The verdict a bar registered on the judged dimension gets on ``baseline``'s cell — what a proposal must be
    seeded on, read off the bundle's own adjudication rather than recomputed."""
    host = _host([baseline], extra_bars=[_judged_bar(1.5)])
    campaign = host.storage.load_campaign("baseline", TOYHOST_SCOPE)
    assert campaign is not None
    bundle = assemble_context_bundle(campaign, storage=host.storage, profile=host.profile)
    (adjudication,) = [bar for bar in bundle.bar_adjudications if bar.measure_id == TOYHOST_JUDGED_DIMENSION]
    (verdict,) = adjudication.verdicts
    return verdict


def _on_the_dimension(result: BaselineBarProposals) -> BarProposal:
    (proposal,) = [proposal for proposal in result.proposals if proposal.bar.measure == TOYHOST_JUDGED_DIMENSION]
    return proposal


class TestAJudgedDimensionIsProposedOn:
    """Done when: each judged dimension of the baseline's cell with a mean and an interval gets a judged bar, seeded
    on the interval its verdict will be read on, vacuity read against its own scale."""

    # Each baseline is built when its test runs, never at import: a run built at import stamps the clock then.
    @pytest.mark.parametrize(
        ("build", "score_range"),
        [
            (_judged, (1.0, 5.0)),
            # Pass on the first two repeats of each document, fail on the third: a pass rate of 2/3, on 0-1.
            (lambda: _rescored(_judged(), lambda result: int(result.k_iteration != 3), scale="pass_fail"), None),
        ],
        ids=["1-5", "pass/fail"],
    )
    def test_the_seed_is_the_verdict_s_own_mean_moved_by_its_own_error(
        self, build: Callable[[], tuple[EvalRun, list[EvalResult]]], score_range: tuple[float, float] | None
    ) -> None:
        """A pass rate is seeded from the interval its verdict states. A mean score is seeded from its clustered t
        interval, clipped to the scale: the interval its verdict is read on reaches further below, and a seed moved
        toward that end catches fewer real falls."""
        baseline = build()
        verdict = _verdict(baseline)
        assert verdict.value is not None and verdict.ci_low is not None and verdict.ci_high is not None
        seeded_from = (verdict.ci_low, verdict.ci_high)
        if score_range is not None:
            assert verdict.sem is not None
            t_interval = mean_interval(verdict.value, verdict.sem, verdict.n_independent, value_range=score_range)
            assert t_interval is not None and verdict.ci_low <= t_interval[0]
            seeded_from = t_interval

        result = _proposals(_host([baseline]))
        proposal = _on_the_dimension(result)

        assert proposal.bar.judged and proposal.bar.higher_is_better and proposal.bar.behavior == BEHAVIOR
        assert proposal.bar.threshold == pytest.approx(bar_seed(verdict.value, seeded_from, higher_is_better=True))
        assert ("clustered t interval over the cases" in proposal.bar.rationale) == (score_range is not None)
        assert verdict.ci_low < proposal.bar.threshold < verdict.value, "neither end: the mean, moved by its own error"
        assert not proposal.vacuous and proposal.reason == ""
        assert TOYHOST_JUDGED_DIMENSION not in result.not_proposed
        assert f"{verdict.n} scores of {verdict.n_independent} cases" in proposal.bar.rationale

    def test_a_seed_at_the_floor_of_1_to_5_is_flagged_vacuous(self) -> None:
        # Every score 1, the bottom of the scale: the seed is the floor, which every score clears.
        proposal = _on_the_dimension(_proposals(_host([_rescored(_judged(), lambda _: 1, scale="ordinal")])))

        assert proposal.bar.threshold == pytest.approx(1.0)
        assert proposal.vacuous and "cleared by every value" in proposal.reason and "[1.0, 5.0]" in proposal.reason

    def test_a_pass_rate_of_none_is_flagged_vacuous_at_the_pass_fail_floor(self) -> None:
        # Every score a fail: a pass rate of 0, the floor of 0-1.
        proposal = _on_the_dimension(_proposals(_host([_rescored(_judged(), lambda _: 0, scale="pass_fail")])))

        assert proposal.bar.threshold == pytest.approx(0.0)
        assert proposal.vacuous and "cleared by every value" in proposal.reason and "[0.0, 1.0]" in proposal.reason

    def test_a_seed_below_a_registered_judged_bar_is_flagged_as_loosening_it(self) -> None:
        # Registered at 4.5; the incumbent scores about 3.3, so its seed would lower the standard in force.
        proposal = _on_the_dimension(_proposals(_host([_judged()], extra_bars=[_judged_bar(4.5)])))

        assert proposal.vacuous
        assert "already registered at 4.5" in proposal.reason and "does not tighten it" in proposal.reason

    def test_a_seed_above_a_registered_judged_bar_tightens_it(self) -> None:
        proposal = _on_the_dimension(_proposals(_host([_judged()], extra_bars=[_judged_bar(1.5)])))

        assert not proposal.vacuous and proposal.reason == ""

    def test_a_judged_dimension_scored_once_is_not_proposed_and_says_why(self) -> None:
        run, results = _judged()

        result = _proposals(_host([(run, results[:1])]))

        assert not any(proposal.bar.judged for proposal in result.proposals)
        assert result.not_proposed[TOYHOST_JUDGED_DIMENSION] == (
            "it was scored 1 time(s), and a single score has no interval to seed a threshold from — nothing would "
            "account for the seed's own error"
        )

    def test_a_judged_dimension_a_host_measure_is_named_after_is_refused_as_registration_refuses_it(self) -> None:
        # A bar's name resolves to the measure first, so a bar on this name would never read the judged dimension.
        namesake = MetricDescriptor.model_validate(
            {
                "name": TOYHOST_JUDGED_DIMENSION,
                "reader_name": "Layout fidelity, computed",
                "data_type": "numeric",
                "family": TOYHOST_EXTRACTION_FAMILY.name,
                "transferability_class": "mechanical",
                "attribution_scope": "subsystem",
                "description": "A host measure sharing the judged dimension's name.",
                "higher_is_better": True,
                "value_range": [0.0, 1.0],
            }
        )

        result = _proposals(_host([_judged()], extra_measures=[namesake]))

        assert not any(proposal.bar.judged for proposal in result.proposals)
        assert "this host declares a measure by that name" in result.not_proposed[TOYHOST_JUDGED_DIMENSION]

    def test_host_measure_proposals_are_unchanged_by_a_judged_dimension_beside_them(self) -> None:
        plain = _proposals(_host([_measured(256, field_accuracy=0.95)]))
        judged = _proposals(_host([_judged()]))

        assert judged.proposals[: len(plain.proposals)] == plain.proposals, "the measures' proposals, first, unchanged"
        assert [proposal.bar.measure for proposal in judged.proposals[len(plain.proposals) :]] == [
            TOYHOST_JUDGED_DIMENSION
        ]
        assert judged.not_proposed == plain.not_proposed


class TestTheRatchetOnAJudgedDimension:
    """:meth:`BarRegistry.propose` given a judged dimension's scale: a judged bar, vacuity on that scale."""

    @pytest.mark.parametrize(
        ("scale", "observed", "vacuous"),
        [
            ("ordinal", 1.0, True),
            ("ordinal", 0.8, True),
            ("ordinal", 1.2, False),
            ("pass_fail", 0.0, True),
            ("pass_fail", 0.8, False),
        ],
    )
    def test_vacuity_is_read_against_the_dimension_s_own_scale(
        self, scale: RubricScale, observed: float, vacuous: bool
    ) -> None:
        proposal = toyhost_profile().bars.propose(
            behavior=BEHAVIOR,
            measure=TOYHOST_JUDGED_DIMENSION,
            observed=observed,
            measures=_measures(),
            rationale="the incumbent's judged baseline",
            scale=scale,
        )

        assert proposal.bar.judged and proposal.bar.higher_is_better
        assert proposal.vacuous is vacuous

    def test_a_host_measure_s_name_is_refused_as_a_judged_bar(self) -> None:
        with pytest.raises(BarRegistrationError, match="this host declares a measure by that name"):
            toyhost_profile().bars.propose(
                behavior=BEHAVIOR,
                measure="field_accuracy",
                observed=0.9,
                measures=_measures(),
                rationale="a judged bar on a measure's name",
                scale="pass_fail",
            )


class TestRefusals:
    def test_an_unknown_campaign_is_refused(self) -> None:
        host = _host([_measured(256, field_accuracy=0.95)])
        with pytest.raises(NotFoundError):
            propose_bars(host, "no-such-campaign", scope_id=TOYHOST_SCOPE)

    def test_a_campaign_of_two_arms_is_not_a_baseline(self) -> None:
        host = _host([_measured(256, field_accuracy=0.95), _measured(1024, field_accuracy=0.97)])
        with pytest.raises(ValidationFailedError, match="measured 2 cells, and a baseline is one configuration"):
            _proposals(host)
