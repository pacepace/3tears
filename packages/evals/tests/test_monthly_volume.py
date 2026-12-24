"""A campaign's monthly volume reaches its report: stated through the campaign actions, stored, and read as money a month.

``EvalCampaign.volume_per_month`` was stored and every reader of a monthly figure read ``meta.volume_per_month``, but no
action took a volume and the report input built from a campaign left it out, so no report could say what a choice costs
a month. Held here, on campaigns built from a store and never on an input written by hand:

- the create and the update take it, at any time, and it freezes with no declaration, carries no time and is never
  listed as a criterion set late;
- a campaign adopting another's aspects keeps the volume they all state;
- a month's figure is an estimate, two significant figures from $100, and the page says about and what it multiplies;
- the input, the keys and the price facts read one volume and agree; over several aspects a month's cost is a range,
  never a sum, and no price per point is stated a month;
- a campaign stating none reads as it did.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable, Mapping
from typing import Any

import pytest

from threetears.evals import Answer, Eval
from threetears.evals.actions import MountedTool, eval_catalogue, standard_tools
from threetears.evals.analysis.analyst.price import price_tradeoff
from threetears.evals.analysis.errors import UnstatedFigure
from threetears.evals.analysis.report.cost_unit import month_dollars
from threetears.evals.analysis.report.figure_keys import format_figure, resolve
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.analysis.service import assemble_campaign_bundle
from threetears.evals.kernel.numbers import spell_dollars
from threetears.evals.ops.analysis import CampaignChanges, campaign_update
from packages.evals.tests.off_loop import off_loop
from packages.evals.tests.ops_support import CALLER, TOYHOST_SCOPE, TOYHOST_SUBJECT, OpsFixture, ops_fixture

VOLUME = 40_000

#: The page's cost measure, as an eval records it.
COST = "production_replicating_cost"


@pytest.fixture
def evals() -> MountedTool:
    return eval_catalogue().mount_all(standard_tools())[0]


def _runner(cost: float, right: int) -> Callable[[Mapping[str, Any]], Awaitable[Answer]]:
    async def run(case: Mapping[str, Any]) -> Answer:
        said = "queued" if int(case["n"]) < right else "other"
        return Answer(said, model="m", input_tokens=100, output_tokens=10, cost_usd=cost)

    return run


async def _measured(volume: float | None) -> ReportInput:
    """A real eval of two arms, its stored campaign given ``volume`` after its results exist, read back as an input."""
    cases = [{"n": n, "label": "queued"} for n in range(12)]
    arms = {"base": _runner(0.01, 6), "v2": _runner(0.013, 10)}
    done = await Eval(cases, arms, ["label"], k=2, name="costs").run(store=":memory:")
    if volume is not None:
        changes = CampaignChanges(volume_per_month=volume)
        off_loop(campaign_update, done.host, done.campaign_id, changes, done.scope_id, updated_by="op")
    return report_input(off_loop(assemble_campaign_bundle, done.host, done.campaign_id, done.scope_id), counted=True)


def _over_two_aspects(held: ReportInput) -> ReportInput:
    """``held`` with a second aspect whose replies cost twice the first's for ``base`` and three times for ``v2``."""
    (lead,) = held.aspects
    measure = held.measures[COST]
    first = measure.per_arm
    second = {
        arm: stat.model_copy(update={"mean": float(stat.mean or 0.0) * (2 if arm == "base" else 3)})
        for arm, stat in first.items()
    }
    by_aspect = {lead.id: first, "second": second}
    return held.model_copy(
        update={
            "aspects": [lead, lead.model_copy(update={"id": "second", "name": "second"})],
            "measures": {**held.measures, COST: measure.model_copy(update={"by_aspect": by_aspect})},
        }
    )


async def test_a_volume_stated_after_the_results_reaches_every_monthly_figure() -> None:
    held = await _measured(VOLUME)
    assert held.meta.volume_per_month == VOLUME
    # 40,000 replies at $0.010 and at $0.013.
    assert resolve("cost_per_month.base", held).value == pytest.approx(400)
    assert resolve("cost_per_month.v2", held).value == pytest.approx(520)
    assert resolve("cost.gap.v2.base.monthly", held).value == pytest.approx(120)
    trade = price_tradeoff(held, "match")
    assert trade.volume is not None and trade.volume.value == VOLUME
    assert [option.monthly_cost.value for option in trade.frontier if option.monthly_cost] == pytest.approx([400, 520])
    (step,) = trade.steps
    assert step.monthly_cost_gap is not None and step.monthly_cost_gap.value == pytest.approx(120)
    assert held.caveats.late_criteria == []


@pytest.mark.parametrize(
    ("a_month", "reads"),
    [(1208.0, "$1,200"), (4576.23, "$4,600"), (994.5, "$990"), (137.0, "$140"), (99.996, "$100"), (36.146, "$36.15")],
)
def test_a_months_money_keeps_what_its_volume_supports(a_month: float, reads: str) -> None:
    """The volume is somebody's estimate, so from $100 a month's cost keeps two significant figures; under it, cents."""
    assert spell_dollars(month_dollars(a_month)) == reads
    assert spell_dollars(month_dollars(-a_month)) == f"-{reads}"


async def test_a_campaign_stating_no_volume_states_no_monthly_figure() -> None:
    held = await _measured(None)
    assert held.meta.volume_per_month is None
    with pytest.raises(UnstatedFigure, match="monthly volume"):
        resolve("cost_per_month.base", held)
    assert any("no monthly volume is declared" in note for note in price_tradeoff(held, "match").notes)


async def test_over_several_aspects_a_month_is_a_range_and_never_a_sum() -> None:
    """The volume is the whole campaign's and nothing says how it splits, so one aspect's cost is no month's."""
    held = _over_two_aspects(await _measured(VOLUME))
    forms = PageForms.of(held)
    assert resolve("cost_per_month.base", held).value == pytest.approx((400, 800))
    assert resolve("cost.gap.v2.base.monthly", held).value == pytest.approx((120, 760))
    assert format_figure(resolve("cost_per_month.base", held), ("usd_whole",), forms=forms) == "$400 to $800"
    trade = price_tradeoff(held, "match")
    assert [option.monthly_cost.value for option in trade.frontier if option.monthly_cost] == [
        pytest.approx((400, 800)),
        pytest.approx((520, 1600)),
    ]
    assert all(step.monthly_cost_gap is None and step.monthly_per_point is None for step in trade.steps)
    assert any("never a sum" in note for note in trade.notes)
    with pytest.raises(UnstatedFigure, match="whole campaign's"):
        resolve("price.base.v2.match.monthly_per_point", held)


async def _create(evals: MountedTool, fixture: OpsFixture, **more: Any) -> str:
    created = await evals.call(
        {
            "action": "campaign_create",
            "name": "priced",
            "subject_id": TOYHOST_SUBJECT.subject_id,
            "behavior": fixture.campaign.behavior,
            "exploratory": True,
            **more,
        },
        host=fixture.host,
        caller=CALLER,
    )
    assert not created.is_error and created.structured is not None, created.text
    return str(created.structured["id"])


def _volume(fixture: OpsFixture, campaign_id: str) -> float | None:
    stored = off_loop(fixture.host.eval_host.storage.load_campaign, campaign_id, TOYHOST_SCOPE)
    assert stored is not None
    return stored.volume_per_month


async def test_the_campaign_actions_take_a_volume_and_an_adopting_campaign_keeps_it(evals: MountedTool) -> None:
    fixture = off_loop(ops_fixture)
    run = fixture.campaign.run_ids[0]
    first = await _create(evals, fixture, aspects=[{"label": "a", "run_ids": [run]}], volume_per_month=VOLUME)
    assert _volume(fixture, first) == VOLUME

    # It holds a run, so its declaration is frozen; its volume is not.
    updated = await evals.call(
        {"action": "campaign_update", "campaign_id": first, "volume_per_month": 2 * VOLUME},
        host=fixture.host,
        caller=CALLER,
    )
    assert not updated.is_error, updated.text
    assert _volume(fixture, first) == 2 * VOLUME

    second = await _create(evals, fixture, aspects=[{"label": "b", "run_ids": [fixture.campaign.run_ids[1]]}])
    assert _volume(fixture, second) is None
    assert _volume(fixture, await _create(evals, fixture, aspects_from=[first])) == 2 * VOLUME
    # One source states none, so which volume the two together serve is not known.
    assert _volume(fixture, await _create(evals, fixture, aspects_from=[first, second])) is None
