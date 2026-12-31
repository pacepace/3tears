"""No sentence the pipeline stored prints an arm by its internal label above the appendix (#1632).

A paid report was refused because code printed a campaign's label for an arm (``1017 (Kairo today)``) where the page
prints its short name (``1017``). The report input's own sentences name every arm by that label, so each place that
prints one above the appendix says the page's name instead. Here Kairo's candidate carries such a label, every sentence
the input holds is made to name it, and every surface that reads one is drawn.
"""

from __future__ import annotations

import re
from collections.abc import Callable
from functools import cache
from typing import Any

import pytest

from packages.evals.tests.report_doc_support import converted_doc, snapshot_of
from threetears.evals.analysis.analyst.blocks import block_catalog
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.call import every_caveat
from threetears.evals.analysis.report.doc_page.build import build
from threetears.evals.analysis.report.doc_page.caveats import caveat_label
from threetears.evals.analysis.report.doc_page.store import page_faults
from threetears.evals.analysis.report.doc_page.text import above_appendix_text
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import render
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.kernel.report_doc import ReportDoc

_KAIRO = "prototype3/kairo"

#: The candidate's name on the page, and the label the campaign holds it by.
_SHOWN, _LABEL = "1017", "1017 (Kairo today)"

#: The fields of the report input that hold a sentence of the pipeline's.
_SENTENCES = frozenset({"why", "reason", "note", "unreported"})

#: The most claims a document holds, each with the most blocks a claim does.
_CLAIMS, _BLOCKS = 12, 2


def _labelled(node: Any, field: str = "", *, planted: bool = True) -> Any:  # Any: a JSON value
    """The input's or a document's JSON with the candidate held by its label and, where ``planted``, every sentence
    opening on it."""
    if field in ("served_model", "settings", "setting_digests", "levers", "served_by"):
        return node
    if isinstance(node, dict):
        return {
            _LABEL if key == _SHOWN else key: _labelled(value, key, planted=planted and field != "examples")
            for key, value in node.items()
        }
    if isinstance(node, list):
        return [_labelled(value, field, planted=planted) for value in node]
    if node == _SHOWN:
        return _LABEL
    if not isinstance(node, str):
        return node
    if planted and field in _SENTENCES and " " in node:
        return f"{_LABEL} is named by its label. {node}"
    return re.sub(r"\{[^{}]*\}", lambda key: key.group().replace(f".{_SHOWN}", f".{_LABEL}"), node)


@cache
def _held() -> ReportInput:
    data = _labelled(
        ReportInput.model_validate(snapshot_of(_KAIRO).report_input).model_dump(mode="json", by_alias=True)
    )
    next(arm for arm in data["arms"] if arm["id"] == _LABEL).update(name=_LABEL, short_name=_SHOWN)
    data["caveats"]["unreported"] = [
        *data["caveats"]["unreported"],
        f"{_LABEL} ran billing under 2 rigs; its figures here are its first rig's.",
        f"{_LABEL}'s results on billing were answered by more than one candidate model",
    ]
    data["caveats"]["stopped"], data["caveats"]["unfinished"] = [], [f"{_LABEL}'s run stopped at its cost cap."]
    return ReportInput.model_validate(data)


def _document(change: Callable[[dict[str, Any]], None] = lambda doc: None) -> ReportDoc:
    doc = _labelled(converted_doc(_KAIRO), planted=False)
    change(doc)
    return ReportDoc.model_validate(doc)


def test_an_observation_about_an_arm_names_it_as_the_page_does() -> None:
    """The input's builder writes some of what was recorded and not reported about an arm, by its label."""
    held = _held()
    look = block_look(held, fact_arms(held))
    labels = [caveat_label([caveat], held, look) for caveat in every_caveat(held)]

    assert any(f"{_SHOWN} ran billing under 2 rigs" in label for label in labels), labels
    assert any(f"{_SHOWN}'s results on billing" in label for label in labels), labels
    assert not [label for label in labels if _LABEL in label]


def test_a_floors_reason_names_its_arm_as_the_page_does() -> None:
    held = _held()
    floor = next(one for one in held.floors if one.arm == _LABEL and one.reason is not None)

    said = render(f"{{aspects.{floor.aspect}.floor.{floor.floor}.{floor.arm}.reason}}", {}, forms=PageForms.of(held))

    assert said.startswith(f"{_SHOWN} is named by its label."), said


def test_no_block_a_document_may_draw_prints_an_arms_label_above_the_appendix() -> None:
    """Every kind of block over every source that holds rows, as evidence beside the page's own parts."""
    held = _held()
    whole = {"aspect": "", "measures": [], "arms": [], "strata": [], "limit": 0}
    whole |= {"transform": "none", "small_multiples_by": "none"}
    catalog = block_catalog(held, "")
    evidence = [
        {"block": kind.kind, "query": {**whole, "source": source.source}, "caption": "What it shows."}
        for source in catalog.sources
        if source.holds_rows
        for kind in catalog.kinds
        if source.source in kind.sources
    ]
    assert len(evidence) > _CLAIMS, "the control: the snapshot offers many blocks"
    drawn = 0
    for start in range(0, len(evidence), _CLAIMS * _BLOCKS):
        shown = evidence[start : start + _CLAIMS * _BLOCKS]

        def with_blocks(doc: dict[str, Any], shown: list[dict[str, Any]] = shown) -> None:
            first = {**doc["claims"][0], "caveats": []}
            doc["claims"] = [
                {**first, "id": f"c{at}", "evidence": shown[at : at + _BLOCKS]} for at in range(0, len(shown), _BLOCKS)
            ]

        doc = _document(with_blocks)
        page = build(doc, held, strict=False)
        text = above_appendix_text(page)

        assert [line for line in text.splitlines() if _LABEL in line] == []
        assert [fault.fault for fault in page_faults(doc, held, page) if _LABEL in fault.fault] == []
        assert f"{_SHOWN}'s run stopped at its cost cap." in text
        drawn += sum(not one.degraded for claim in page.claims for one in claim.evidence)
    assert drawn > _CLAIMS, "the control: most blocks draw"


@pytest.mark.parametrize("name", [_SHOWN, _LABEL])
def test_the_page_check_refuses_the_label_and_never_the_name(name: str) -> None:
    """The control: the check these pages pass finds the label where a page prints it."""
    held = _held()
    doc = _document()
    page = build(doc, held, strict=False)
    planted = page.model_copy(update={"stopped": f"{name}'s run stopped."})

    assert [fault.path for fault in page_faults(doc, held, planted)] == (["page"] if name == _LABEL else [])
