"""How far settle_cases and arms_compare reach: a slice's stated cases, a repeated design, a margin or floor, and an
assumed count.

Contracts held here (``threetears.evals.analysis.separation``, the ``spread.``, ``settle.`` and ``assumed.`` families
of ``analysis.report.figure_keys``, ``analysis.analyst.settle`` and ``analysis.analyst.compare``):

- **a rate with no count of its own** reads the slice's stated cases, and its basis says so;
- **on a repeated design a size counts cases**, each run as often as today, and ``trials_needed`` is the trials that
  takes (s3's bars here; r2 with three trials a case in ``test_analyst_separation``); a design that repeats no case
  states no trials;
- **a candidate's reading against its margin, or a floor read on it**: the change from the control against minus the
  margin, at the level a rerun of it is judged at, over the cases it rests on (a floor on another rate: the change the
  floor states in that rate); with one arm and nothing named, every criterion, margin and floor reading it;
  ``against`` names one, a wrong one is refused naming those that read, and one whose every case reads alike is
  refused a size, with the fewest cases that could settle it;
- **an assumed count** is a what-if keyed ``assumed.<cases>.`` (or ``assumed.share.``): a slice whose figure states no
  count is read as holding it, a place whose figures state their count is read as they state it, and an assumption
  that fills nothing is refused.

Every expectation is computed from the input's own figures.
"""

from __future__ import annotations

import math
from functools import cache
from statistics import NormalDist
from typing import Any, Literal

import pytest

from packages.evals.tests.analyst_support import budget_inputs, fixture_inputs, rate_spread_at, with_case_spreads
from packages.evals.tests.fixtures.report_inputs.misfits import gates_in_each_task, reference_data
from threetears.evals.analysis.analyst.compare import arms_compare
from threetears.evals.analysis.analyst.settle import SettleRow, settle_cases
from threetears.evals.analysis.errors import UnresolvableReference, UnstatedFigure
from threetears.evals.analysis.report.figure_keys import resolve
from threetears.evals.analysis.report.call import dominant_options
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.separation import level_share, reading_cases_to_settle, reading_rerun_level
from threetears.evals.kernel.errors import RefusedInput

_NORMAL = NormalDist()

#: Every page a test reads whole asks for this many rows.
WHOLE = 200


def _number(value: object) -> float:
    assert isinstance(value, int | float), value
    return float(value)


def _least(per_case: float, distance: float, z: float) -> int:
    return math.ceil((z * per_case / abs(distance)) ** 2)


# --- a slice's stated cases -----------------------------------------------------------------------------------------


@cache
def _tasks_counted() -> ReportInput:
    """r2 with each task stating its cases, read off the scoreboard's cases and the task's traffic share."""
    data = reference_data("r2")
    cases = next(iter(data["scoreboard"].values()))["cases"]
    for task in data["tasks"]:
        task["n_cases"] = round(cases * task["share"])
    return ReportInput.model_validate(data)


def test_a_rate_with_no_count_reads_its_tasks_stated_cases_and_its_basis_says_so() -> None:
    held = _tasks_counted()
    task = held.tasks[0]
    arm = next(iter(task.per_arm))
    stat = task.per_arm[arm]["pass_rate"]
    assert stat.mean is not None and stat.n is None and stat.n_cases is None and task.n_cases is not None
    prefix = f"spread.{arm}.pass_rate.task.{task.id}"
    share = float(stat.mean) / 100
    assert _number(resolve(f"{prefix}.se", held).value) == pytest.approx(
        math.sqrt(share * (1 - share) / task.n_cases) * 100
    )
    assert resolve(f"{prefix}.n", held).value == task.n_cases
    basis = resolve(f"{prefix}.basis", held).value
    assert isinstance(basis, str) and "binomial" in basis and "the task's stated cases" in basis


# --- a repeated design ----------------------------------------------------------------------------------------------


def test_s3s_bar_rows_read_their_own_aspect_and_size_cases_and_the_trials_they_take() -> None:
    """Each bar reads its own aspect's figure (the lead's from the by-arm maps, another's from by_aspect), and sizes
    cases on that figure's spread over its repeats, read at the bar as the interval on a pass rate reads it, with the
    trials beside."""
    held = budget_inputs()["s3"]
    arm = held.arms[0].id
    lead = held.aspects[0].id
    checked: set[str] = set()
    for row in settle_cases(held, [arm], limit=WHOLE).rows:
        if row.cases_needed is None or not row.against.startswith("criterion "):
            continue
        criterion = next(c for c in held.criteria if f"criterion {c.id}" == row.against)
        table = held.judged.get(criterion.measure) or held.measures[criterion.measure]
        aspect = criterion.aspect or lead
        stat = (table.per_arm if aspect == lead else table.by_aspect[aspect])[arm]
        assert stat.mean is not None and [figure.value for figure in row.estimate] == [stat.mean]
        assert stat.n is not None and stat.n_cases is not None and stat.n_cases < stat.n, "s3 repeats its cases"
        assert stat.sem is not None
        per_case = float(stat.sem) * math.sqrt(stat.n_cases)
        distance = float(stat.mean) - float(criterion.threshold)
        at_the_bar = rate_spread_at(float(criterion.threshold), rate=float(stat.mean), per_case=per_case)
        assert row.cases_needed.value == _least(at_the_bar, distance, _NORMAL.inv_cdf(0.95))
        assert row.trials_needed is not None
        assert row.trials_needed.value == math.ceil(_number(row.cases_needed.value) * stat.n / stat.n_cases - 1e-9)
        assert [figure.value for figure in row.repeats] == [pytest.approx(stat.n / stat.n_cases)]
        checked.add(aspect)
    assert checked == {aspect.id for aspect in held.aspects}, "each aspect's bar is settled on its own figure"


def test_a_design_that_repeats_no_case_states_no_trials() -> None:
    held = fixture_inputs()["r2"]
    (pick,) = dominant_options(held)
    gate = next(criterion for criterion in held.criteria if criterion.measure == "pass_rate")
    (row,) = settle_cases(held, [pick], criterion=gate.id).rows
    assert row.cases_needed is not None and row.trials_needed is None and not row.repeats
    with pytest.raises(UnstatedFigure, match="no count of trials"):
        resolve(f"settle.criteria.{gate.id}.{pick}.overall.trials_needed", held)


# --- margins and floors ---------------------------------------------------------------------------------------------


def _margin_inputs() -> dict[str, ReportInput]:
    held = {name: budget_inputs()[name] for name in ("s1", "s2", "s3")}
    return held | dict(fixture_inputs())


#: Every input a margin or floor is settled on.
MARGIN_INPUTS = _margin_inputs()


def _harmonic(counts: list[int]) -> float:
    return len(counts) / sum(1 / count for count in counts)


@pytest.mark.parametrize("name", sorted(MARGIN_INPUTS))
def test_a_readings_margin_is_settled_on_the_readings_own_case_spread_and_cases(name: str) -> None:
    """A margin's sizes are the cases the strict test that reads the rerun needs, from the spread of one case's change
    the reading states and never from its interval read as a standard error. A reading frozen before it carried that
    spread still reads its change, distance and level, and its sizes are refused with the remedy."""
    frozen = MARGIN_INPUTS[name]
    held = with_case_spreads(frozen)
    for aspect, as_frozen in zip(held.aspects, frozen.aspects, strict=True):
        for reading, before in zip(aspect.readings, as_frozen.readings, strict=True):
            margin = reading.margin if reading.margin is not None else aspect.margin
            if margin is None:
                continue
            prefix = f"settle.margin.{aspect.id}.{reading.arm}"
            assert resolve(f"{prefix}.line", held).value == -float(margin)
            level = level_share(reading.confidence)
            if reading.interval is None and reading.within_interval is None:
                with pytest.raises(UnstatedFigure):
                    resolve(f"{prefix}.cases_needed", held)
                continue
            distance = float(reading.change) + float(margin)
            for stated in (held, frozen):
                assert resolve(f"{prefix}.distance", stated).value == pytest.approx(distance)
                assert resolve(f"{prefix}.change", stated).value == pytest.approx(float(reading.change))
            if before.precision is None or before.precision.case_spread is None:
                with pytest.raises(UnstatedFigure, match="build the report input again"):
                    resolve(f"{prefix}.cases_needed", frozen)
            assert reading.precision is not None and reading.precision.case_spread is not None
            spread = float(reading.precision.case_spread)
            if abs(distance) < 1e-9 or not reading.cases or spread == 0:
                # On its line (to rounding), or every case alike: no size settles it, and the key says so.
                with pytest.raises(UnstatedFigure):
                    resolve(f"{prefix}.cases_needed", held)
                continue
            # Both at the one level the rerun is judged at (``test_rerun_size.py``): inside the margin what the
            # campaign's next look may spend; past it the reading's family level.
            at = reading_rerun_level(
                level,
                change=float(reading.change),
                line=-float(margin),
                planned_looks=None if aspect.looks is None else aspect.looks.planned,
                taken=1 if aspect.looks is None else aspect.looks.taken or 1,
            )
            assert resolve(f"{prefix}.level", held).value == pytest.approx(at)
            sides: tuple[tuple[str, Literal[1, 2]], ...] = (("cases_needed", 1), ("cases_needed_two_sided", 2))
            for field, sided in sides:
                assert resolve(f"{prefix}.{field}", held).value == reading_cases_to_settle(
                    spread,
                    float(reading.change),
                    -float(margin),
                    at,
                    sided=sided,
                    power=0.5,
                )
            se = spread / math.sqrt(_harmonic(reading.cases))
            assert resolve(f"{prefix}.wrong_side", held).value == pytest.approx(_NORMAL.cdf(-abs(distance) / se))


def test_some_fixture_settles_a_margin() -> None:
    assert any(
        reading.interval is not None and (reading.margin is not None or aspect.margin is not None)
        for held in MARGIN_INPUTS.values()
        for aspect in held.aspects
        for reading in aspect.readings
    )


@pytest.mark.parametrize("name", sorted(MARGIN_INPUTS))
def test_a_floor_on_the_pass_rate_reads_as_the_readings_margin_at_the_floors_own(name: str) -> None:
    held = MARGIN_INPUTS[name]
    for read in held.floors:
        if read.reading is not None or read.margin is None:
            continue
        aspect = next((aspect for aspect in held.aspects if aspect.id == read.aspect), None)
        reading = next((r for r in aspect.readings if r.arm == read.arm), None) if aspect is not None else None
        if reading is None or reading.interval is None:
            continue
        prefix = f"settle.floor.{read.aspect}.{read.floor}.{read.arm}"
        assert resolve(f"{prefix}.line", held).value == -float(read.margin)
        assert resolve(f"{prefix}.distance", held).value == pytest.approx(float(reading.change) + float(read.margin))


def test_a_floor_on_a_check_reads_the_two_arms_rates_on_its_measure() -> None:
    held = budget_inputs()["s1"]
    control = next(arm.id for arm in held.arms if arm.role == "control")
    checked = 0
    for read in held.floors:
        if read.reading is None or read.margin is None:
            continue
        key = next(key for key in held.measures if key.endswith(read.reading))
        table = held.measures[key]
        figures = table.by_aspect.get(read.aspect, table.per_arm)
        mine, theirs = figures[read.arm].mean, figures[control].mean
        assert mine is not None and theirs is not None
        factor = 100.0 if resolve(f"measure.{key}.{control}.mean", held).scale == "share" else 1.0
        change = factor * (float(mine) - float(theirs))
        prefix = f"settle.floor.{read.aspect}.{read.floor}.{read.arm}"
        assert resolve(f"{prefix}.change", held).value == pytest.approx(change)
        assert resolve(f"{prefix}.distance", held).value == pytest.approx(change + float(read.margin))
        checked += 1
    assert checked, "the control: s1 holds a floor on a check"


def test_one_arm_with_nothing_named_reads_every_margin_and_floor_and_against_names_one() -> None:
    held = budget_inputs()["s1"]
    arm = next(arm.id for arm in held.arms if any(read.arm == arm.id for read in held.floors))
    margins = [
        f"margin:{aspect.id}"
        for aspect in held.aspects
        if any(r.arm == arm and (r.margin is not None or aspect.margin is not None) for r in aspect.readings)
    ]
    floors = [
        f"floor:{read.aspect}/{read.floor}" for read in held.floors if read.arm == arm and read.margin is not None
    ]
    # The floor on a check both arms passed alike on every case: listed with the rest, and refused a size by name.
    alike = [
        f"floor:{read.aspect}/{read.floor}"
        for read in held.floors
        if read.arm == arm and [rate.case_spread for rate in read.to_settle] == [0]
    ]
    assert alike, "the control: s1 holds a floor whose every case reads alike"
    rows = settle_cases(held, [arm], limit=WHOLE).rows
    criteria = [f"criterion {criterion.id}" for criterion in held.criteria]
    assert [row.against for row in rows if row.against not in criteria] == margins + floors
    assert [row.against for row in rows if "every case reads alike" in row.unsettled] == alike
    for against in margins + floors:
        if against in alike:
            with pytest.raises(RefusedInput, match="no size can be promised: the strict test needs at least 26 cases"):
                settle_cases(held, [arm], against=against)
            continue
        (row,) = settle_cases(held, [arm], against=against).rows
        assert row.against == against and row.line is not None
        assert row.line.key.startswith("settle.margin." if against.startswith("margin:") else "settle.floor.")


@pytest.mark.parametrize(
    ("named", "says"),
    [
        ({"against": "margin:no-such"}, "names no margin or floor"),
        ({"against": "margin:billing", "criterion": "x"}, "not both"),
        ({"against": "margin:billing", "line": 0.5, "measure": "cost_usd"}, "not both"),
    ],
)
def test_against_naming_nothing_or_beside_another_line_is_refused_with_a_remedy(
    named: dict[str, Any], says: str
) -> None:
    held = budget_inputs()["s1"]
    arm = next(reading.arm for aspect in held.aspects for reading in aspect.readings)
    with pytest.raises(RefusedInput, match=says) as refused:
        settle_cases(held, [arm], **named)
    assert refused.value.remedy


def test_two_arms_settled_apart_refuse_a_margin() -> None:
    held = budget_inputs()["s1"]
    first, second = (arm.id for arm in held.arms[:2])
    with pytest.raises(RefusedInput, match="not against a line"):
        settle_cases(held, [first, second], measure=next(iter(held.measures)), against="margin:billing")


# --- an assumed count -----------------------------------------------------------------------------------------------


@cache
def _uncounted() -> ReportInput:
    """r2 with its gates read in each task: each task's pass rate states a mean, and no count."""
    return ReportInput.model_validate(gates_in_each_task())


def _per_task_rows(rows: list[SettleRow]) -> list[SettleRow]:
    return [row for row in rows if row.where.startswith("task.")]


def test_an_uncounted_tasks_rows_cannot_be_settled_without_an_assumption() -> None:
    held = _uncounted()
    (pick,) = dominant_options(fixture_inputs()["r2"])
    with pytest.raises(RefusedInput, match="no count to read a rate's spread from"):
        settle_cases(held, [pick], limit=WHOLE)


@pytest.mark.parametrize("assumed", [300, "share"])
def test_an_assumed_count_reads_each_uncounted_task_as_holding_it_keyed_as_an_assumption(assumed: int | str) -> None:
    held = _uncounted()
    (pick,) = dominant_options(fixture_inputs()["r2"])
    result = settle_cases(held, [pick], assumed=assumed, limit=WHOLE)  # type: ignore[arg-type]
    assert result.assumed and f"assumed.{assumed}." in result.assumed
    rows = _per_task_rows(result.rows)
    assert rows
    cases = held.scoreboard[pick].cases
    assert cases is not None
    for row in rows:
        task = next(task for task in held.tasks if f"task.{task.id}" == row.where)
        assert task.share is not None
        count = assumed if isinstance(assumed, int) else round(cases * float(task.share))
        stat = task.per_arm[pick]["pass_rate"]
        assert stat.mean is not None
        criterion = next(c for c in held.criteria if f"criterion {c.id}" == row.against)
        if criterion.statistic != "mean":
            assert row.cases_needed is None, "a p95 states no spread, assumed count or not"
            continue
        assert [figure.value for figure in row.counts] == [count]
        assert all(figure.key.startswith(f"assumed.{assumed}.") for figure in [*row.counts, *row.basis])
        share = float(stat.mean) / 100
        per_case = math.sqrt(share * (1 - share)) * 100
        distance = float(stat.mean) - float(criterion.threshold)
        if distance == 0:
            assert row.cases_needed is None and "exactly on its line" in row.unsettled
            continue
        assert row.cases_needed is not None and row.cases_needed.key.startswith(f"assumed.{assumed}.settle.")
        at_the_line = math.sqrt(float(criterion.threshold) * (100 - float(criterion.threshold)))
        assert row.cases_needed.value == _least(at_the_line, distance, _NORMAL.inv_cdf(0.95))
        assert row.wrong_side is not None
        assert row.wrong_side.value == pytest.approx(_NORMAL.cdf(-abs(distance) / (per_case / math.sqrt(count))))


def test_arms_compare_reads_an_uncounted_task_under_an_assumption_and_a_counted_place_as_it_states() -> None:
    held = _uncounted()
    first, second = (arm.id for arm in held.arms[:2])
    plain = arms_compare(held, [first, second], "pass_rate", limit=WHOLE)
    assert all(row.interval is None for row in plain.rows if row.where.startswith("task."))
    assumed = arms_compare(held, [first, second], "pass_rate", assumed=400, limit=WHOLE)
    for row in assumed.rows:
        if row.where.startswith("task."):
            assert row.interval is not None and row.interval.key.startswith("assumed.400.compare.")
            basis = row.basis.value if row.basis is not None else ""
            assert isinstance(basis, str) and "assumed" in basis
        elif row.interval is not None:
            assert not row.interval.key.startswith("assumed.")


def test_an_assumption_that_fills_nothing_is_refused_naming_why() -> None:
    held = _tasks_counted()
    (pick,) = dominant_options(fixture_inputs()["r2"])
    with pytest.raises(RefusedInput, match="nothing to assume") as refused:
        settle_cases(held, [pick], assumed=300)
    assert refused.value.remedy
    first, second = (arm.id for arm in held.arms[:2])
    with pytest.raises(RefusedInput, match="nothing to assume"):
        arms_compare(held, [first, second], "pass_rate", assumed=300)


@pytest.mark.parametrize(
    ("key", "refused"),
    [
        ("assumed.300.spread.{arm}.pass_rate.overall.se", UnresolvableReference),
        ("assumed.2.5.spread.{arm}.pass_rate.task.{task}.se", UnresolvableReference),
        ("assumed.0.spread.{arm}.pass_rate.task.{task}.se", UnresolvableReference),
    ],
)
def test_an_assumed_key_overall_or_on_no_whole_count_is_refused(key: str, refused: type[Exception]) -> None:
    held = _uncounted()
    arm, task = held.arms[0].id, held.tasks[0].id
    with pytest.raises(refused):
        resolve(key.format(arm=arm, task=task), held)


def test_an_assumed_key_where_the_slice_states_its_count_is_refused() -> None:
    held = _tasks_counted()
    arm, task = held.arms[0].id, held.tasks[0].id
    with pytest.raises(UnresolvableReference, match="states its own"):
        resolve(f"assumed.300.spread.{arm}.pass_rate.task.{task}.se", held)


@cache
def _uncounted_repeated() -> ReportInput:
    """r2 with its gates read in each task, each overall pass rate stating three trials of each of its cases: a
    repeated design whose tasks state no count."""
    data = gates_in_each_task()
    for arm, stat in data["measures"]["pass_rate"]["per_arm"].items():
        cases = data["scoreboard"][arm]["cases"]
        stat["n_cases"], stat["n"] = cases, 3 * cases
    return ReportInput.model_validate(data)


def test_a_share_on_a_repeated_design_reads_the_arms_cases_and_keeps_its_repeats() -> None:
    """assumed share reads a task as holding the arm's distinct cases times its traffic share, and its trials times
    the share, so the task keeps the arm's three repeats: never its trials times the share read as cases."""
    held = _uncounted_repeated()
    (pick,) = dominant_options(fixture_inputs()["r2"])
    stat = held.measures["pass_rate"].per_arm[pick]
    assert stat.n is not None and stat.n_cases is not None
    rows = _per_task_rows(settle_cases(held, [pick], assumed="share", limit=WHOLE).rows)
    checked = 0
    for row in rows:
        if not row.counts:
            continue
        task = next(task for task in held.tasks if f"task.{task.id}" == row.where)
        assert task.share is not None
        cases, trials = round(stat.n_cases * float(task.share)), round(stat.n * float(task.share))
        assert [figure.value for figure in row.counts] == [trials]
        assert [figure.value for figure in row.cases] == [cases]
        assert [figure.value for figure in row.count_of] == ["trials"]
        assert [figure.value for figure in row.repeats] == [pytest.approx(trials / cases)]
        checked += 1
    assert checked


def test_a_count_is_cited_as_the_whole_number_it_is() -> None:
    held = fixture_inputs()["r2"]
    (pick,) = dominant_options(held)
    gate = next(criterion for criterion in held.criteria if criterion.measure == "pass_rate")
    (row,) = settle_cases(held, [pick], criterion=gate.id).rows
    for figure in (row.cases_needed, row.cases_needed_two_sided, *row.counts):
        assert figure is not None and isinstance(figure.value, int) and not isinstance(figure.value, bool)
        assert figure.reads == f"{figure.value}" or figure.reads.replace(",", "") == f"{figure.value}"


def test_a_derived_mean_of_shares_graded_by_class_label_reads_no_binomial_spread() -> None:
    """r3's balanced accuracy is graded by class label but is the mean of each class's recall, no share of counted
    trials: no binomial spread is read on it. As r3 states it, it is the plain mean of its cells, so it reads the spread
    derived from theirs, never a binomial one; with a cell stating no spread it reads none, so no interval, settle size
    or independent comparison. A cell's plain accuracy, a share of its trials, still reads one."""
    stated = fixture_inputs()["r3"]
    data = stated.model_dump(mode="json", by_alias=True, exclude_none=True)
    for figures in data["cells"]["complex|news"]["per_arm"].values():
        figures["accuracy"].pop("half_width")
    held = ReportInput.model_validate(data)
    for arm in stated.measures["balanced_accuracy"].per_arm:
        basis = resolve(f"spread.{arm}.balanced_accuracy.overall.basis", stated).value
        assert isinstance(basis, str) and "derived from its target-matrix cells" in basis and "binomial" not in basis
    derived = [
        key
        for key, measure in held.measures.items()
        if measure.grade == "class_label"
        and all(s.ci is None and s.half_width is None and s.sem is None for s in measure.per_arm.values())
    ]
    plain = {"accuracy", "match"}
    assert [key for key in derived if key not in plain], "the control: r3 grades a derived mean by class label"
    for key in derived:
        if key in plain:
            continue
        for arm in held.measures[key].per_arm:
            with pytest.raises(UnstatedFigure, match="no share of counted trials"):
                resolve(f"spread.{arm}.{key}.overall.se", held)
    cell = next(iter(held.cells.values()))
    arm = next(iter(cell.per_arm))
    measure = next(key for key in cell.per_arm[arm] if key in plain and held.measures[key].grade == "class_label")
    where = f"cells.{cell.row}.{cell.column}"
    assert resolve(f"spread.{arm}.{measure}.{where}.basis", held).value != ""
