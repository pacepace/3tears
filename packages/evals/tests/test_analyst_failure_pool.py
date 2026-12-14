"""The failures an analyst's examples are a sample of, and the cases two aspects share.

Contracts held here (``threetears.evals.analysis.report_input_build.report_input`` with ``counted``, as
``analyst.snapshot.analyst_input`` builds a snapshot's input; ``analyst.facts.examples_list`` and
``campaign_overview``; the ``count.examples``, ``count.failures`` and ``overlap`` key families; the example cards):

- **each slice's failed trials are counted off the bundle**, every trial its pass rule failed, for any cause, so
  every kept example falls in a slice that failed at least as often as it was kept from; an aspect whose bundle left
  failures out is not counted, and reads as not known;
- **examples_list says what the examples are a sample of**: per aspect and arm the filters keep, how many it froze
  against how many failed, and why not where the snapshot does not count them (a bare input);
- **an example carries the start of what its case asked**, where the bundle holds it;
- **a planner's input counts nothing**, so its view is what it was;
- **which cases two aspects ran** is counted off the bundle's case ids, keyed and listed by the overview, and reads
  as not known where the snapshot does not hold them;
- **an example card names its aspect** where the input holds more than one;
- **the failures key and the scoreboard's failed count** read the same trials, and each one's key text says so, and
  that the examples are noughts on the primary judged dimension, no sample of every failure.

Every expectation is computed from the bundle or the input, never typed.
"""

from __future__ import annotations

from itertools import combinations

import pytest
from threetears.evals.analysis.analyst.blocks import block_render
from threetears.evals.analysis.analyst.facts import campaign_overview, examples_list
from threetears.evals.analysis.analyst.keys import figure_keys_check
from threetears.evals.analysis.analyst.snapshot import analyst_input, frozen_input
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report.figure_keys import reader_name, resolve
from threetears.evals.analysis.report.input_build import EXAMPLE_EXCERPT_CHARS, report_input
from threetears.evals.analysis.report.keys.counts import OVERLAP_WORDS
from threetears.evals.analysis.report_input import ReportInput, report_input_digest, report_input_document_digest
from threetears.evals.kernel.chart_query import ChartQuery

from packages.evals.tests.analyst_support import (
    KAIRO,
    SHAPE_NAMES,
    budget_inputs,
    fixture_inputs,
    fixture_snapshots,
    shape_bundle,
)
from packages.evals.tests.figure_support import figure_number
from packages.evals.tests.fixtures.report_inputs.dataset import kairo_bundle
<<<<<<< HEAD
from threetears.evals.analysis.analyst.blocks import block_render
from threetears.evals.analysis.analyst.facts import campaign_overview, examples_list
from threetears.evals.analysis.analyst.keys import figure_keys_check
from threetears.evals.analysis.analyst.snapshot import analyst_input, frozen_input
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report_input import report_input_digest, report_input_document_digest
from threetears.evals.analysis.report.figure_keys import reader_name, resolve
from threetears.evals.analysis.report.keys.counts import OVERLAP_WORDS
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report_input_build import EXAMPLE_EXCERPT_CHARS, report_input
from threetears.evals.kernel.chart_query import ChartQuery
||||||| merged common ancestors
from threetears.evals.analysis.analyst.blocks import block_render
from threetears.evals.analysis.analyst.facts import campaign_overview, examples_list
from threetears.evals.analysis.analyst.keys import figure_keys_check
from threetears.evals.analysis.analyst.snapshot import analyst_input, frozen_input
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report_input import report_input_digest, report_input_document_digest
from threetears.evals.analysis.report.figure_keys import reader_name, resolve
from threetears.evals.analysis.report.keys.counts import OVERLAP_WORDS
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report.input_build import EXAMPLE_EXCERPT_CHARS, report_input
from threetears.evals.kernel.chart_query import ChartQuery
=======
>>>>>>> origin/develop


def _bundles() -> dict[str, CampaignBundle]:
    return {KAIRO: kairo_bundle(), **{name: shape_bundle(name) for name in SHAPE_NAMES}}


#: Every campaign frozen from its bundle, by name.
BUNDLES = _bundles()


def _counted(name: str) -> ReportInput:
    if name == KAIRO:
        return frozen_input(fixture_snapshots("s")[KAIRO])
    return budget_inputs()[name]


def _failures(bundle: CampaignBundle) -> dict[tuple[str, str, str | None], int]:
    """Each slice's failed trials, read off the bundle's trials: every one its pass rule failed."""
    counted: dict[tuple[str, str, str | None], int] = {}
    for aspect in bundle.aspects:
        for trial in aspect.trials:
            key = (aspect.aspect, bundle.label_of(trial.arm), trial.stratum)
            counted[key] = counted.get(key, 0) + int(trial.state == "failed")
    return counted


def _every_failure_held(bundle: CampaignBundle) -> bool:
    return all(
        aspect.trials_omitted == 0 or any(trial.state == "passed" for trial in aspect.trials)
        for aspect in bundle.aspects
    )


@pytest.mark.parametrize("name", sorted(BUNDLES))
def test_each_slices_failed_trials_are_counted_off_the_bundle(name: str) -> None:
    bundle, held = BUNDLES[name], _counted(name)
    assert _every_failure_held(bundle), "each fixture bundle holds every failure"
    assert held.failed_trials is not None
    read = {(row.aspect, row.arm, row.stratum): row.failed for row in held.failed_trials}
    assert read == _failures(bundle)
    for example in held.examples:
        kept = sum(
            (e.aspect, e.arm, e.stratum) == (example.aspect, example.arm, example.stratum) for e in held.examples
        )
        assert read[example.aspect or "", example.arm or "", example.stratum] >= kept


def test_the_failures_key_reads_the_scoreboards_failed_trials_and_says_what_the_examples_are() -> None:
    """Kairo's analyst read `count.failures` at 126 beside the scoreboard's 200 failed: a key named failures counted
    noughts on one judged dimension. It counts every trial the pass rule failed, so each arm's reads the scoreboard's;
    its own text says so, and that the examples are noughts on the primary judged dimension, no sample of them."""
    held = _counted(KAIRO)
    assert held.failed_trials is not None and held.primary_judged is not None
    lead = held.aspects[0].id
    for arm, row in held.scoreboard.items():
        assert resolve(f"count.failures.{lead}.{arm}", held).value == sum(row.failed.values())
    arm = next(iter(held.scoreboard))
    failures, board = figure_keys_check(held, [f"count.failures.{lead}.{arm}", f"scoreboard.{arm}.failed"]).keys
    assert failures.status == board.status == "reads"
    assert failures.what is not None and board.what is not None
    assert "`scoreboard.<arm>.failed`" in failures.what and "primary judged dimension" in failures.what
    assert "`count.failures.<aspect>.<arm>`" in board.what


def test_an_aspect_whose_bundle_left_failures_out_is_not_counted_and_reads_as_not_known() -> None:
    bundle = shape_bundle("s3")
    capped, whole = bundle.aspects
    failing = [trial for trial in capped.trials if trial.state != "passed"]
    left_out = capped.model_copy(update={"trials": failing[:1], "trials_omitted": len(capped.trials) - 1})
    held = analyst_input(bundle.model_copy(update={"aspects": [left_out, whole]}))
    assert held.failed_trials is not None
    assert {row.aspect for row in held.failed_trials} == {whole.aspect}
    arm = held.arms[0].id
    with pytest.raises(UnstatedFigure):
        resolve(f"count.failures.{capped.aspect}.{arm}", held)
    with pytest.raises(UnstatedFigure):
        resolve("count.failures", held)
    pair = f"overlap.{capped.aspect}.{whole.aspect}"
    assert resolve(f"{pair}.same", held).value == OVERLAP_WORDS["unknown"]
    with pytest.raises(UnstatedFigure):
        resolve(f"{pair}.shared", held)


def _inputs() -> dict[str, ReportInput]:
    held = dict(fixture_inputs())
    return held | {name: _counted(name) for name in BUNDLES}


#: Every input examples_list is held to: the bare fixtures, and every campaign frozen from its bundle.
INPUTS = _inputs()


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_examples_list_says_how_many_it_kept_of_how_many_failed(name: str) -> None:
    held = INPUTS[name]
    listing = examples_list(held, {}, limit=200)
    named = {(e.aspect, e.arm) for e in held.examples if e.aspect is not None and e.arm is not None}
    named |= {(row.aspect, row.arm) for row in held.failed_trials or ()}
    assert {(row.aspect, str(row.arm.value)) for row in listing.kept_from} == named
    for row in listing.kept_from:
        arm = str(row.arm.value)
        kept = [e for e in held.examples if (e.aspect, e.arm) == (row.aspect, arm)]
        assert row.kept.value == len(kept)
        if held.failed_trials is None:
            assert row.failed is None and row.unknown, "a bare input does not count the run's failures"
            continue
        failed = sum(r.failed for r in held.failed_trials if (r.aspect, r.arm) == (row.aspect, arm))
        assert row.failed is not None and row.failed.value == failed >= len(kept)
        assert not row.unknown


@pytest.mark.parametrize("name", sorted(BUNDLES))
def test_a_slice_kept_from_more_failures_than_it_shows_says_so(name: str) -> None:
    held = _counted(name)
    rows = examples_list(held, {}, limit=200).kept_from
    short = [row for row in rows if row.failed is not None and figure_number(row.failed) > figure_number(row.kept)]
    expected = {
        (row.aspect, row.arm)
        for row in held.failed_trials or ()
        if sum(r.failed for r in held.failed_trials or () if (r.aspect, r.arm) == (row.aspect, row.arm))
        > sum((e.aspect, e.arm) == (row.aspect, row.arm) for e in held.examples)
    }
    assert {(row.aspect, str(row.arm.value)) for row in short} == expected
    assert expected, "every bundle fixture keeps fewer examples than some slice failed"


def test_a_stratum_filter_counts_within_the_stratum() -> None:
    held = _counted(KAIRO)
    example = next(e for e in held.examples if e.stratum is not None)
    rows = examples_list(held, {}, stratum_filter=example.stratum, limit=200).kept_from
    assert rows and all(row.stratum == example.stratum for row in rows)
    for row in rows:
        arm = str(row.arm.value)
        kept = sum((e.aspect, e.arm, e.stratum) == (row.aspect, arm, example.stratum) for e in held.examples)
        failed = sum(
            r.failed
            for r in held.failed_trials or ()
            if (r.aspect, r.arm, r.stratum) == (row.aspect, arm, example.stratum)
        )
        assert row.kept.value == kept
        assert row.failed is not None and row.failed.value == failed


@pytest.mark.parametrize("name", sorted(BUNDLES))
def test_the_campaign_counts_read_every_kept_example_and_every_failure(name: str) -> None:
    held = _counted(name)
    assert resolve("count.examples", held).value == len(held.examples)
    assert resolve("count.failures", held).value == sum(row.failed for row in held.failed_trials or ())


@pytest.mark.parametrize("name", sorted(fixture_inputs()))
def test_a_bare_input_counts_its_examples_and_refuses_its_failures_as_not_known(name: str) -> None:
    held = fixture_inputs()[name]
    assert resolve("count.examples", held).value == len(held.examples)
    with pytest.raises(UnstatedFigure):
        resolve("count.failures", held)


def test_each_example_carries_the_start_of_what_its_case_asked() -> None:
    bundle = kairo_bundle()
    held = _counted(KAIRO)
    trials = {(aspect.aspect, trial.trial_id): trial for aspect in bundle.aspects for trial in aspect.trials}
    named = bundle.trial_ids()
    assert any(example.input for example in held.examples), "Kairo's trials record what each case asked"
    for example in held.examples:
        trial = trials[named[example.trial or ""]]
        if not trial.first_input:
            assert example.input is None
            continue
        assert example.input is not None and len(example.input) <= EXAMPLE_EXCERPT_CHARS
        assert trial.first_input.startswith(example.input[:20])


@pytest.mark.parametrize("name", sorted(BUNDLES))
def test_an_uncounted_input_counts_nothing(name: str) -> None:
    built = report_input(BUNDLES[name])
    assert built.failed_trials is None and built.case_overlap is None
    assert all(example.input is None for example in built.examples)
    dumped = built.model_dump(mode="json", by_alias=True, exclude_none=True)
    assert "failed_trials" not in dumped and "case_overlap" not in dumped


@pytest.mark.parametrize("name", sorted(BUNDLES))
def test_which_cases_each_two_aspects_ran_is_counted_off_the_bundles_case_ids(name: str) -> None:
    bundle, held = BUNDLES[name], _counted(name)
    cases = {aspect.aspect: {trial.case_id for trial in aspect.trials} for aspect in bundle.aspects}
    pairs = list(combinations([aspect.aspect for aspect in bundle.aspects], 2))
    assert [row.aspects for row in held.case_overlap or ()] == pairs
    for first, second in pairs:
        shared, only_first, only_second = (
            len(cases[first] & cases[second]),
            len(cases[first] - cases[second]),
            len(cases[second] - cases[first]),
        )
        assert resolve(f"overlap.{first}.{second}.shared", held).value == shared
        assert resolve(f"overlap.{first}.{second}.only_first", held).value == only_first
        assert resolve(f"overlap.{second}.{first}.only_first", held).value == only_second
        word = "same" if not only_first and not only_second else "apart" if not shared else "partly"
        assert resolve(f"overlap.{first}.{second}.same", held).value == OVERLAP_WORDS[word]


@pytest.mark.parametrize("name", sorted(INPUTS))
def test_the_overview_says_whether_each_aspect_ran_the_same_cases_as_each_later_one(name: str) -> None:
    held = INPUTS[name]
    overview = campaign_overview(held, "snapshot", limit=10_000)
    ids = [aspect.id for aspect in held.aspects]
    for row in overview.aspects:
        later = ids[ids.index(row.aspect) + 1 :]
        assert [figure.key for figure in row.same_cases] == [f"overlap.{row.aspect}.{other}.same" for other in later]
        if held.case_overlap is None:
            assert all(figure.value == OVERLAP_WORDS["unknown"] for figure in row.same_cases)


#: A query of every example the input holds.
_ALL_EXAMPLES = ChartQuery.model_validate(
    {
        "source": "examples",
        "aspect": "",
        "measures": [],
        "arms": [],
        "strata": [],
        "limit": 0,
        "transform": "none",
        "small_multiples_by": "none",
    }
)


@pytest.mark.parametrize("name", sorted(BUNDLES))
def test_an_example_card_names_its_aspect_where_the_input_holds_more_than_one(name: str) -> None:
    held = _counted(name)
    rendered = block_render(held, block_kind="examples", query=_ALL_EXAMPLES, limit=200)
    for row, example in zip(rendered.rows, held.examples, strict=False):
        meta = row.cells[0].split(" · ")
        aspect = reader_name("aspect", example.aspect or "", held)
        assert (aspect in meta) == (len(held.aspects) > 1), (meta, aspect)


def _capped(bundle: CampaignBundle, axis: str) -> CampaignBundle:
    """s3 with its first aspect capped: its passed trials but one left out of the bundle, and its primary judged
    dimension described on the given axis."""
    first, *rest = bundle.aspects
    kept = [trial for trial in first.trials if trial.state != "passed"]
    kept += [trial for trial in first.trials if trial.state == "passed"][:1]
    measures = [
        measure.model_copy(update={"axis": axis}) if measure.name == "answer.correct" else measure
        for measure in first.judged_measures
    ]
    capped = first.model_copy(
        update={"trials": kept, "trials_omitted": len(first.trials) - len(kept), "judged_measures": measures}
    )
    return bundle.model_copy(update={"aspects": [capped, *rest]})


@pytest.mark.parametrize("axis", ["capability", "boundary"])
def test_a_capped_aspect_that_kept_a_passed_trial_counts_every_failure_whatever_its_primary_dimension(
    axis: str,
) -> None:
    """The cap keeps every failed and lost trial before any that passed, so an aspect that kept one that passed lost no
    failure to it: its failures are counted, and the primary judged dimension's axis, which says nothing of which
    trials failed, changes nothing."""
    bundle = _capped(shape_bundle("s3"), axis)
    held = analyst_input(bundle)
    assert held.primary_judged == "answer.correct"
    capped = bundle.aspects[0].aspect
    arm = held.arms[0].id
    assert held.failed_trials is not None and capped in {row.aspect for row in held.failed_trials}
    expected = _failures(shape_bundle("s3"))
    assert resolve(f"count.failures.{capped}.{arm}", held).value == sum(
        count for (aspect, named, _stratum), count in expected.items() if (aspect, named) == (capped, arm)
    )
    row = next(row for row in examples_list(held, {}, limit=200).kept_from if row.aspect == capped)
    assert row.failed is not None and not row.unknown


@pytest.mark.parametrize("name", sorted(BUNDLES))
def test_a_planners_input_and_a_bare_one_dump_no_count_so_their_digest_is_as_it_was(name: str) -> None:
    """The counted fields are left out of an input that does not count them, so a planner's input built from a bundle
    and every bare fixture dump exactly the fields they did before the fields existed."""
    counted = {"failed_trials", "case_overlap"}
    before = {field.alias or name for name, field in ReportInput.model_fields.items()} - counted
    for held in (report_input(BUNDLES[name]), *fixture_inputs().values()):
        document = held.model_dump(mode="json", by_alias=True)
        assert set(document) <= before and not counted & set(document)
        assert report_input_digest(held) == report_input_document_digest(
            {key: value for key, value in document.items() if key not in counted}
        )
    analyst = _counted(name).model_dump(mode="json", by_alias=True)
    assert counted <= set(analyst)
