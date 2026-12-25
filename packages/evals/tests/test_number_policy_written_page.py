"""The number policy on a written page: Kairo's page, as design.md's before-and-after table states it, row by row.

Each test holds one Kairo row of the table under "What the policy changed" (``packages/evals/docs/design.md``, The
number policy) to the text the page prints, read off its Markdown, so a reader's view of one measure is held where
the reader meets it: every measure at one precision on the whole page, read from its uncertainty (rule 2); an
interval in its one form, the unit once (rule 3); the fixed forms of a p, a margin and an exact zero (rule 4); and
every heading saying what a level was adjusted for. A quick comparison's states the joint guarantee its intervals hold
at; a campaign's calls hold no interval at one, so its heading states each one's own level (owner ruling, 2026-12-24).
"""

from __future__ import annotations

import copy
import json
from functools import cache

import pytest

from packages.evals.tests.report_doc_support import converted_doc, make_quick, snapshot_of, strict_only
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.markdown import doc_page_markdown
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.report_doc import ReportDoc

#: Kairo's written page: the third prototype's document on its own snapshot.
_KAIRO = "prototype3/kairo"


#: The key that names the per-interval level, which a writer citing it gets by definition.
_FAMILY_LEVEL = "{family.level}"


def _held(*, quick: bool = False, strict: bool = False) -> ReportInput:
    """Kairo's input: ``quick``, as a comparison no campaign is decided on; ``strict``, with no likely range held, so its
    page tables the interval each row is called on beside its adjusted p."""
    held = copy.deepcopy(snapshot_of(_KAIRO).report_input)
    if quick:
        make_quick(held)
    read = ReportInput.model_validate(held)
    return strict_only(read) if strict else read


def _markdown(doc: dict[str, object], *, quick: bool = False, strict: bool = False) -> str:
    """Kairo's written page for a document, as Markdown."""
    return doc_page_markdown(build(ReportDoc.model_validate(doc), _held(quick=quick, strict=strict), strict=True))


@cache
def _lines() -> tuple[str, ...]:
    """Kairo's written page as Markdown, line by line."""
    return tuple(_markdown(converted_doc(_KAIRO)).splitlines())


@cache
def _strict_lines() -> tuple[str, ...]:
    """The same page where no likely range is held, line by line."""
    return tuple(_markdown(converted_doc(_KAIRO), strict=True).splitlines())


def _up(name: str) -> str:
    """A measure's label in the results by arm, marked higher is better."""
    return f"{name}\N{NO-BREAK SPACE}↑"


def _row(*cells: str) -> str:
    """A Markdown table row of these cells."""
    return "| " + " | ".join(cells) + " |"


def test_the_results_table_s_pass_rate_reads_at_its_measure_s_precision_with_its_counts() -> None:
    """Every arm by measure, pass rate: ``85.3% (765 of 897)``: its narrowest interval is 7 points wide, which reads to two
    significant figures at a tenth (owner ruling, 2026-11-14; it read ``85%`` under the half-width's first figure)."""
    assert any(line.startswith("| Pass rate\N{NO-BREAK SPACE}↑ | 85.3% (765 of 897) |") for line in _lines())


def test_the_change_chart_s_head_reads_the_pass_rate_at_its_measure_s_precision() -> None:
    """Change chart head: ``Pass rate · September 85.3%``, as the results table prints it."""
    heads = [line for line in _lines() if line.startswith("| Pass rate · September")]
    assert heads and all(line.startswith("| Pass rate · September 85.3% |") for line in heads), heads


def test_the_change_chart_reads_qwen_s_change_its_interval_and_its_note_at_one_precision() -> None:
    """Change chart, qwen3.8-flash: ``-7.6 pts · -12.9 to -1.8 pts``, its likely range, at the pass rate's one precision, its
    values table writing the unit its values are read in (rule 3: an interval alone ends on its unit), then its luck and
    what it comes to by it; the note's figure is the value's, so it is not printed twice."""
    assert (
        _row(
            "Pass rate · September 85.3%",
            "qwen3.8-flash",
            "-7.6 pts",
            "-12.9 to -1.8 pts",
            "under 0.1% of the time",
            "shown worse, within the margin",
        )
        in _lines()
    )


def test_1017_s_change_reads_as_its_prose_does() -> None:
    """Prose, 1017: its drop of ``3.0`` points sits beside ``-3.0 pts (-7.4 to +2.6 pts)``, one precision. The range and the luck
    are the campaign's call's, over its 16 comparisons (owner ruling, 2026-12-24)."""
    lines = _lines()
    assert (
        _row(
            "Pass rate · September 85.3%",
            "1017",
            "-3.0 pts",
            "-7.4 to +2.6 pts",
            "28% of the time",
            "no worse than the margin",
        )
        in lines
    )
    assert any("1017's drop of 3.0 points" in line for line in lines)


def test_the_margin_reads_as_declared_on_the_chart_and_in_the_prose() -> None:
    """Margin line: ``margin -15 pts``, its value ``-15 pts``, never ``-15.0``, as the prose's ``15-point margin``."""
    lines = _lines()
    assert _row("margin -15 pts; shaded: no worse than the margin", "-15 pts", "", "", "") in lines
    assert any("the 15-point margin" in line for line in lines)
    assert not any("-15.0" in line for line in lines)


def test_holds_character_reads_at_a_tenth_for_every_arm() -> None:
    """Holds character, arm by measure: ``91.5% · 85.4% · 86.6%`` (its comparisons' narrowest interval is 8.1 points
    wide, a tenth at two significant figures)."""
    assert _row(_up("Persona holds character"), "91.5%", "85.4%", "86.6%") in _lines()


def test_holds_character_s_strata_read_at_its_one_precision() -> None:
    """Holds character, strata: ``65.8%, 42.9%, 45.6%`` off lane, as the measure reads everywhere on the page."""
    assert _row("off lane", "Persona holds character", "38", "65.8%", "42.9%", "45.6%") in _lines()


def test_the_send_message_check_keeps_its_decimal() -> None:
    """Send message check: ``99.7% · 98.7% · 100.0%`` and ``-1.0 pts (-3.6 to +1.6)``, unchanged: its interval is
    ±0.6 points, so it reads to a tenth."""
    lines = _lines()
    assert _row(_up("Send message or queue voice check"), "99.7%", "98.7%", "100.0%") in lines
    assert any("| Send message or queue voice check | -1.0 pts |" in line for line in lines)
    assert any("| Send message or queue voice check | -3.6 to +1.6 pts |" in line for line in _strict_lines())


def test_failed_reply_notices_read_at_two_figures_of_their_interval_s_width() -> None:
    """Failed-reply notices: ``0.0022`` under a label naming its unit, and ``-0.0022 (-0.0069 to +0.0025)``; an exact zero ``0``."""
    lines = _lines()
    assert _row("Failed-reply notices\N{NO-BREAK SPACE}↓", "0.0022", "0", "0") in lines
    assert any("| Failed-reply notices | -0.0022 notices |" in line for line in lines)
    assert any("| Failed-reply notices | -0.0069 to +0.0025 notices |" in line for line in _strict_lines())


@pytest.mark.parametrize(
    ("quick", "head", "stated"),
    [
        (True, "Likely range", "Each likely range is read on its own, at 90%."),
        (
            False,
            "Likely range (adjusted for 16 comparisons)",
            "The 16 comparisons the campaign is decided on are adjusted together, so each likely range of theirs is read at "
            "99.69%.",
        ),
    ],
)
def test_every_heading_says_what_its_range_was_adjusted_for_and_method_names_the_per_interval_level(
    quick: bool, head: str, stated: str
) -> None:
    """A range of changes is headed by what it is and how many comparisons it is adjusted for, a likely range and the
    interval a stored input's changes are called on alike, and Method names each one's level once, at its stored precision:
    ``99.69%``, never ``99.7%`` (owner ruling, 2026-12-25)."""
    doc = converted_doc(_KAIRO)
    lines = _markdown(doc, quick=quick).splitlines()
    strict = _markdown(doc, quick=quick, strict=True).splitlines()
    heads = [line for line in strict if " (adjusted for" in line and line.startswith("| Row |")]
    assert heads and all("| Interval it is called on (adjusted for 16 comparisons) |" in line for line in heads), heads
    assert not any("% interval (adjusted" in line for line in [*lines, *strict])
    beside = "The range the margin is read on is at 95%. A range marked unpaired is read on its own, at 95%."
    assert any(f"| {head} |" in line for line in lines)
    assert [line for line in lines if line.startswith("- **Likely ranges**")] == [
        f"- **Likely ranges** {stated} {beside}"
    ]
    assert [line for line in strict if line.startswith("- **Likely ranges**")] == [
        "- **Likely ranges** The interval a gap is called on, where that is not its likely range, is read at 99.69%. "
        f"{beside}"
    ]
    assert not any("99.7% (" in line or "99.7% interval" in line for line in lines)
    assert any(line.startswith("- **Intervals**") and "each interval at 99.69%" in line for line in lines)


def test_adjusted_p_values_read_as_apa_writes_them() -> None:
    """Adjusted p: ``< 0.001 · < 0.001 · 0.50 · 1.00`` for ``< 0.000001 · 0.00008342 · 0.4996 · 1``."""
    lines = _strict_lines()
    cost = _row("B · 1017", "Production cost, per 1,000 replies", "+$0.17 to +$0.81", "< 0.001")
    assert any(line.startswith(cost) for line in lines)
    assert any(
        line.startswith("| B · 1017 | Send message or queue voice check |") and "| 0.50 |" in line for line in lines
    )
    assert any(line.startswith("| B · 1017 | Outcome (1–5) |") and "| 1.00 |" in line for line in lines)
    assert not any("0.00008342" in line or "0.4996" in line or "< 0.000001" in line for line in lines)


def test_a_corrected_comparison_s_interval_writes_its_unit_once() -> None:
    """Corrected comparison interval: ``-12.9 to -1.8 pts``, never ``-12.9 pts to -1.8 pts``."""
    assert any(line.startswith("| A · qwen3.8-flash | Pass rate | -12.9 to -1.8 pts |") for line in _strict_lines())


@pytest.mark.parametrize("quick", [True, False], ids=["quick", "campaign"])
def test_only_the_family_level_key_and_a_campaign_s_method_print_the_per_interval_level(quick: bool) -> None:
    """The per-interval 99.69% is the ``{family.level}`` key's, and Method's and the glossary's where they cite it:
    Kairo's page prints it once for each time its document cites the key. With every such citation written out in words
    a quick comparison's page prints it nowhere at all: no heading, scale line or phrase the package builds states it. A
    campaign's prints it once, in the method line that says how its likely ranges are read, and nowhere else."""
    doc = converted_doc(_KAIRO)
    cited = json.dumps(doc).count(_FAMILY_LEVEL)
    assert cited, "Kairo's document cites the family's level, so this tests something"
    worded = _markdown(json.loads(json.dumps(doc).replace(_FAMILY_LEVEL, "the corrected level")), quick=quick)
    stated = [line for line in worded.splitlines() if "99.69" in line]
    assert [line.startswith("- **Likely ranges** ") for line in stated] == [True] * (not quick), stated
    assert _markdown(doc, quick=quick).count("99.69%") == cited + len(stated)


def test_a_preference_reads_at_its_interval_s_precision() -> None:
    """Rung 5's preference chart read ``40.000 to 60.000%``: its shares and its interval's ends read at the precision
    its interval supports, as a rate's do (number policy, rule 2), ``50%`` and ``40 to 60%``, one decimal more only
    where a figure would otherwise print on none or all."""
    forms = PageForms.off_page()
    even = forms.preference(0.5, (-0.2, 0.2))
    assert even is not None and (even.share_text(even.candidate), even.ends) == ("50", ("40", "60"))
    near_all = forms.preference(0.995, (0.98, 1.0))
    assert near_all is not None and (near_all.share_text(near_all.candidate), near_all.ends) == (
        "99.5",
        ("99.0", "100.0"),
    )


def test_a_preference_keeps_off_even_as_it_keeps_off_none_and_all() -> None:
    """Even, 50%, is a preference's boundary (the owner's "important boundaries"): an end of ``49.7`` that read ``50``
    would hide that the interval crosses even, so it takes the one decimal that keeps it off, and so does a share of
    ``49.7``; the set reads at that one precision. A share exactly even reads ``50``, as above."""
    forms = PageForms.off_page()
    crossing = forms.preference(0.6, (-0.006, 0.406))
    assert crossing is not None and (crossing.share_text(crossing.candidate), crossing.ends) == (
        "60.0",
        ("49.7", "70.3"),
    )
    short = forms.preference(0.497, (-0.3, 0.3))
    assert short is not None and (short.share_text(short.candidate), short.ends) == ("49.7", ("35.0", "65.0"))
