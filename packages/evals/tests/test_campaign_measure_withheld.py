"""A mean whose interval the engine withheld keeps its row on the campaign page, with the reason (#1185).

A spend or a time with under five cases above zero has a mean and a standard error and states no interval
(``stats.observed_mean_interval``). The campaign's measure readings skipped every summary with no interval, on the
ground that such a figure is a derived one, so the spend's row left the page with nothing said. It stays: the readings
hold it with no interval, and each table that shows it says why, in the sentence its aspect's page gives.
"""

from __future__ import annotations

from collections.abc import Mapping

from threetears.evals import Answer, Eval
from threetears.evals.analysis.campaign_readings import PASSED_READING, measure_interval_withheld
from threetears.evals.analysis.report.model import CampaignReport, TableBlock
from threetears.evals.analysis.report.serialize_md import campaign_report_markdown
from threetears.evals.analysis.stats import SKEWED_INTERVAL_WITHHELD, SMALL_N_BAND_FLOOR

_SPEND = "Measuring spend, all roles, per 1,000,000 replies"


async def _priced(case: Mapping[str, int]) -> Answer:
    """Answers right, at a cost under a cent that grows with the case."""
    return Answer("right", model="m-1", cost_usd=(20 + case["n"]) * 1e-6)


def _right(case: Mapping[str, int], answer: str) -> bool:
    """Whether the answer is right."""
    return answer == "right"


def _table(page: CampaignReport, name: str) -> TableBlock:
    (table,) = [block for block in page.blocks if isinstance(block, TableBlock) and block.name == name]
    return table


async def test_a_spend_under_five_cases_keeps_its_row_and_says_why_no_interval_is_stated() -> None:
    result = await Eval([{"n": index} for index in range(SMALL_N_BAND_FLOOR - 1)], _priced, [_right], k=1).run(
        store=":memory:"
    )
    # One arm's matrix is turned: a row per measure, its interval in a column of its own.
    (row,) = [line for line in _table(result.page, "scorecard").rows if line["measure"].text == _SPEND]
    assert row["value"].text == "$21.50"
    assert row["interval"].text == SKEWED_INTERVAL_WITHHELD
    assert row["cases"].text == str(SMALL_N_BAND_FLOOR - 1)
    (folded,) = [line for line in _table(result.page, "measures").rows if line["measure"].text == _SPEND]
    assert (folded["value"].text, folded["interval"].text) == ("$21.50", SKEWED_INTERVAL_WITHHELD)
    assert f"| {_SPEND} | $21.50 | {SKEWED_INTERVAL_WITHHELD} | 4 |" in campaign_report_markdown(result.page)


async def test_at_five_cases_the_row_states_its_interval_and_no_reason() -> None:
    result = await Eval([{"n": index} for index in range(SMALL_N_BAND_FLOOR)], _priced, [_right], k=1).run(
        store=":memory:"
    )
    (row,) = [line for line in _table(result.page, "scorecard").rows if line["measure"].text == _SPEND]
    assert " to " in row["interval"].text
    assert "no interval" not in campaign_report_markdown(result.page)


async def test_the_reason_is_read_off_the_cell_s_summary_and_only_for_a_mean_that_withholds_one() -> None:
    """The pass rate under two cases states no interval for its own reason, said where it is shown; a reading that
    states an interval has nothing withheld."""
    few = await Eval([{"n": index} for index in range(4)], _priced, [_right], k=1).run(store=":memory:")
    readings, bundle = few.page.readings.measures, few.report.bundle
    by_measure = {reading.measure: reading for reading in readings}
    assert measure_interval_withheld(by_measure[PASSED_READING], bundle) is None
    withheld = [reading for reading in readings if reading.interval is None]
    assert withheld and all(reading.value is not None for reading in withheld)
    assert {measure_interval_withheld(reading, bundle) for reading in withheld} == {SKEWED_INTERVAL_WITHHELD}
