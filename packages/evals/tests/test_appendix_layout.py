"""A written page's appendix as a record to look things up in: what each table says, and how it is laid out.

Contracts held here:

- a stored setting is said in words, one cut short up to its last whole entry, and what it is stored as stays on the
  arms table; a setting an arm leaves out reads the control's, and one the control does not state says so;
- the arms table is the home of who served and priced each arm, on every aspect;
- the results by arm put the pass rate first, then the measure luck is least likely to explain; measures alike in every
  arm are gathered in a line with their figure, a unit of words is written once, and each measure is marked with which
  way is better;
- a comparison says how often luck alone would do it, what that comes to and whether the strict test agrees; the
  exploratory ones have a table of their own, corrected apart; those that show no change, or were never tested, are
  gathered, and nothing the input holds is dropped.
"""

from __future__ import annotations

import pytest

from packages.evals.tests.analyst_support import fixture_inputs
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.blocks import TableBlock, TableCell
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.html_parts import check_header_links
from threetears.evals.analysis.report.parts.full_results import LaidTable, every_table, laid_out
from threetears.evals.analysis.report.parts.tables import arms_key, setting_said
from threetears.evals.analysis.report_input import Aspect, Contrast, Measure, Pricing, ReportInput, ScoreboardRow, Stat

_ARMS = ("September", "qwen3.8-flash", "1017")


@pytest.mark.parametrize(
    ("stored", "said"),
    [
        ('{"allow_fallbacks": false, "only": ["anthropic"]}', "served by Anthropic only, no fallback"),
        ('{"allow_fallbacks": true, "order": ["groq", "azure"]}', "asks Groq, then Azure, fallback allowed"),
        ('{"ignore": ["groq"], "sort": "price", "order": null}', "never served by Groq, sort price"),
        (
            '{"allow_fallbacks":false,"only":["anthropic"],"order":null,…',
            "served by Anthropic only, no fallback, and more, cut short where it was stored",
        ),
        (
            '{"only":["anthropic"],"max_price":{"prompt":1,"comp…',
            "served by Anthropic only, and more, cut short where it was stored",
        ),
        ("{}", "none"),
        ("(none)", "none"),
        ("{not json", "{not json"),
        ("medium", "medium"),
        (3, "3"),
        (False, "False"),
    ],
)
def test_a_setting_is_said_in_words_and_any_other_value_as_written(stored: object, said: str) -> None:
    assert setting_said(stored) == said


def _measure(label: str, figures: tuple[float, float, float], *, higher: bool | None = True, unit: str = "share"):
    return Measure(
        label=label,
        unit=unit,
        higher_is_better=higher,
        per_arm={arm: Stat(mean=mean) for arm, mean in zip(_ARMS, figures, strict=True)},
    )


def _contrast(arm: str, measure: str, delta: float | None, luck: float | None, verdict: str = "not_separated", **more):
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
                _contrast("qwen3.8-flash", "habit", 0.5, 0.03, confounds=["observed:reasoning_ratio"]),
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


def test_a_comparison_says_its_luck_what_it_comes_to_and_whether_the_strict_test_agrees() -> None:
    table, laid = _laid("contrasts")
    assert [row["measure"].text for row in table.rows] == ["Noise", "Leap"], "the table keeps the input's order"
    (part,) = laid.parts
    assert part.table is not None
    assert [column.header for column in part.table.columns] == [
        "Arm",
        "Measure",
        "Change",
        "Luck alone would do this",
        "So",
        "Strict interval",
        "Adjusted p",
    ]
    leap, noise = part.table.rows
    assert (leap["luck"].text, leap["verdict"].text) == (
        "under 0.1% of the time",
        "Clearly better (strict test agrees)",
    )
    assert leap["verdict"].status == "good"
    assert (noise["luck"].text, noise["verdict"].text) == ("40% of the time", "Maybe worse")
    assert noise["verdict"].status == "neutral", "what could be chance is no regression"
    assert laid.said == "2 comparisons: 1 clear, 1 could be chance"


def test_the_exploratory_comparisons_gather_what_shows_no_change_or_was_never_tested() -> None:
    _, laid = _laid("exploratory")
    (part,) = laid.parts
    assert part.table is not None
    assert [(row["measure"].text, row["verdict"].text) for row in part.table.rows] == [("Habit", "Likely higher")]
    assert "confounds" not in part.table.rows[0] and "level" not in part.table.rows[0]
    assert part.lead == (
        "Strict intervals are at 99.9%.",
        "Also differed from the control on A · qwen3.8-flash: reasoning ratio.",
    )
    assert part.notes == (
        "No change at all on A · qwen3.8-flash: Never (strict interval -30 to +30 pts).",
        "Not tested on A · qwen3.8-flash: Parcels (+1.5 crates): too few cases.",
    )
    assert laid.said == "3 comparisons: 1 likely, 1 could be chance, 1 not measured"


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
    assert any("Priced by (reported)" in note for note in laid.parts[0].notes)


def test_a_row_s_label_links_its_check_through_the_mark_of_which_way_is_better() -> None:
    label = "Refund amount check\N{NO-BREAK SPACE}↑"
    linked = check_header_links(f'<th scope="row">{label}</th>', ["Refund amount check"])
    assert 'href="#g-check-refund-amount-check"' in linked and label in linked


def test_a_cell_s_luck_is_held_and_never_printed() -> None:
    assert TableCell(value="50%", luck=0.2).text == "50%"
    assert "luck" not in TableCell(value="50%").model_dump()
