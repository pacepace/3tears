"""An analyst's examples show the failure, every dimension's reason and the case's input (engine item 5).

Discodon reported three faults in the report input's examples: the excerpt was the head of a 2,000-character tail,
only the primary dimension's reason was kept, and ``Example.input`` / ``expected`` were never filled. Contracts held
here, on the analyst's input (``analyst_input``, what every snapshot is frozen from):

- **the excerpt is cut around the failure**, centred on the passage the reason quotes, never the head of the tail;
- **every judged dimension's reason** rides on the example (``Example.reasons``, by dimension, the primary's among
  them), and the analyst's example row shows them; ``reason`` stays the primary's;
- **the case's input is filled** wherever the trial has one; ``expected`` stays unset, since no trial the bundle holds
  carries an expected answer;
- **a planner's input is unchanged**: it carries no ``reasons`` key, so its view and its digest are as they were.
"""

from __future__ import annotations

import json

from packages.evals.tests.fixtures.report_inputs.dataset import kairo_bundle
from threetears.evals.analysis.analyst.blocks import block_render
from threetears.evals.analysis.analyst.facts import examples_list
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.asked import cut_asked
from threetears.evals.analysis.bundle.caps import MAX_INPUT_CHARS, capped_text
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, TrialRow
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.report_input import Example, ReportInput
from threetears.evals.analysis.report_input_build import EXAMPLE_EXCERPT_CHARS, report_input
from threetears.evals.analysis.style import trial_dimension
from threetears.evals.kernel.chart_query import ChartQuery

SNAPSHOT = "report-snapshot:" + "0" * 32


def _trial_of(bundle: CampaignBundle, example: Example) -> TrialRow:
    """The bundle's trial an example shows, by the trial id the input names it with."""
    assert example.trial is not None
    where, trial_id = bundle.trial_ids()[example.trial]
    aspect: AnalysisContextBundle = next(held for held in bundle.aspects if held.aspect == where)
    return next(trial for trial in aspect.trials if trial.trial_id == trial_id)


def _planted(bundle: CampaignBundle, text: str, reason: str) -> tuple[CampaignBundle, TrialRow]:
    """The bundle with the first shown example's excerpt replaced, and every dimension's reason set to ``reason``."""
    shown = _trial_of(bundle, analyst_input(bundle).examples[0])
    planted = shown.model_copy(
        update={"excerpt": text, "judge": [judged.model_copy(update={"reason": reason}) for judged in shown.judge]}
    )
    aspects = [
        aspect.model_copy(update={"trials": [planted if trial is shown else trial for trial in aspect.trials]})
        for aspect in bundle.aspects
    ]
    return bundle.model_copy(update={"aspects": aspects}), planted


def _shown(bundle: CampaignBundle, held: ReportInput, trial: TrialRow) -> Example:
    return next(example for example in held.examples if _trial_of(bundle, example).trial_id == trial.trial_id)


def test_the_excerpt_is_cut_around_the_failure_never_the_head_of_the_tail() -> None:
    passage = "do I look like a man to you, Jules"
    text = "queued a track and searched again\n" * 40 + passage + "\nplayed the next record" * 40
    bundle, trial = _planted(kairo_bundle(), text, f"It fails: “{passage}” is out of character.")

    example = _shown(bundle, analyst_input(bundle), trial)

    assert example.excerpt is not None and passage in example.excerpt
    assert len(example.excerpt) <= EXAMPLE_EXCERPT_CHARS
    assert not example.excerpt.startswith(text[:40]), "not the head of the tail"


def test_every_judged_dimensions_reason_rides_on_the_example_the_primarys_among_them() -> None:
    bundle = kairo_bundle()
    held = analyst_input(bundle)
    assert held.examples
    for example in held.examples:
        trial = _trial_of(bundle, example)
        # The trial holds each dimension by its id; the example names it as a trial's record prints it.
        given = {trial_dimension(judged.dim): judged.reason.strip() for judged in trial.judge if judged.reason.strip()}
        assert example.reasons == given, example.trial
        assert len(given) > 1, "Kairo's trials are judged on several dimensions"
        assert example.reason in given.values(), "reason stays the primary dimension's"


def test_the_analysts_example_row_shows_every_dimensions_reason_cut_as_the_excerpt_is() -> None:
    long = "the reply narrates the booth in the third person, " * 20
    bundle, trial = _planted(kairo_bundle(), "a short reply", long)
    held = analyst_input(bundle)
    example = _shown(bundle, held, trial)
    (row,) = [row for row in examples_list(held, {}, limit=len(held.examples)).examples if row.trial == example.trial]
    assert example.reasons and all(reason == long.strip() for reason in example.reasons.values()), "the input is whole"
    assert set(row.reasons) == set(example.reasons)
    for reason in row.reasons.values():
        assert len(reason) == EXAMPLE_EXCERPT_CHARS and reason.endswith("…") and long.startswith(reason[:-1])

    held = analyst_input(kairo_bundle())
    rows = examples_list(held, {}, limit=len(held.examples)).examples
    assert rows and all(
        row.reasons == {dim: _cut(reason) for dim, reason in (example.reasons or {}).items()}
        for row, example in zip(rows, held.examples, strict=True)
    )


def _cut(text: str) -> str:
    """A reason as the example row shows it: whole up to the excerpt's length, else cut there and marked."""
    return text if len(text) <= EXAMPLE_EXCERPT_CHARS else text[: EXAMPLE_EXCERPT_CHARS - 1] + "…"


def test_the_cases_input_is_filled_where_the_trial_has_one_and_expected_stays_unset() -> None:
    bundle = kairo_bundle()
    held = analyst_input(bundle)
    for example in held.examples:
        trial = _trial_of(bundle, example)
        assert bool(example.input) == bool(trial.first_input.strip()), example.trial
        assert example.expected is None, "no trial the bundle holds carries an expected answer"
    assert any(example.input for example in held.examples)


def _asked_of(text: str) -> tuple[str, str]:
    """An example's input, built from a bundle whose first shown trial keeps ``text`` as a bundle keeps it, and the
    details its card prints."""
    bundle = kairo_bundle()
    shown = _trial_of(bundle, analyst_input(bundle).examples[0])
    planted = shown.model_copy(update={"first_input": cut_asked(text, MAX_INPUT_CHARS, capped_text)})
    aspects = [
        aspect.model_copy(update={"trials": [planted if trial is shown else trial for trial in aspect.trials]})
        for aspect in bundle.aspects
    ]
    moved = bundle.model_copy(update={"aspects": aspects})
    held = analyst_input(moved)
    example = _shown(moved, held, planted)
    assert example.input is not None
    query = ChartQuery.model_validate(
        {"source": "examples", "aspect": "", "measures": [], "arms": [], "strata": [], "limit": 0}
        | {"transform": "none", "small_multiples_by": "none"}
    )
    drawn = block_render(held, block_kind="examples", query=query, limit=len(held.examples))
    (details,) = [
        str(row.cells[drawn.columns.index("Details")])
        for row in drawn.rows
        if str(row.cells[drawn.columns.index("Example")]).startswith(f"{example.trial} · ")
    ]
    return example.input, details


def test_what_a_case_asked_reaches_its_card_past_a_state_that_holds_headings_of_its_own() -> None:
    """The escapes in a state are its JSON's: read early, a line of a wiki page is a heading, its rules are printed as
    what the case asked, and the visitor's line is cut."""
    page = "# Parking\n## Rules\nNo parking on Main St. " + "Mind the kerb. " * 80
    text = f"## wiki\n{json.dumps({'page': page})}\n\n## Jules\nwhere can I park\\u2026 on a Sunday?"
    held, details = _asked_of(text)
    assert len(held) <= EXAMPLE_EXCERPT_CHARS and held.endswith("where can I park… on a Sunday?")
    assert "Input · Jules: where can I park… on a Sunday?" in details and "World state: wiki" in details
    assert "Rules" not in details and "{" not in details


def test_json_held_as_a_string_reaches_its_card_whole() -> None:
    text = json.dumps({"world": json.dumps({"place": "Kairo"}), "asked": 'She said "closed" to me. Are you open?'})
    _, details = _asked_of(text)
    assert "Input · world: place Kairo" in details
    assert 'Input · asked: She said "closed" to me. Are you open?' in details


def test_a_payload_with_words_beside_it_reaches_its_card_with_its_quotes_whole() -> None:
    _, details = _asked_of(json.dumps({"asked": 'She said "closed" to me'}) + " Reply in one line.")
    assert "Input: Reply in one line." in details and 'Input · asked: She said "closed" to me' in details


def test_a_state_json_does_not_strictly_allow_never_pushes_out_what_was_asked() -> None:
    """A gauge that reads NaN, and a list its host shortened: state all the same, cut or whole."""
    gauges = json.dumps({"now": float("nan"), "past": list(range(300))})
    for state in (gauges, '{"tracks": [' + '{"title": "Two Shell"}, ' * 40 + "..."):
        held, details = _asked_of(f"## gauges\n{state}\n\n## Jules\nwhat time is it?")
        assert held.endswith("## Jules\nwhat time is it?")
        assert details == "World state: gauges; Input · Jules: what time is it?"


def test_a_planners_input_carries_no_reasons_so_its_digest_is_as_it_was() -> None:
    held = report_input(kairo_bundle())
    assert held.examples and all(example.reasons is None for example in held.examples)
    # What the digest reads: the caveat list and the first screen are derived and outside it (a first screen's own
    # ``reasons`` are caveat ids, no example's).
    assert '"reasons"' not in held.model_dump_json(by_alias=True, exclude={"caveat_list", "first_screen"})
