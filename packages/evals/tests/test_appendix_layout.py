"""A written page's appendix as a record to look things up in: what each table says, and how it is laid out.

Contracts held here:

- a stored setting is said in words, one cut short up to its last whole entry, and what it is stored as stays on the
  arms table; a setting an arm leaves out reads the control's, and one the control does not state says so;
- the arms table is the home of who served and priced each arm, on every aspect;
- the results by arm put the pass rate first, then the measure luck is least likely to explain; measures alike in every
  arm are gathered in a line with their figure, a unit of words is written once, and each measure is marked with which
  way is better;
- what a cost is made of stands under it, what the test itself spent comes last, and a few passes in many trials read as
  their count;
- a comparison says how often luck alone would do it and what that comes to; what the stricter test reads sits in a fold
  of its own; each table says how many luck alone would give so rare a gap; everything the question was not decided on is
  listed by arm, what is shown in its favour and against it, and what is not shown is folded; nothing the input holds is
  dropped;
- what a pass is is said in words, each check by its name; initials take the capitals the campaign writes them in.
"""

from __future__ import annotations

from typing import Any

import pytest

from packages.evals.tests.analyst_support import fixture_inputs
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.blocks import TableBlock, TableCell
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.html_parts import check_header_links
from threetears.evals.analysis.report.parts.full_results import LaidTable, every_table, laid_out
from threetears.evals.analysis.report.keys.names import known_capitals
from threetears.evals.analysis.report.parts.tables import arms_key, pass_rate_cell
from threetears.evals.analysis.report.setting_words import arm_setting_said
from threetears.evals.analysis.report_input import (
    Arm,
    Aspect,
    Contrast,
    CostSource,
    CostSources,
    Judged,
    Measure,
    PassRule,
    Pricing,
    ReportInput,
    ScoreboardRow,
    Stat,
)

_ARMS = ("September", "qwen3.8-flash", "1017")


@pytest.mark.parametrize(
    ("stored", "said"),
    [
        ('{"allow_fallbacks": false, "only": ["anthropic"]}', "served by Anthropic only, no fallback"),
        ('{"allow_fallbacks": true, "order": ["groq", "azure"]}', "asks Groq, then Azure, fallback allowed"),
        ('{"ignore": ["groq"], "sort": "price", "order": null}', "never served by Groq, sort price"),
        (
            '{"allow_fallbacks":false,"only":["anthropic"],"order":null,…',
            "served by Anthropic only, no fallback; the rest was not stored",
        ),
        (
            '{"only":["anthropic"],"max_price":{"prompt":1,"comp…',
            "served by Anthropic only; the rest was not stored",
        ),
        ("{}", "nothing set"),
        # Not set is not empty: the first left in place what was there, the second took it away.
        ("(none)", "not changed (its own)"),
        (None, "not changed (its own)"),
        ("(empty)", "empty"),
        ("", "empty"),
        ("[]", "empty"),
        ("{not json", "{not json"),
        ("medium", "medium"),
        (3, "3"),
        # A setting is held as its display string or a number (SettingValue): an arm cannot hold a bool, which reads as 0.
        ("False", "False"),
    ],
)
def test_a_setting_is_said_in_words_and_any_other_value_as_written(stored: str | int | float | None, said: str) -> None:
    arm = Arm(id="a", role="control", settings={"route": stored})
    assert arm_setting_said(_held(), arm, "route") == said


def _measure(
    label: str, figures: tuple[float, float, float], *, higher: bool | None = True, unit: str = "share"
) -> Measure:
    return Measure(
        label=label,
        unit=unit,
        higher_is_better=higher,
        per_arm={arm: Stat(mean=mean) for arm, mean in zip(_ARMS, figures, strict=True)},
    )


def _contrast(
    arm: str, measure: str, delta: float | None, luck: float | None, verdict: str = "not_separated", **more: Any
) -> Contrast:
    return Contrast(
        arm=arm,
        control="September",
        kind="measure",
        measure=measure,
        verdict=verdict,
        delta=delta,
        interval=None if verdict == "untested" else (-0.3, 0.3),
        level="99.9%",
        p_adjusted=None if verdict == "untested" else 1.0,
        luck=luck,
        **more,
    )


def _held() -> ReportInput:
    """r5 with a few measures of its own and the comparisons on them."""
    held = fixture_inputs()["r5"]
    measures = {
        "steady": _measure("Steady", (0.5, 0.5, 0.5)),
        "never": _measure("Never", (0.0, 0.0, 0.0), higher=False),
        "noise": _measure("Noise", (0.4, 0.45, 0.4), higher=False),
        "leap": _measure("Leap", (0.2, 0.9, 0.2)),
        "parcels": _measure("Parcels", (3.0, 4.5, 1.5), unit="crates"),
        "habit": _measure("Habit", (0.1, 0.6, 0.1), higher=None),
    }
    return held.model_copy(
        update={
            "measures": measures,
            "judged": {},
            "strata": [],
            "contrasts": [
                _contrast("qwen3.8-flash", "noise", 0.05, 0.4),
                _contrast("qwen3.8-flash", "leap", 0.7, 0.0002, "improved"),
            ],
            "contrast_families": [],
            "exploratory": [
                _contrast("qwen3.8-flash", "habit", 0.5, 0.03, "improved", confounds=["observed:reasoning_ratio"]),
                _contrast("qwen3.8-flash", "never", 0.0, 1.0, confounds=["observed:reasoning_ratio"]),
                _contrast(
                    "qwen3.8-flash",
                    "parcels",
                    1.5,
                    None,
                    "untested",
                    reason="too few cases",
                    confounds=["observed:reasoning_ratio"],
                ),
            ],
        }
    )


def _laid(name: str) -> tuple[TableBlock, LaidTable]:
    held = _held()
    (table,) = [
        one
        for one in every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
        if one.name == name
    ]
    return table, laid_out(table)


def test_the_results_put_real_differences_first_and_gather_what_is_alike_in_every_arm() -> None:
    _, laid = _laid("arms_by_measure")
    (part,) = laid.parts
    assert part.table is not None
    labels = [row["measure"].text.replace("\N{NO-BREAK SPACE}", " ") for row in part.table.rows]
    assert labels[:4] == ["Pass rate ↑", "Leap ↑", "Habit", "Noise ↓"], "luck ascending, no mark where no way is better"
    # r5's cost is no measure here, so the page's one cost rule states it, and no comparison reads it.
    assert labels[4:] == ["Parcels (crates) ↑", "Cost per 1,000 replies ↓"], "no luck figure last, a unit written once"
    assert [cell.text for key, cell in part.table.rows[4].items() if key != "measure"] == ["3.0", "4.5", "1.5"]
    gathered = [note.replace("\N{NO-BREAK SPACE}", " ") for note in part.notes]
    assert gathered == ["Zero in every arm: Never ↓.", "The same in every arm: Steady ↑ (50%)."]
    assert laid.said == "8 measures on 3 arms"


def test_a_measure_luck_does_not_explain_keeps_its_row_though_its_figures_print_alike() -> None:
    held = _held()
    close = held.model_copy(update={"contrasts": [_contrast("qwen3.8-flash", "steady", 0.001, 0.002)]})
    (table, *_) = every_table(close, block_look(close, fact_arms(close)), forms=PageForms.of(close))
    (part,) = laid_out(table).parts
    assert part.table is not None
    assert any(row["measure"].text.startswith("Steady") for row in part.table.rows)
    assert not any("Steady" in note for note in part.notes)


def _headers(table: TableBlock | None) -> list[str]:
    assert table is not None
    return [column.header for column in table.columns]


def test_a_comparison_says_its_luck_and_what_it_comes_to_and_what_is_called_sits_in_a_fold_of_its_own() -> None:
    """The adjusted p beside "shown better" reads as a contradiction, so it is never a column there. What is called is
    called over every comparison of the campaign (owner ruling, 2026-12-24), and its fold says so."""
    table, laid = _laid("contrasts")
    assert [row["measure"].text for row in table.rows] == ["Noise", "Leap"], "the table keeps the input's order"
    decided, called = laid.parts
    assert _headers(decided.table) == ["Arm", "Measure", "Change", "Luck alone would do this", "So"]
    assert decided.table is not None and not decided.fold
    leap, noise = decided.table.rows
    assert (leap["luck"].text, leap["verdict"].text) == ("under 0.1% of the time", "Shown better")
    assert leap["verdict"].status == "good"
    assert (noise["luck"].text, noise["verdict"].text) == ("40% of the time", "No clear difference")
    assert noise["verdict"].status == "neutral", "what could be chance is no regression"
    assert laid.said == "2 comparisons: 1 shown; 1 could be chance"
    assert (called.heading, called.fold) == ("What is called better or worse", "1 of 2 called")
    assert _headers(called.table) == ["Arm", "Measure", "Interval it is called on", "Adjusted p", "Called"]
    assert called.table is not None
    assert [row["called"].text for row in called.table.rows] == ["Shown better", "No call"]
    assert "ask for more evidence the more comparisons are decided together" in called.lead[0]
    assert called.lead[-1] == "The intervals' confidence is 99.9%."


def test_a_comparisons_table_says_how_many_luck_alone_would_make_and_how_many_there_are() -> None:
    held = _held()
    many = [_contrast("qwen3.8-flash", "noise", 0.05, luck) for luck in [0.005] * 4 + [0.05] * 6 + [0.5] * 90]
    many.append(_contrast("qwen3.8-flash", "leap", 0.5, None))
    held = held.model_copy(update={"contrasts": many, "exploratory": []})
    (table,) = [
        one
        for one in every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
        if one.name == "contrasts"
    ]
    assert laid_out(table).lead == (
        "If nothing differed, we would expect at most about 5 of these 100 to reach a luck of 5% or less. 10 did.",
    )
    _, few = _laid("contrasts")
    assert (
        "If nothing differed, we would expect fewer than 1 of these 2 to reach a luck of 5% or less. 1 did."
        in few.lead[0]
    )


@pytest.mark.parametrize(
    ("low", "high", "said"),
    [
        (0, 2, "If nothing differed, we would expect fewer than 1 of these 2 to reach a luck of 5% or less. None did."),
        (2, 0, "If nothing differed, we would expect fewer than 1 of these 2 to reach a luck of 5% or less. 2 did."),
        # Half a comparison is fewer than one, and so is all but a twentieth of one.
        (1, 9, "If nothing differed, we would expect fewer than 1 of these 10 to reach a luck of 5% or less. 1 did."),
        (1, 18, "If nothing differed, we would expect fewer than 1 of these 19 to reach a luck of 5% or less. 1 did."),
        (
            1,
            19,
            "If nothing differed, we would expect at most about 1 of these 20 to reach a luck of 5% or less. 1 did.",
        ),
        (
            3,
            27,
            "If nothing differed, we would expect at most about 2 of these 30 to reach a luck of 5% or less. 3 did.",
        ),
        # Of one alone its own luck says it all.
        (1, 0, None),
        (0, 1, None),
    ],
)
def test_what_luck_would_make_of_a_list_is_true_for_every_count(low: int, high: int, said: str | None) -> None:
    held = _held()
    rows = [_contrast("qwen3.8-flash", "noise", 0.05, luck) for luck in [0.05] * low + [0.5] * high]
    held = held.model_copy(update={"contrasts": rows, "exploratory": []})
    (table,) = [
        one
        for one in every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
        if one.name == "contrasts"
    ]
    lead = laid_out(table).lead
    assert lead == (() if said is None else (said,))


def test_everything_else_is_listed_by_arm_in_its_favour_against_it_then_folded_what_is_not_shown() -> None:
    """ "Which measures got better under this arm" is one table, not a hundred rows with the arms between each other."""
    held = _held()
    more = [
        _contrast("1017", "leap", 0.4, 0.001, "improved"),
        _contrast("qwen3.8-flash", "leap", 0.7, 0.0002, "improved"),
        _contrast("qwen3.8-flash", "noise", 0.2, 0.004, "regressed"),
        _contrast("qwen3.8-flash", "steady", 0.1, 0.6),
        *held.exploratory,
    ]
    held = held.model_copy(update={"exploratory": more})
    (table,) = [
        one
        for one in every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
        if one.name == "exploratory"
    ]
    laid = laid_out(table, first="qwen3.8-flash")
    assert [(part.group, part.heading, bool(part.fold)) for part in laid.parts] == [
        ("A · qwen3.8-flash", "In its favour", False),
        ("A · qwen3.8-flash", "Against it", False),
        ("A · qwen3.8-flash", "Different, with no better direction", False),
        ("A · qwen3.8-flash", "Not shown", True),
        ("B · 1017", "In its favour", False),
        ("B · 1017", "Against it", False),
    ]
    assert laid_out(table, first="1017").parts[0].group == "B · 1017", "the arm the page compares comes first"
    favour, against, neither, chance = laid.parts[:4]
    for part, names in ((favour, ["Leap"]), (against, ["Noise"]), (neither, ["Habit"]), (chance, ["Steady"])):
        assert part.table is not None and [row["measure"].text for row in part.table.rows] == names
        assert _headers(part.table) == ["Measure", "Change", "Luck alone would do this", "So"]
    assert favour.lead == ("Also differed from the control: reasoning ratio.",)
    assert chance.fold == "3 comparisons"
    assert chance.notes == ("No change at all: Never.", "Not tested: Parcels (+1.5 crates): too few cases.")
    assert laid.parts[5].notes == ("Nothing.",)


def _source(usd: float | None, unpriced: int = 0) -> CostSource:
    return CostSource(usd=usd, unpriced=unpriced)


def test_what_a_cost_is_made_of_stands_under_it_in_its_own_money_and_what_the_test_spent_comes_last() -> None:
    held = fixture_inputs()["r5"]
    split = CostSources(
        replies=10,
        candidate=_source(0.001),
        inner_agent=_source(0.0002),
        external=_source(0.0005, unpriced=2),
        tools=_source(0.0007),
    )
    spend = held.measures["cost_usd"].model_copy(update={"label": "Measuring spend, all roles"})
    held = held.model_copy(
        update={
            "cost_sources": {held.aspects[0].id: {"September": split}},
            "measures": {**held.measures, "cost_usd": spend},
            "strata": [],
        }
    )
    (table, *_) = every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
    main, about = laid_out(table).parts
    assert main.table is not None and about.table is not None
    labels = [row["measure"].text for row in main.table.rows]
    at = next(at for at, label in enumerate(labels) if label.startswith("Production"))
    assert labels[at + 1 : at + 4] == [
        "of which: its own calls",
        "of which: models its tools call",
        "of which: paid tools",
    ]
    own, _inner, paid = main.table.rows[at + 1 : at + 4]
    assert (own["arm:0"].text, own["arm:1"].text) == ("$1.00", "—"), "an arm with no split says none"
    assert paid["arm:0"].text == "$0.50 (at least: some of it was not priced)"
    assert about.heading == "About the test itself, not the arm"
    assert [row["measure"].text.partition(",")[0] for row in about.table.rows] == ["Measuring spend"]


def test_a_pass_is_said_in_words_with_each_check_by_its_name() -> None:
    held = _held()
    rule = PassRule(
        criteria=["goal_checks", "rubric"],
        threshold=3,
        label="pass^k (k=6, every goal check and criterion >= 3 of 5)",
        dimensions=["polite", "depth"],
        boundary=["safe"],
        checks=['goal_state:call_count("support.reply") >= 1', "never", "steady"],
        named_checks=["Never is false", "Steady is true"],
        no_criterion=0,
    )
    judged = {"polite": Judged(scale="pass_fail"), "depth": Judged(scale="ordinal"), "safe": Judged(scale="pass_fail")}
    aspects = [held.aspects[0].model_copy(update={"pass_rule": rule})]
    held = held.model_copy(update={"aspects": aspects, "judged": judged})
    (table,) = [
        one
        for one in every_table(held, block_look(held, fact_arms(held)), forms=PageForms.of(held))
        if one.name == "pass_rules"
    ]
    assert table.title == "What a pass is"
    assert table.rows[0]["rule"].text == (
        "the arm answered, and all of these hold. Code checks: Reply calls check. Must be true: Steady. Must not be "
        "true: Never. The judge says yes to each of: Polite. The judge scores at least 3 out of 5 on each of: Depth. "
        "Judged too, but never fails a trial: Safe."
    )


def test_a_few_passes_in_many_trials_read_as_their_count_where_the_percent_would_round_them_away() -> None:
    held = fixture_inputs()["r5"]
    board = {
        "September": ScoreboardRow(ran=120, usable=120, passed=60),
        "qwen3.8-flash": ScoreboardRow(ran=120, usable=120, passed=0),
        "1017": ScoreboardRow(ran=2000, usable=2000, passed=1),
    }
    held = held.model_copy(update={"scoreboard": board})
    forms = PageForms.of(held)
    assert pass_rate_cell(held, "1017", forms=forms).text == "1 of 2000"
    assert "(60 of 120)" in pass_rate_cell(held, "September", forms=forms).text
    assert pass_rate_cell(held, "qwen3.8-flash", forms=forms).text.endswith("(0 of 120)"), (
        "an exact zero is no rounding"
    )


def test_initials_take_the_capitals_the_campaign_writes_them_in_and_no_word_is_guessed() -> None:
    held = _held()

    def asked(question: str) -> ReportInput:
        return held.model_copy(update={"meta": held.meta.model_copy(update={"question": question})})

    assert known_capitals("dj voice for the ear", asked("Does it do the DJ job?")) == "DJ voice for the ear"
    assert known_capitals("dj voice", asked("Does it do the job?")) == "dj voice"
    assert known_capitals("not late", asked("Is it NOT late, or not?")) == "not late", "a word shouted once is a word"


def _priced() -> ReportInput:
    """r5 on two aspects, its candidate pinned to one provider and the control stating no such setting."""
    held = fixture_inputs()["r5"]
    stored = '{"allow_fallbacks": false, "only": ["anthropic"]}'

    def row(*providers: str) -> ScoreboardRow:
        pricing = Pricing(sources=["reported"], providers=list(providers), calls=10, priced_calls=10)
        return ScoreboardRow(ran=20, usable=20, passed=10, reply_cost_usd=0.002, pricing=pricing)

    arms = [
        arm.model_copy(update={"settings": {**arm.settings, "persona.provider_routing": stored}})
        if arm.id == "qwen3.8-flash"
        else arm
        for arm in held.arms
    ]
    lead = held.aspects[0].model_copy(update={"name": "chat"})
    second = Aspect(
        id="arrival", name="arrival", asked=False, readings=[], scoreboard={arm: row("Google") for arm in _ARMS}
    )
    board = {"September": row("Google"), "qwen3.8-flash": row("Anthropic"), "1017": row("Google", "Together")}
    return held.model_copy(update={"arms": arms, "aspects": [lead, second], "scoreboard": board})


def test_the_arms_table_says_each_setting_in_words_and_who_served_each_arm_on_every_aspect() -> None:
    held = _priced()
    table = arms_key(held, block_look(held, fact_arms(held)), forms=PageForms.of(held)).table
    by_arm = {row["arm"].figure: row for row in table.rows}
    pinned, control = by_arm["qwen3.8-flash"], by_arm["September"]
    routing = "setting:persona.provider_routing"
    assert pinned[routing].text == "served by Anthropic only, no fallback"
    assert control[routing].text == "not stated"
    assert '`{"allow_fallbacks": false, "only": ["anthropic"]}`' in pinned["stored"].text
    assert control["stored"].value is None
    assert pinned["served_by"].text == "Anthropic on chat; Google on arrival"
    assert control["served_by"].text == "Google", "said once where the aspects agree"
    assert {column.key for column in table.columns} >= {"cost_per_1k@arrival", "usable@arrival", "priced_by"}
    laid = laid_out(table)
    assert any("Priced by: reported" in note for note in laid.parts[0].notes)


def test_a_row_s_label_links_its_check_through_the_mark_of_which_way_is_better() -> None:
    label = "Refund amount check\N{NO-BREAK SPACE}↑"
    linked = check_header_links(f'<th scope="row">{label}</th>', ["Refund amount check"])
    assert 'href="#g-check-refund-amount-check"' in linked and label in linked


def test_a_cell_s_luck_is_held_and_never_printed() -> None:
    assert TableCell(value="50%", luck=0.2).text == "50%"
    assert "luck" not in TableCell(value="50%").model_dump()
