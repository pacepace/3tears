"""What code reads off a campaign: each candidate against the control on every aspect, called with every other row the
campaign is decided on (owner ruling, 2026-12-24), and floors.

Each campaign is stored trial by trial and assembled as a host's is, so its rows pass through everything a real one's
do. Twenty cases, each passed on every repeat or on none, so a pass rate's luck is a coin's: ``n`` cases gained and none
lost come up by luck once in ``2 ** (n - 1)``. No looks are planned, so a first look may spend half of the 1 in 20 and
a row's figure is twice its luck, over the rows still to be called: seven cases read alone are shown (3.1%), and in a
family of two are not (6.3%), where eight are.
"""

from __future__ import annotations

import random
from collections.abc import Mapping, Sequence
from typing import Literal

import pytest

from threetears.evals.analysis import AnalysisContextBundle, campaign_kind, campaign_readings
from threetears.evals.analysis.campaign_readings import AspectReading, held_open, margin_open, reading_name
from threetears.evals.analysis.floors import evaluate_floor, floor_projection, floor_readings, floor_subject, read_floor
from threetears.evals.analysis.stats import (
    SIGNIFICANCE_ALPHA,
    bounded_difference_interval,
    holm_adjust,
    pooled_rate_interval,
)
from threetears.evals.kernel import RefusedInput
from threetears.evals.kernel.identity import IDENTITY_VERSION
from threetears.evals.kernel.declaration import BarOverride, CampaignArm, Floor, RateDrop
from threetears.evals.storage import InMemoryDocumentStore

from packages.evals.tests.campaign_support import (
    CASES,
    QUESTION,
    REPEATS,
    MeasuredKind,
    called_as_one,
    joined,
    measured_kind,
)
from packages.evals.tests.report_shapes_support import ArmTrials, AspectTrials, Shape, shape_of

#: The attempts passing each case, the control's and then each candidate's.
Passes = tuple[Sequence[int], ...]


def _gained(cases: int) -> Passes:
    """The control failing every case, the candidate passing the first ``cases`` of them."""
    return [0] * CASES, [REPEATS] * cases + [0] * (CASES - cases)


def _dropped(cases: int) -> Passes:
    """The control passing every case, the candidate failing the first ``cases`` of them."""
    return [REPEATS] * CASES, [0] * cases + [REPEATS] * (CASES - cases)


def _campaign(
    shapes: Mapping[str, Passes],
    *,
    margins: Mapping[str, float | None] | None = None,
    floors: Mapping[str, float] | None = None,
    lost: tuple[int, int] = (0, 0),
    apart: bool = False,
    asked: bool = True,
    planned: int | None = None,
) -> Shape:
    """A campaign of one aspect per ``shapes`` entry: its passes, its margin (10 points where none is named), its floor and
    the looks ``planned``. ``lost`` is each side's last cases lost to the test setup, ``apart`` gives every candidate cases of its own,
    and ``asked`` false asks no question, so every row is a lead's question and still called."""
    aspects = [
        AspectTrials(
            label=label,
            margin=(margins or {}).get(label, 10.0),
            floors=[RateDrop(max_points=(floors or {})[label])] if label in (floors or {}) else [],
            arms=[
                ArmTrials(
                    label=arm, k=REPEATS, passes=passes, lost=lost[index > 0], starts=CASES if apart and index else 0
                )
                for index, (arm, passes) in enumerate(zip(("production", "v2", "v3"), sides, strict=False))
            ],
        )
        for label, sides in shapes.items()
    ]
    return shape_of("support", aspects, control=True, question=QUESTION if asked else "", planned=planned)


def _rows(shape: Shape) -> dict[str, AspectReading]:
    """A campaign's rows by aspect, one candidate in it."""
    return {row.aspect: row for row in shape.readings.readings}


def _luck(cases: int) -> float:
    """How often luck alone moves ``cases`` cases all one way and none the other."""
    return 2.0 ** (1 - cases)


async def test_every_row_a_campaign_is_decided_on_is_corrected_with_every_other() -> None:
    shape = _campaign({"tone": _gained(12), "speed": _gained(9), "billing": _gained(7)})
    by = _rows(shape)
    lucks = [_luck(12), _luck(9), _luck(7)]
    rows = [by[label] for label in ("tone", "speed", "billing")]
    assert shape.readings.family_size == 3
    assert [row.p for row in rows] == pytest.approx(lucks)
    # A first look with none planned may spend half of the 5%, so each luck counts double; then Holm over the three.
    assert [row.p_holm for row in rows] == pytest.approx(holm_adjust([2 * luck for luck in lucks]))
    assert [row.reading for row in rows] == ["better", "better", "better"]
    # Every row is called, so every interval is read at the last step's level: what the look may spend, over one row.
    assert [row.confidence for row in rows] == pytest.approx([1 - SIGNIFICANCE_ALPHA / 2] * 3)


async def test_a_gain_alone_shown_is_not_shown_once_the_family_must_correct_for_it() -> None:
    (alone,) = _campaign({"billing": _gained(7)}).readings.readings
    assert alone.reading == "better"
    by = _rows(_campaign({"tone": _gained(12), "speed": _gained(7), "billing": _gained(7)}))
    assert by["tone"].reading == "better"
    # With tone called, the other two are read over two rows, where seven of twenty comes up too often, and the
    # correction stops there. A gain of thirty-five points is no worse than the 10-point margin, which the row says.
    assert by["speed"].reading == by["billing"].reading == "within_margin"
    assert by["billing"].confidence == pytest.approx(1 - SIGNIFICANCE_ALPHA / 4)
    assert by["billing"].interval is not None and by["billing"].interval[0] == 0
    assert by["billing"].reason == "v2's drop is shown to stay within 10 points"
    # Where nothing can be said of a margin, the reason says luck was ruled out on the row alone and not over all.
    bare = _rows(_campaign({"speed": _dropped(7), "billing": _dropped(7)}, margins={"speed": None, "billing": None}))
    assert bare["billing"].reading == "unclear"
    assert bare["billing"].reason == (
        "v2's drop is more than luck read on its own, and not over every row the campaign is decided on and every look "
        "it may have"
    )


async def test_a_drop_is_read_against_zero_and_the_margin_is_a_second_fact() -> None:
    """Owner rulings, 2026-12-24: worse is worse than the control by more than luck, whatever margin was declared, and a
    row shown worse may be shown within its margin too. Both are said, each by its own test."""
    by = _rows(
        _campaign(
            {"tone": _dropped(12), "speed": _dropped(9), "billing": _dropped(7)},
            margins={"tone": 0.5, "speed": 80.0, "billing": 60.0},
            planned=1,
        )
    )
    assert [by[label].reading for label in ("tone", "speed", "billing")] == ["worse", "worse", "worse"]
    assert [by[label].within_margin for label in ("tone", "speed", "billing")] == [False, True, False]
    assert by["tone"].reason == (
        "v2's drop below production is shown: its whole interval is below zero; v2 passed 24 of 60 to production's 60, "
        "a drop that exceeds the margin of 0.5 points on its whole interval (at least 29.9)"
    )
    assert by["speed"].reason == (
        "v2's drop below production is shown: its whole interval is below zero; v2's drop is shown to stay within 80 "
        "points (it is at most 75.1)"
    )
    # Within the margin is read as a floor reads it: at 95% on its own, by the test that assumes nothing.
    assert by["speed"].within_interval is not None and by["speed"].within_interval[0] > -80.0
    assert by["billing"].within_interval is not None and by["billing"].within_interval[0] < -60.0


async def test_gains_and_drops_are_corrected_together() -> None:
    by = _rows(_campaign({"tone": _gained(7), "billing": _dropped(7)}))
    # Either alone is shown; over two rows neither is, whichever way each went.
    assert by["tone"].p_holm == by["billing"].p_holm == pytest.approx(4 * _luck(7))
    assert (by["tone"].reading, by["billing"].reading) == ("within_margin", "unclear")
    by = _rows(_campaign({"tone": _gained(8), "billing": _dropped(8)}))
    assert (by["tone"].reading, by["billing"].reading) == ("better", "worse")


async def test_an_asked_aspect_with_no_margin_is_a_superiority_question() -> None:
    """Owner, 2026-11-06: the question's type decides the margin. Asked with none, a candidate is shown better, shown
    worse or neither; no margin is assumed, so nothing reads no worse than one and nothing is projected toward one."""
    (worse,) = _campaign({"billing": _dropped(15)}, margins={"billing": None}).readings.readings
    assert worse.confirmatory and worse.margin is None and worse.reading == "worse"
    assert worse.interval is not None and worse.interval[1] < 0
    assert worse.p_holm is not None and worse.p_holm <= SIGNIFICANCE_ALPHA
    assert worse.within_interval is None and not worse.within_margin and worse.projection is None
    assert worse.reason == "v2's drop below production is shown: its whole interval is below zero"
    (better,) = _campaign({"billing": _gained(15)}, margins={"billing": None}).readings.readings
    assert better.reading == "better"
    (even,) = _campaign({"billing": _dropped(0)}, margins={"billing": None}).readings.readings
    assert even.reading == "unclear" and even.interval is None and even.p == 1.0
    assert even.reason == "every case read the same on both arms, so v2 and production are not separated"


async def test_a_campaign_that_asks_nothing_is_called_by_the_same_rule() -> None:
    """Owner ruling, 2026-12-24: undeclared, each aspect's pass rate decides, and a call means the same on every one."""
    (row,) = _campaign({"billing": _dropped(15)}, margins={"billing": None}, asked=False).readings.readings
    assert not row.confirmatory
    assert row.reading == "worse" and row.interval is not None and row.interval[1] < 0


async def test_a_gap_every_case_shares_is_called_and_states_no_interval() -> None:
    """Every case moved by one amount leaves no spread to read an interval from, and the gap is no less shown."""
    (rose,) = _campaign({"billing": _gained(CASES)}).readings.readings
    assert rose.reading == "better" and rose.interval is None and rose.confidence is None
    assert rose.p == pytest.approx(_luck(CASES))
    assert rose.reason == "v2's gain over production is shown: every case rose by the same amount"


async def test_floors_are_read_uncorrected_while_the_rows_are_corrected() -> None:
    margins = {"tone": 0.5, "speed": 0.5, "billing": 0.5}
    shapes = {"tone": _dropped(12), "speed": _dropped(7), "billing": _dropped(7)}
    shape = _campaign(shapes, margins=margins, floors={"billing": 0.5})
    by = _rows(shape)
    assert by["billing"].reading == "unclear"
    (status,) = shape.readings.floors
    assert status.aspect == "billing" and status.status == "broken" and status.floor == "billing/rate_drop/*"
    assert shape.readings.broken_floors() == [status]
    assert status.interval is not None and status.interval[1] < -0.5
    # The row's own interval is read over the campaign's rows, so it reaches back to zero.
    assert by["billing"].interval is not None and by["billing"].interval[1] == 0


def _shares(rng: random.Random, shift: int) -> Passes:
    """Random passes of three attempts a case, the candidate's moved by ``shift`` attempts on a random share of cases."""
    control = [rng.randint(0, REPEATS) for _ in range(CASES)]
    return control, _moved(rng, control, shift)


def _moved(rng: random.Random, control: Sequence[int], shift: int) -> list[int]:
    return [min(REPEATS, max(0, value + shift)) if rng.random() < 0.6 else value for value in control]


async def test_a_one_aspect_floor_and_the_row_s_margin_on_the_same_rate_never_disagree() -> None:
    rng = random.Random(846)
    seen: set[tuple[str, bool]] = set()
    waited = False
    for index in range(14):
        margin = rng.choice([5.0, 10.0, 20.0])
        control, v2 = _shares(rng, (-3, -2, -1, 0, 1, 2, 3)[index % 7])
        v3 = _moved(rng, control, (3, 1, -1, -3, 2, 0, -2)[index % 7])
        if index == 1:
            control, v2, v3 = [REPEATS] * 10 + [0] * 10, [0] * CASES, [REPEATS] * CASES
        shape = _campaign(
            {"billing": (control, v2, v3)},
            margins={"billing": margin},
            floors={"billing": margin},
            lost=(0, rng.choice([0, 0, 2])) if index > 1 else (0, 0),
            apart=index == 1,
            planned=1,
        )
        read = shape.readings
        assert len(read.readings) == 2 and len(read.floors) == 2
        for row, status in zip(read.readings, read.floors, strict=True):
            assert row.arm == status.arm
            verdict = read_floor(
                Floor(aspect="billing", clause=RateDrop(max_points=margin)),
                floor_readings(shape.bundles["billing"], shape.key("production"), row.arm),
                control="production",
                candidate=row.arm_label,
            )
            pass_rate = next(rate for rate in verdict.rates if rate.rate.measure is None)
            # Held is the row's drop shown within its margin, whatever the row is called. A row that waits for the trials the
            # setup lost is shown nothing of, and the floor reads the trials that were graded.
            waits = held_open(row, shape.bundles["billing"]) == "lost"
            assert (pass_rate.outcome == "held" and not waits) == row.within_margin
            waited |= waits and pass_rate.outcome == "held"
            assert row.within_interval is not None and pass_rate.rate.interval is not None
            assert row.within_interval == pytest.approx(tuple(100 * end for end in pass_rate.rate.interval))
            if row.reading == "within_margin":
                # The row is the floor's reading of the pass rate; the floor itself holds only once every rate its
                # clause reads holds, so it may stay unclear on a check's rate beside the row.
                assert row.reason == pass_rate.reason.stored() and status.status in ("held", "unclear")
            seen.add((row.reading, row.within_margin))
    assert {reading for reading, _ in seen} == {"better", "worse", "within_margin", "unclear"} and waited


async def test_two_candidates_are_corrected_together() -> None:
    """Owner ruling, 2026-12-24: any call at all is what the 1 in 20 is of, so a second candidate counts like a second
    aspect. Seven cases gained is shown of a lone candidate and of neither of two; eight is shown of both."""
    control, gained = _gained(7)
    (alone,) = _campaign({"billing": (control, gained)}).readings.readings
    assert alone.reading == "better"
    pair = _campaign({"billing": (control, gained, gained)}).readings
    assert pair.family_size == 2 and {row.arm_label for row in pair.readings} == {"v2", "v3"}
    assert [row.reading for row in pair.readings] == ["within_margin", "within_margin"]
    control, more = _gained(8)
    assert [row.reading for row in _campaign({"billing": (control, more, more)}).readings.readings] == [
        "better",
        "better",
    ]


async def test_a_corrected_figure_is_at_most_alpha_exactly_where_the_row_is_called() -> None:
    rng = random.Random(851)
    seen = set()
    for _ in range(10):
        shapes = {label: _shares(rng, rng.choice([-3, -2, 0, 2, 3])) for label in ("tone", "speed", "billing")}
        margins = {label: rng.choice([None, 10.0, 20.0]) for label in shapes}
        for row in _campaign(shapes, margins=margins, lost=(0, rng.choice([0, 9]))).readings.readings:
            assert row.p_holm is not None
            assert (row.p_holm <= SIGNIFICANCE_ALPHA) == (row.reading in ("better", "worse"))
            seen.add(row.reading)
    assert {"better", "worse"} < seen


async def test_a_gap_the_trials_the_setup_lost_could_close_is_called_nothing() -> None:
    """The control was lost on eight cases and passed none of the twelve it was read on; the candidate passed eight of
    those. Were every lost trial a pass the two would tie, so nothing is called, and the row states no interval and says
    how many trials each lost."""
    (row,) = _campaign({"billing": _gained(8)}, margins={"billing": None}, lost=(8, 0)).readings.readings
    assert row.reading == "unclear" and row.p == 1.0 and row.p_holm == 1.0 and row.interval is None
    assert "24 of production's 60 trials were not graded and none of v2's" in row.reason
    # Two cases lost of the same twenty could not close it, but six trials to none is more than chance leaves one side.
    (uneven,) = _campaign({"billing": _gained(8)}, margins={"billing": None}, lost=(2, 0)).readings.readings
    assert uneven.reading == "unclear" and "too uneven a loss to compare the two" in uneven.reason
    # One case lost is neither, so it is called.
    (called,) = _campaign({"billing": _gained(8)}, margins={"billing": None}, lost=(1, 0)).readings.readings
    assert called.reading == "better"


def test_a_bounded_interval_at_a_stricter_level_holds_every_looser_one() -> None:
    rng = random.Random(7)
    thirds = [0.0, 1 / 3, 2 / 3, 1.0]
    for _ in range(60):
        cases = rng.choice([5, 8, 12, 20, 30])
        paired = rng.random() < 0.7
        control = [rng.choice(thirds) for _ in range(cases)]
        shift = rng.choice([-1.0, -1 / 3, 0.0, 1 / 3, 1.0])
        candidate = [min(1.0, max(0.0, value + shift)) if rng.random() < 0.6 else value for value in control]
        if not paired:
            candidate = [rng.choice(thirds) for _ in range(cases + rng.choice([0, 3]))]
        wider = None
        for k in range(1, 6):
            interval = bounded_difference_interval(
                control, candidate, paired=paired, value_range=(0.0, 1.0), confidence=1.0 - SIGNIFICANCE_ALPHA / k
            )
            assert interval is not None
            if wider is not None:
                assert interval[0] <= wider[0] + 1e-12 and interval[1] >= wider[1] - 1e-12
            wider = interval


async def test_a_reading_and_its_interval_never_contradict() -> None:
    rng = random.Random(3)
    seen = set()
    for _ in range(12):
        shapes = {
            label: _shares(rng, rng.choice([-3, -1, 0, 1, 3]))
            for label in ("tone", "speed", "billing")[: rng.choice([1, 2, 3])]
        }
        margins = {label: rng.choice([None, 10.0, 20.0]) for label in shapes}
        for row in _campaign(shapes, margins=margins).readings.readings:
            if row.interval is None:
                # Every case read the same on both arms: no spread to read an interval from, and nothing to call.
                assert row.change == 0 and row.reading in ("within_margin", "unclear")
            else:
                assert (row.interval[0] > 0) == (row.reading == "better")
                assert (row.interval[1] < 0) == (row.reading == "worse")
                assert row.interval[0] <= row.change <= row.interval[1]
            within = row.margin is not None and row.within_interval is not None and row.within_interval[0] > -row.margin
            assert row.within_margin == within
            if row.reading in ("within_margin", "unclear"):
                assert (row.reading == "within_margin") == within
            # The projection is a row's whose margin's own test left it open, one shown worse than zero among them.
            assert (row.projection is not None) <= margin_open(row)
            seen.add(row.reading)
    assert seen == {"better", "worse", "within_margin", "unclear"}


async def test_only_an_unclear_row_with_a_margin_carries_the_cases_that_would_settle_it() -> None:
    by = _rows(_campaign({"tone": _gained(12), "speed": _dropped(12), "billing": _gained(2)}))
    assert (by["tone"].reading, by["speed"].reading, by["billing"].reading) == ("better", "worse", "unclear")
    assert by["tone"].projection is None and by["speed"].projection is None
    projection = by["billing"].projection
    assert projection is not None and projection.cases == CASES
    assert projection.if_none.kind in ("more", "enough", "beyond")


async def test_a_row_no_worse_than_the_margin_reads_as_its_floor_does_and_has_nothing_to_settle() -> None:
    # Both arms pass every trial on every aspect: at 95% the drop is at most 19 points, within a 20-point margin on
    # each, so the row reads no worse than the margin on the floor's own interval, uncorrected across the aspects.
    labels = ("tone", "speed", "billing")
    shape = _campaign(
        dict.fromkeys(labels, _dropped(0)),
        margins=dict.fromkeys(labels, 20.0),
        floors=dict.fromkeys(labels, 20.0),
        planned=1,
    )
    read = shape.readings
    assert len(read.readings) == 3 and len(read.floors) == 3
    for row, status in zip(read.readings, read.floors, strict=True):
        assert row.aspect == status.aspect
        assert row.reading == "within_margin" and status.status == "held"
        assert row.within_interval is not None and status.interval == pytest.approx(row.within_interval)
        assert row.within_interval[0] > -20.0 and row.within_interval[0] < -15.0
        said = status.reason(floor_subject(status.decision, shape.bundles[row.aspect]), control=read.control_label)
        assert row.reason == said == "v2's drop is shown to stay within 20 points (it is at most 19)"
        assert row.projection is None
        # Nothing differed, so luck gives it every time.
        assert row.p_holm == 1.0
    assert read.broken_floors() == []


async def test_an_unclear_row_s_cases_to_settle_are_its_floor_s_own_count() -> None:
    # The candidate fails one case of twenty: at 95% its drop could be as much as 28.4 points, past a 15-point
    # margin, so the row is unclear and counts the cases that would show it within the margin at that same level,
    # the floor's, so the two counts are one.
    shape = _campaign({"billing": _dropped(1)}, margins={"billing": 15.0}, floors={"billing": 15.0}, planned=1)
    bundle = shape.bundles["billing"]
    (row,) = shape.readings.readings
    (status,) = shape.readings.floors
    assert row.reading == "unclear" and status.status == "unclear"
    assert row.reason == (
        "its interval reaches zero, and v2's drop is not shown to stay within 15 points (it could be as much as 28.4)"
    )
    assert status.reason(floor_subject(status.decision, bundle), control=shape.readings.control_label) == (
        "v2's drop is not shown to stay within 15 points (it could be as much as 28.4)"
    )
    verdict = read_floor(
        Floor(aspect="billing", clause=RateDrop(max_points=15.0)),
        floor_readings(bundle, shape.key("production"), row.arm),
        control="production",
        candidate="v2",
    )
    projected = floor_projection(verdict)
    assert projected is not None and row.projection is not None
    assert row.projection.if_none == projected.if_none and row.projection.if_observed == projected.if_observed
    assert row.projection.if_none.kind == "more" and row.projection.if_none.cases > CASES


async def test_a_floor_looser_than_the_margin_can_hold_beside_a_row_left_unclear() -> None:
    # The same evidence against a 10-point margin is unclear, while a 20-point floor holds: the floor and the row
    # read the same interval against different points.
    read = _campaign({"billing": _dropped(0)}, floors={"billing": 20.0}, planned=1).readings
    (row,) = read.readings
    (status,) = read.floors
    assert row.reading == "unclear" and status.status == "held"
    assert row.within_interval is not None and status.interval == pytest.approx(row.within_interval)


async def test_a_row_counts_and_names_both_arms() -> None:
    shape = _campaign({"billing": _dropped(12)})
    (row,) = shape.readings.readings
    assert (row.arm, row.arm_label) == (shape.key("v2"), "v2")
    assert shape.readings.control == shape.key("production")
    assert (row.control_passed, row.control_trials, row.arm_passed, row.arm_trials) == (60, 60, 24, 60)
    assert row.change == pytest.approx(-60.0)
    assert (row.control_cases, row.arm_cases) == (CASES, CASES)
    assert row.confirmatory
    assert shape.readings.aspects == ["billing"] and shape.readings.alpha == SIGNIFICANCE_ALPHA


async def test_a_campaign_with_no_control_reads_no_row_and_no_floor() -> None:
    shape = _campaign({"billing": _dropped(CASES)}, floors={"billing": 10.0})
    campaign = shape.campaign.model_copy(update={"arms": []})
    read = campaign_readings(campaign, shape.bundles, arms=[arm for arm in shape.arms if arm.role != "control"])
    assert read.control is None and read.control_label == "" and read.readings == [] and read.floors == []


async def test_a_bundle_for_each_aspect_is_required_and_each_reads_its_own() -> None:
    shape = _campaign({"billing": _dropped(0), "tone": _dropped(0)})
    billing, tone = shape.bundles["billing"], shape.bundles["tone"]
    with pytest.raises(RefusedInput, match="no evidence bundle for aspect"):
        campaign_readings(shape.campaign, {"billing": billing}, arms=shape.arms)
    with pytest.raises(RefusedInput, match="reads aspect billing"):
        campaign_readings(shape.campaign, {"billing": billing, "tone": billing}, arms=shape.arms)
    with pytest.raises(RefusedInput, match="holds no aspect labelled speed"):
        campaign_readings(shape.campaign, {"billing": billing, "tone": tone, "speed": billing}, arms=shape.arms)


async def test_a_floor_status_is_evaluate_floor_s_own() -> None:
    """Every floor status is evaluate_floor's own, at its nominal level."""
    shape = _campaign({"billing": _dropped(10)}, floors={"billing": 10.0})
    readings = floor_readings(shape.bundles["billing"], shape.key("production"), shape.key("v2"))
    floor = Floor(aspect="billing", clause=RateDrop(max_points=10))
    (status,) = shape.readings.floors
    assert status == evaluate_floor(floor, readings, arm=shape.key("v2"), arm_label="v2", control_label="production")


def test_a_campaign_s_kind_is_derived_from_its_arms() -> None:
    def arm(label: str, role: Literal["control", "candidate"], digit: str) -> CampaignArm:
        return CampaignArm(label=label, role=role, variant_key=digit * 64, identity_version=IDENTITY_VERSION)

    assert campaign_kind([]) == "measurement"
    assert campaign_kind([arm("v1", "candidate", "a")]) == "measurement"
    assert campaign_kind([arm("v1", "control", "a")]) == "measurement"
    # The same variant named twice is one arm.
    assert campaign_kind([arm("v1", "candidate", "a"), arm("v1 again", "candidate", "a")]) == "measurement"
    assert campaign_kind([arm("v1", "candidate", "a"), arm("v2", "candidate", "b")]) == "choice"
    assert campaign_kind([arm("v1", "control", "a"), arm("v2", "candidate", "b")]) == "change"


# =============================================================================
# A choice and a measurement
# =============================================================================

_KINDS: dict[str, MeasuredKind] = {}

#: Where every one is stored, so a campaign of several is assembled as one.
_STORE = InMemoryDocumentStore()

#: The bar every kind's aspects are held to: no reply may cost more than a tenth of a cent. Each arm costs 0.2 cents
#: a reply unless its name says otherwise, so it misses this bar.
_COST_BAR = BarOverride(measure_id="cost_usd", threshold=0.001, direction="lower_is_better")


async def _kind(label: str) -> MeasuredKind:
    """Each fixture aspect, measured once for the module: on tone alpha passes nineteen cases to beta's six; on
    billing ten to nine; solo is one arm alone. ``cheap`` arms cost a twentieth of a cent a reply."""
    if label not in _KINDS:
        shapes: dict[str, tuple[dict[str, int], bool]] = {
            "tone": ({"alpha": 19, "beta": 6}, False),
            "billing": ({"alpha": 10, "beta": 9}, False),
            "solo": ({"alpha": 15}, True),
        }
        arms, control = shapes[label]
        _KINDS[label] = await measured_kind(
            label, arms, control=control, bars=[_COST_BAR], costs={"beta": 0.0005}, store=_STORE
        )
    return _KINDS[label]


async def test_a_choice_shows_an_arm_ahead_on_one_aspect_and_no_separation_on_another() -> None:
    tone, billing = await _kind("tone"), await _kind("billing")
    campaign = joined([tone, billing])
    read = campaign_readings(campaign, called_as_one(campaign, [tone, billing]), arms=tone.arms())
    assert read.kind == "choice" and read.readings == [] and read.floors == [] and read.control is None
    by = {pair.aspect: pair for pair in read.pairs}
    assert (by["tone"].first_label, by["tone"].second_label) == ("alpha", "beta")
    assert by["tone"].ahead == by["tone"].first and by["tone"].ahead_label == "alpha"
    assert by["tone"].change == pytest.approx(65.0)
    assert by["tone"].interval is not None and by["tone"].interval[0] > 0
    assert by["billing"].ahead is None and "no separation" in by["billing"].reason
    assert by["billing"].interval is not None and by["billing"].interval[0] <= 0 <= by["billing"].interval[1]
    # One family over both aspects' pairs: tone leaves it, so both intervals are read at what one row may spend of a
    # first look with none planned.
    assert read.family_size == 2
    assert by["tone"].confidence == by["billing"].confidence == pytest.approx(1 - SIGNIFICANCE_ALPHA / 2)
    assert (by["tone"].p_holm or 1.0) <= SIGNIFICANCE_ALPHA < (by["billing"].p_holm or 1.0)


async def test_a_choice_with_nothing_separated_has_no_arm_ahead() -> None:
    billing = await _kind("billing")
    read = campaign_readings(billing.campaign, {"billing": billing.bundle}, arms=billing.arms())
    (pair,) = read.pairs
    assert read.kind == "choice" and pair.ahead is None


async def test_every_kind_reads_each_arm_against_its_bars_as_the_bundle_adjudicated_them() -> None:
    tone, solo = await _kind("tone"), await _kind("solo")
    choice = campaign_readings(tone.campaign, {"tone": tone.bundle}, arms=tone.arms())
    assert [(bar.arm_label, bar.status) for bar in choice.bars] == [("alpha", "missed"), ("beta", "met")]
    assert [bar.arm_label for bar in choice.missed_bars()] == ["alpha"]
    measurement = campaign_readings(solo.campaign, {"solo": solo.bundle}, arms=solo.arms())
    assert measurement.kind == "measurement" and measurement.pairs == [] and measurement.readings == []
    (bar,) = measurement.bars
    assert (bar.status, bar.bar, bar.direction, bar.measure) == ("missed", 0.001, "lower_is_better", "cost_usd")
    # The readings hold the bar's decision and its measure by key; a page words the reason, naming the measure.
    assert bar.decision == "missed"
    assert bar.reason(reading_name(solo.bundle, bar.measure)).startswith("alpha misses the bar on ")
    measures = {reading.measure: reading for reading in measurement.measures}
    passed = measures["passed"]
    assert passed.value == pytest.approx(0.75) and passed.cases == CASES
    assert all(reading.arm_label == "alpha" and reading.aspect == "solo" for reading in measurement.measures)
    # Every measure has its interval, the pass rate's on its count with the cases the independent draws.
    assert all(reading.interval is not None for reading in measurement.measures)
    assert passed.interval is not None and passed.interval[0] < 0.75 < passed.interval[1]
    assert (passed.passed, passed.trials) == (15 * REPEATS, CASES * REPEATS)
    assert passed.interval == pooled_rate_interval(15 * REPEATS, CASES * REPEATS, cases=CASES)
    # The pass rate is counted over every rig; every other measure is its cell's, under its rig.
    (rig,) = {cell.apparatus_class_id for cell in solo.bundle.cells}
    assert passed.rig is None and all(reading.rig == rig for reading in measurement.measures if reading is not passed)


async def test_a_choice_of_three_arms_reads_every_pair_once_in_one_family() -> None:
    trio = await measured_kind("trio", {"alpha": 19, "beta": 6, "gamma": 12}, control=False)
    read = campaign_readings(trio.campaign, {"trio": trio.bundle}, arms=trio.arms())
    assert read.kind == "choice"
    pairs = {(pair.first_label, pair.second_label): pair for pair in read.pairs}
    assert list(pairs) == [("alpha", "beta"), ("alpha", "gamma"), ("beta", "gamma")]
    # One family of three: thirteen cases apart is shown, and seven and six are not over the two rows left.
    assert read.family_size == 3
    assert [pair.p for pair in pairs.values()] == pytest.approx([_luck(13), _luck(7), _luck(6)])
    assert [pair.p_holm for pair in pairs.values()] == pytest.approx(
        holm_adjust([2 * _luck(13), 2 * _luck(7), 2 * _luck(6)])
    )
    assert [pair.ahead_label for pair in pairs.values()] == ["alpha", None, None]
    assert [pair.ahead for pair in pairs.values()] == [trio.keys["alpha"], None, None]
    # Each change is the first arm's minus the second's and lies in its own interval.
    assert [pair.change for pair in pairs.values()] == pytest.approx([65.0, 35.0, -30.0])
    assert all(pair.interval is not None and pair.interval[0] <= pair.change <= pair.interval[1] for pair in read.pairs)


#: A test setup no arm of the fixture ran under.
_ELSEWHERE = "f" * 64


def _apart(bundle: AnalysisContextBundle, key: str) -> AnalysisContextBundle:
    """``bundle`` with the arm ``key`` moved to a rig no other arm ran under, so no per-case shares pair it."""
    cells = [
        cell.model_copy(update={"apparatus_class_id": _ELSEWHERE}) if cell.variant_key == key else cell
        for cell in bundle.cells
    ]
    nothing = bundle.multiple_comparisons.model_copy(update={"families": []})
    return bundle.model_copy(update={"cells": cells, "floor_contrasts": [], "multiple_comparisons": nothing})


def _also_elsewhere(bundle: AnalysisContextBundle) -> AnalysisContextBundle:
    """``bundle`` with every arm also run under a second rig, whose shares it does not carry."""
    extra = [cell.model_copy(update={"apparatus_class_id": _ELSEWHERE}) for cell in bundle.cells]
    return bundle.model_copy(update={"cells": [*bundle.cells, *extra]})


async def test_arms_that_share_no_rig_read_no_interval_and_say_why() -> None:
    shape = _campaign({"billing": _dropped(7)})
    apart = _apart(shape.bundles["billing"], shape.key("v2"))
    (row,) = campaign_readings(shape.campaign, {"billing": apart}, arms=shape.arms).readings
    assert row.reading == "unclear" and row.interval is None and row.within_interval is None
    assert "ran under no test setup in common" in row.reason
    tone = await _kind("tone")
    choice = campaign_readings(tone.campaign, {"tone": _apart(tone.bundle, tone.keys["beta"])}, arms=tone.arms())
    (pair,) = choice.pairs
    assert pair.interval is None and pair.ahead is None
    assert "alpha and beta ran under no test setup in common" in pair.reason


async def test_a_row_read_under_one_of_several_rigs_names_it_and_its_change_lies_in_its_interval() -> None:
    shape = _campaign({"billing": _dropped(7)})
    bundle = shape.bundles["billing"]
    (alone,) = shape.readings.readings
    assert alone.rig is None
    (row,) = campaign_readings(shape.campaign, {"billing": _also_elsewhere(bundle)}, arms=shape.arms).readings
    (contrast,) = [c for c in bundle.floor_contrasts if c.reading == "trial"]
    assert row.rig == contrast.control.apparatus_class_id
    for interval in (row.interval, row.within_interval):
        assert interval is not None and interval[0] <= row.change <= interval[1]
