"""One cost gap has one size: every key, table and price of two arms' costs apart reads the same pair of costs.

A comparison's row reads the arms over the cases both ran, where an arm's own mean covers cases the other never
answered. The multiple's keys, the uplift a headline cites, the cost gap and the price of a move divided the arms' own
means instead, so on an eval whose candidate failed its four dearest cases the headline said ``23% less`` over a row
saying ``costs 30% more``. Measured here on real evals read back from their store, never on an input written by hand.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Collection, Mapping
from typing import Any

import pytest

from threetears.evals import Answer, Eval
from threetears.evals.analysis.analyst.price import price_tradeoff
from threetears.evals.analysis.report.block_spec import block_look
from threetears.evals.analysis.report.doc_page.compare import compare_table
from threetears.evals.analysis.report.fact_arms import fact_arms
from threetears.evals.analysis.report.figure_keys import format_figure, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.luck import contrast_luck, cost_contrast
from threetears.evals.analysis.report.parts.tables import arms_key
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.kernel.report_doc import PageCompare
from packages.evals.tests.off_loop import off_loop

#: The page's cost measure, as an eval records it.
COST = "production_replicating_cost"

#: The cases, the last four of which cost five times the rest to answer.
CASES = 24
DEAR = range(20, CASES)


def _runner(cost: float, right: int, fails: Collection[int] = ()) -> Callable[[Mapping[str, Any]], Awaitable[Answer]]:
    async def run(case: Mapping[str, Any]) -> Answer:
        n = int(case["n"])
        if n in fails:
            raise RuntimeError("no answer")
        said = "queued" if n < right else "other"
        dollars = cost * (5 if n in DEAR else 1) * (1 + 0.05 * (n % 3))
        return Answer(said, model="m", input_tokens=100, output_tokens=10, cost_usd=dollars)

    return run


async def _measured(fails: Collection[int]) -> ReportInput:
    """A control and a candidate costing 1.3 times it on every case, the candidate answering none of ``fails``."""
    cases = [{"n": n, "label": "queued"} for n in range(CASES)]
    arms = {"base": _runner(0.010, 6), "v2": _runner(0.013, 18, fails)}
    done = await Eval(cases, arms, ["label"], k=2, name="costs").run(store=":memory:")
    return report_input(off_loop(assemble_campaign_bundle, done.host, done.campaign_id, done.scope_id), counted=True)


@pytest.mark.parametrize("fails", [(), tuple(DEAR)], ids=["the same cases", "four cases one arm never answered"])
async def test_every_reader_of_one_cost_gap_says_one_size(fails: tuple[int, ...]) -> None:
    held = await _measured(fails)
    (aspect,) = held.aspects
    contrast = cost_contrast(held, "v2", "base")
    assert contrast is not None and contrast.baseline is not None and contrast.delta is not None
    own = [held.measures[COST].per_arm[arm].mean for arm in ("base", "v2")]
    if fails:
        assert own[0] is not None and own[1] is not None
        assert own[1] < own[0], "the control: over its own cases the candidate's mean reads the cheaper"
    row = contrast_luck(held, contrast)
    assert row is not None and row.multiple == pytest.approx(1.3)
    for key in (
        f"aspects.{aspect.id}.contrast.v2.{COST}.multiple",
        f"multiples.v2.{COST}",
        "cost.gap.v2.base.multiple",
    ):
        assert resolve(key, held).value == pytest.approx(1.3), key
    assert resolve("cost.gap.base.v2.multiple", held).value == pytest.approx(1 / 1.3)
    assert resolve("cost.uplift.v2", held).value == pytest.approx(0.3)
    assert resolve("cost.uplift_range", held).value == pytest.approx((0.3, 0.3))
    gap = resolve(f"aspects.{aspect.id}.contrast.v2.{COST}.delta", held).value
    assert isinstance(gap, float) and gap > 0
    for key in ("cost.gap.v2.base.per_1k", "price.base.v2.match.cost_gap"):
        assert resolve(key, held).value == pytest.approx(1000 * gap), key


async def test_a_frontier_orders_the_options_as_their_rows_compare_them() -> None:
    """On the arms' own means the candidate is cheaper and better, so the control would read as dominated: over the
    cases both ran it is better for more, and the move to it has a price."""
    held = await _measured(DEAR)
    priced = price_tradeoff(held, "match")
    assert [option.arm for option in priced.frontier] == ["arm:base", "arm:v2"]
    (step,) = priced.steps
    assert step.per_point is not None
    assert any("over the cases both ran" in note for note in priced.notes)


async def test_the_page_says_the_size_its_headline_cites_and_over_which_cases() -> None:
    held = await _measured(DEAR)
    forms, look = PageForms.of(held), block_look(held, fact_arms(held))
    assert format_figure(resolve("cost.uplift.v2", held), forms=forms) == "30%"
    table = compare_table(held, PageCompare.model_validate({"arms": ["v2"], "measures": [COST]}), look, forms=forms)
    assert table is not None
    (row,) = [row for group in table.groups for row in group.rows]
    assert "costs 30% more" in row.so and row.over == "over the 20 cases both ran"
    # The arms' table prints each arm's own cost, so the uplift beside it says which cases it is over.
    cells = [cell.flag for line in arms_key(held, look, forms=forms).table.rows for cell in line.values() if cell.flag]
    assert any(cell.startswith("+30% over the 20 cases both ran") for cell in cells)
