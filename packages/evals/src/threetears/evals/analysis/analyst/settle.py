"""The cases that would settle a reading: an arm against the line it is judged by, or two arms apart.

Design note. ``settle_cases`` answers the question a next step owes its reader (ANALYST §4, "what would settle an open
question?"), which the W2 prototype's analysts could only name in words and its editors computed with their own power
scripts. Every number is a ``settle.*`` figure key (:mod:`~threetears.evals.analysis.report.figure_keys`); the
arithmetic and its design note are :mod:`~threetears.evals.analysis.separation`.

**What it settles.**

- *One arm against a line*: each declared criterion (gate, guardrail, floor or bar) reading the arm, at each place it
  reads it and on the aspect it reads (a criterion declared on an aspect other than the lead reads that aspect's
  figure, its count and its spread basis, by the criterion's own ``settle.criteria.`` keys), or the one criterion
  named (``criterion_id``), or a **hypothetical line** the caller gives on one measure
  (``hypothetical_line`` with ``measure_key``), which the snapshot does not declare. The question is one-sided (which
  side of the line is the figure on?), at the snapshot's stated level, else 95%. Every figure read against a
  hypothetical line is keyed ``settle.hypothetical.<line>.``, so it reads as hypothetical wherever it is cited, and
  the result says so.
- *A candidate's reading against its aspect's margin, or a floor read on it* (``against``: ``margin:<aspect>`` or
  ``floor:<aspect>/<floor>``, as ``decision_sensitivity`` names them): the change from the control, in points, against
  minus the margin, one-sided at the level the rerun is judged at, each arm running the size. The size is for the
  strict test that reads the rerun, from the spread of one case's change the reading states
  (:func:`~threetears.evals.analysis.separation.difference_spread`,
  :func:`~threetears.evals.analysis.separation.reading_cases_to_settle`), never from its interval's width; a floor
  on another rate than the aspect's reads the change in that rate, by the spread of one case's change the floor states.
  With
  one arm and nothing named, every line the arm is judged by: each declared criterion, each margin a reading of it is
  read against, each floor read on it. Every figure is keyed ``settle.margin.`` or ``settle.floor.``.
- *Two arms apart* (two ``arm_ids`` and a ``measure_key``): overall and in each slice holding both, two-sided at the
  same level, each arm running the cases named. Read as independent arms: a paired design over the same cases needs
  fewer where the arms agree case by case *(inferred: the snapshot holds no case-level differences to size a paired
  design by)*.
- *Two arms apart on an aspect's pass rate* (two ``arm_ids`` and ``measure_key`` ``passed``, the name the snapshot's
  contrasts give a trial's pass, where no measure of that key is held): a row per aspect whose scoreboard states both
  arms' trials passed over usable (``where`` ``aspects.<aspect>``), keyed ``settle.passed.<aspect>.``, two-sided.
  Paired where the aspect's reading of a candidate against the control states one case's spread
  (its own change, over the cases both arms ran); otherwise each arm's binomial spread from its own
  trials, read on its distinct cases where its scoreboard states them (the widest its repeats allow), the two counted
  as if they ran different cases. Either way the size is for the test that calls one better or worse: the sign-flip
  where the arms are paired, the strict test where they are not. The basis says which read it is for, the campaign's
  next look with today's cases counted in, or a new campaign's one look where the planned looks are spent. A row says about what
  each size costs
  (``cost_needed``, ``cost_needed_80``): the cases, each run as often as today, at each arm's measured spend. The
  row cites each arm's usable trials and cases from the aspect's scoreboard, its repeats, and the basis: the count
  basis the sizes rest on, per arm where one arm's scoreboard states its cases and the other's does not. Its two
  estimates are each arm's pooled rate on the scoreboard; on an independent row the difference is their difference,
  and on a paired row it is the reading's own change (a mean of per-case shares over the cases it pairs), which need
  not equal it: the basis says so, and the sizes rest on the reading's change.
- *An assumed count* (``assumed``, a what-if the caller states): a slice whose figure states no count has no spread to
  read; read as if each such slice held that many cases, or (``share``) the arm's own distinct cases times the
  slice's traffic share (and, on a repeated design, its trials times the share). Every figure read under it is keyed ``assumed.<cases>.`` or ``assumed.share.``, so it reads as an assumption
  wherever it is cited; a place whose figures state their count is read as they state it.

**What a row says.** Today's estimate and the line (or the two arms' difference), its distance toward passing, the
cases a design needs for an interval at the level, centred on today's estimate, to sit wholly on today's side of the
line (``cases_needed``: if the truth equals today's estimate, half such designs do, so it is the size at which
settling is a coin toss; ``cases_needed_80``: four in five do), how often a fresh run of today's size lands on the
other side, and the count and spread basis it rests on. The variance is the binomial one for a pass/fail rate with a
count, else the arm's own stated spread times the root of its count; a pass/fail rate's size is for the interval a
rate is read on (:func:`~threetears.evals.analysis.separation.line_cases_to_settle`).

- *Which way it settles* (``settles``): the sizes are read on the distance's size, so they settle whichever side
  today's estimate is on. A row whose estimate passes says ``clears`` (the size would show the line cleared); one whose
  estimate misses says ``misses`` (the size would confirm the miss, never that the arm clears).
- *An estimate exactly on its line* (``settles``: ``on_the_line``) is answered, never refused: a fresh run of today's
  size reads it on the wrong side half the time (``wrong_side``, one half), no finite size settles it at today's
  estimate (its sizes are absent, ``unsettled`` says why), and ``what_would`` says what would: only a truth away from
  the line can be settled, so the run that would is sized for a truth the caller assumes, by a hypothetical line that
  far from today's (its sizes are the sizes for that truth, on today's spread). Two arms with equal estimates read the
  same way: either arm ahead half the time, and only a true difference can be settled.
- *Sidedness*: a line row's sizes are for a one-sided bound, and its ``level`` reads ``95% one-sided``; since a page
  prints two-sided intervals, a line row gives beside them the sizes at which the two-sided interval at the level
  sits on today's side (``cases_needed_two_sided``, ``cases_needed_two_sided_80``). A two-arm row is two-sided, and
  its ``level`` says so.
- *What a case is*: a fresh run adds cases, so a size counts cases, each run as often as today's design runs one;
  ``trials_needed`` (and its siblings) is the trials that takes at today's repeats (``repeats``). On a repeated design
  the count a spread rests on is trials (``count_of``); where the figure states its distinct cases the size is read
  on one case's spread over its repeats. A binomial spread read from trials treats each repeat as independent, so
  where a case's repeats agree the cases needed are more, at most the trials figure. Where a figure states no
  distinct cases its size counts what its count counts.

- *Whether the line gates* (``gates``): each criterion row says whether its criterion removes an option that misses
  it, as the caller reads the bars (``bars_as``: ``warnings`` as the snapshot declares them, or ``gates``). Code never
  chooses the reading; the sizes are the same either way.

**What it refuses**, teaching: the wrong number of arms; a criterion the snapshot does not declare, or one reading no
figure for the arm; a hypothetical line with no measure, or a measure that states no direction; a line written only
in exponent notation; and a call where no row can be read (every figure a p50 or p95, no spread, or no count),
naming why. A row that cannot be read among others that can is listed with why
(``unsettled``), never dropped.

**No branch on the kind of eval.** Every condition is on what the snapshot holds: a declared criterion, a stated
spread, a count, a slice holding the arms.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from typing import ClassVar, Literal

from pydantic import BaseModel, ConfigDict, Field

from threetears.evals.analysis.analyst.analyses import BarsAs
from threetears.evals.analysis.analyst.cited import CitedFigure, cite
from threetears.evals.analysis.analyst.compare import (
    assumed_words,
    cite_or_why,
    mean_key,
    place_name,
    refuse_arms,
    unkeyed_strata,
)
from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.report.keys.settle import assumable, criterion_wheres, passed_aspects, separation_wheres
from threetears.evals.analysis.report_input import ReportInput
from threetears.evals.analysis.report_margins import criterion_aspect, lead_aspect
from threetears.evals.kernel.errors import RefusedInput

__all__ = ["SETTLE_PAGE", "Assumed", "Settle", "settle_cases"]

#: The criterion kinds that remove an option that misses them, as declared.
_GATING = frozenset({"gate", "guardrail"})

#: The rows one page holds unless the caller asks for more.
SETTLE_PAGE = 10

#: How many valid choices a refusal lists before it stops.
_SHOWN = 24

#: What every result says it is.
_READS_AS = (
    "code's arithmetic on the frozen input: the cases a design needs, sized on today's estimate and its spread (a "
    "normal approximation, except against a margin or a floor and between two arms on an aspect's pass rate, whose size "
    "is the cases the strict test that reads the rerun needs, and for a pass/fail rate against a line, whose size is "
    "for the interval a rate is read on), and how often today's design would read the other way if the "
    "truth equals today's estimate; it plans a run, it tests nothing"
)

#: What a row against a line reads, and what one between two arms reads.
_ONE_SIDED = (
    "one-sided at the snapshot's level: a bound centred on today's figure sits wholly on today's side of the line, "
    "which clears the line where today's figure passes (settles: clears) and confirms the miss where it misses "
    "(settles: misses); cases_needed is the size at which half such designs do if the truth equals today's figure, "
    "cases_needed_80 the size at which four in five do. A page prints two-sided intervals, which need more: "
    "cases_needed_two_sided and cases_needed_two_sided_80 are the same sizes for the two-sided interval at the level. "
    "Each size counts cases, each run as often as today (repeats), and trials_needed and its siblings count the trials "
    "that takes; where a figure states no distinct cases its sizes count what count_of says its count counts. On a "
    "repeated design a pass/fail rate's spread is read on its distinct cases, each counted once (basis says so): the "
    "widest its repeats allow, so cases_needed is the most cases they could need; were the repeats independent it "
    "would need fewer, as few as cases_needed over the repeats"
)
_TWO_SIDED = (
    "two-sided at the snapshot's level, each arm running cases_needed: an interval on the difference, centred on "
    "today's, excludes zero; half such designs do at cases_needed if the truth equals today's difference, four in five "
    "at cases_needed_80. Read as independent arms: a paired design over the same cases needs fewer. Each size counts "
    "cases per arm, each run as often as today (repeats), and trials_needed counts the trials that takes; on a "
    "repeated design a pass/fail rate's spread is read on its distinct cases, each counted once, the widest its "
    "repeats allow"
)

#: What a row against a margin or a floor reads.
_AGAINST_MARGIN = (
    "the candidate's change from the control, in points, against minus the margin, each arm running the size, sized "
    "for the strict test that reads the rerun (the bounded interval at the level) from the spread of one case's "
    "change the reading states, never from its interval's width (a floor on another rate: from the change in that "
    "rate the floor states). A floor that leaves several rates open is sized on the one that needs most, since it "
    "holds only when each does. Two arms that share too few cases to pair are counted as if they "
    "ran different cases, which asks for more. Where every case read alike no size can be promised: unsettled says "
    "the fewest cases that could settle it. The level is the one the rerun is judged at, which level states: inside "
    "a margin what the campaign's next look may spend, inside a floor 95%, tighter under a plan of looks; past a margin "
    "the reading's family level, past a floor 95%. The two-sided "
    "sizes are the ones a page reads; the one-sided are smaller and no page reads a claim on them. Settles says which "
    "side today's change is on; cost_needed and its siblings say about what each size costs"
)

#: The fields a row reads beside its sizes where a run can be priced: about what each size costs.
_COST_FIELDS = ("cost_needed", "cost_needed_80", "cost_needed_two_sided", "cost_needed_two_sided_80")

#: The fields every row against a line reads, in the key's spelling.
_LINE_FIELDS = (
    "distance",
    "cases_needed",
    "cases_needed_80",
    "cases_needed_two_sided",
    "cases_needed_two_sided_80",
    "trials_needed",
    "trials_needed_80",
    "trials_needed_two_sided",
    "trials_needed_two_sided_80",
    "wrong_side",
    "level",
)

#: The fields a row between two arms reads.
_PAIR_FIELDS = (
    "difference",
    "cases_needed",
    "cases_needed_80",
    "trials_needed",
    "trials_needed_80",
    "wrong_side",
    "level",
)

#: The fields a row is read without, where its figure states no count of trials over fewer cases, or no spend to
#: price a run by.
_UNREPEATED = frozenset(
    {"trials_needed", "trials_needed_80", "trials_needed_two_sided", "trials_needed_two_sided_80", "level"}
    | set(_COST_FIELDS)
)

#: What an assumed count is, as the caller gives it: a number of cases, or ``share`` (the arm's own distinct cases times
#: the slice's traffic share).
Assumed = int | Literal["share"]

#: Which side of its line today's estimate is on, so which way a row's sizes settle it; ``on_the_line`` where it sits
#: exactly on it, which no size settles at today's estimate.
Settles = Literal["clears", "misses", "on_the_line"]

_MODEL = ConfigDict(frozen=True, extra="forbid")


def _arm(arm_id: str) -> str:
    return f"arm:{arm_id}"


def _listed(names: Sequence[str]) -> str:
    shown = ", ".join(repr(name) for name in names[:_SHOWN])
    return shown + (f", and {len(names) - _SHOWN} more" if len(names) > _SHOWN else "") if names else "none"


class SettleRow(BaseModel):
    """One reading to settle, at one place: today's estimate against its line or the other arm, and the cases."""

    model_config = _MODEL

    where: str = Field(
        description="overall, or the slice: task.<task>, cells.<row>.<column> or strata.<stratum>; aspects.<aspect> "
        "for two arms apart on an aspect's pass rate."
    )
    name: CitedFigure | None = Field(description="What a reader calls the slice; None overall.")
    against: str = Field(
        description="What the reading is settled against: criterion <id>, the hypothetical line, or arm:<id>."
    )
    estimate: list[CitedFigure] = Field(description="Today's mean: the arm's, or each of the two arms'.")
    line: CitedFigure | None = Field(description="The line: the criterion's threshold or the hypothetical line.")
    distance: CitedFigure | None = Field(
        description="Against a line, the estimate's distance toward passing (negative where it misses); between arms, "
        "the first minus the second, except on a paired pass-rate row: there it is the reading's own change, which "
        "need not equal the two estimates' difference (its basis says why)."
    )
    settles: Settles | None = Field(
        description="Against a line, which side today's estimate is on, so what the sizes would settle: clears (the "
        "line cleared), misses (the miss confirmed), or on_the_line (exactly on it: no size settles it at today's "
        "estimate, what_would says what would); None between arms or with no distance."
    )
    cases_needed: CitedFigure | None = Field(
        description="The size at which half such designs settle it, sized at the level's sidedness. None between arms "
        "where it would be under 30 cases, too few to say that of any size."
    )
    cases_needed_80: CitedFigure | None = Field(description="The size at which four in five such designs do.")
    cases_needed_two_sided: CitedFigure | None = Field(
        description="Against a line, the size at which half such designs' two-sided interval, as a page prints it, "
        "sits on today's side; None between arms, whose sizes are two-sided already."
    )
    cases_needed_two_sided_80: CitedFigure | None = Field(
        description="Against a line, the two-sided size at which four in five do."
    )
    trials_needed: CitedFigure | None = Field(
        description="The trials cases_needed takes, each case run as often as today; None where the figure states no "
        "count of trials over fewer cases."
    )
    trials_needed_80: CitedFigure | None = Field(description="The trials cases_needed_80 takes.")
    trials_needed_two_sided: CitedFigure | None = Field(
        description="Against a line, the trials cases_needed_two_sided takes."
    )
    trials_needed_two_sided_80: CitedFigure | None = Field(
        description="Against a line, the trials cases_needed_two_sided_80 takes."
    )
    cost_needed: CitedFigure | None = Field(
        default=None,
        description="On a pass-rate, margin or floor row, about what a run of cases_needed costs: the cases, each run "
        "as often as today, at each arm's measured spend a case, judging included; None where no spend is stated.",
    )
    cost_needed_80: CitedFigure | None = Field(default=None, description="About what a run of cases_needed_80 costs.")
    cost_needed_two_sided: CitedFigure | None = Field(
        default=None, description="Against a margin or a floor, about what a run of cases_needed_two_sided costs."
    )
    cost_needed_two_sided_80: CitedFigure | None = Field(
        default=None, description="Against a margin or a floor, about what a run of cases_needed_two_sided_80 costs."
    )
    wrong_side: CitedFigure | None = Field(
        description="How often a fresh run of today's size reads the other way, if the truth equals today's estimate."
    )
    level: CitedFigure | None = Field(description="The level the design is sized at, with its sidedness in words.")
    counts: list[CitedFigure] = Field(description="The count each arm's spread rests on, today.")
    count_of: list[CitedFigure] = Field(
        description="What each count counts: cases, trials (a repeated case counts again), or observations."
    )
    cases: list[CitedFigure] = Field(
        description="Today's distinct cases, for each arm whose count is trials over its stated cases: the unit the "
        "sizes count."
    )
    repeats: list[CitedFigure] = Field(
        description="The trials each case ran today, for each arm whose count is trials over its stated cases."
    )
    basis: list[CitedFigure] = Field(description="What each arm's spread was read from.")
    unsettled: str = Field(
        description="Why no design size is read here, or none for an even chance; empty where both are."
    )
    what_would: str = Field(
        default="",
        description="Where today's estimate sits exactly on its line (or two arms read alike), what would settle it "
        "and the call that sizes it; empty otherwise.",
    )
    gates: bool | None = Field(
        default=None,
        description="Against a declared criterion, whether it removes an option that misses it as the caller reads "
        "the bars (bars_as): a gate or guardrail does, a floor never, a bar where bars_as is gates; None against a "
        "hypothetical line or another arm.",
    )


class Settle(BaseModel):
    """The cases that would settle each reading named, a page of them."""

    model_config = _MODEL

    reads_as: str = Field(description="What this is: code's arithmetic, which plans a run and tests nothing.")
    sided: str = Field(
        description="How the question is read: one-sided against a line (with the two-sided sizes beside), two-sided "
        "between arms; which way each line row settles, and what its sizes count."
    )
    hypothetical: bool = Field(
        description="True where the line is the caller's own: every figure read against it is hypothetical."
    )
    assumed: str = Field(
        description="The count the caller assumed for each slice stating none, and the key prefix its figures carry; "
        "empty where none is assumed."
    )
    arms: list[str] = Field(description="The arms, as arm:<id>.")
    rows: list[SettleRow] = Field(description="The readings on this page, each criterion's places in order.")
    #: What its total counts, one and many: its page says how much of the whole it holds in it.
    page_unit: ClassVar[tuple[str, str]] = ("reading", "readings")
    total: int = Field(description="The readings in all.")
    offset: int = Field(description="The first reading this page holds.")
    next_offset: int | None = Field(description="The offset of the next page; None when this is the last.")
    notes: list[str] = Field(description="What could not be read, and why.")
    bars_as: BarsAs = Field(
        default="warnings",
        description="How the declared bars were read, as the caller chose: warnings or gates (each row's gates says "
        "which way its criterion reads).",
    )


def _spread_figures(
    report_input: ReportInput, arms: Sequence[str], key: str, where: str, head: str
) -> dict[str, list[CitedFigure]]:
    """Each arm's count, what it counts, its repeats and its spread basis at a place, where its spread reads; ``head``
    the assumption's key prefix, or empty."""
    found: dict[str, list[CitedFigure]] = {"n": [], "counts": [], "cases": [], "repeats": [], "basis": []}
    for arm in arms:
        if where not in separation_wheres(report_input, (arm,), key):
            continue
        for field, figures in found.items():
            figure, _why = cite_or_why(f"{head}spread.{arm}.{key}.{where}.{field}", report_input)
            figures += [figure] if figure is not None else []
    return found


def _on_the_line(against: str, arms: Sequence[str], key: str) -> str:
    """What would settle a reading whose estimate sits exactly on its line, or two arms read alike, and the call that
    sizes it (this module's An estimate exactly on its line); ``key`` empty where no hypothetical line on the figure
    reads it (a margin's or floor's change, a criterion on another aspect)."""
    if len(arms) == 2:
        return (
            "the two arms read alike, so either reads ahead half the time and no finite size settles which is ahead: "
            "only a true difference can be; arms_compare gives the interval on how large it may be"
        )
    head = (
        "only a truth away from the line can be settled, and a run of any size centred on the line reads either side "
        "alike"
    )
    if key:
        return (
            f"{head}: size the run for the truth you assume with settle_cases, arm_ids=[{arms[0]!r}], "
            f"measure_key={key!r} and hypothetical_line set that far from this line on the side you would settle; its "
            "cases_needed is the size for a truth that far off, on today's spread"
        )
    parameter = f"threshold:{against.removeprefix('criterion ')}" if against.startswith("criterion ") else against
    return f"{head}: decision_sensitivity on {parameter} gives the call on either side of it"


def _row(
    report_input: ReportInput,
    prefix: str,
    *,
    where: str,
    against: str,
    arms: Sequence[str],
    key: str,
    estimate: Sequence[CitedFigure],
    line: CitedFigure | None,
    fields: Sequence[str],
    head: str = "",
) -> SettleRow:
    """One row: every field the prefix's key family reads, the first unstated one's reason as ``unsettled``; ``head``
    the assumption's key prefix where one applies here, else empty. A row with no measure key (a margin's or floor's)
    names no spread figures."""
    read: dict[str, CitedFigure | None] = {}
    why = ""
    for field in fields:
        figure, reason = cite_or_why(f"{head}{prefix}.{field}", report_input)
        read[field] = figure
        if figure is None and not why and field not in _UNREPEATED:
            why = reason
    spread = _spread_figures(report_input, arms, key, where, head) if key else {}
    distance = read.get("distance")
    settles: Settles | None = None
    what_would = ""
    if distance is not None and isinstance(distance.value, int | float) and distance.value != 0:
        settles = "clears" if distance.value > 0 else "misses"
    elif distance is not None and isinstance(distance.value, int | float):
        settles = "on_the_line"
        what_would = _on_the_line(against, arms, key)
    difference = read.get("difference")
    if difference is not None and isinstance(difference.value, int | float) and difference.value == 0:
        what_would = _on_the_line(against, arms, key)
    return SettleRow(
        where=where,
        name=place_name(report_input, where),
        against=against,
        estimate=list(estimate),
        line=line,
        distance=distance or read.get("difference"),
        settles=settles,
        cases_needed=read["cases_needed"],
        cases_needed_80=read["cases_needed_80"],
        cases_needed_two_sided=read.get("cases_needed_two_sided"),
        cases_needed_two_sided_80=read.get("cases_needed_two_sided_80"),
        trials_needed=read.get("trials_needed"),
        trials_needed_80=read.get("trials_needed_80"),
        trials_needed_two_sided=read.get("trials_needed_two_sided"),
        trials_needed_two_sided_80=read.get("trials_needed_two_sided_80"),
        cost_needed=read.get("cost_needed"),
        cost_needed_80=read.get("cost_needed_80"),
        cost_needed_two_sided=read.get("cost_needed_two_sided"),
        cost_needed_two_sided_80=read.get("cost_needed_two_sided_80"),
        wrong_side=read["wrong_side"],
        level=read["level"],
        counts=spread.get("n", []),
        count_of=spread.get("counts", []),
        cases=spread.get("cases", []),
        repeats=spread.get("repeats", []),
        basis=spread.get("basis", []),
        unsettled=why if read["cases_needed"] is None or read["wrong_side"] is None else "",
        what_would=what_would,
    )


def _means(report_input: ReportInput, arms: Sequence[str], key: str, where: str) -> list[CitedFigure]:
    """Each arm's own mean at a place, by its key."""
    return [cite(mean_key(report_input, arm, key, where), report_input) for arm in arms]


def _line_text(line: float) -> str:
    """A hypothetical line as a key spells it: digits with an optional sign and decimals, no trailing ``.0``.

    :raises RefusedInput: The line is not finite, or only exponent notation writes it.
    """
    text = repr(float(line))
    if not math.isfinite(line) or "e" in text:
        raise RefusedInput(
            "hypothetical_line is written in exponent notation or is not a number, which a figure key cannot spell",
            remedy="give the line in the figure's own units as a plain decimal (a rate on its own scale, as "
            "measure_read prints its mean)",
            parameters=("hypothetical_line",),
        )
    return text.removesuffix(".0")


def _head(report_input: ReportInput, assumed: Assumed | None, arms: Sequence[str], key: str, where: str) -> str:
    """The key prefix an assumed count gives a row's figures where it fills something there; empty elsewhere."""
    return f"assumed.{assumed}." if assumed is not None and assumable(report_input, arms, key, where) else ""


def _on_own_aspect(report_input: ReportInput, row: SettleRow, prefix: str) -> SettleRow:
    """A criterion row on an aspect other than the lead, its count, what it counts, its repeats and its spread basis
    read on that aspect by the criterion's own settle keys, where a ``spread.`` key reads the lead aspect's."""
    found: dict[str, list[CitedFigure]] = {}
    for field, named in (
        ("n", "counts"),
        ("counts", "count_of"),
        ("cases", "cases"),
        ("repeats", "repeats"),
        ("basis", "basis"),
    ):
        figure, _why = cite_or_why(f"{prefix}.{field}", report_input)
        found[named] = [figure] if figure is not None else []
    return row.model_copy(update=found)


def _criteria_rows(
    report_input: ReportInput,
    arm: str,
    criteria: Sequence[str],
    bars_as: BarsAs = "warnings",
    assumed: Assumed | None = None,
) -> list[SettleRow]:
    rows: list[SettleRow] = []
    for criterion_id in criteria:
        criterion = next(held for held in report_input.criteria if held.id == criterion_id)
        line = cite(f"criteria.{criterion_id}.threshold", report_input)
        wheres = criterion_wheres(report_input, criterion_id, arm)
        for where in wheres:
            place = "" if len(wheres) == 1 else "." + where.removeprefix("task.").removeprefix("cells.")
            value = cite(f"criteria.{criterion_id}.{arm}{place}.value", report_input)
            head = _head(report_input, assumed, (arm,), criterion.measure, where)
            prefix = f"{head}settle.criteria.{criterion_id}.{arm}.{where}"
            row = _row(
                report_input,
                f"settle.criteria.{criterion_id}.{arm}.{where}",
                where=where,
                against=f"criterion {criterion_id}",
                arms=(arm,),
                key=criterion.measure,
                estimate=[value],
                line=line,
                fields=_LINE_FIELDS,
                head=head,
            )
            on_lead = criterion_aspect(report_input, criterion) == lead_aspect(report_input)
            row = row if on_lead else _on_own_aspect(report_input, row, prefix)
            if row.what_would and not on_lead:
                row = row.model_copy(update={"what_would": _on_the_line(row.against, (arm,), "")})
            gates = criterion.kind in _GATING or (criterion.kind == "bar" and bars_as == "gates")
            rows.append(row.model_copy(update={"gates": gates}))
    return rows


def _margin_lines(report_input: ReportInput, arm: str) -> dict[str, str]:
    """Every margin and floor a candidate's reading is read against, as ``decision_sensitivity`` names them
    (``margin:<aspect>``, ``floor:<aspect>/<floor>``), each to the prefix of its ``settle.`` keys."""
    lines: dict[str, str] = {}
    for aspect in report_input.aspects:
        for reading in aspect.readings:
            margin = reading.margin if reading.margin is not None else aspect.margin
            if reading.arm == arm and margin is not None:
                lines[f"margin:{aspect.id}"] = f"settle.margin.{aspect.id}.{arm}"
    for read in report_input.floors:
        if read.arm == arm and read.margin is not None:
            lines[f"floor:{read.aspect}/{read.floor}"] = f"settle.floor.{read.aspect}.{read.floor}.{arm}"
    return lines


def _margin_rows(report_input: ReportInput, arm: str, named: Sequence[str]) -> list[SettleRow]:
    """A row per margin or floor named, read on one candidate's change from the control."""
    lines = _margin_lines(report_input, arm)
    rows: list[SettleRow] = []
    for against in named:
        prefix = lines[against]
        change, _why = cite_or_why(f"{prefix}.change", report_input)
        rows.append(
            _row(
                report_input,
                prefix,
                where="overall",
                against=against,
                arms=(arm,),
                key="",
                estimate=[change] if change is not None else [],
                line=cite(f"{prefix}.line", report_input),
                fields=(*_LINE_FIELDS, *_COST_FIELDS),
            )
        )
    return rows


#: How two arms apart on an aspect's pass rate are read.
_PASSED_SIDED = (
    "two-sided at the level, on each aspect's pass rate (trials passed over usable, its scoreboard's): each arm running "
    "that many cases, one is called better or worse in about half such designs at "
    "cases_needed and about four in five at cases_needed_80 if the truth equals today's difference; basis says the count "
    "the spread rests on: paired, the aspect's reading of a candidate against the control (its own change, over the "
    "cases both arms ran; the change need not equal the two pooled rates' difference, and the sizes rest on it); else "
    "each arm's binomial spread from its own trials, read on its distinct cases where its scoreboard states them, the "
    "two counted as if they ran different cases, which asks for far more than a paired comparison of the same two "
    "usually needs. The sizes are for the test that calls better or worse at the level the rerun is read at; basis also "
    "says which read that is: this campaign's next look, today's cases counted in, or, where its planned looks are spent, "
    "a new campaign's one look; trials_needed counts the trials that takes at today's repeats, and "
    "cost_needed and cost_needed_80 say about what each size costs at each arm's measured spend a case"
)


def _passed_rows(report_input: ReportInput, first: str, second: str) -> list[SettleRow]:
    """A row per aspect stating both arms' pass rates: the two apart on it, by the ``settle.passed.`` keys, each arm's
    trials and cases as its scoreboard on the aspect states them."""
    rows: list[SettleRow] = []
    for aspect in passed_aspects(report_input, (first, second)):
        prefix = f"settle.{TRIAL_PASS_NAME}.{aspect}.{first}.{second}"
        row = _row(
            report_input,
            prefix,
            where=f"aspects.{aspect}",
            against=_arm(second),
            arms=(first, second),
            key="",
            estimate=[cite(f"{prefix}.first", report_input), cite(f"{prefix}.second", report_input)],
            line=None,
            fields=(*_PAIR_FIELDS, *_COST_FIELDS[:2]),
        )
        boards = [f"aspects.{aspect}.scoreboard.{arm}" for arm in (first, second)]
        counts = [figure for board in boards if (figure := cite_or_why(f"{board}.usable", report_input)[0])]
        cases = [figure for board in boards if (figure := cite_or_why(f"{board}.cases", report_input)[0])]
        repeats, _why = cite_or_why(f"{prefix}.repeats", report_input)
        rows.append(
            row.model_copy(
                update={
                    "counts": counts,
                    "cases": cases,
                    "repeats": [repeats] if repeats is not None else [],
                    "basis": [cite(f"{prefix}.basis", report_input)],
                }
            )
        )
    return rows


def _refuse_measure(
    report_input: ReportInput, measure: str | None, arms: Sequence[str], need: str
) -> tuple[str, list[str]]:
    """The measure and the places the arms hold it at, refusing one that is absent or held nowhere by all of them;
    for two arms whose aspect states both pass rates, the refusal names the pass rate (``passed``) among them."""
    known = list(dict.fromkeys([*report_input.measures, *report_input.judged]))
    passed = [TRIAL_PASS_NAME] if len(arms) == 2 and passed_aspects(report_input, arms) else []
    shared = [*passed, *(key for key in known if separation_wheres(report_input, arms, key))]
    wheres = separation_wheres(report_input, arms, measure) if measure in known else []
    if measure is None or not wheres:
        fault = "is not given" if measure is None else f"names {measure!r}, which the arms do not all state a mean on"
        raise RefusedInput(
            f"{need}, and measure_key {fault}",
            remedy=f"name a measure the arms hold: {_listed(shared)}",
            parameters=("measure_key",),
            valid_values=shared,
        )
    return measure, wheres


def refuse_lines_the_arms_cannot_take(
    arms: Sequence[str], measure: str | None, criterion: str | None, line: float | None, against: str | None
) -> None:
    """Refuse lines a settle of ``arms`` cannot read, whatever the snapshot holds: :func:`settle_cases`'s rule over its
    arguments alone, which ``settle_cases``'s parameters hold too. Two arms are settled apart on one measure, against
    no line; one arm against one line at most, a hypothetical one on a measure.

    :raises RefusedInput: Two arms with a criterion, a line or a margin, or with no measure; one arm with two lines,
        or a hypothetical line with no measure.
    """
    if len(arms) == 2:
        if criterion is not None or line is not None or against is not None:
            raise RefusedInput(
                "two arms are settled against each other, not against a line, and criterion_id, hypothetical_line or "
                "against is given",
                remedy="omit criterion_id, hypothetical_line and against to settle the two arms apart, or name one arm",
                parameters=("criterion_id", "hypothetical_line", "against"),
            )
        if measure is None:
            raise RefusedInput(
                "two arms are settled apart on one measure, and measure_key is not given",
                remedy="name a measure both arms hold, by the key campaign_overview lists",
                parameters=("measure_key",),
            )
    if len(arms) == 1:
        given = [
            name
            for name, value in (("criterion_id", criterion), ("hypothetical_line", line), ("against", against))
            if value is not None
        ]
        if len(given) > 1:
            raise RefusedInput(
                f"{' and '.join(given)} each name a line; settle reads one, or every line the arm is judged by with "
                "none named",
                remedy="name a declared criterion, a margin or floor (against), or a hypothetical line with its "
                "measure_key; one, not both",
                parameters=tuple(given),
            )
        if line is not None and measure is None:
            raise RefusedInput(
                "a hypothetical line is read on one measure, and measure_key is not given",
                remedy="name the measure the line is in the units of, by the key campaign_overview lists",
                parameters=("measure_key",),
            )


def _rows(
    report_input: ReportInput,
    arms: Sequence[str],
    measure: str | None,
    criterion: str | None,
    line: float | None,
    against: str | None = None,
    assumed: Assumed | None = None,
    bars_as: BarsAs = "warnings",
) -> tuple[list[SettleRow], str, bool]:
    """Every row the call names, how they are read (one- or two-sided), and whether the line is hypothetical."""
    if len(arms) == 2:
        first, second = arms
        held = {*report_input.measures, *report_input.judged}
        if measure == TRIAL_PASS_NAME and measure not in held and passed_aspects(report_input, arms):
            return _passed_rows(report_input, first, second), _PASSED_SIDED, False
        key, wheres = _refuse_measure(report_input, measure, arms, "two arms are settled apart on one measure")
        rows = [
            _row(
                report_input,
                f"settle.{first}.{second}.{key}.{where}",
                where=where,
                against=_arm(second),
                arms=arms,
                key=key,
                estimate=_means(report_input, arms, key, where),
                line=None,
                fields=_PAIR_FIELDS,
                head=_head(report_input, assumed, arms, key, where),
            )
            for where in wheres
        ]
        return rows, _TWO_SIDED, False
    (arm,) = arms
    if line is not None:
        key, wheres = _refuse_measure(report_input, measure, arms, "a hypothetical line is read on one measure")
        spelled = _line_text(line)
        cited_line = cite(f"settle.hypothetical.{spelled}.{arm}.{key}.{wheres[0]}.line", report_input)
        rows = [
            _row(
                report_input,
                f"settle.hypothetical.{spelled}.{arm}.{key}.{where}",
                where=where,
                against="the hypothetical line",
                arms=arms,
                key=key,
                estimate=_means(report_input, arms, key, where),
                line=cited_line,
                fields=_LINE_FIELDS,
                head=_head(report_input, assumed, arms, key, where),
            )
            for where in wheres
        ]
        return rows, _ONE_SIDED, True
    margins = list(_margin_lines(report_input, arm))
    if against is not None:
        if against not in margins:
            raise RefusedInput(
                f"against {against!r} names no margin or floor a reading of {_arm(arm)} is read against",
                remedy=f"name one of {_listed(margins)}; or a criterion_id, or a hypothetical_line and measure_key",
                parameters=("against",),
                valid_values=margins,
            )
        return _margin_rows(report_input, arm, [against]), _AGAINST_MARGIN, False
    reading = [held.id for held in report_input.criteria if criterion_wheres(report_input, held.id, arm)]
    if criterion is not None and criterion not in reading:
        declared = criterion in {held.id for held in report_input.criteria}
        fault = (
            "reads no figure for the arm: the snapshot states none where it reads (unknown there, not a miss)"
            if declared
            else "names no criterion the snapshot declares"
        )
        raise RefusedInput(
            f"criterion_id {criterion!r} {fault}",
            remedy=f"name a criterion reading {_arm(arm)}: {_listed(reading)}; or a margin or floor (against: "
            f"{_listed(margins)}); or give a hypothetical_line and measure_key",
            parameters=("criterion_id",),
            valid_values=reading,
        )
    if criterion is not None:
        return _criteria_rows(report_input, arm, [criterion], bars_as, assumed), _ONE_SIDED, False
    if not reading and not margins:
        raise RefusedInput(
            f"no declared criterion reads a figure for {_arm(arm)}, and no margin or floor is read on it, so there is "
            "no line to settle it against",
            remedy="give a hypothetical_line with its measure_key (the line in the figure's own units), or name a "
            "second arm to settle the two apart",
            parameters=("hypothetical_line", "measure_key"),
        )
    rows = _criteria_rows(report_input, arm, reading, bars_as, assumed) + _margin_rows(report_input, arm, margins)
    sided = " ".join(text for text, held in ((_ONE_SIDED, reading), (_AGAINST_MARGIN, margins)) if held)
    return rows, sided, False


def settle_cases(
    report_input: ReportInput,
    arms: Sequence[str],
    *,
    measure: str | None = None,
    criterion: str | None = None,
    line: float | None = None,
    against: str | None = None,
    assumed: Assumed | None = None,
    limit: int = SETTLE_PAGE,
    offset: int = 0,
    bars_as: BarsAs = "warnings",
) -> Settle:
    """The cases that would settle each named reading: one arm against every line it is judged by (its criteria, the
    margins its readings are read against, the floors read on it), one criterion, margin or floor, or a hypothetical
    line; or two arms apart on one measure.

    :param report_input: The snapshot's report input.
    :param arms: One arm (against a line) or two (apart), by id.
    :param measure: The measure or judged dimension, by key: for two arms, or a hypothetical line.
    :param criterion: For one arm, the one declared criterion to settle it against; None for every one reading it.
    :param line: For one arm, a hypothetical line on ``measure``, in the figure's own units.
    :param against: For one arm, the one margin or floor to settle its reading against: ``margin:<aspect>`` or
        ``floor:<aspect>/<floor>``.
    :param assumed: A what-if: the cases each slice stating no count of its own is read as holding, or ``share``
        (the arm's own distinct cases times the slice's traffic share); its figures are keyed ``assumed.<cases>.``.
    :param limit: The most rows one page holds.
    :param offset: The first row the page holds.
    :param bars_as: How the caller reads the declared bars, which each criterion row's ``gates`` says: ``warnings``
        as declared, or ``gates``. The sizes are the same either way.
    :return: A page of rows.
    :raises RefusedInput: The arms, criterion, line or measure name nothing that can be settled, or no row reads.
    """
    refuse_lines_the_arms_cannot_take(arms, measure, criterion, line, against)
    refuse_arms(report_input, arms, (1, 2), "settle_cases")
    rows, sided, hypothetical = _rows(
        report_input, arms, measure, criterion, line, against=against, assumed=assumed, bars_as=bars_as
    )
    if assumed is not None and not any(row.basis and row.basis[0].key.startswith("assumed.") for row in rows):
        raise RefusedInput(
            f"assumed is {assumed!r}, and every row named reads a count its figures state, or is read against a "
            "margin or floor: there is nothing to assume",
            remedy="omit assumed; it fills a slice whose figure states no count (measure_read with by=task, stratum "
            "or cell shows which state n or n_cases)",
            parameters=("assumed",),
        )
    if all(row.cases_needed is None and row.wrong_side is None for row in rows):
        raise RefusedInput(
            f"nothing named can be settled: {rows[0].unsettled}",
            remedy="settle a mean that states its spread and count (measure_read lists each arm's statistics), or "
            "name another criterion or measure",
            parameters=("measure_key", "criterion_id") if len(arms) == 1 else ("measure_key",),
        )
    page = rows[offset : offset + limit]
    end = offset + len(page)
    return Settle(
        reads_as=_READS_AS,
        sided=sided,
        hypothetical=hypothetical,
        assumed=assumed_words(assumed),
        arms=[_arm(arm) for arm in arms],
        rows=page,
        total=len(rows),
        offset=offset,
        next_offset=end if end < len(rows) else None,
        notes=unkeyed_strata(report_input) if measure is not None else [],
        bars_as=bars_as,
    )
