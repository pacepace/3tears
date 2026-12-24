"""A page works out each gap's luck once, and says exactly what it says when every place works it out afresh.

Contracts held here, on one stored campaign of several arms:

- the page is the same bytes in both forms, with the figures kept and without;
- no gap's figure is worked out twice for one page;
- nothing is kept past the page: the next one works every figure out again.
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Callable, Sequence
from inspect import unwrap
from typing import Any

import pytest

from packages.evals.tests.hot_path_support import hot_path_corpus
from threetears.evals.analysis.report import CampaignReport
from threetears.evals.analysis.report.serialize_html import campaign_report_html
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis import comparison_luck
from threetears.evals.analysis.service import campaign_report


def test_a_page_works_out_each_luck_once_and_reads_the_same(monkeypatch: pytest.MonkeyPatch) -> None:
    corpus = hot_path_corpus(cases_per_run=4)
    asked: Counter[Any] = Counter()

    def counted(name: str, figure: Callable[..., Any]) -> Callable[..., Any]:
        def ask(control: Sequence[float], arm: Sequence[float], **how: Any) -> Any:
            asked[(name, tuple(control), tuple(arm))] += 1
            return figure(control, arm, **how)

        return ask

    for name in ("luck_p", "luck_range"):
        monkeypatch.setattr(comparison_luck, name, counted(name, getattr(comparison_luck, name)))

    def page(build: Callable[..., CampaignReport]) -> tuple[str, str, Counter[Any]]:
        asked.clear()
        report = build(corpus.host, corpus.campaign.id, corpus.scope_id, trials="all")
        return campaign_report_html(report), campaign_report_markdown(report), Counter(asked)

    html, markdown, once = page(campaign_report)
    afresh_html, afresh_markdown, afresh = page(unwrap(campaign_report))
    assert html == afresh_html and markdown == afresh_markdown
    assert once and set(once.values()) == {1} and set(once) == set(afresh)
    assert max(afresh.values()) > 1, "no gap is asked about twice, so this shows nothing"
    assert page(campaign_report)[2] == once, "a figure outlived its page"
