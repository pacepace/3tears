"""What an arm's cost is made of reaches a report, sums to the cost beside it, and never reads an unknown as zero.

Contracts held here:

- **the split** (``production_cost_by_source``) is of the same rows, withheld exactly where the total is, and a judge
  under test spends as its own calls;
- **the bundle** holds each source per reply over the replies the cost per reply reads, refuses a split that is not of the
  cost beside it, and moves no fingerprint by holding one;
- **the report input** states each source's share of the gap against the control and its luck, neither where a call went
  unpriced, and holds nothing at all for a bundle read before the split was;
- **the figure keys** read all of it, and refuse a gap on the control;
- **the analyst** meets the shares in ``campaign_overview`` and every figure in ``measure_read`` on production cost.
"""

from __future__ import annotations

import pytest
from pydantic import ValidationError

from packages.evals.tests.run_facts_support import ASPECT, CASES, aspect_bundle, campaign_over, result_of, run_of
from threetears.evals.analysis.analyst.facts import campaign_overview, measure_read
from threetears.evals.analysis.analyst.snapshot import analyst_input
from threetears.evals.analysis.bundle.schema import FLOOR_COST_MEASURE, ArmScoreboard, evidence_digest
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.errors import UnresolvableReference, UnstatedFigure
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.analysis.report.keys.cost_sources import COST_SOURCE_NAMES
from threetears.evals.analysis.report_input import CostSources, ReportInput
from threetears.evals.analysis.report_input_build import report_input
from threetears.evals.kernel.judge_cases import JUDGE_KIND
from threetears.evals.kernel.usage_capture import production_cost_by_source, production_replicating_cost
from threetears.evals.schema.models import EvalResult, EvalRun, RoleUsage

#: The arms: the control and the candidate.
BASE, FAST = "base", "fast"


def _row(role: str, cost: float | None) -> RoleUsage:
    return RoleUsage(role=role, model="m", cost_usd=cost, call_count=1)


def _trials(searched: list[float | None], own: float = 0.002) -> list[tuple[EvalRun, list[EvalResult]]]:
    """The control on its own calls alone; the candidate on ``own`` a case, a tool's model, and a search at the price
    given for the case (None: a search nobody priced)."""
    base, fast = run_of(BASE), run_of(FAST)
    usage = [
        [_row("candidate", own), _row("inner_agent", 0.001), _row("external", price), _row("judge", 0.5)]
        for price in searched
    ]
    return [
        (base, [result_of(base, index) for index in range(CASES)]),
        (fast, [result_of(fast, index, usage=rows) for index, rows in enumerate(usage)]),
    ]


#: Every search priced alike: 0.001 a reply in a tool's model and 0.005 in searches, on the control's own 0.002.
_PRICED = _trials([0.005] * CASES)

#: One case's search went unpriced.
_PARTLY = _trials([None, *[0.005] * (CASES - 1)])


def _sources(held: ReportInput, arm: str) -> CostSources:
    return held.cost_sources[ASPECT][arm]


# --- the split ------------------------------------------------------------------------------------------------------


def test_the_split_is_of_the_rows_the_total_sums() -> None:
    usage = [_row("candidate", 0.002), _row("candidate", 0.001), _row("external", None), _row("judge", 0.5)]

    split = production_cost_by_source(usage, substituted_deliveries=0, candidate_kind=None)

    assert split is not None
    assert {source: (part.usd, part.unpriced) for source, part in split.items()} == {
        "candidate": (0.003, False),
        "inner_agent": (0.0, False),
        "external": (0.0, True),
    }
    assert sum(part.usd for part in split.values()) == production_replicating_cost(
        usage, substituted_deliveries=0, candidate_kind=None
    )


@pytest.mark.parametrize(
    ("usage", "substituted"),
    [
        ([_row("candidate", 0.002)], 1),
        ([_row("candidate", None)], 0),
        ([_row("candidate", 0.1).model_copy(update={"role": "a_newer_role"})], 0),
    ],
    ids=["a substituted delivery", "nothing priced", "a role this build does not know"],
)
def test_the_split_is_withheld_exactly_where_the_total_is(usage: list[RoleUsage], substituted: int) -> None:
    how = {"substituted_deliveries": substituted, "candidate_kind": None}
    assert production_replicating_cost(usage, **how) is None  # type: ignore[arg-type]
    assert production_cost_by_source(usage, **how) is None  # type: ignore[arg-type]


def test_a_judge_under_test_spends_as_its_own_calls() -> None:
    split = production_cost_by_source([_row("judge", 0.5)], substituted_deliveries=0, candidate_kind=JUDGE_KIND)
    assert split is not None and split["candidate"].usd == 0.5


# --- the bundle -----------------------------------------------------------------------------------------------------


def _board(trials: list[tuple[EvalRun, list[EvalResult]]]) -> ArmScoreboard:
    """The candidate's row: the one whose tools' model spent."""
    _, bundle, _ = aspect_bundle(trials)
    (row,) = [row for row in bundle.scoreboard if row.cost_sources is not None and row.cost_sources.inner_agent.usd]
    return row


def test_the_bundle_holds_each_source_over_the_replies_the_cost_reads() -> None:
    row = _board(_PRICED)
    assert row.cost_sources is not None and row.reply_cost_usd is not None
    assert row.cost_sources.replies == CASES
    assert row.cost_sources.external.usd == pytest.approx(0.005)
    assert row.cost_sources.by_case == {f"tc-{index}": (0.002, 0.001, 0.005) for index in range(CASES)}
    assert row.cost_sources.total == pytest.approx(row.reply_cost_usd)


def test_a_source_nobody_priced_is_not_known_and_one_priced_in_part_says_how_much_was_not() -> None:
    unknown = _board(_trials([None] * CASES)).cost_sources
    assert unknown is not None and (unknown.external.usd, unknown.external.unpriced) == (None, CASES)
    partly = _board(_PARTLY).cost_sources
    assert partly is not None and partly.external.unpriced == 1
    assert partly.external.usd == pytest.approx(0.005 * (CASES - 1) / CASES)


def test_a_split_that_is_not_of_the_cost_beside_it_is_refused() -> None:
    row = _board(_PRICED).model_dump()
    row["cost_sources"]["external"]["usd"] = 0.05
    with pytest.raises(ValidationError, match="cost sources sum to"):
        ArmScoreboard.model_validate(row)


def _without_the_split(campaign: CampaignBundle) -> CampaignBundle:
    """The campaign as a build before the split read it."""
    aspects = [
        aspect.model_copy(
            update={"scoreboard": [row.model_copy(update={"cost_sources": None}) for row in aspect.scoreboard]}
        )
        for aspect in campaign.aspects
    ]
    return campaign.model_copy(update={"aspects": aspects})


def test_holding_the_split_moves_no_fingerprint() -> None:
    held = campaign_over(_PRICED)
    before = _without_the_split(held)
    (aspect,), (older,) = held.aspects, before.aspects
    assert "cost_sources" not in str(older.to_dict()) and "cost_sources" in str(aspect.to_dict())
    for like in (None, "v2:"):
        assert evidence_digest(aspect.to_dict(), like=like) == evidence_digest(older.to_dict(), like=like)


# --- the report input and its keys ----------------------------------------------------------------------------------


def test_an_analysts_input_says_how_much_of_the_gap_each_source_is() -> None:
    held = analyst_input(campaign_over(_PRICED))
    fast, base = _sources(held, FAST), _sources(held, BASE)
    shares = [fast.candidate.gap_share, fast.inner_agent.gap_share, fast.external.gap_share, fast.tools.gap_share]
    assert shares == pytest.approx([0.0, 1 / 6, 5 / 6, 1.0])
    changes = [fast.candidate.change, fast.inner_agent.change, fast.external.change, fast.tools.change]
    assert changes == pytest.approx([0.0, 0.001, 0.005, 0.006])
    assert fast.candidate.luck == 1.0, "level in every case"
    assert fast.external.luck == pytest.approx(2 / 2**CASES), "apart one way in every case"
    assert base.candidate.gap_share is None and base.candidate.luck is None, "the control has no gap on itself"


def _costing(base: tuple[float, float, float], fast: tuple[float, float, float], wobble: float = 0.0) -> CostSources:
    """The candidate's sources, each arm's cost per case by source as given; ``wobble`` swings the candidate's searches
    from case to case."""
    runs = run_of(BASE), run_of(FAST)
    trials = []
    for run, spent in zip(runs, (base, fast), strict=True):
        results = []
        for index in range(CASES):
            swing = (wobble if index % 2 else -wobble) if run is runs[1] else 0.0
            own, inner, searched = spent
            rows = [_row("candidate", own), _row("inner_agent", inner), _row("external", searched + swing)]
            results.append(result_of(run, index, usage=rows))
        trials.append((run, results))
    return _sources(analyst_input(campaign_over(trials)), FAST)


def test_a_small_move_the_other_way_leaves_the_tools_all_of_the_gap() -> None:
    fast = _costing((0.0100, 0.001, 0.001), (0.0098, 0.003, 0.009))
    assert fast.candidate.change == pytest.approx(-0.0002) and fast.candidate.gap_share == 0.0
    assert fast.tools.gap_share == pytest.approx(1.0)
    assert fast.external.gap_share == pytest.approx(0.8) and fast.inner_agent.gap_share == pytest.approx(0.2)


@pytest.mark.parametrize(
    ("base", "fast", "wobble"),
    [((0.010, 0.004, 0.040), (0.016, 0.001, 0.0), 0.0), ((0.01, 0.001, 0.031), (0.01, 0.001, 0.032), 0.030)],
    ids=["its own calls dearer and its tools cheaper", "a gap luck could easily give"],
)
def test_a_gap_with_no_honest_shares_states_none_and_every_change(
    base: tuple[float, float, float], fast: tuple[float, float, float], wobble: float
) -> None:
    held = _costing(base, fast, wobble)
    parts = [held.candidate, held.inner_agent, held.external, held.tools]
    assert [part.gap_share for part in parts] == [None] * 4
    assert all(part.change is not None and part.luck is not None for part in parts)


def test_a_call_nobody_priced_leaves_every_share_of_the_gap_unstated() -> None:
    fast = _sources(analyst_input(campaign_over(_PARTLY)), FAST)
    assert fast.external.unpriced == 1 and fast.external.luck is None
    assert [fast.candidate.gap_share, fast.external.gap_share, fast.tools.gap_share] == [None, None, None]
    assert fast.candidate.luck == 1.0, "its own calls were all priced"


def test_an_input_without_the_split_says_nothing_of_it() -> None:
    before = analyst_input(_without_the_split(campaign_over(_PRICED)))
    assert before.cost_sources == {} and "cost_sources" not in before.model_dump()
    with pytest.raises(UnresolvableReference):
        resolve(f"aspects.{ASPECT}.cost_source.{FAST}.external", before)
    assert report_input(campaign_over(_PRICED)).cost_sources == {}, "a page's own input is not an analyst's"


def test_the_keys_read_every_figure_and_refuse_a_gap_on_the_control() -> None:
    held = analyst_input(campaign_over(_PRICED))
    stem = f"aspects.{ASPECT}.cost_source"
    for source in COST_SOURCE_NAMES:
        part = getattr(_sources(held, FAST), source)
        assert resolve(f"{stem}.{FAST}.{source}", held).value == part.usd
        assert resolve(f"{stem}.{FAST}.{source}.gap_share", held).value == part.gap_share
        assert resolve(f"{stem}.{FAST}.{source}.luck", held).value == part.luck
        assert resolve(f"{stem}.{FAST}.{source}.change", held).value == part.change
    with pytest.raises(UnstatedFigure, match="names the control"):
        resolve(f"{stem}.{BASE}.external.gap_share", held)
    unknown = analyst_input(campaign_over(_trials([None] * CASES)))
    with pytest.raises(UnstatedFigure, match="nobody priced"):
        resolve(f"{stem}.{FAST}.external", unknown)
    assert resolve(f"{stem}.{FAST}.external.unpriced", unknown).value == CASES


def test_the_analyst_meets_the_split_where_they_already_look() -> None:
    held = analyst_input(campaign_over(_PRICED))
    (aspect,) = campaign_overview(held, "snapshot").aspects
    assert [figure.key for figure in aspect.cost_gap] == [
        f"aspects.{ASPECT}.cost_source.{FAST}.{source}.gap_share" for source in COST_SOURCE_NAMES
    ]
    rows = {row.arm.key: row for row in measure_read(held, FLOOR_COST_MEASURE).rows}
    assert {figure.key.rsplit(".", 1)[1] for figure in rows[f"arm:{BASE}"].cost_sources} == set(COST_SOURCE_NAMES)
    assert len(rows[f"arm:{FAST}"].cost_sources) == 4 * len(COST_SOURCE_NAMES)
    other = next(key for key in held.measures if key != FLOOR_COST_MEASURE)
    assert not any(row.cost_sources for row in measure_read(held, other).rows)
