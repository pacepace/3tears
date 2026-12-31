"""The statistics certification: what the pages and guides of ``3tears-evals`` promise a reader about error rates, each
beside the sentence that promises it, and the simulation that counts it.

**A claim is here because a sentence is.** Each names the words it holds (:class:`Said`), in a guide or on a type a host
reads, and ``test_stats_certificate.py`` fails when those words are no longer there. So a claim whose sentence goes is
dropped, and a figure that moves takes its text along. Two kinds of sentence are held: a promise ("at most 1 campaign in
20"), which the count must keep, and a figure the text states ("in 95% of campaigns"), which the count must agree with to
the digits printed. The limits of the method are stated figures, not promises.

A promise such as "read as often as you like" needs thousands of simulated comparisons to bound, minutes of the pool, so no
build counts them. What every build runs instead is the fast guards (``test_stats_guards.py`` and those ``docs/testing.md``
names), which fail for a wrong formula in seconds and pin the first draws of each count here. The simulations are run by
choice, when a statistical method changes or a claim is added, by the certification command
(``packages/evals/scripts/certify_stats.py``), which prints each claim, its count, its Clopper-Pearson 95% bounds and
whether it holds, and exits 1 if one does not.

- **Restated claims** are counted on the package's own statistics functions over seeded values, with no run. Whether a gap
  is shown, on a campaign or a quick comparison, is ``shown_nulls.py``; the advice is ``advice_nulls.py``, the luck beside a
  lead ``luck_nulls.py``, and the on-ramp's comparison ``null_newcomers.py``, which the ``restated-as-product`` claims hold
  to ``Eval.run`` read for read.
- **Product claims** run through the product, because what they claim depends on time (which cells a stop finds in flight)
  or on what the engine does with a whole campaign. A drained stop draws nothing afresh, so its claims are exact, not
  counted: every drained engine comparison reads as the uninterrupted one on its first draws
  (``engine_take_up.drained_as_uninterrupted``), and every drained quick-path watcher separates only where the bet over its
  whole committed path does (``null_newcomers.drained_held``), whose rate the ``quick.alike`` claims bound.

Every shard, restated or through the product, runs on the testament pool as one request
(``test_certified_simulations.py``, the ``simulation`` suite), each recording its counts as metrics named by the run's
key, which the command reads back. The command's ``--local`` runs them all on the submitting machine instead, for a
pool that is down.
"""

from __future__ import annotations

import asyncio
import math
from collections.abc import Mapping, Sequence
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final, Literal, NamedTuple, cast

from threetears.evals.analysis.stats import ADVICE_BARS, EVIDENCE_STEPS, SIGNIFICANCE_ALPHA, exact_rate_interval

from packages.evals.tests import advice_nulls as advice
from packages.evals.tests import claim_loss_nulls as claim_loss
from packages.evals.tests import claim_read_nulls as claim_read
from packages.evals.tests import engine_take_up as engine
from packages.evals.tests import luck_nulls as luck
from packages.evals.tests import null_newcomers as quick
from packages.evals.tests import shown_nulls as shown

#: Where a certification run's key is written while it runs, so the pool's shards name their metrics by it.
RUN_KEY = Path(__file__).resolve().parent / "fixtures" / "stats_certification_run.txt"

# --- the shards ------------------------------------------------------------------------------------------------------

#: How a shard counts: ``restated`` over seeded values (:func:`run_restated`), or ``product`` through ``Eval.run`` or the
#: engine's operator path (:func:`run_product`). Both run on the pool.
Through = Literal["restated", "product"]

#: The counts a shard through the product returns, of which it records as metrics those its claims read
#: (:func:`recorded_fields`): ``n`` newcomers or comparisons read; ``hits`` the claim's event (separated, missed);
#: ``held`` how many held what an exact claim asserts of each; ``low`` and ``high`` the intervals whose lower end passed the
#: truth, and whose upper end fell short of it; ``arm_low`` and ``arm_high`` the same of one arm's figure. A restated shard
#: counts fields of its own (``shown_nulls``, ``advice_nulls``, ``luck_nulls``).
FIELDS = ("n", "hits", "held", "low", "high", "arm_low", "arm_high")


@dataclass(frozen=True)
class Shard:
    """One unit of a claim group's simulation: its id (a pytest id), the group it counts toward, how it counts, the job
    that runs it and that job's arguments."""

    id: str
    group: str
    through: Through
    job: str
    args: Mapping[str, Any] = field(default_factory=dict)


def _split(group: str, through: Through, job: str, draws: int, each: int, **args: Any) -> list[Shard]:
    """``draws`` draws of one group, ``each`` to a shard."""
    return [
        Shard(f"{group}-{start}", group, through, job, {**args, "start": start, "count": min(each, draws - start)})
        for start in range(0, draws, each)
    ]


class Counted(NamedTuple):
    """One design of ``shown_nulls.py`` as the certification counts it.

    :ivar job: The job its shards run: ``campaign``, ``quick-bet``, or ``limit`` for what the rule does not cover.
    :ivar kind: How it is counted (``shown_nulls.COUNTS``).
    :ivar name: The design.
    :ivar draws: How many of its draws are counted.
    :ivar each: How many a shard makes: a few minutes of them at most.
    """

    job: str
    kind: str
    name: str
    draws: int
    each: int

    @property
    def group(self) -> str:
        return f"{self.kind}-{self.name}"


#: Every design counted, each at the draws its claims need: enough that a promise's 95% upper bound clears its level at the
#: rate the design runs at, and that a stated figure is placed to about its last digit.
COUNTED: Final[tuple[Counted, ...]] = (
    *(Counted("campaign", "campaign", f"alike.{size}", 20_000, 10_000) for size in ("10x1", "20x6", "40x3", "mixed")),
    Counted("campaign", "campaign", "alike.100x10", 20_000, 5_000),
    Counted("campaign", "campaign", "choice.20x6", 20_000, 10_000),
    Counted("campaign", "campaign", "choice.7x1", 20_000, 20_000),
    Counted("campaign", "campaign", "read.pass", 4_000, 2_000),
    Counted("campaign", "campaign", "read.score", 10_000, 10_000),
    Counted("campaign", "campaign", "read.cost", 20_000, 20_000),
    *(Counted("campaign", "campaign", f"drop.{rows}", 20_000, 20_000) for rows in (1, 5, 9)),
    Counted("campaign", "campaign", "added.20", 40_000, 10_000),
    Counted("campaign", "campaign", "added.60", 40_000, 5_000),
    Counted("campaign", "interval", "drop.5", 2_000, 2_000),
    *(Counted("limit", "rare", name, 20_000, 20_000) for name in shown.RARE),
    *(Counted("limit", "drift", name, 20_000, 20_000) for name in shown.DRIFTS),
    Counted("limit", "picked", "picked", 40_000, 40_000),
    Counted("limit", "foreseen", "foreseen", 40_000, 20_000),
    *(Counted("limit", "lost", name, 10_000, 5_000) for name in shown.LOST),
    Counted("limit", "margin", "margin", 20_000, 5_000),
    Counted("quick-bet", "quick", "alike.once", 40_000, 10_000),
    *(Counted("quick-bet", "quick", f"alike.{name}", 20_000, 20_000) for name in ("three", "six", "of-three")),
    *(Counted("quick-bet", "quick", f"drop.{runs}", 40_000, 40_000) for runs in (6, 3, 1)),
    *(Counted("quick-bet", "quick", f"small.{rate}", 20_000, 10_000) for rate in (90, 60)),
    *(Counted("quick-bet", "quick-interval", f"interval.{name}", 4_000, 4_000) for name in (36, 85, 90)),
    Counted("quick-bet", "quick-interval", "interval.of-three", 2_000, 1_000),
    *(Counted("quick-bet", "gate", name, 100_000, 100_000) for name in shown.GATES),
    Counted("quick-bet", "score-interval", "score-interval", 4_000, 2_000),
)

#: The luck a page prints beside a lead, counted at twelve cases, where every pattern is, and at forty for a cost, whose
#: smaller differences the figure then reads as one normal sum; and the range beside it.
LUCK_ROWS: Final[tuple[tuple[luck.Family, int], ...]] = (
    ("passfail", 12),
    ("shares", 12),
    ("scores", 12),
    ("costs", 12),
    ("costs", 40),
    ("shares-lost", 12),
    ("costs-lost", 12),
)
LUCK_RANGES: Final[tuple[tuple[luck.Family, int], ...]] = (
    ("passfail", 12),
    ("shares", 12),
    ("scores", 12),
    ("costs", 40),
)

#: Which comparisons are read through ``Eval.run`` and restated, each with who they are, their null and how many: a drawn
#: read of a question with a margin takes some five seconds.
EQUIVALENT: Final[Mapping[str, tuple[str, quick.Null, int, int]]] = {
    "small-continued": ("a question continued from eight cases to five reads", "binary", 60, 30),
    "small-gate": ("a question with a margin, continued to five reads", "binary", 60, 15),
    "small-late": ("a question set after each read, pointed at the leader", "binary", 60, 20),
    "small-planned": ("the on-ramp's planned comparison, twenty-four apps then eight more", "onramp", 60, 30),
}

#: The quick path's watchers whose every stop drains: arms alike in speed but slow when wrong, stopped when one leads, and
#: one arm twenty times slower when wrong, stopped blind; each with its tag, its stop, its trials a case, its runs and how
#: many are watched.
WATCHED: Final[Mapping[str, tuple[str, str, int, int, int]]] = {
    "alike-slow-wrong": ("alike-alike-slow-wrong", "lead", 3, 5, 300),
    "b-slower-20x": ("drained-b-slower-20x", "blind", 1, 2, 500),
}

#: How many comparisons of each drained engine simulation are held, and how many are counted of each cut one.
DRAINED, CUT = 400, 1_500


def _shards() -> list[Shard]:
    shards = [
        shard
        for one in COUNTED
        for shard in _split(one.group, "restated", one.job, one.draws, one.each, kind=one.kind, name=one.name)
    ]
    # The on-ramp's held-out plans under its null, read at twenty-four apps and continued once with eight more.
    shards += _split("small-planned-onramp", "restated", "small-planned", 6_000, 1_500)
    for family in advice.FAMILIES:
        shards += _split(f"advice-{family}", "restated", "advice", 4_000, 1_000, family=family)
    for drawn in advice.MARGIN_FAMILIES:
        shards += _split(f"advice-margin-{drawn}", "restated", "advice-margin", 4_000, 1_000, family=drawn)
    for several in advice.ARMS_FAMILIES:
        shards += _split(f"advice-arms-{several}", "restated", "advice-arms", 4_000, 1_000, family=several)
    # Some comparisons that lost trials are withheld and not counted, so more are drawn. A cost over forty cases takes some
    # 25 ms, the rest a tenth of that.
    for row, cases in LUCK_ROWS:
        total, each = 64_000 if row in luck.LOST else 40_000, 4_000 if cases > 12 else 32_000
        shards += _split(f"luck-{row}-{cases}", "restated", "luck", total, each, family=row, cases=cases)
    for row, cases in LUCK_RANGES:
        each = 500 if cases > 12 else 2_000
        shards += _split(f"luck-range-{row}-{cases}", "restated", "luck-range", 2_000, each, family=row, cases=cases)
    for row in luck.SHIFTS:
        shards += _split(f"luck-shift-{row}-12", "restated", "luck-shift", 40_000, 20_000, family=row, cases=12)
    for cases, plus, looks in engine.NULL_READS:
        group = f"engine-null-{looks}-{cases}-{plus}"
        shards += _split(group, "restated", "engine-null", 10_000, 5_000, cases=cases, plus=plus, looks=looks)
    for control, contrast, rate, looks in engine.NULL_UNPAIRED:
        shards += _split(
            f"engine-unpaired-{looks}-{control}-{contrast}-{rate}",
            "restated",
            "engine-unpaired",
            4_000,
            1_000,
            cases=(control, contrast),
            rate=rate,
            looks=looks,
        )
    for flow, (_, null, total, each) in EQUIVALENT.items():
        shards += _split(f"eq-{flow}", "product", "equivalence", total, each, flow=flow, null=null)
    for latency, (tag, stop, k, launches, total) in WATCHED.items():
        shards += _split(
            f"quick-drained-{latency}",
            "product",
            "quick-watched",
            total,
            25,
            tag=tag,
            latency=latency,
            stop=stop,
            k=k,
            launches=launches,
        )
    for reading, law, grader, stop in engine.SIMULATED:
        drains = stop == "drain"
        shards += _split(
            f"engine-{stop}-{reading}-{law}-{grader}",
            "product",
            "engine-drained" if drains else "engine-counted",
            DRAINED if drains else CUT,
            50,
            reading=reading,
            law=law,
            grader=grader,
            stop=stop,
        )
    shards += _split("engine-declared-pass", "product", "engine-declared-pass", engine.PASS_REPLICATES, 200)
    for held in claim_loss.ROWS:
        shards += _split(f"claim-loss-{held}", "product", "claim-loss", claim_loss.NULL_DRAWS, 200, row=held)
    for read in claim_read.COUNTED:
        shards += _split(f"claim-read-{read}", "product", "claim-read", claim_read.ROWS[read].draws, 100, row=read)
    return shards


#: Every shard of every claim group.
SHARDS: tuple[Shard, ...] = tuple(_shards())


def _counts(n: int, hits: int = 0, **more: int) -> dict[str, int]:
    return {"n": n, "hits": hits, **more}


def _planned(tag: str) -> list[quick.Read]:
    """One on-ramp newcomer's planned comparison, restated."""
    return quick.small_continued(
        "onramp", tag, start=quick.PLANNED_START, reads=quick.PLANNED_READS, add=quick.PLANNED_ADD
    )


def _planned_tag(index: int) -> str:
    """The on-ramp's newcomers are named by the blocks of 150 their claim was first counted in."""
    return f"planned-onramp-{index // 150}-{index % 150}"


def run_restated(shard: Shard) -> dict[str, int]:
    """Run one restated shard: pure arithmetic over seeded values, no ``Eval.run``."""
    args = shard.args
    indices = range(args["start"], args["start"] + args["count"])
    if shard.job in ("campaign", "limit", "quick-bet"):
        return shown.count(args["kind"], args["name"], indices)
    if shard.job == "small-planned":
        return _counts(len(indices), sum(quick.came_to(_planned(_planned_tag(index))).separated for index in indices))
    if shard.job == "advice":
        return advice.count(args["family"], indices)
    if shard.job == "advice-margin":
        return advice.count_of(advice.margin_advised, args["family"], indices)
    if shard.job == "advice-arms":
        return advice.count_of(advice.arms_advised, args["family"], indices)
    if shard.job in ("luck", "luck-range", "luck-shift"):
        counted = {"luck": luck.count, "luck-range": luck.count_ranges, "luck-shift": luck.count_shifted}[shard.job]
        return counted(args["family"], args["cases"], indices)
    if shard.job == "engine-null":
        cases, plus, looks = args["cases"], args["plus"], args["looks"]
        tag = f"engine-null-{looks}-{cases}-{plus}"
        return _counts(
            len(indices), sum(engine.null_reads_separate(f"{tag}-{index}", cases, plus, looks) for index in indices)
        )
    if shard.job == "engine-unpaired":
        (control, contrast), rate, looks = args["cases"], args["rate"], args["looks"]
        tag = f"engine-unpaired-{looks}-{control}-{contrast}-{rate}"
        return _counts(
            len(indices),
            sum(
                engine.unpaired_null_separates(f"{tag}-{index}", (control, contrast), rate, looks) for index in indices
            ),
        )
    raise ValueError(f"shard {shard.id} runs through the product, not restated")


async def run_product(shard: Shard) -> dict[str, int]:
    """Run one product shard: through ``Eval.run`` or the engine's operator path. A shard holding an exact claim fails
    at the first newcomer or comparison that breaks it, saying where."""
    args = shard.args
    indices = range(args["start"], args["start"] + args["count"])
    if shard.job == "equivalence":
        return await _equivalence(args["flow"], args["null"], indices)
    if shard.job == "quick-watched":
        for index in indices:
            seen = await quick.watched(
                f"{args['tag']}-{index}",
                latency=args["latency"],
                stop=args["stop"],
                k=args["k"],
                cut_share=0.0,
                launches=args["launches"],
            )
            broke = quick.drained_held(seen)
            assert broke is None, f"{shard.id} newcomer {index}: {broke}"
        return _counts(len(indices), held=len(indices))
    if shard.job == "engine-drained":
        for index in indices:
            tag = engine.comparison_tag("engine", args["reading"], args["law"], args["grader"], "drain", index)
            outcome = await engine.one_comparison(tag, args["reading"], args["law"], args["grader"], "drain")
            broke = engine.drained_as_uninterrupted(outcome)
            assert broke is None, f"{shard.id} comparison {index}: {broke}"
        return _counts(len(indices), held=len(indices))
    if shard.job == "engine-counted":
        separated, _ = await engine.simulate(
            args["reading"], args["law"], args["grader"], args["stop"], len(indices), "engine", start=indices.start
        )
        return _counts(len(indices), separated)
    if shard.job == "engine-declared-pass":
        parted = await asyncio.to_thread(
            lambda: [engine.declared_pass_separates(f"engine-declared-pass-{index}") for index in indices]
        )
        return _counts(len(indices), sum(parted))
    if shard.job == "claim-loss":
        withheld = await asyncio.to_thread(lambda: [claim_loss.withheld(args["row"], index) for index in indices])
        return _counts(len(indices), sum(withheld))
    if shard.job == "claim-read":
        outcomes = await asyncio.to_thread(lambda: [claim_read.one(args["row"], index) for index in indices])
        return _counts(
            len(outcomes),
            sum(outcome.leaned for outcome in outcomes),
            low=sum(outcome.low_missed for outcome in outcomes),
            high=sum(outcome.high_missed for outcome in outcomes),
            arm_low=sum(outcome.arm_low_missed for outcome in outcomes),
            arm_high=sum(outcome.arm_high_missed for outcome in outcomes),
        )
    raise ValueError(f"shard {shard.id} is restated, not run through the product")


async def _equivalence(flow: str, null: quick.Null, indices: Sequence[int]) -> dict[str, int]:
    """Read each newcomer of ``flow`` through ``Eval.run`` and restated; fail at the first whose reads part."""
    asks = cast("quick.Asks", {"small-gate": "gate", "small-late": "late"}.get(flow, "question"))
    for index in indices:
        if flow == "small-planned":
            tag = _planned_tag(index)
            product = await quick.small_continued_product(
                null, tag, start=quick.PLANNED_START, reads=quick.PLANNED_READS, add=quick.PLANNED_ADD
            )
            restated = _planned(tag)
        else:
            tag = f"{asks}-{index}"
            product = await quick.small_continued_product(null, tag, asks)
            restated = quick.small_continued(null, tag, asks)
        parted = quick.same_reads(product, restated)
        assert parted is None, f"{flow} {tag}: {parted}"
    return _counts(len(indices), held=len(indices))


async def run(shard: Shard) -> dict[str, int]:
    """Run one shard, restated or through the product, inside a running event loop: the pool's test of each shard."""
    if shard.through == "restated":
        return await asyncio.to_thread(run_restated, shard)
    return await run_product(shard)


def run_shard(shard: Shard) -> dict[str, int]:
    """Run one shard in this process with an event loop of its own: each worker of the command's ``--local``."""
    return asyncio.run(run(shard))


# --- the claims ------------------------------------------------------------------------------------------------------

#: How a claim's count is held to its target:
#:
#: - ``at_most``: a promise. The Clopper-Pearson 95% upper bound on the rate is at most the target;
#: - ``states``: a figure the text gives. The 95% bounds reach a rate that prints as it does (:func:`printing_as`);
#: - ``every``: every newcomer or comparison held the exact property (``held`` equals ``n``).
Test = Literal["at_most", "states", "every"]


class Said(NamedTuple):
    """The words of a sentence a claim holds.

    :ivar where: The file they stand in, under ``packages/evals``.
    :ivar words: Enough of the sentence to find it by, as the file prints it but for where its lines break, with the figure a
        claim that ``states`` one holds.
    """

    where: str
    words: str


@dataclass(frozen=True)
class Claim:
    """One certified claim: its id, what it says, the shard group that counts it and the field it counts, how the
    count is held to the target, its seeds, the sentences it is here for, and, where it ``states`` a figure, that figure as
    they print it."""

    id: str
    says: str
    group: str
    field: str
    test: Test
    target: float
    seeds: str
    said: tuple[Said, ...]
    prints: str = ""


def printing_as(figure: str) -> tuple[float, float]:
    """The lowest and the highest rate a percentage as printed stands for: ``7.1%`` is 0.0705 to 0.0715."""
    digits = figure.removesuffix("%")
    half = 0.5 * 10.0 ** -len(digits.partition(".")[2])
    return (float(digits) - half) / 100, (float(digits) + half) / 100


_MEASURING = "docs/measuring-soundly.md"
_READING = "docs/reading-reports.md"
_PROBLEMS = "docs/open-problems.md"
_SERVING = "docs/serving.md"
_CONCEPTS = "docs/concepts.md"

_PROMISE = Said(_MEASURING, "if the versions behave alike, at most 1 campaign in 20 shows any gap.")
_EVER = Said(_READING, "Chance alone brings it to 10 at most one time in ten and to 20 at most one time in twenty")
_GATE = Said(_SERVING, "On a pass or fail question, at most 2.5% of the time over all the candidates, however often")
_ADVICE = Said(_CONCEPTS, "the advice says switch at most one time in three, or one time in ten for a switch declared")
_FAIRLY = Said(_READING, "reads fairly at any size, a handful of cases included, and may be read after every case")

_BY_GROUP: Final[Mapping[str, Counted]] = {one.group: one for one in COUNTED}


def _of(one: Counted) -> str:
    """Where a design's draws come from."""
    return f"shown_nulls, {one.kind} {one.name}, draws 0-{one.draws - 1}"


def _promised(name: str, says: str, group: str, field_name: str, most: float, *said: Said) -> Claim:
    """A claim on a promise, counted on a design of ``shown_nulls.py``."""
    return Claim(name, says, group, field_name, "at_most", most, _of(_BY_GROUP[group]), said)


def _stated(name: str, says: str, group: str, field_name: str, prints: str, *said: Said) -> Claim:
    """A claim on a figure the text states, counted on a design of ``shown_nulls.py``."""
    target = float(prints.removesuffix("%")) / 100
    return Claim(name, says, group, field_name, "states", target, _of(_BY_GROUP[group]), said, prints)


def _campaign_claims() -> list[Claim]:
    """Whether a gap is shown on a campaign."""
    claims = [
        _promised(
            f"shown.alike.{size}",
            f"Of campaigns whose versions behave alike ({shown.CAMPAIGNS[f'alike.{size}'].says}), read once under a plan of "
            "one look, at most 5% call anything.",
            f"campaign-alike.{size}",
            "called",
            SIGNIFICANCE_ALPHA,
            _PROMISE,
        )
        for size in ("10x1", "20x6", "40x3", "100x10", "mixed")
    ]
    claims += [
        _promised(
            f"shown.choice.{size}",
            "Of campaigns that name no control and whose three versions behave alike "
            f"({shown.CAMPAIGNS[f'choice.{size}'].says}), read once under a plan of one look, at most 5% put any version "
            "ahead.",
            f"campaign-choice.{size}",
            "called",
            SIGNIFICANCE_ALPHA,
            _PROMISE,
        )
        for size in ("20x6", "7x1")
    ]
    claims += [
        _promised(
            f"shown.no-plan.{value}",
            f"Of campaigns whose versions behave alike, decided on {shown.CAMPAIGNS[f'read.{value}'].says}, with no plan and "
            "read after every five cases to a hundred and twenty, at most 5% call anything at any of the 24 reads.",
            f"campaign-read.{value}",
            "called",
            SIGNIFICANCE_ALPHA,
            Said(_MEASURING, "With none declared, read as often as you like"),
        )
        for value in ("pass", "score", "cost")
    ]
    for rows, prints, words in (
        (1, "95%", "in 95% of campaigns that decide on one comparison"),
        (5, "80%", "80% on five"),
        (9, "73%", "73% on nine"),
    ):
        claims.append(
            _stated(
                f"shown.finds.{rows}",
                "Twenty cases run six times each find a fall from 60% to 36% this often in a campaign decided on "
                f"{shown.CAMPAIGNS[f'drop.{rows}'].says}, where the rest behave alike and a case's own rate sits 15 points "
                "either side of its version's.",
                f"campaign-drop.{rows}",
                "found",
                prints,
                Said(_MEASURING, words),
                *([Said("docs/design.md", "from 95% to 80% at five comparisons")] if rows < 9 else []),
            )
        )
    claims.append(
        Claim(
            "shown.interval",
            "The interval beside a call leaves zero out exactly where the row is called, on every row of a campaign decided "
            "on five comparisons, one of them a true fall.",
            "interval-drop.5",
            "held",
            "every",
            1.0,
            _of(_BY_GROUP["interval-drop.5"]),
            (Said(_MEASURING, "so it leaves out zero exactly where the row is called"),),
        )
    )
    for size, prints, words in (
        ("20", "4.3%", "in 4.3% of campaigns whose versions behave alike at twenty cases run six times"),
        ("60", "5.5%", "in 5.5%"),
    ):
        claims.append(
            _stated(
                f"shown.added.{size}",
                f"Nine aspects added one at a time with no plan, {shown.CAMPAIGNS[f'added.{size}'].says} on each and the "
                "campaign read after each, call something this often where the versions behave alike.",
                f"campaign-added.{size}",
                "called",
                prints,
                Said(_PROBLEMS, words),
            )
        )
    claims.append(
        _promised(
            "shown.added.at-most",
            "Those campaigns call something no more often than the page says they may.",
            "campaign-added.60",
            "called",
            shown.NINE_ADDED_AT_MOST,
            Said(_PROBLEMS, "7.1% after nine added one at a time and read once each"),
        )
    )
    for brought in shown.BROUGHT:
        claims.append(
            _promised(
                f"shown.later-aspect.{brought}",
                "A campaign of two aspects whose versions behave alike, two deciding readings counted on each until the second "
                f"brings {brought}, calls something no more often than its page says it may.",
                "foreseen-foreseen",
                f"brought{brought}",
                shown.foreseen_at_most(brought),
                Said(_PROBLEMS, "The page states the most it can be: 6% where two were counted on each of two aspects"),
            )
        )
    return claims


def _limit_claims() -> list[Claim]:
    """What the rule does not cover, as the text states it: figures, never promises."""
    claims: list[Claim] = []
    for name, alone, among in (("rare.six", "16%", "2%"), ("rare.ten", "31%", "15%")):
        design = shown.RARE[name]
        for field_name, prints, how in (
            ("alone", alone, "read alone"),
            ("among", among, f"in a campaign decided on it and {design.others} others that behave alike"),
        ):
            claims.append(
                _stated(
                    f"limit.{name}.{field_name}",
                    f"A version that passes as often as the control ({design.rate:.0%}) but fails one kind of case, 1 in 20 "
                    f"of them, outright is shown better this often on {design.cases} cases run {design.repeats} times, "
                    f"{how}.",
                    f"rare-{name}",
                    field_name,
                    prints,
                    Said(_PROBLEMS, f"in {alone} of comparisons read alone and {among} in a campaign decided on nine"),
                )
            )
    for cases, low, high in ((20, "8%", "13%"), (100, "26%", "44%")):
        for end, prints in (("low", low), ("high", high)):
            design_name = f"drift.{cases}.{end}"
            claims.append(
                _stated(
                    f"limit.{design_name}",
                    f"Two copies of a version that scores 3 points apart from one run to the next, passing "
                    f"{shown.DRIFTS[design_name].rate:.0%}, are called apart this often on {cases} cases run six times.",
                    f"drift-{design_name}",
                    "called",
                    prints,
                    Said(
                        _PROBLEMS,
                        f"in {low} to {high} of comparisons at 20 cases" if cases == 20 else f"{low} to {high} at 100",
                    ),
                )
            )
    claims.append(
        _stated(
            "limit.size-from-control",
            "Two versions that behave alike, each case run once, are called apart this often where the candidate runs the "
            "number of cases, from ten to a hundred by tens, at which the control stood furthest from its usual rate.",
            "picked-picked",
            "called",
            "7.7%",
            Said(_PROBLEMS, "In simulation that called two identical versions apart 7.7% of the time"),
        )
    )
    first = "in up to 43% of quick comparisons, where the page promises 5%"
    nineties = "| 90% | all | 12% to 43% | 0% to 5% | 0% to 6% |"
    high_nineties = "| 95% | all | 8% to 27% | 0% to 22% | 0% to 23% |"
    for name, field_name, prints, words in (
        ("lost.90.100x1", "any", "43%", (first, nineties)),
        ("lost.90.100x1", "last", "5%", (nineties,)),
        ("lost.90.100x1", "campaign", "6%", (nineties,)),
        ("lost.95.100x1", "any", "27%", (high_nineties,)),
        ("lost.95.100x1", "last", "22%", (high_nineties,)),
        ("lost.95.40x3", "campaign", "23%", (high_nineties,)),
        ("lost.80.30x1", "campaign", "19%", ("in 19% at 30 cases where both pass 80%",)),
        ("lost.90.60x1", "campaign", "22%", ("in 22% at 60 cases where both pass 90%",)),
    ):
        lost = shown.LOST[name]
        how = {
            "any": "a quick comparison read after every case, at some read",
            "last": "a quick comparison, at its last read",
            "campaign": "a campaign of that one comparison, read once",
        }[field_name]
        claims.append(
            _stated(
                f"limit.{name}.{field_name}",
                f"Two versions that both pass {lost.rate:.0%}, one losing every trial it fails, are called apart this often on "
                f"{lost.cases} cases of {lost.repeats} by {how}.",
                f"lost-{name}",
                field_name,
                prints,
                *(Said(_PROBLEMS, each) for each in words),
            )
        )
    for reads, prints, often in zip(
        shown.FLOOR_READS, ("1.5%", "7.3%", "10.5%"), ("once", "five times", "eight times"), strict=True
    ):
        claims.append(
            _stated(
                f"limit.floor.{reads}",
                f"A version that truly loses exactly a floor's {shown.MARGIN_POINTS:g} points is held by it at some look this "
                f"often, read {often} with no plan, {shown.MARGIN_CASES} cases a look.",
                "margin-margin",
                f"floor{reads}",
                prints,
                Said(_PROBLEMS, f"{prints} of campaigns read {often}"),
                *([Said(_MEASURING, "in 10.5% of simulated campaigns after eight reads")] if reads == 8 else []),
            )
        )
    claims.append(
        _promised(
            "shown.margin.pays-for-its-looks",
            f"A version that truly loses exactly its margin of {shown.MARGIN_POINTS:g} points is shown no worse than it at "
            f"some look in at most 2.5% of campaigns read {shown.MARGIN_LOOKS} times with no plan.",
            "margin-margin",
            "inside",
            SIGNIFICANCE_ALPHA / 2,
            Said(_MEASURING, "It does pay for its reads"),
        )
    )
    return claims


def _quick_claims() -> list[Claim]:
    """Whether a gap is shown on a quick comparison, and how often its gate fails a build."""
    claims: list[Claim] = []
    for name in ("once", "three", "six", "of-three"):
        group, who = f"quick-alike.{name}", shown.QUICK[f"alike.{name}"].says
        for field_name, what, most, said in (
            ("called", "shown apart from the control after some case", SIGNIFICANCE_ALPHA, _EVER),
            ("strong", "ever given strong evidence either way", 1.0 / EVIDENCE_STEPS[1], _EVER),
            ("worse", "shown worse, which fails a build, after some case", SIGNIFICANCE_ALPHA / 2, _GATE),
        ):
            claims.append(
                _promised(
                    f"quick.alike.{name}.{field_name}",
                    f"On a pass or fail question whose versions behave alike ({who}), any version is {what} at most "
                    f"{100 * most:g}% of the time.",
                    group,
                    field_name,
                    most,
                    said,
                )
            )
    for runs, prints, words in (
        (6, "73%", "73% of the time when each ran six times"),
        (3, "38%", "38% at three"),
        (1, "18%", "18% at one"),
    ):
        claims.append(
            _stated(
                f"quick.finds.{runs}",
                f"A fall from 60% to 36% is shown this often by twenty cases, {shown.QUICK[f'drop.{runs}'].says}, where a "
                "case's own rate sits 15 points either side of its version's.",
                f"quick-drop.{runs}",
                "found",
                prints,
                Said(_READING, words),
            )
        )
    for rate, prints, words in (
        (90, "64%", "in 64% of comparisons where v1 passes 90%"),
        (60, "20%", "in 20% where it passes 60%"),
    ):
        claims.append(
            _stated(
                f"quick.small.{rate}",
                f"On cases run once, {shown.QUICK[f'small.{rate}'].says} is shown this often by 1,000 cases.",
                f"quick-small.{rate}",
                "found",
                prints,
                Said(_READING, words),
            )
        )
    for name in ("36", "85", "90", "of-three"):
        claims.append(
            _promised(
                f"quick.interval.{name}",
                f"Read after every case to a hundred ({shown.QUICK[f'interval.{name}'].says}), the interval leaves some true "
                "gap out at any read at most 5% of the time.",
                f"quick-interval-interval.{name}",
                "missed",
                SIGNIFICANCE_ALPHA,
                Said(_READING, "The interval holds every gap no read so far has ruled out"),
            )
        )
    low, high = shown.GATE_CASES
    table = (
        "| once | up to 1.3% | up to 1.2% | up to 1.0% |",
        "| again after every 4 cases | up to 5.5% | up to 5.1% | up to 4.4% |",
        "| again after every case | up to 6.7% | up to 6.5% | up to 5.6% |",
    )
    for name, cells in (("gate.2", ("1.2%", "5.1%", "6.5%")), ("gate.3", ("1.0%", "4.4%", "5.6%"))):
        rows = (("once", "once"), ("every4", "again after every 4 cases"), ("every1", "again after every case"))
        for (field_name, often), row, prints in zip(rows, table, cells, strict=True):
            claims.append(
                _stated(
                    f"quick.{name}.{field_name}",
                    f"A build of {shown.GATES[name].candidates} candidates no different from the control, on a score at one end "
                    f"of its range or the other over {low} to {high} cases run once, fails on strong evidence that one is "
                    f"worse this often, read {often}"
                    + (
                        f" (at {shown.GATES[name].once} cases, where it fails most often)."
                        if field_name == "once"
                        else "."
                    ),
                    f"gate-{name}",
                    field_name,
                    prints,
                    Said(_SERVING, row),
                )
            )
    for side, end in (("low", "its lower end above the true gap"), ("high", "its upper end below it")):
        claims.append(
            _promised(
                f"quick.score-interval.{side}",
                f"A score's interval, read at {', '.join(map(str, shown.SCORE_READS))} cases of skewed changes, misses with "
                f"{end} at some read at most 5% of the time.",
                "score-interval-score-interval",
                side,
                SIGNIFICANCE_ALPHA,
                Said(_READING, "is read at 90%, each end a 95% bound on its own side"),
            )
        )
    return claims


def _advice_claims() -> list[Claim]:
    """How often the advice says switch to a candidate that is not better."""
    claims: list[Claim] = []
    counted = [
        *(
            (f"advice.no-better.{family}", f"advice-{family}", f"no better than the control ({family})", ())
            for family in advice.FAMILIES
        ),
        *(
            (
                f"advice.margin.{drawn}",
                f"advice-margin-{drawn}",
                f"worse by exactly the question's margin, {advice.MARGIN:g} of the reading's range ({drawn})",
                (),
            )
            for drawn in advice.MARGIN_FAMILIES
        ),
        *(
            (
                f"advice.arms.{several}",
                f"advice-arms-{several}",
                f"one of {advice.ARMS} no better than the control ({several}), each bar times the candidates",
                (Said(_CONCEPTS, "With several candidates every bar is multiplied by their number"),),
            )
            for several in advice.ARMS_FAMILIES
        ),
    ]
    for name, group, who, more in counted:
        for undo, bar in ADVICE_BARS.items():
            claims.append(
                Claim(
                    f"{name}.{undo}.every-look",
                    f"Where the candidate is {who} and the switch {undo} to undo, the advice, read after every case from the "
                    f"second to {advice.HORIZON}, ever says switch at most one time in {bar:g}.",
                    group,
                    f"ever{bar:g}",
                    "at_most",
                    1.0 / bar,
                    f"{group}-<index>, 0-3999",
                    (_ADVICE, *more),
                )
            )
    return claims


#: How far above the level it states (10%, then 5%) the luck figure's 95% upper bound may sit where the values never tie:
#: a sign-flip's size is its level by construction and is reached where nothing ties, so no draw count could put the bound
#: under it. At 40,000 draws a true 10% clears 11% and a true 5% clears 5.5% almost surely; a true 12%, or 6%, almost never.
#: Where the values tie (a share, a score) the rate falls short of the level, and is held to the level itself.
LUCK_TOLERANCE = 0.01
LUCK_SHOWN_TOLERANCE = 0.005


def _luck_claims() -> list[Claim]:
    """The luck beside a lead: its rate at each edge a page's word turns on, and the range beside it."""
    claims: list[Claim] = []
    for row, cases in LUCK_ROWS:
        untied, lost = row in luck.UNTIED, row in luck.LOST
        shown_at = "A pass/fail gap is shown better or worse at 5% or less."
        likely_at = "From 5 to 10% it is `likely better, not shown`, over 10% it could be chance."
        for field_name, edge, tolerance, told, words in (
            ("shown", luck.SHOWN_EDGE, LUCK_SHOWN_TOLERANCE, "half a point", shown_at),
            ("likely", luck.LIKELY_EDGE, LUCK_TOLERANCE, "one point", likely_at),
        ):
            claims.append(
                Claim(
                    f"luck.{row}.{cases}.{field_name}",
                    f"Between two identical arms paired over {cases} cases ({luck.FAMILIES[row]})"
                    + (", counted only where the figure is shown" if lost else "")
                    + f", the luck figure reads {edge:.0%} or less at most {edge:.0%} of the time"
                    + (f", within a tolerance of {told}." if untied else "."),
                    f"luck-{row}-{cases}",
                    field_name,
                    "at_most",
                    edge + tolerance if untied else edge,
                    f"luck-{row}-{cases}-<index>, 0-{63_999 if lost else 39_999}, on luck.luck_p"
                    + (", those luck.luck_misled withholds left out" if lost else ""),
                    (
                        Said(_READING, "Two identical versions would differ this much 2% of the time."),
                        Said(_READING, words),
                    ),
                )
            )
    size = Said(
        _READING, "beside it is how big the change could be, and leaves out zero exactly where the change is shown"
    )
    for row, cases in LUCK_RANGES:
        claims.append(
            Claim(
                f"luck.range.{row}.{cases}.agrees",
                f"Between two identical arms paired over {cases} cases ({luck.FAMILIES[row]}), the likely range at 95% and "
                "at 90% leaves zero out exactly where the luck beside it is 5% or less, and 10% or less.",
                f"luck-range-{row}-{cases}",
                "held",
                "every",
                1.0,
                f"luck-{row}-{cases}-<index>, 0-1999, on luck.luck_p and luck.luck_range",
                (size,),
            )
        )
    for row, shift in luck.SHIFTS.items():
        untied = row in luck.UNTIED
        claims.append(
            Claim(
                f"luck.range.{row}.12.misses-a-shift",
                f"Where two arms paired over 12 cases ({luck.FAMILIES[row]}) are identical but for one amount added to every "
                f"case's value ({shift:.3g}), the likely range at 90% leaves that amount out at most "
                f"{luck.LIKELY_EDGE:.0%} of the time"
                + (", within a tolerance of one point." if untied else ".")
                + " A change that differs by case is not claimed.",
                f"luck-shift-{row}-12",
                "missed",
                "at_most",
                luck.LIKELY_EDGE + LUCK_TOLERANCE if untied else luck.LIKELY_EDGE,
                f"luck-{row}-12-<index>, 0-39999, on luck.luck_range",
                (size,),
            )
        )
    return claims


def _eval_claims() -> list[Claim]:
    """What holds the quick path itself to the counts above."""
    claims = [
        Claim(
            "small-n.planned.onramp.separates",
            "Under the onramp null a question's primary read at twenty-four cases and, where it does not separate, "
            "continued once with eight more (the on-ramp's held-out plans: apps as cases, three trials each), separates "
            "at most α.",
            "small-planned-onramp",
            "hits",
            "at_most",
            SIGNIFICANCE_ALPHA,
            "planned-onramp-<block>-<index>, blocks 0-39 of 150, restated",
            (
                Said(
                    "onramp/README.md",
                    "Its error rate for the held-out plans' shape (24 apps, then 8) is the certified claim",
                ),
            ),
        )
    ]
    claims += [
        Claim(
            f"restated-as-product.{flow}",
            f"Through Eval.run, {said} reads exactly as the bet alone reads the same seeded answers: every reading's luck "
            "and evidence to float rounding, its decision and its interval.",
            f"eq-{flow}",
            "held",
            "every",
            1.0,
            f"the first {total} of its newcomers",
            (_FAIRLY,),
        )
        for flow, (said, _, total, _) in EQUIVALENT.items()
    ]
    claims += [
        Claim(
            f"watched.drained.{latency}",
            f"Watchers whose arms are {latency}, every stop drained, through Eval.run: every reading is the bet over the "
            "longest complete prefix of the committed order, no cell draws twice, and a gap is shown only where the bet over "
            "the whole committed path shows it.",
            f"quick-drained-{latency}",
            "held",
            "every",
            1.0,
            f"{tag}-<index>, 0-{total - 1}, through the product",
            (Said(_SERVING, "The first Ctrl+C lets the cases in flight finish"),),
        )
        for latency, (tag, _, _, _, total) in WATCHED.items()
    ]
    return claims


def _engine_claims() -> list[Claim]:
    """The engine's own readings: the bounded test at a size no table enumerates, and a campaign that was interrupted."""
    claims: list[Claim] = []
    by_simulation = Said(
        _READING, "from 10 to 100 pairs (6 to 96 a side unpaired) the rate is certified by seeded simulation"
    )
    ties = {0.05: "rarely discordant", 0.25: "two fair coins", 0.5: "never tied"}
    for cases, plus, looks in engine.NULL_READS:
        claims.append(
            Claim(
                f"engine.null.{looks}.{cases}.{plus}",
                f"{cases} pass/fail pairs of two versions that pass alike ({ties[plus]}: each alone right {plus:.0%} of the "
                f"time), read {_looks(looks)} by the bounded test, separate at most α.",
                f"engine-null-{looks}-{cases}-{plus}",
                "hits",
                "at_most",
                SIGNIFICANCE_ALPHA,
                f"engine-null-{looks}-{cases}-{plus}-<index>, 0-9999, over the product's p",
                (by_simulation,),
            )
        )
    for control, contrast, rate, looks in engine.NULL_UNPAIRED:
        claims.append(
            Claim(
                f"engine.null.unpaired.{looks}.{control}-{contrast}.{rate}",
                f"Two unpaired arms of {control} and {contrast} pass/fail cases, each passing {rate:.0%} of the time, read "
                f"{_looks(looks)} by the unpaired bounded test, separate at most α.",
                f"engine-unpaired-{looks}-{control}-{contrast}-{rate}",
                "hits",
                "at_most",
                SIGNIFICANCE_ALPHA,
                f"engine-unpaired-{looks}-{control}-{contrast}-{rate}-<index>, 0-3999, over the product's p",
                (by_simulation,),
            )
        )
    claims.append(
        Claim(
            "engine.declared-pass.separates",
            f"Through the engine's bundle, two identical arms of {engine.FIXED_CASES} cases whose aspect declares a pass of "
            "one check, of the two each trial is graded on, and is decided on that pass alone, separate at most α.",
            "engine-declared-pass",
            "hits",
            "at_most",
            SIGNIFICANCE_ALPHA,
            f"engine-declared-pass-<index>, 0-{engine.PASS_REPLICATES - 1}, through the bundle",
            (_PROMISE,),
        )
    )
    for reading, law, grader, stop in engine.SIMULATED:
        how = "at a fixed count of 40" if reading == "fixed" else "over a plan of three looks"
        group, seeds = f"engine-{stop}-{reading}-{law}-{grader}", f"engine-{reading}-{law}-{grader}-{stop}-<index>"
        if stop == "drain":
            claims.append(
                Claim(
                    f"engine.drain.{reading}.{law}.{grader}",
                    f"An engine comparison of two versions that pass alike ({law}, {grader}), read {how}, whose interrupts "
                    "drain draws every cell once and separates exactly where the uninterrupted reading of its first draws "
                    "does.",
                    group,
                    "held",
                    "every",
                    1.0,
                    f"{seeds}, 0-{DRAINED - 1}, through the engine",
                    (Said(_SERVING, "it ends as an uninterrupted run would have"),),
                )
            )
            continue
        claims.append(
            Claim(
                f"engine.{stop}.{reading}.{law}.{grader}.separates",
                f"An engine comparison of two versions that pass alike ({law}, {grader}), read {how}, three of ten interrupts "
                "cut by a second, separates at most α, though the cells cut run again.",
                group,
                "hits",
                "at_most",
                SIGNIFICANCE_ALPHA,
                f"{seeds}, 0-{CUT - 1}, through the engine",
                (Said(_SERVING, "a cell a cancel cut short"), _PROMISE),
            )
        )
    return claims


def _looks(looks: int) -> str:
    return "at a fixed count, at α" if looks == 1 else f"over {looks} looks, each at α/{looks}, stopping at the first"


#: How far above the level it states the rate of a claim instrument's own reading may sit, on the 95% upper bound. Each
#: test's size is its level by construction and is reached, or nearly, so no draw count could put the bound under it. A row
#: certifies instead that the implementation errs no further: at four thousand draws a true 5% clears this margin and a true
#: 7% does not.
CLAIM_TOLERANCE = 0.01


def _instrument_claims() -> list[Claim]:
    """What a claims judge's readings promise: when they are withheld, and how they stand to people's."""
    claims: list[Claim] = []
    for row, held in claim_loss.ROWS.items():
        claims.append(
            Claim(
                f"claim-loss.{row}",
                f"Under equal claim loss ({_claim_loss_words(row)}) at {len(held.losses)} arms, {held.cases} cases of "
                f"{held.repeats} repeat{'s' if held.repeats > 1 else ''}, one test across every arm withholds a claim "
                f"reading not more than {CLAIM_TOLERANCE:.0%} above α.",
                f"claim-loss-{row}",
                "hits",
                "at_most",
                SIGNIFICANCE_ALPHA + CLAIM_TOLERANCE,
                f"claim-loss-{row}-<index>, 0-{claim_loss.NULL_DRAWS - 1}, through the bundle's judged measures",
                (
                    Said(
                        "docs/judges-and-calibration.md",
                        "arms losing cells at shares that differ beyond chance withhold the rate, as a claim reading is",
                    ),
                ),
            )
        )
    schema = "src/threetears/evals/schema/claim_read.py"
    ends = Said(schema, "the lower end one-sided 95%, the upper one-sided 97.5%")
    for row in claim_read.COUNTED:
        drawn = claim_read.ROWS[row]
        arms = len(drawn.arms)
        who = (
            f"{arms} arms alike"
            if row.startswith("equal")
            else f"{arms} arms whose verdict mixes, base rates and cell sizes differ sharply, the instrument fair, on "
            f"{'groundedness under the draw by truth verdict' if drawn.question == 'grounded' else 'truth'}"
        )
        read: list[tuple[str, str, float, str, Said]] = [
            ("lower", "low", 0.05, "kappa's one-sided 95% lower end sits above the campaign's own kappa", ends),
            ("upper", "high", 0.025, "kappa's one-sided 97.5% upper end falls short of the campaign's own kappa", ends),
            (
                "lean",
                "hits",
                SIGNIFICANCE_ALPHA,
                "the one lean test across every arm reads a lean",
                Said(schema, "The test across arms of a lean on recall and the false-fail rate"),
            ),
        ]
        if row.startswith("equal"):
            recall = "the instrument's recall on that arm"
            read += [
                ("arm-lower", "arm_low", 0.05, f"an arm's recall's lower end sits above {recall}", ends),
                ("arm-upper", "arm_high", 0.025, f"an arm's recall's upper end falls short of {recall}", ends),
            ]
        for name, field_name, level, what, said in read:
            claims.append(
                Claim(
                    f"claim-read.{row}.{name}",
                    f"At {who}, {drawn.planned} labels and at most two claims a cell, {what} at most "
                    f"{100 * (level + CLAIM_TOLERANCE):g}% of the time: its nominal {100 * level:g}%, within a tolerance of one "
                    "point.",
                    f"claim-read-{row}",
                    field_name,
                    "at_most",
                    level + CLAIM_TOLERANCE,
                    f"claim-read-{row}-<index>, 0-{drawn.draws - 1}, through draw_claim_read and its reading",
                    (said,),
                )
            )
    return claims


def _claim_loss_words(row: str) -> str:
    """How a claim-loss row's equal loss reads in its claim: its name, or, for a row that loses many cells, its share
    and how many cells a draw loses."""
    if row.startswith("many-20"):
        return "20% of cells, about 64 lost a draw, in strata of eight"
    if row.startswith("sparse-clustered"):
        return "two fifths of the cases carrying most of it, about 65 lost a draw, in strata of one cell an arm"
    return row.split(".")[0]


#: Every certified claim.
CLAIMS: tuple[Claim, ...] = (
    *_campaign_claims(),
    *_limit_claims(),
    *_quick_claims(),
    *_advice_claims(),
    *_luck_claims(),
    *_eval_claims(),
    *_engine_claims(),
    *_instrument_claims(),
)


@dataclass(frozen=True)
class Verdict:
    """A claim's count read against its target: the bounds, the figure the test reads, and whether it holds."""

    bounds: tuple[float, float]
    figure: float
    holds: bool


def judge(claim: Claim, count: int, replicates: int) -> Verdict:
    """Read ``count`` of ``replicates`` against ``claim``'s target, as :data:`Test` says."""
    interval = exact_rate_interval(count, replicates)
    if interval is None:
        return Verdict((0.0, 1.0), math.nan, False)
    low, high = interval
    if claim.test == "at_most":
        return Verdict(interval, high, high <= claim.target)
    share = count / replicates
    if claim.test == "states":
        least, most = printing_as(claim.prints)
        return Verdict(interval, share, low <= most and high >= least)
    return Verdict(interval, share, count == replicates)


def chosen(jobs: Sequence[str]) -> tuple[tuple[Shard, ...], tuple[Claim, ...]]:
    """The shards that run the ``jobs`` named (:attr:`Shard.job`) and the claims they count, each in the order
    stated here. A group's shards all run one job, so a claim is counted by the shards chosen in full or not at all.

    :raises ValueError: A name that is no shard's job, which would otherwise choose nothing and read as nothing failing.
    """
    unknown = sorted(set(jobs) - {shard.job for shard in SHARDS})
    if unknown:
        known = ", ".join(sorted({shard.job for shard in SHARDS}))
        raise ValueError(f"no shard runs {', '.join(unknown)}; the jobs are {known}")
    shards = tuple(shard for shard in SHARDS if shard.job in jobs)
    groups = {shard.group for shard in shards}
    return shards, tuple(claim for claim in CLAIMS if claim.group in groups)


def tally(results: Mapping[str, Mapping[str, int]], claims: Sequence[Claim] = CLAIMS) -> dict[str, tuple[int, int]]:
    """Each of ``claims``' (count, replicates), summed over its group's shards' ``results`` (by shard id). A shard with
    no result, or a result without the field a claim counts or without ``n``, is refused by name: a count read as 0
    would move the claim."""
    out: dict[str, tuple[int, int]] = {}
    for claim in claims:
        shards = [shard for shard in SHARDS if shard.group == claim.group]
        missing = [shard.id for shard in shards if shard.id not in results]
        if missing:
            raise KeyError(f"claim {claim.id} has no result for shards {missing}")
        short = [
            f"{shard.id} ({field})"
            for shard in shards
            for field in dict.fromkeys((claim.field, "n"))
            if field not in results[shard.id]
        ]
        if short:
            raise KeyError(f"claim {claim.id} has no count for {', '.join(short)}")
        out[claim.id] = (
            sum(int(results[shard.id][claim.field]) for shard in shards),
            sum(int(results[shard.id]["n"]) for shard in shards),
        )
    return out


def verdicts(results: Mapping[str, Mapping[str, int]], claims: Sequence[Claim] = CLAIMS) -> list[dict[str, Any]]:
    """Each of ``claims`` read against its target: its count over ``results``, its bounds, whether it holds, its
    seeds and the sentences it holds."""
    counted = tally(results, claims)
    entries = []
    for claim in claims:
        count, replicates = counted[claim.id]
        verdict = judge(claim, count, replicates)
        entries.append(
            {
                "id": claim.id,
                "says": claim.says,
                "test": claim.test,
                "target": claim.target,
                "count": count,
                "replicates": replicates,
                "bounds": list(verdict.bounds),
                "figure": verdict.figure,
                "holds": verdict.holds,
                "seeds": claim.seeds,
                "said": [f"{said.where}: {said.words}" for said in claim.said],
            }
        )
    return entries


def run_key() -> str:
    """The key the running certification named its metrics by, or ``unkeyed`` outside one."""
    return RUN_KEY.read_text().strip() if RUN_KEY.exists() else "unkeyed"


#: The most series one ``testament metrics`` call returns (its ``--limit``). A call that returns this many may have cut
#: some off, so the command refuses it rather than read it as complete.
METRICS_PER_CALL = 1000

#: How many shards share one bucket of metric names: under :data:`METRICS_PER_CALL`, so one call per bucket and field
#: reads every shard of the bucket back.
METRIC_BUCKET = 900

_POSITION = {shard.id: index for index, shard in enumerate(SHARDS)}


def _read_by_group() -> dict[str, frozenset[str]]:
    read: dict[str, set[str]] = {}
    for claim in CLAIMS:
        read.setdefault(claim.group, set()).add(claim.field)
    return {group: frozenset(fields) for group, fields in read.items()}


_READ_BY_GROUP = _read_by_group()


def recorded_fields(shard: Shard) -> tuple[str, ...]:
    """The counts a shard records: ``n`` and every field a claim of its group reads (:func:`tally`)."""
    return ("n", *sorted(_READ_BY_GROUP.get(shard.group, frozenset()) - {"n"}))


def metric_bucket(shard: Shard) -> int:
    """The bucket of metric names ``shard`` records its counts under (:data:`METRIC_BUCKET`)."""
    return _POSITION[shard.id] // METRIC_BUCKET


def metric_name(key: str, bucket: int, field_name: str) -> str:
    """The metric a shard of ``bucket`` records one count under, in the certification run keyed ``key``."""
    return f"simcert_{key}_{bucket}_{field_name}"


def shard_by_id(shard_id: str) -> Shard:
    return next(shard for shard in SHARDS if shard.id == shard_id)


__all__ = [
    "CLAIMS",
    "FIELDS",
    "SHARDS",
    "Claim",
    "Said",
    "Shard",
    "judge",
    "METRIC_BUCKET",
    "METRICS_PER_CALL",
    "metric_bucket",
    "metric_name",
    "printing_as",
    "recorded_fields",
    "run_key",
    "run",
    "run_product",
    "run_restated",
    "run_shard",
    "shard_by_id",
    "tally",
]
