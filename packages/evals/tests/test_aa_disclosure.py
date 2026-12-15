"""Every A/A check is on the page, whatever it came to, and the first screen carries it when it is anything but met.

The check (``analysis/aa_check.py``) used to reach a page only where it set an improved contrast aside. These tests
hold that a ``met``, ``undecided`` or ``insufficient`` result, and a separated one beside no improved contrast, is
stated in every form ``report_read`` serves: an aspect's page and a campaign's, in Markdown, HTML and JSON, and in the
typed caveat list the first screen is ranked from.
"""

from __future__ import annotations

import json
from collections.abc import Callable

import pytest

from threetears.evals.analysis import AnalysisContextBundle, build_code_only_report
from threetears.evals.analysis.checks import Check
from threetears.evals.analysis.report.model import DisclosureBlock, TableBlock
from threetears.evals.analysis.report.serialize import serialize_report
from threetears.evals.analysis.report_input import ReportInput, report_input_digest
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.schema.reading_states import StateOf
from packages.evals.tests.campaign_page_support import aspect_fixture, page_of
from packages.evals.tests.campaign_bundle_support import campaign_bundle
from packages.evals.tests.campaign_support import ASSEMBLED_AT
from packages.evals.tests.test_aa_check import seeded_aa_campaign


def _check(bundle: AnalysisContextBundle, result: str, **facts: object) -> Check:
    """One check of the rig on the fixture aspect's pass rate, covering its last indexed arm."""
    held = {
        "instrument": "rig",
        "against": "identical_arms",
        "result": result,
        "reading": "trial:passed",
        "covers_arms": [bundle.variant_index[-1].variant_key],
    }
    return Check.model_validate({**held, **facts})


def _with(
    *checks: Callable[[AnalysisContextBundle], Check],
) -> Callable[[AnalysisContextBundle], AnalysisContextBundle]:
    return lambda bundle: bundle.model_copy(update={"checks": [make(bundle) for make in checks]})


MET = lambda bundle: _check(bundle, "met")  # noqa: E731
UNDECIDED = lambda bundle: _check(bundle, "undecided")  # noqa: E731
SEPARATED = lambda bundle: _check(bundle, "not_met", reason="identical_arms_separated")  # noqa: E731
ANOTHER_GROUP = lambda bundle: _check(bundle, "insufficient", reason="not_recorded")  # noqa: E731
REPLAYED = lambda bundle: _check(  # noqa: E731
    bundle, "insufficient", state=StateOf(state="not_available", reason="replayed")
)


async def _forms(*checks: Callable[[AnalysisContextBundle], Check]) -> dict[str, str]:
    """The campaign's page and the aspect's own, each in every form, over a bundle holding the checks."""
    changed = _with(*checks)
    page = await page_of("billing", bundle=changed)
    own = build_code_only_report(changed((await aspect_fixture("billing")).bundle), assembled_at=ASSEMBLED_AT)
    forms = {f"page-{form}": serialize_report(page, form) for form in ("markdown", "html")}
    forms |= {f"aspect-{form}": serialize_report(own, form) for form in ("markdown", "html")}
    forms["page-json"] = serialize_report(page, "json")
    forms["aspect-json"] = serialize_report(own, "json")
    return forms


@pytest.mark.parametrize("form", ["page-markdown", "page-html", "aspect-markdown", "aspect-html"])
async def test_a_met_check_is_stated_on_every_page_and_is_not_a_first_screen_line(form: str) -> None:
    said = (await _forms(MET))[form]

    assert "The A/A check" in said and "read level with itself" in said
    assert "pass rate" in said, "it names the reading it covered"
    assert "caveat-aa" not in said, "a met check opens no line on the first screen"


@pytest.mark.parametrize("form", ["page-markdown", "page-html", "aspect-markdown", "aspect-html"])
@pytest.mark.parametrize(
    ("check", "words"),
    [
        (UNDECIDED, "neither separated from itself nor read level"),
        (SEPARATED, "read differently from itself"),
        (ANOTHER_GROUP, "another launch group"),
        (REPLAYED, "replayed a recording"),
    ],
    ids=["undecided", "separated", "another_group", "replayed"],
)
async def test_every_result_but_met_is_on_the_first_screen_and_in_full_below(
    form: str, check: Callable[[AnalysisContextBundle], Check], words: str
) -> None:
    said = (await _forms(check))[form]

    assert said.count(words) >= 1
    assert "A/A check" in said


async def test_the_first_screen_line_names_the_aspect_and_the_detail_names_the_arms_it_covers() -> None:
    page = await page_of("billing", bundle=_with(UNDECIDED))
    (line,) = [block for block in page.blocks if isinstance(block, DisclosureBlock) and block.anchor == "caveat-aa"]
    assert line.section == "warnings" and line.source == "apparatus" and "billing" in line.text
    (row,) = [
        row
        for block in page.blocks
        if isinstance(block, TableBlock) and block.name == "test_setup"
        for row in block.rows
        if "A/A" in str(row["setup"].value)
    ]
    assert "It covers" in str(row["detail"].value)


async def test_the_json_forms_carry_the_checks() -> None:
    forms = await _forms(MET, SEPARATED)

    (aspect,) = json.loads(forms["page-json"])["aspects"]
    assert [check["result"] for check in aspect["aa"]] == ["met", "not_met"]
    assert [check["result"] for check in json.loads(forms["aspect-json"])["checks"]] == ["met", "not_met"]


async def test_a_page_with_no_second_set_up_says_nothing_of_an_a_a_check() -> None:
    forms = await _forms()

    for form, said in forms.items():
        assert "A/A check" not in said, form
    assert json.loads(forms["page-json"])["aspects"][0]["aa"] == []


def _read(**seeded: object) -> ReportInput:
    bundle, _ = seeded_aa_campaign(**seeded)  # type: ignore[arg-type]
    return report_input(campaign_bundle(bundle))


def test_the_input_holds_every_check_and_an_undecided_one_is_a_first_screen_reason() -> None:
    read = _read(seed="quiet-standing")

    (aspect,) = read.aspects
    assert {check.result for check in aspect.aa} == {"undecided"}
    (caveat,) = [caveat for caveat in read.caveat_list or () if caveat.kind == "aa_check"]
    assert caveat.cls == "B" and caveat.reach == "report" and caveat.check == "undecided"
    assert read.first_screen is not None and caveat.id in read.first_screen.reasons


def test_a_met_check_is_held_on_the_input_and_raises_no_caveat() -> None:
    read = _read(cases=80, seed="quiet", noise=0.2, margin=0.1)

    (aspect,) = read.aspects
    assert "met" in {check.result for check in aspect.aa}
    assert {caveat.check for caveat in read.caveat_list or () if caveat.kind == "aa_check"} == {"undecided"}, (
        "the met reading raises none; only the reading with no declared margin does"
    )


def test_the_checks_are_outside_the_input_s_digest() -> None:
    held = _read(seed="quiet-standing")
    bare = held.model_copy(update={"aspects": [aspect.model_copy(update={"aa": []}) for aspect in held.aspects]})

    assert report_input_digest(held) == report_input_digest(bare)


def test_a_separated_check_is_a_first_screen_reason_beside_no_improved_contrast() -> None:
    read = _read(drift=0.25, improvement=0.0, seed="separated-alone")

    assert not [contrast for contrast in read.contrasts if contrast.state is not None]
    (separated,) = [
        caveat
        for caveat in read.caveat_list or ()
        if caveat.kind == "aa_check" and caveat.reason == "identical_arms_separated"
    ]
    assert separated.check == "not_met"
    assert read.first_screen is not None and separated.id in read.first_screen.reasons


def test_an_input_over_no_second_set_up_is_as_it_was() -> None:
    bundle, _ = seeded_aa_campaign(again={"apparatus_settings": {"replicate": 1}})
    read = report_input(campaign_bundle(bundle))

    assert read.aspects[0].aa == []
    assert "aa" not in read.model_dump(by_alias=True, mode="json", exclude_none=True)["aspects"][0]
    assert not [caveat for caveat in read.caveat_list or () if caveat.kind == "aa_check"]


@pytest.mark.parametrize("form", ["markdown", "html"])
def test_a_replicate_in_the_candidates_launch_group_with_no_contrast_separating_is_on_the_page(form: str) -> None:
    """A sweep arm run twice (``replicate: 2``) in one launch group with its candidate, where no contrast separates:
    nothing reads improved or is set aside, and the check is still stated, on the first screen and in full."""
    bundle, _ = seeded_aa_campaign(improvement=0.0, seed="no-separation", groups=("launch-1", "launch-1", "launch-1"))
    read = report_input(campaign_bundle(bundle))

    assert not [contrast for contrast in read.contrasts if contrast.verdict in ("improved", "regressed")]
    assert not [contrast for contrast in read.contrasts if contrast.state is not None], "nothing is set aside"
    (aspect,) = read.aspects
    assert aspect.aa and {check.result for check in aspect.aa} <= {"met", "undecided"}
    assert read.first_screen is not None and any(reason.startswith("aa_check:") for reason in read.first_screen.reasons)

    page = build_code_only_report(bundle, assembled_at=ASSEMBLED_AT)
    (line,) = [block for block in page.blocks if getattr(block, "anchor", None) == "caveat-aa"]
    assert line.section == "header"
    said = serialize_report(page, form)  # type: ignore[arg-type]
    assert "A/A check" in said and "It covers" in said and "an arm set up twice" in said
