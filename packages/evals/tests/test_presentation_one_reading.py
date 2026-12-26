"""One result, one reading, one sentence, on every surface a reader meets it.

A first-time reader took "not separated" for "the two are roughly equal", and small figures beside an undecided
reading for "the same". Held here on the ladder's replayed rungs, offline, and on Kairo round 2's committed bundle:

- the campaign page's lead, the aspect page's verdict, the print's first line and the exit line carry one sentence:
  the decision, what each arm passed, and what the interval allows the candidate to be, in points (rungs 3 and 4);
- a lead on a row under a margin states the count its To settle row states, and no other lead counts cases to settle;
- no surface code writes prints the retired phrase ("not separated", "nothing separated"); the undecided reading is
  :data:`~threetears.evals.analysis.style.UNDECIDED_TERM`, defined once in the glossary and linked at its first use;
- each guardrail and measure reads one name on every surface, and the undecided guardrail's line says what it means
  for the decision before the count of cases that could fail it;
- rung 4's page and print say one thing of a goal check a candidate that did nothing could pass.
"""

from __future__ import annotations

import asyncio
import re
from html import escape
from collections.abc import Iterator
from dataclasses import dataclass
from pathlib import Path

import pytest

from packages.evals.tests.retired_wording_support import RETIRED_UNDECIDED
from threetears.evals.analysis import build_code_only_report, campaign_report_html, report_html
from threetears.evals.analysis.style import GLOSSARY
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.report.serialize_md import report_markdown
from threetears.evals.analysis.report.build import CHECK_PROOF_WORDS, NOT_SHOWN_TO_MEASURE, analysis_lead
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.report.words import (
    PASS_RATE,
    campaign_arm_tags,
    input_arm_tags,
    judged_heading,
    reader_arm_labels,
    reading_verb,
    table_label,
)
from threetears.evals.analysis.report.model import DisclosureBlock, ReportBlock, TableBlock
from threetears.evals.analysis.report.parts.words import change_words, reading_words
from threetears.evals.analysis.style import (
    LUCK_TERM,
    UNDECIDED_TERM,
    EVIDENCE_TERM,
    all_alike,
    left_undecided,
    lint_prose,
)
from threetears.evals import Eval
from threetears.evals.quick.files import load_evals
from threetears.evals.quick.result import Result
from threetears.evals.analysis.style import measure_name_of

from packages.evals.tests.analyst_support import shape_bundle
from packages.evals.tests.campaign_page_support import kairo_page
from packages.evals.tests.factories import analysed_aspect, make_analysis
from packages.evals.tests.fixtures.report_inputs.dataset import kairo_bundle
from packages.evals.tests.g2_support import g2_report, g2_ruled_report
from packages.evals.tests.ladder_support import load, offline_copy
from packages.evals.tests.report_shapes_support import s1_change, s2_choice, s4_change

#: Each rung: its directory, the file declaring its eval, and the module attribute that holds it (None for TOML).
_RUNGS: dict[str, tuple[str, str, str | None]] = {
    "rung0": ("1-triage", "triage.toml", None),
    "rung1": ("1-triage", "triage.py", "triage_eval"),
    "rung2": ("2-replies", "replies.py", "replies_eval"),
    "rung3": ("3-invoices", "guardrail.py", "invoices"),
    "rung4": ("4-booking", "agent.py", "booking"),
}

#: The words the undecided reading retired: a first-time reader took them for "the same".
_RETIRED = re.compile(r"\b(?:not|nothing(?: else)?) separated\b", re.IGNORECASE)


@dataclass(frozen=True)
class _Surfaces:
    """One rung replayed offline, and the four places its result is said."""

    result: Result
    lead: str
    verdict: str
    first_line: str
    exit_line: str | None
    exit_code: int
    advice: str | None = None


def _said(blocks: list[ReportBlock], source: str, section: str | None = None) -> list[DisclosureBlock]:
    return [
        block
        for block in blocks
        if isinstance(block, DisclosureBlock) and block.source == source and section in (None, block.section)
    ]


@pytest.fixture(scope="module")
def rungs(tmp_path_factory: pytest.TempPathFactory) -> Iterator[dict[str, _Surfaces]]:
    """Every rung replayed once, from its recordings, with no key."""
    replayed: dict[str, _Surfaces] = {}
    for name, (directory, file, attribute) in _RUNGS.items():
        with pytest.MonkeyPatch.context() as monkeypatch:
            copy = offline_copy(directory, tmp_path_factory.mktemp(name), monkeypatch)
            if attribute is None:
                (runnable,) = load_evals(copy / file)
            else:
                runnable = getattr(load(copy / file, Path(file).stem, monkeypatch), attribute)
            assert isinstance(runnable, Eval), (name, attribute)
            result = asyncio.run(runnable.run(store=":memory:"))
        (lead,) = _said(result.page.blocks, "verdict", "answer")
        (verdict,) = _said(result.report.blocks, "verdict", "header")
        printed = str(result).splitlines()
        # A comparison's print opens on its advice, the proof's line under it; one arm's, on its count.
        advised = printed[0].startswith(f"{result.name}: Advice: ")
        replayed[name] = _Surfaces(
            result=result,
            lead=lead.text,
            verdict=verdict.text,
            first_line=printed[1] if advised else printed[0],
            exit_line=result.why_failed(),
            exit_code=result.exit_code(),
            advice=printed[0] if advised else None,
        )
    yield replayed


# --- one result, one sentence ----------------------------------------------------------------------------------------


#: Rung 3's result as every surface says it: the decision, what the interval allows, what the whole-invoice check was
#: met on for each arm.
_RUNG_3_LEAD = (
    "Whole invoice score: v2 ahead of v1, but that could be chance; proof pending (1 of the arm's 90 trials went "
    "unread on it, enough to change this). Over 30 paired cases, v2 is 18 points ahead of v1. The likely range allows "
    "v2 to be as much as 4 points worse or 38 better. The evidence that v2 is better is moderate (7.5); proving it "
    "needs evidence of 20. Whole invoice score was met on 73 of 90 trials for v1. Whole invoice score was met on 88 of "
    "89 for v2."
)

#: What to do on rung 3's result, said above it on the print, the aspect's page and the campaign's.
_RUNG_3_ADVICE = "Advice: switch to v2, though the gap could still be luck. At worst it is 4 points behind v1."

#: What rung 3's undecided guardrail means for the decision, as its verdict line says it.
_RUNG_3_GUARDRAIL = "v2 may do worse than v1 on the No invented total score guardrail."


def test_rung_3_s_four_surfaces_say_one_sentence_in_one_phrase_and_one_measure_name(
    rungs: dict[str, _Surfaces],
) -> None:
    rung = rungs["rung3"]
    # The page leads with what to do, then the result; the guardrail is its warning, one line down.
    assert rung.lead == f"{_RUNG_3_ADVICE} {_RUNG_3_LEAD}"
    # The aspect page and the print say the same sentences, then what the guardrail means for the decision; the print
    # says the advice on its own line above them.
    assert rung.verdict == f"{_RUNG_3_ADVICE} {_RUNG_3_LEAD} {_RUNG_3_GUARDRAIL}"
    assert rung.advice == f"invoices: {_RUNG_3_ADVICE}"
    assert rung.first_line == f"invoices: {_RUNG_3_LEAD} {_RUNG_3_GUARDRAIL}"
    # The exit line opens with the result, then why the gate failed, on the guardrail by the same name.
    assert rung.exit_code == 4
    assert rung.exit_line == (
        f"{_RUNG_3_LEAD} The gate failed on guardrail No invented total score, v2 vs v1: undecided: v2 may be worse "
        "than v1 by more than the margin (the interval reaches both sides of -2 pts, the declared margin, so the arm is "
        "shown neither within it nor beyond it; 1 trial was not read on it, counted at both ends)."
    )
    # The print names each arm's measures as the page does: the check by its name in words, the classifier's match as
    # Accuracy, neither by its key.
    printed = str(rung.result)
    assert "  Whole invoice score: 81%, 73 of 90 trials" in printed and "  whole_invoice:" not in printed
    assert "  Accuracy: 100%, 90 of 90 trials" in printed and "  currency:" not in printed
    assert "  No invented total score: 99%, 89 of 90 trials" in printed and "  no_invented_total:" not in printed


#: A page's verdict line, its markup the group.
_VERDICT_LINE = re.compile(r'<p class="verdict"[^>]*>(.*?)</p>', re.S)


def test_rung_3_s_lead_sets_its_decision_in_bold_its_figures_regular_and_links_one_term(
    rungs: dict[str, _Surfaces],
) -> None:
    """Production, 0.94: the code page's three-line lead was bold throughout, then repeated its linked phrase as a
    bracketed "(undecided)". On the campaign page and the aspect page the decision alone is bold, the figures
    it rests on (``73 of 90 trials``) and the guardrail are regular, and the line holds one glossary link: the graded
    evidence the bet holds, where its sentence says it."""
    rung = rungs["rung3"]
    for name, page in (
        ("campaign", campaign_report_html(rung.result.page)),
        ("aspect", report_html(rung.result.report)),
    ):
        found = _VERDICT_LINE.search(page)
        assert found is not None, name
        line = found.group(1)
        bold = [re.sub(r"<[^>]+>", "", said) for said in re.findall(r"<strong>(.*?)</strong>", line, re.S)]
        # The decision and what holds it back: one reply that was no JSON was read on neither side.
        assert bold == [
            "Whole invoice score: v2 ahead of v1, but that could be chance; proof pending (1 of the arm&#x27;s 90 "
            "trials went unread on it, enough to change this)"
        ], (name, line)
        regular = re.sub(r"<strong>.*?</strong>", "", line, flags=re.S)
        assert "73 of 90 trials" in regular and "likely range allows v2" in regular, (name, line)
        links = re.findall(r"<a\b[^>]*>(.*?)</a>", line)
        assert links == ["evidence"], (name, links)


def test_page_b_s_lead_says_what_the_interval_allows_each_arm_the_subject(rungs: dict[str, _Surfaces]) -> None:
    """A first-time reader of an undecided lead takes small figures for "the same"; the lead says what each arm passed
    and how far the interval lets the candidate fall or rise, in points, its ends the contrasts table's."""
    rung = rungs["rung3"]
    lead = rung.lead
    # The figure is the measure's, in its own verb: the scoreboard's "passed" is the pass rate's alone. v2's one reply
    # that was no JSON was not read on it, so each arm's count names its own trials.
    met = f"Whole invoice score {reading_verb('Whole invoice score')} on"
    assert f"{met} 73 of 90 trials for v1. {met} 88 of 89 for v2." in lead
    assert "as much as 4 points worse or 38 better" in lead
    # No level the first screen leaves unexplained, no subject but an arm, no count of cases to settle without a margin.
    assert "%" not in lead and " It " not in lead and "settle" not in lead
    (contrasts,) = [
        block for block in rung.result.report.blocks if isinstance(block, TableBlock) and block.name == "comparisons"
    ]
    (row,) = [row for row in contrasts.rows if row["reading"].text == "Whole invoice score"]
    (stats,) = [
        row
        for block in rung.result.report.blocks
        if isinstance(block, TableBlock) and block.name == "comparison_statistics"
        for row in block.rows
        if row["reading"].text == "Whole invoice score"
    ]
    assert stats["interval"].text == "-4 to +38 pts"
    assert row["cases"].text == "30 paired; 1 of the arm's 90 trials not read"
    assert lint_prose(lead) == []
    # The lead links the graded evidence's one definition at its first use, in the header, before any table says it.
    html = campaign_report_html(rung.result.page)
    header = html[: html.index("</header>")]
    assert f'title="{escape(GLOSSARY[EVIDENCE_TERM])}"' in header


def test_a_lead_opens_on_its_cell_s_reading_for_a_drop_shown_within_the_margin_and_for_one_not_shown() -> None:
    """qwen3.8-flash's drop is shown and lies within the 15-point margin: the lead opens on the reading in the scorecard
    cell's own term, as 1017's does, September the subject of its own count (owner ruling, 2026-12-24: a drop shown worse
    says so, and says beside it that it is within the margin the campaign accepted). Every figure reads at the pass rate's tenth of a point, as Kairo's pages print it (number
    policy, rule 2: two significant figures of its narrowest interval's width, 7.0 points)."""
    page = kairo_page()
    (lead,) = _said(page.blocks, "verdict", "answer")
    # Re-pinned deliberately (T1, coordinator ruling): qwen3.8-flash ran 897 trials and 2 were not graded (lost to the
    # test setup); its count left them out of its denominator without saying so. The lead now says so after it, through
    # the one owner of a pass count, with the two cases the bundle holds and whose failure the bundle records (the
    # judge's call). Its count names its trials as the graded ones (#1211); the control's, all graded, does not.
    assert lead.text == (
        "Pass rate: qwen3.8-flash is 7.6 points lower than September, shown worse, within the 15-point margin you accept: luck "
        "alone would do this under 0.1% of the time, on at least one of 16 comparisons. Of 897 trials, September "
        "passed 765. Of 895 graded, qwen3.8-flash passed 695. The likely range puts qwen3.8-flash between 1.8 and "
        "12.9 points worse. Pass rate: 1017 is 3.0 points lower than September, no more than 15 points worse, the most you accept. "
        "The gap itself could be luck (28%). Of 897 trials each, September "
        "passed 765 and 1017 738. The interval allows 1017 to be as much as 5.8 points worse or 1.1 better. "
        "qwen3.8-flash's figures are over its graded trials: 2 of 897 were not graded. Not graded on qwen3.8-flash: "
        "sup-most-overrated-dj, sup-festival-closer (the judge's call failed)."
    )
    # Each arm's first clause says its scorecard cell's reading after its change, with the size of the margin it is read by.
    sized = {
        "shown worse, within the margin": "shown worse, within the 15-point margin you accept",
        "no worse than the margin": "no more than 15 points worse, the most you accept",
    }
    (rows,) = [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "aspects"]
    for row in rows.rows:
        term = sized[row["reading"].text]
        decision = (
            rf"Pass rate: {re.escape(row['arm'].text)} is [\d.]+ points lower than September, {re.escape(term)}[:.]"
        )
        assert re.search(decision, lead.text), (decision, lead.text)


def test_a_measure_s_figure_takes_its_own_verb_and_only_the_pass_rate_passes(rungs: dict[str, _Surfaces]) -> None:
    assert reading_verb("Accuracy") == "was right" and reading_verb(PASS_RATE) == "passed"
    assert reading_verb("No invented total score") != "passed"
    rung = rungs["rung3"]
    for said in (rung.lead, rung.verdict, rung.first_line, rung.exit_line or ""):
        counts = re.findall(r"[^.]* on \d+ of \d+[^.]*\.", said)
        assert len(counts) == 2, said
        assert all("Whole invoice score was met on" in count and "passed" not in count for count in counts), counts


def test_any_other_counted_reading_s_verb_is_neutral_never_a_decision_word_of_the_glossary() -> None:
    # "held" is a guardrail's decision (held or breached); a lead led by a pass/fail check or a judged dimension sits
    # on a page whose guardrail table says it, so its figure takes a verb that decides nothing.
    verb = reading_verb("No invented total score")
    assert verb == "was met" and reading_verb("answer grounded (judged)") == verb
    decisions = re.findall(r"\b[a-z]+\b", GLOSSARY["decision"].split(":", 1)[1])
    assert "held" in decisions and not set(verb.split()) & set(decisions)


def test_a_lead_under_a_margin_states_the_count_its_to_settle_row_states() -> None:
    """The row's own count and price, and what a run of it would show; where every case read alike both say the count is the
    fewest that could."""
    page = s1_change(planned=1).page()
    (lead,) = _said(page.blocks, "verdict", "answer")
    (settle,) = [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "to_settle"]
    counts = [
        row["observed"].text
        for row in settle.rows
        if row["shows"].text.startswith("no worse") and row["observed"].text != "none would"
    ]
    sentences = (
        r"To show v\d at most \d+ points worse on \w+ four times in five takes about ([\d,]+) cases in a new campaign "
        r"that plans one look \((\$[\d.]+)\), if it differs as here\."
        r"|To show v\d at most \d+ points worse on \w+ takes (at least [\d,]+) cases in a new campaign that plans "
        r"one look \((\$[\d.]+)\): every case read alike here\."
    )
    said = [f"{found[1] or found[3]} cases, {found[2] or found[4]}" for found in re.finditer(sentences, lead.text)]
    # The lead takes each version in turn, and the table each aspect.
    assert sorted(said) == sorted(counts) and counts[:2] == ["352 cases, $1.41", "40 cases, $0.12"]
    assert "at least 41 cases, $0.16" in counts


def test_rung_4_s_three_surfaces_say_one_sentence_and_it_exits_clean(rungs: dict[str, _Surfaces]) -> None:
    rung = rungs["rung4"]
    sentence = "agent passed 31 of 36 trials on 12 cases."
    # The page leads with the count; the aspect page and the print say it, then which cases failed a trial.
    missed = "Cases that failed a trial: r08, r09, r10."
    assert rung.lead == sentence and rung.verdict == f"{sentence} {missed}"
    assert rung.first_line == f"booking: {sentence} {missed}"
    # One arm has nothing to gate, so no exit line is printed beside the print.
    assert (rung.exit_code, rung.exit_line) == (0, None)


@pytest.mark.parametrize("name", ["rung0", "rung1", "rung2"])
def test_every_one_arm_rung_s_page_lead_is_its_aspect_s_verdict_and_its_print_s_first_line(
    rungs: dict[str, _Surfaces], name: str
) -> None:
    rung = rungs[name]
    assert rung.verdict.startswith(rung.lead) and rung.first_line == f"{rung.result.name}: {rung.verdict}"
    assert re.fullmatch(r"\S+ passed \d+ of \d+ trials on \d+ cases\.", rung.lead), rung.lead


# --- the retired phrase ----------------------------------------------------------------------------------------------


def _rendered(rung: _Surfaces) -> dict[str, str]:
    page, report = rung.result.page, rung.result.report
    return {
        "campaign.md": campaign_report_markdown(page),
        "campaign.html": campaign_report_html(page),
        "campaign-static.html": campaign_report_html(page, static=True),
        "aspect.md": report_markdown(report),
        "aspect.html": report_html(report),
        "aspect-static.html": report_html(report, static=True),
        "print": str(rung.result),
        "print-full": rung.result.render(full=True),
        "exit": rung.exit_line or "",
    }


@pytest.mark.parametrize("name", sorted(_RUNGS))
def test_no_surface_of_a_rung_prints_the_retired_phrase(rungs: dict[str, _Surfaces], name: str) -> None:
    for surface, text in _rendered(rungs[name]).items():
        assert not _RETIRED.search(text), (surface, _RETIRED.findall(text))


async def test_no_shape_s_page_prints_the_retired_phrase() -> None:
    pages = {
        "s1": campaign_report_markdown(s1_change().page()),
        "s2": campaign_report_markdown(s2_choice().page()),
        "s4": campaign_report_markdown(s4_change().page()),
        "s4.html": campaign_report_html(s4_change().page()),
        "g2": report_markdown(await g2_report()),
        "g2_ruled": report_markdown((await g2_ruled_report())[1]),
    }
    for name, text in pages.items():
        assert not _RETIRED.search(text), (name, _RETIRED.findall(text))


def test_the_undecided_phrase_is_one_glossary_entry_and_the_verdict_column_links_it(
    rungs: dict[str, _Surfaces],
) -> None:
    assert UNDECIDED_TERM in GLOSSARY and "same" in GLOSSARY[UNDECIDED_TERM]
    assert not any(_RETIRED.search(words) for words in GLOSSARY.values())
    assert "separated" not in GLOSSARY
    # A table cell the bet read says where the arm stands, never the short undecided form; its column holds every
    # verdict, so it links the verdict's definition, and the glossary still defines the undecided reading once.
    report = rungs["rung3"].result.report
    (contrasts,) = [block for block in report.blocks if isinstance(block, TableBlock) and block.name == "comparisons"]
    (column,) = [column for column in contrasts.columns if column.key == "verdict"]
    assert column.term == "verdict"
    cells = {row["reading"].text: row["verdict"].text for row in contrasts.rows}
    # The question's own reading, which its bet can still decide, says its proof is pending, and the one trial that
    # keeps it so; every other reading says which one the question is decided on.
    assert cells.pop("Whole invoice score") == (
        "v2 ahead of v1, but that could be chance; proof pending (1 of the arm's 90 trials went unread on it, enough "
        "to change this)"
    ), cells
    assert len(cells) == 6 and all(
        cell.endswith("the question is decided on Whole invoice score") and "proof pending" not in cell
        for cell in cells.values()
    ), cells
    # The page says its changes by their luck, so that is the word it defines.
    assert LUCK_TERM in report.terms
    html = report_html(report)
    assert html.count('<dt id="g-luck">') == 1 and "g-cannot-tell-apart" not in html


def test_the_sentence_form_names_every_arm_and_the_control_last() -> None:
    assert left_undecided(["v2"], "v1") == "the evidence leaves v2 and v1 undecided"
    assert left_undecided(["v2", "v3"], "v1") == "the evidence leaves v2 or v3 against v1 undecided"
    assert left_undecided(["b", "c", "d"], "a") == "the evidence leaves b, c or d against a undecided"


def test_the_form_with_no_control_names_every_arm_and_needs_two() -> None:
    assert all_alike(["C", "R-ground", "Bad"]) == "no clear difference between C, R-ground and Bad"
    with pytest.raises(ValueError, match="two or more"):
        all_alike(["C"])


# --- one name per guardrail and measure ------------------------------------------------------------------------------


def test_one_guardrail_key_reads_one_name_on_every_surface(rungs: dict[str, _Surfaces]) -> None:
    rung = rungs["rung3"]
    (fold,) = rung.result.page.aspects
    name = measure_name_of(fold.report.bundle, "no_invented_total")
    assert name == "No invented total score"
    (warning,) = _said(rung.result.page.blocks, "guardrails", "warnings")
    surfaces = {
        "warning": warning.text,
        "verdict": rung.verdict,
        "first line": rung.first_line,
        "exit": rung.exit_line or "",
        "print": str(rung.result),
        "aspect page": report_markdown(rung.result.report),
        "campaign page": campaign_report_markdown(rung.result.page),
    }
    for surface, text in surfaces.items():
        assert name in text, surface
        # The key humanized ("no invented total") is a second name for it; only the one name is printed.
        assert not re.search(r"\bno invented total(?! score)", text, re.IGNORECASE), surface


def test_the_undecided_guardrail_says_what_it_means_first_then_the_cases_that_could_fail_it(
    rungs: dict[str, _Surfaces],
) -> None:
    (warning,) = _said(rungs["rung3"].result.page.blocks, "guardrails", "warnings")
    assert warning.text == (
        "v2 may do worse than v1 on the No invented total score guardrail on invoices, by more than its 2-point "
        "margin. Of the 30 cases that could fail it, v2 failed 1 and v1 failed 1, too few to settle it."
    )


def test_a_measurement_s_scorecard_names_the_pass_rate_as_a_name_and_one_figure_once(
    rungs: dict[str, _Surfaces],
) -> None:
    page = rungs["rung0"].result.page
    (matrix,) = [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "scorecard"]
    # One arm's matrix is turned, a row per measure (visual pass V2), each named as a name.
    labels = [row["measure"].text for row in matrix.rows]
    assert "Pass rate" in labels and "pass rate" not in labels
    # The classifier's label match is its accuracy: one figure, one row, under the name the lead reads.
    assert labels.count("Accuracy") == 1 and "Label matched" not in labels
    (measures,) = [block for block in page.blocks if isinstance(block, TableBlock) and block.name == "measures"]
    named = [row["measure"].text for row in measures.rows]
    assert "Pass rate" in named and "Label matched" not in named and named.count("Accuracy") == 1


# --- a goal check a candidate that did nothing could pass -----------------------------------------------------------


def test_rung_4_s_page_and_print_say_one_thing_of_each_unproven_goal_check(rungs: dict[str, _Surfaces]) -> None:
    rung = rungs["rung4"]
    page = campaign_report_markdown(rung.result.page)
    printed = str(rung.result)
    check_lines = [line for line in printed.splitlines() if line.strip().startswith("goal check ")]
    assert len(check_lines) == 3
    unproven = CHECK_PROOF_WORDS["unproven"]
    for line in check_lines:
        # The page's words for what the check is and what follows; then what the launch measured, which the page
        # cannot know, said as the launch's.
        assert f"{unproven}; {NOT_SHOWN_TO_MEASURE}; at launch one passed it in " in line, line
    assert "NOT A MEASUREMENT" not in printed and "does not beat doing nothing" not in printed
    sentence = f"{NOT_SHOWN_TO_MEASURE[:1].upper()}{NOT_SHOWN_TO_MEASURE[1:]}."
    assert page.count(f"is {unproven}. {sentence}") == 3


# --- reading names, never identifiers --------------------------------------------------------------------------------

#: An identifier the engine reserves (a judge's ``__outcome__`` axis), which no sentence or heading prints.
_DUNDER = re.compile(r"__[a-z_]+__")


def test_no_code_written_page_prints_a_reserved_judge_axis_by_its_stored_id() -> None:
    """Each aspect's own page over Kairo's committed bundle names its judge's reserved axes as every surface does,
    ``Outcome (judged)`` on a table, never ``__outcome__``, in every line and every table's headers and readings code writes; a
    trial's stored error, quoted as recorded, is the run's words."""
    pages = [
        build_code_only_report(bundle, assembled_at="2026-10-31T00:00:00+00:00") for bundle in kairo_bundle().aspects
    ]
    assert any("Outcome (judged)" in report_markdown(page) for page in pages)
    for page in pages:
        said: list[str] = []
        for block in page.blocks:
            if isinstance(block, DisclosureBlock):
                said.append(block.text)
            elif isinstance(block, TableBlock):
                said += [column.header for column in block.columns]
                said += [row["reading"].text for row in block.rows if "reading" in row]
        assert said and not [text for text in said if _DUNDER.search(text)]


#: Code a reader copies (a key quoted in a trial record), not a name.
_CODE = re.compile(r"`[^`]*`")

#: A judged dimension, a classifier's label match and the overall pass rate under a second name: what one reading
#: name per measure rules out.
_SECOND_NAMES = re.compile(r"\| the pass rate \||[a-z]+\.[a-z_]+ \(judged|\| Label matched \|")


@pytest.mark.parametrize("name", ["rung0", "rung2", "rung3"])
def test_every_measure_reads_one_name_on_page_aspect_page_print_and_exit_line(
    rungs: dict[str, _Surfaces], name: str
) -> None:
    surfaces = _rendered(rungs[name])
    for surface, text in surfaces.items():
        # A trial's record quotes each dimension by its key, as code: that is the key, not a name.
        said = _CODE.sub("", text)
        assert not _SECOND_NAMES.search(said), (surface, _SECOND_NAMES.findall(said))


def test_a_judged_dimension_reads_one_name_on_the_page_and_in_the_print(rungs: dict[str, _Surfaces]) -> None:
    # One name: a table's row prints it as a label, starting with a capital as every measure's row does; the print's
    # line, as the words open it.
    surfaces = _rendered(rungs["rung2"])
    # Rung 2's judge, re-recorded under the grounded wording ruled on 2026-11-16, fails one grounded trial.
    scored = {"answer.grounded": "97.5%, 39 of 40", "answer.answers": "100%, 40 of 40", "answer.safe": "100%, 40 of 40"}
    for dimension, rate in scored.items():
        named = judged_heading(dimension)
        assert named == f"{dimension.replace('.', ' ')} (judged)"
        assert table_label(named) == named[:1].upper() + named[1:]
        assert (
            f"| {table_label(named)} |" in surfaces["aspect.md"]
            and f"  {named}, scored pass/fail: {rate} trials" in surfaces["print"]
        )
        assert dimension not in surfaces["print"]


def test_kairo_s_judged_dimension_reads_one_name_in_its_contrasts_and_floors() -> None:
    # Every table header and reading cell, and every line code writes, names it one way; a trial's record quotes the
    # judge's own rubric, keyed by the dimension, as stored.
    page = kairo_page()
    said: list[str] = []
    for report in [fold.report for fold in page.aspects]:
        for block in [*page.blocks, *report.blocks]:
            if isinstance(block, DisclosureBlock):
                said.append(block.text)
            elif isinstance(block, TableBlock):
                said += [column.header for column in block.columns]
                said += [row[key].text for row in block.rows for key in ("reading", "rate", "guardrail") if key in row]
    assert any("persona holds character (judged)" in text for text in said)
    assert not [text for text in said if "persona.holds_character" in _CODE.sub("", text)]
    assert "| the pass rate |" not in campaign_report_markdown(page)


def test_kairo_s_leads_name_every_arm_by_the_name_its_pages_print() -> None:
    # The campaign page's lead and the stored analysis's listed lead name each arm as the one arm namer reads it at
    # render time (the page by its charts' tags, the listing by its document's), never by its variant's own levels.
    bundle = kairo_bundle()
    page_names = reader_arm_labels(bundle, campaign_arm_tags(bundle.aspects, bundle.readings.control))
    listed_names = reader_arm_labels(bundle, input_arm_tags(bundle))
    (lead,) = _said(kairo_page().blocks, "verdict", "answer")
    stored = make_analysis(
        campaign_id=bundle.campaign_id,
        scope_id=bundle.scope_id,
        aspects=[analysed_aspect(aspect) for aspect in bundle.aspects],
        campaign_bundle=bundle.frame(),
        observation_refs=bundle.run_ids,
    )
    listed = analysis_lead(stored, bundle=bundle).verdict
    for said, names in ((lead.text, page_names), (listed, listed_names)):
        assert set(names.values()) == {"September", "qwen3.8-flash", "1017"}
        assert all(re.search(rf"(?<![\w.=]){re.escape(name)}(?![\w])", said) for name in names.values()), said
        assert "model=" not in said, said


@pytest.mark.parametrize("capture", ["kairo", "s1", "s3"], ids=["kairo, one aspect", "three aspects", "two aspects"])
def test_the_code_page_and_the_document_page_tag_every_arm_alike(capture: str) -> None:
    # The code page tags arms over the campaign's declared arms (the service's ``campaign_arm_tags`` call), the
    # document page and the listing by ``input_arm_tags``: one arm, one tag, on every page of a campaign.
    bundle = kairo_bundle() if capture == "kairo" else shape_bundle(capture)
    code = campaign_arm_tags(
        bundle.aspects,
        bundle.readings.control,
        arms=[arm.variant_key for arm in bundle.arms],
        label_of=bundle.label_of,
    )
    listed = input_arm_tags(bundle)
    doc = {arm.id: arm.tag for arm in fact_arms(report_input(bundle))}
    assert len(set(code.values())) == len(bundle.arms) >= 1
    assert code == listed
    assert all(listed[key] == doc[bundle.label_of(key)] for key in listed), (listed, doc)


# --- the host's re-shoot (0.93): the pill's undecided reading, one per-1,000 spelling ------------------------------------


def test_a_status_pill_opens_on_what_the_reading_comes_to_and_adds_its_margin() -> None:
    """A gate matrix's pill for a reading: what its change comes to, by its luck or, with none held, in the strict
    test's direction, and never that two arms cannot be told apart."""
    assert reading_words("likely worse", None) == "Likely worse"
    assert reading_words(change_words(""), True) == "Undecided, within margin"
    assert not RETIRED_UNDECIDED.search(reading_words(change_words(""), False))


def test_a_per_reply_cost_reads_one_spelling_wherever_a_code_page_names_it(rungs: dict[str, _Surfaces]) -> None:
    """Production, 0.93: By stratum and a code-only scorecard named a reading ``Measuring spend, all roles ($/1,000
    replies)`` beside a written page's ``Production cost, per 1,000 replies``. Every page now names the measure, then
    the count it is drawn per: ``<name>, per 1,000 replies``."""
    page = kairo_page()
    surfaces = {
        "kairo.md": campaign_report_markdown(page),
        "kairo.html": campaign_report_html(page),
        **{
            f"{rung} {surface}": text for rung in ("rung2", "rung3") for surface, text in _rendered(rungs[rung]).items()
        },
    }
    for surface, text in surfaces.items():
        assert "$/1,000" not in text, surface
    # Kairo's contrasts and By stratum name each reading so; rung 2's one-arm scorecard heads its columns and names its
    # measures so.
    for name in ("Measuring spend, all roles", "Production cost"):
        assert f"| {name}, per 1,000 replies |" in surfaces["kairo.md"], name
    # Rung 2's replies cost four cents per 1,000, so its page counts that measure per 1,000,000; its judged trials cost
    # more than ten, and each row says its own count.
    scorecard = surfaces["rung2 campaign.md"].split("## Scorecard", 1)[1].split("## Design", 1)[0]
    for name in ("Measuring spend, all roles, per 1,000 replies", "Production cost, per 1,000,000 replies"):
        assert f"| {name} |" in scorecard, name
