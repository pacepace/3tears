"""A report says what each aspect tests, for an eval of any kind, with nothing written for it beforehand.

The owner's requirement: "this needs to be automatic, so tomorrow when we do a classifier test for whether a dungeon master
should respond, the tests are populated int he report without you or me doing it manually". So the line is the report writer's,
from what the eval's own template states (every template states an intent), and a draft that leaves one out is refused. A
field somebody fills would be empty on exactly the eval made tomorrow.
"""

from __future__ import annotations

import html
import json
import re
from collections.abc import Callable
from functools import cache
from typing import Any

import pytest
from pydantic import ValidationError

from packages.evals.tests.factories import make_aspect_campaign, make_eval_run, make_template
from packages.evals.tests.fixtures.toyhost.corpus import ToyhostStorage
from packages.evals.tests.fixtures.toyhost.profile import toyhost_profile
from packages.evals.tests.report_doc_support import converted_doc, snapshot_of
from packages.evals.tests.report_shapes_support import s1_change
from threetears.evals.analysis import assemble_context_bundle
from threetears.evals.analysis.bundle.schema import AnalysisContextBundle, evidence_digest
from threetears.evals.analysis.campaign_bundle import build_campaign_bundle
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.checks import DocVerdict, check_report_doc
from threetears.evals.analysis.report.doc_page.html import doc_page_html
from threetears.evals.analysis.report.doc_page.markdown import doc_page_markdown
from threetears.evals.analysis.report.doc_page.model import DocPage
from threetears.evals.analysis.report.doc_page.text import above_appendix_text
from threetears.evals.analysis.report_input import ReportInput, report_input_digest
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.metrics import MATCH_MEASURE
from threetears.evals.kernel.report_doc import TEST_CHARS, ReportDoc

_KAIRO = "prototype5/kairo"
_LEAD = "character adherence (v2)"

_PERSONA = "A listener chats with the host. Verify the reply stays in character."
_CLASSIFIER = "Label whether a dungeon master should respond to the table's latest message."


# --- an eval's own definition reaches the writer, whatever its kind ------------------------------------------------


def _assembled(*intents: str, resolves: bool = True, description: str = "") -> AnalysisContextBundle:
    runs = [
        make_eval_run(
            id=f"run-{at}", status="completed", template_id=f"tpl-{at}", created_at="2026-12-23T00:00:00+00:00"
        )
        for at in range(len(intents))
    ]
    campaign = make_aspect_campaign(
        id="campaign-tests",
        label="responds",
        run_ids=[run.id for run in runs],
        design=None,
        scope_id=runs[0].scope_id,
        subject_id=runs[0].subject_snapshot.subject_id,
    )
    templates = [
        make_template(id=f"tpl-{at}", name=f"template {at}", intent=intent, description=description)
        for at, intent in enumerate(intents)
    ]
    return assemble_context_bundle(
        campaign,
        storage=ToyhostStorage(runs, {run.id: [] for run in runs}, templates=templates if resolves else []),
        profile=toyhost_profile(),
    )


@pytest.mark.parametrize("intent", [_PERSONA, _CLASSIFIER])
def test_an_aspect_carries_what_its_eval_says_it_tests(intent: str) -> None:
    assert _assembled(intent).definition == intent
    assert _assembled(intent, description="Twenty messages.").definition == f"{intent}\n\nTwenty messages."


def test_runs_of_two_evals_and_a_deleted_one_carry_none() -> None:
    assert _assembled(_PERSONA, _CLASSIFIER).definition is None
    assert _assembled(_PERSONA, resolves=False).definition is None


def test_the_definition_is_in_no_fingerprint() -> None:
    one, other = _assembled(_PERSONA), _assembled(_CLASSIFIER)
    assert one.fingerprint() == other.fingerprint() and evidence_digest(one.to_dict()) == evidence_digest(
        other.to_dict()
    )


def test_it_reaches_the_report_input_and_is_part_of_what_a_snapshot_freezes() -> None:
    """A snapshot is named by its input's digest and a freeze hands back one already stored. A digest blind to the
    definition would hand back one frozen without it, and a report written again would say nothing of what was tested."""
    shape = s1_change()

    def read(definition: str | None) -> ReportInput:
        bundles = [held.model_copy(update={"definition": definition}) for held in shape.bundles.values()]
        return report_input(build_campaign_bundle(shape.campaign, bundles, arms=shape.arms, readings=shape.readings))

    said, bare = read(_CLASSIFIER), read(None)

    assert said.aspects and all(aspect.definition == _CLASSIFIER for aspect in said.aspects)
    assert all(aspect.definition is None for aspect in bare.aspects)
    assert len({report_input_digest(each) for each in (said, bare, read(_PERSONA))}) == 3


# --- a draft that leaves one out is refused ------------------------------------------------------------------------

_Change = Callable[[dict[str, Any]], None]


@cache
def _raw_input() -> str:
    return ReportInput.model_validate(snapshot_of(_KAIRO).report_input).model_dump_json(by_alias=True)


def _read(tests: list[dict[str, str]], change: _Change | None = None) -> tuple[ReportDoc, ReportInput]:
    held = json.loads(_raw_input())
    if change is not None:
        change(held)
    return ReportDoc.model_validate(converted_doc(_KAIRO) | {"tests": tests}), ReportInput.model_validate(held)


def _defined(held: dict[str, Any]) -> None:
    for aspect in held["aspects"]:
        aspect["definition"] = _PERSONA


def _about_tests(tests: list[dict[str, str]], change: _Change | None = _defined) -> list[DocVerdict]:
    return [verdict for verdict in check_report_doc(*_read(tests, change)) if verdict.path.startswith("tests")]


_LINE = {"aspect": _LEAD, "text": "A listener chats with the host. Does the reply stay in character?"}


def test_a_draft_with_no_line_for_an_aspect_is_refused_naming_it_and_how_to_write_one() -> None:
    (verdict,) = _about_tests([])
    assert verdict.path == "tests" and _LEAD in verdict.fault and "campaign_overview" in verdict.remedy
    assert _about_tests([_LINE]) == []


def test_each_aspect_is_asked_for() -> None:
    def another(held: dict[str, Any]) -> None:
        held["aspects"].append({"id": "arrival", "asked": True, "readings": []})
        _defined(held)

    (verdict,) = _about_tests([_LINE], another)
    assert "arrival" in verdict.fault and _LEAD not in verdict.fault


def test_a_snapshot_that_holds_no_definition_asks_for_none() -> None:
    assert _about_tests([], change=None) == []


def test_a_line_for_no_aspect_and_one_past_its_cap_are_refused() -> None:
    (unknown,) = _about_tests([_LINE, {"aspect": "nowhere", "text": "It is nothing."}])
    assert unknown.path == "tests[1].aspect" and "nowhere" in unknown.fault
    (long,) = _about_tests([{**_LINE, "text": "A listener chats " * 9}])
    assert long.path == "tests[0].text" and str(TEST_CHARS) in long.fault


def test_an_aspect_is_said_once() -> None:
    with pytest.raises(ValidationError, match="once"):
        _read([_LINE, _LINE])


# --- the page says them --------------------------------------------------------------------------------------------


def _page(tests: list[dict[str, str]], change: _Change | None = _defined, *, table: bool = True) -> DocPage:
    doc, report_input = _read(tests, change)
    return build(doc if table else doc.model_copy(update={"compare": None}), report_input, strict=False)


def _forms(page: DocPage) -> list[str]:
    body = doc_page_html(page).split("</style>")[-1]
    plain = html.unescape(re.sub(r"<[^>]+>", "", body))
    return [plain, doc_page_markdown(page).replace("**", "").replace("\\", ""), above_appendix_text(page)]


def test_the_lines_stand_under_the_headline_in_every_form() -> None:
    # Page one's table says the cases over its columns, so the title says them only where the page draws no table.
    bare = _page([_LINE], table=False)
    assert bare.tests_title == "What was tested, on 299 cases"
    for form in _forms(bare):
        assert form.index("Keep September") < form.index(bare.tests_title) < form.index(_LINE["text"])
    page = _page([_LINE])
    assert page.tests_title == "What was tested"
    drawn, *plain = _forms(page)
    # The drawn table says each line in its own test's row, under the headline, with no title over them.
    assert page.tests_title not in drawn and drawn.count(_LINE["text"]) == 1
    row = drawn.index("Character adherence (v2)", drawn.index("Keep September"))
    assert drawn.index("299 cases") < row < drawn.index(_LINE["text"]) < drawn.index("85.3%", row)
    # The plain forms say them between the headline and the table.
    for form in plain:
        assert "299 cases" in form and form.index("Keep September") < form.index(page.tests_title)
        assert form.index(page.tests_title) < form.index(_LINE["text"]) < form.index("Luck alone would do this |")


def test_a_line_says_how_many_checks_a_pass_takes_counted_off_the_rule() -> None:
    def ruled(checks: list[str], dimensions: list[str]) -> _Change:
        def change(held: dict[str, Any]) -> None:
            _defined(held)
            held["aspects"][0]["pass_rule"] |= {"checks": checks, "dimensions": dimensions}

        return change

    # A classifier passes on its label alone; a persona trial on its checks and its judged dimensions together.
    assert [test.checks for test in _page([_LINE], ruled([MATCH_MEASURE], [])).tests] == ["1 check"]
    many = _page([_LINE], ruled([f"check_{at}" for at in range(11)], [f"dim_{at}" for at in range(8)]))
    assert [test.checks for test in many.tests] == ["19 checks"]
    assert all("(19 checks)" in form for form in _forms(many))


def test_two_aspects_are_counted_and_a_case_count_is_said_only_where_every_arm_ran_it() -> None:
    def another(cases: int) -> _Change:
        def change(held: dict[str, Any]) -> None:
            depth = {arm: {**ran, "cases": cases} for arm, ran in held["aspects"][0]["depth"].items()}
            held["aspects"].append({"id": "arrival", "asked": True, "readings": [], "depth": depth})
            _defined(held)

        return change

    lines = [_LINE, {"aspect": "arrival", "text": "A listener joins a silent room. Does the host greet them?"}]
    assert _page(lines, another(299), table=False).tests_title == "2 tests, 299 cases each"
    assert _page(lines, another(20), table=False).tests_title == "2 tests"

    def uncounted(held: dict[str, Any]) -> None:
        another(299)(held)
        held["aspects"][1].pop("depth")

    assert _page(lines, uncounted, table=False).tests_title == "2 tests"
    assert [test.aspect for test in _page(lines, another(20)).tests] == ["Character adherence (v2)", "Arrival"]


def test_a_document_stored_before_the_lines_reads_and_draws_without_them() -> None:
    stored = converted_doc(_KAIRO)
    assert "tests" not in stored
    doc = ReportDoc.model_validate(stored)
    assert "tests" not in doc.model_dump(mode="json", by_alias=True)
    page = _page([])
    assert page.tests == [] and page.tests_title == ""
    assert 'data-part="tests"' not in doc_page_html(page)
    assert "tests" not in page.model_dump(mode="json")
