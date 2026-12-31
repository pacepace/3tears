"""Which versions a campaign counts on each aspect, settled by what it named and launched, never by a result.

**Why every one counts from the first read** (owner ruling, 2026-12-24: at most 1 campaign in 20 whose versions behave
alike calls anything). A comparison's figure is corrected over every comparison the campaign is decided on. Were only those
holding results counted, the first to finish would be read as if it were the only one asked, and a call made then could be
lost once the rest arrived. So each aspect counts every version the campaign named, before its runs or from one, and every
version it ever launched. One with no result there has a luck of 1: before it runs, and after its run is archived or taken
out. Holm's figure for a comparison only falls as the others' lucks do, so whatever is called while some stand at 1 is
still called at the end.

**Late, under a plan of looks.** A plan spends the 1 in 20 over the looks it names, so nothing is left for a comparison
added once the first could be read. A version or an aspect that came later is called nothing, and is left out, so it moves
no other call. With no plan it joins: each look already leaves the rest for later ones.

- **A version** came in time where it was named, or a run of it launched, before the campaign's first comparison could be
  read. A run of a launch that began before then is no later than its launch, whenever it started. One that had finished by
  then and was put in afterwards came when it was put in, with its results there to see.
- **An aspect** came in time where it was asked or declared, or a run of it launched, before then.

**How often a campaign whose comparisons grow calls anything by luck.** A comparison that joins later was not there to
count against the ones read before it. One joins so in two ways: a version or an aspect is added with no plan; or an aspect
brings more readings than were counted for it while it held none, as a question on cost does where its trials are read on
two costs, and that a plan allows too. A comparison that came when the campaign then held ``n`` is read at one part in ``n``
at least, at every look, so the chance of any wrong call is at most the 1 in 20, times what its looks may have spent of
it, times the sum over additions of the comparisons that came over those held once they had
(:meth:`Counting.over_additions`). Everything counted at the first read adds one; each later addition adds its own part.

**What this cannot see.** A deleted run's version is not recorded, so a version nobody named whose every run was deleted no
longer counts, though its look does. A sweep names none of its versions, and neither does a run put in by hand under no arm.
Archive a run rather than delete it, and its version still counts. An aspect read before is taken to have held all it
holds now, since when each of its readings was first measured is not recorded. So one that gains a reading at a later look
is missed, and only where another aspect's look of the same number came before that one.
"""

from __future__ import annotations

from collections import Counter, defaultdict
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from datetime import datetime
from itertools import combinations
from typing import NamedTuple

from threetears.evals.analysis.bundle.cell_reads import CellKey
from threetears.evals.analysis.bundle.observations import variant_key_of_run
from threetears.evals.kernel.campaign import EvalCampaign
from threetears.evals.kernel.declaration import MembershipChange, resolve_control_arm
from threetears.evals.kernel.host import HostProfile
from threetears.evals.kernel.identity import resolve_variant_identity
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.schema.campaign_upgrade import aware_instant
from threetears.evals.schema.models import EvalRun, replicate_of

__all__ = [
    "AspectVersions",
    "Counting",
    "CountedReadings",
    "VersionRun",
    "count_versions",
    "ordered",
    "ran_apart",
    "trials_unrun",
    "version_runs",
]


def ordered(stamp: str | None) -> datetime | None:
    """A stored time as an aware instant; None where none is stored, and where it cannot be ordered against another."""
    if stamp is None:
        return None
    try:
        return aware_instant(stamp, "a look")
    except ValueError:
        # NOSILENT: an unorderable time dates no look: the caller marks the count a lower bound, and the bundle counts
        # results with no ordered time apart
        return None


class VersionRun(NamedTuple):
    """One run an aspect holds or held, as the counting reads it.

    :ivar id: The run.
    :ivar version: The variant key its results are stamped with; where they are not read, the one its lever map digests to.
    :ivar keyed: The key its lever map digests to.
    :ivar launch: Its launch group, or itself where it was launched alone.
    :ivar launched: When it was created; None where that cannot be ordered.
    :ivar joined: When it first joined the aspect; None where that was never recorded.
    :ivar first: When its first result was scored; None where it holds none.
    :ivar ended: When its last was; None where it holds none.
    :ivar held: Whether the aspect holds it still.
    :ivar archived: Whether it was archived since.
    :ivar unfinished: Whether it has trials to come, or had when it went: running, or stopped and never taken up again.
        One the aspect still reads has none where other runs of its version ran what it left.
    :ivar undated: Whether it may hold results, though when they were scored is not known.
    """

    id: str
    version: str
    keyed: str
    launch: str
    launched: datetime | None
    joined: datetime | None
    first: datetime | None
    ended: datetime | None
    held: bool
    archived: bool
    unfinished: bool
    undated: bool = False

    @property
    def read(self) -> bool:
        """Whether the aspect's figures hold its results."""
        return self.held and not self.archived


def version_runs(
    runs: Iterable[EvalRun],
    results: Mapping[str, Sequence[ResultView]],
    membership: Sequence[MembershipChange],
    *,
    held: Collection[str],
    paused: Collection[str],
    profile: HostProfile,
) -> list[VersionRun]:
    """Every run an aspect holds or held whose document the store still has, with the version each carries.

    A version is the key its results are stamped with, else the key its lever map digests to; a run stamped under an
    earlier identity predicate says which stamped key that is. A second set-up of a version is read by the A/A check alone,
    and a run that left with no result brought nothing: neither is here.

    :param runs: The stored runs: the aspect's members, archived ones among them, and those that have left it.
    :param results: The results read of each; an archived run's or a departed one's may not be.
    :param membership: The aspect's membership record.
    :param held: The members' ids.
    :param paused: The runs a later launch finished, on a comparison taken up again.
    :param profile: The host whose variant map a run that recorded none is read through.
    :return: They, in the runs' order.
    """
    first_joined: dict[str, datetime | None] = {}
    left: dict[str, MembershipChange] = {}
    for change in membership:
        if change.change == "joined":
            first_joined.setdefault(change.run_id, ordered(change.at))
        else:
            left[change.run_id] = change
    first_setups = [run for run in runs if replicate_of(run.apparatus_settings) == 1]
    stamped = {run.id: variant_key_of_run(results.get(run.id, ())) for run in first_setups}
    keyed = {run.id: resolve_variant_identity(run=run, profile=profile).variant_key for run in first_setups}
    known = {keyed[run_id]: key for run_id, key in stamped.items() if key is not None}
    versions = {run_id: stamped[run_id] or known.get(key, key) for run_id, key in keyed.items()}
    reads = {run.id for run in first_setups if run.id in held and not run.archived}
    ran: defaultdict[str, Counter[str]] = defaultdict(Counter)
    for run_id in reads:
        ran[versions[run_id]].update(one.test_case_id for one in results.get(run_id, ()))
    found = []
    for run in first_setups:
        departure = left.get(run.id) if run.id not in held else None
        if departure is not None and departure.empty:
            continue
        scored = [at for one in results.get(run.id, ()) if (at := ordered(one.scored_at)) is not None]
        measured = run.completeness is None or run.completeness.measured_cells > 0
        if not scored and departure is not None and departure.first_result_at is not None:
            scored = [at for at in [ordered(departure.first_result_at)] if at is not None]
        elif not scored and run.archived and measured and run.completed_at is not None:
            # Its results are not read, so it is dated by its end.
            scored = [at for at in [ordered(run.completed_at)] if at is not None]
        found.append(
            VersionRun(
                id=run.id,
                version=versions[run.id],
                keyed=keyed[run.id],
                launch=run.launch_group_id or run.id,
                launched=ordered(run.created_at),
                joined=first_joined.get(run.id),
                first=min(scored, default=None),
                ended=max(scored, default=None),
                held=run.id in held,
                archived=run.archived,
                unfinished=run.status != "completed"
                and run.id not in paused
                and not (run.id in reads and run_elsewhere(run, ran[versions[run.id]])),
                undated=run.archived and measured and not scored and run.status != "pending",
            )
        )
    return found


def run_elsewhere(run: EvalRun, ran: Mapping[str, int]) -> bool:
    """Whether a run that stopped left nothing to run: ``ran`` holds how often its version ran each case, over every run of
    it the aspect reads."""
    stopped = run.status not in ("pending", "running")
    return stopped and all(ran.get(case, 0) >= run.k_runs for case in run.test_case_ids)


def trials_unrun(
    runs: Iterable[EvalRun],
    launched: Iterable[VersionRun],
    results_by_cell: Mapping[CellKey, Sequence[ResultView]],
    *,
    continued: bool,
) -> dict[CellKey, Counter[str]]:
    """The trials a cell's runs planned and hold no result of, by case: a run still going, or stopped short, has not run
    them, and a finished one lost them. What a stopped run left is none where other runs of its version ran it
    (:func:`run_elsewhere`).

    :param runs: The aspect's runs.
    :param launched: The same runs as the counting reads them.
    :param results_by_cell: Each cell's results.
    :param continued: Whether each launch ran only what the ones before it left, as a quick comparison's does: a version's
        runs then planned each case's repeats once between them, and otherwise each run planned its own.
    :return: How many of each case, for each cell short of some; a run's are counted on every cell that holds a result of it.
    """
    counted = {one.id: one for one in launched if one.read}
    together: defaultdict[str, list[EvalRun]] = defaultdict(list)
    for run in runs:
        one = counted.get(run.id)
        if one is not None and (continued or run.status == "completed" or one.unfinished):
            together[one.version if continued else run.id].append(run)
    short: defaultdict[CellKey, Counter[str]] = defaultdict(Counter)
    for members in together.values():
        ids = {run.id for run in members}
        rows = {key: [row for row in held if row.eval_run_id in ids] for key, held in results_by_cell.items()}
        ran = Counter(
            case for case, _ in {(row.test_case_id, row.k_iteration) for held in rows.values() for row in held}
        )
        planned: Counter[str] = Counter()
        for run in members:
            planned |= Counter(dict.fromkeys(run.test_case_ids, run.k_runs))
        version = counted[members[0].id].version
        for key in [key for key, held in rows.items() if held] or [key for key in rows if key[0] == version]:
            short[key] += planned - ran
    return {key: cases for key, cases in short.items() if cases}


def ran_apart(runs: Sequence[VersionRun], control: str | None, versions: Collection[str]) -> bool:
    """Whether some version an aspect compares ran at another time than the one it is read against: no run of the one was
    under way while any of the other was, so what changed between them is in the gap too.

    :param runs: The aspect's runs.
    :param control: The control's variant key; None for a choice, whose every pair is compared.
    :param versions: The versions it counts, the control aside.
    :return: Whether one did; False for a run whose times are not recorded, which says nothing.
    """
    spans: dict[str, list[tuple[datetime, datetime]]] = {}
    for run in runs:
        if run.read and run.launched is not None and run.ended is not None:
            spans.setdefault(run.version, []).append((run.launched, run.ended))
    ran = [version for version in versions if version in spans]
    pairs = combinations(ran, 2) if control is None else [(control, one) for one in ran if control in spans]
    return any(
        all(ended < began or finished < launched for launched, ended in spans[a] for began, finished in spans[b])
        for a, b in pairs
    )


class AspectVersions(NamedTuple):
    """One aspect, as the counting reads it.

    :ivar label: Its label.
    :ivar asked: When it was asked or declared, whichever came first; None where neither is recorded.
    :ivar planned: When a plan of looks in force was declared; None where none is.
    :ivar runs: Its runs.
    """

    label: str
    asked: datetime | None
    planned: datetime | None
    runs: Sequence[VersionRun]


class CountedReadings(NamedTuple):
    """How many comparisons an aspect counts, as the ones a campaign holds are added up over time.

    :ivar over: How many one reading makes over a number of versions.
    :ivar readings: How many readings decide it now.
    :ivar foreseen: How many its declaration foresees.
    :ivar open_ended: Whether its declaration does not name them all, so its first results may bring more. Until then it is
        counted at the larger of what is foreseen and the most any such aspect read by then is decided on.
    :ivar tested: Whether some comparison of its own gives ``readings``.
    """

    over: Callable[[int], int]
    readings: int
    foreseen: int
    open_ended: bool = False
    tested: bool = True


class Counting(NamedTuple):
    """The versions a campaign counts, the control aside, and those that came late to an aspect.

    :ivar versions: Every one named or ever launched: its variant key, or for one declared ahead that no run has joined, its
        label.
    :ivar late: By aspect, the versions called nothing there.
    :ivar came: By aspect, when each version's comparisons came: the later of when the version did and when the aspect did, and
        no earlier than the campaign's first comparison could be read; None where that is not recorded. Empty where none
        could be read.
    :ivar read: By aspect, when its own first comparison could be read; None where none could, or where that is not recorded.
    """

    versions: tuple[str, ...]
    late: Mapping[str, frozenset[str]]
    came: Mapping[str, Mapping[str, datetime | None]] = {}
    read: Mapping[str, datetime | None] = {}

    def on(self, aspect: str) -> tuple[str, ...]:
        """The versions that count on an aspect."""
        return tuple(version for version in self.versions if version not in self.late[aspect])

    def over_additions(self, aspects: Mapping[str, CountedReadings]) -> float | None:
        """The sum, over additions, of the comparisons that came over those the campaign held once they had (the module's
        bound); 1 where all were counted at the first read.

        :param aspects: What decides each aspect.
        :return: It; None where when one came is not recorded.
        """
        if not self.came:
            return 1.0
        came = {aspect: [self.came[aspect][version] for version in self.on(aspect)] for aspect in aspects}
        if any(
            None in each and aspects[aspect].over(len(each)) * aspects[aspect].readings for aspect, each in came.items()
        ):
            return None
        reads = {aspect: self.read[aspect] for aspect, one in aspects.items() if one.open_ended and one.tested}
        if any(at is None and aspects[aspect].readings > aspects[aspect].foreseen for aspect, at in reads.items()):
            return None

        def counted(aspect: str, at: datetime) -> int:
            """How many readings ``aspect`` was counted at then, of those that decide it now."""
            one = aspects[aspect]
            by_then = {name: aspects[name].readings for name, read in reads.items() if read is not None and read <= at}
            if not one.open_ended or aspect in by_then:
                return one.readings
            return min(one.readings, max([one.foreseen, *by_then.values()]))

        held, over = 0, 0.0
        for at in sorted({at for each in (*came.values(), reads.values()) for at in each if at is not None}):
            now = sum(
                aspects[aspect].over(sum(1 for one in each if one and one <= at)) * counted(aspect, at)
                for aspect, each in came.items()
            )
            over += (now - held) / now if now else 0.0
            held = now
        return max(1.0, over)


def count_versions(campaign: EvalCampaign, aspects: Sequence[AspectVersions]) -> Counting:
    """The versions a campaign counts on each aspect (the module's rules).

    :param campaign: The campaign: the versions it names, and when.
    :param aspects: Every aspect of it.
    :return: They.
    """
    # A version whose run left one aspect is the one another aspect holds, whichever of its keys each knows it by.
    known = {run.keyed: run.version for aspect in aspects for run in aspect.runs if run.version != run.keyed}
    aspects = [
        aspect._replace(runs=[run._replace(version=known.get(run.version, run.version)) for run in aspect.runs])
        for aspect in aspects
    ]
    runs = [run for aspect in aspects for run in aspect.runs]
    held = {run.version for run in runs}
    controls = set(resolve_control_arm(campaign.control).variant_keys)
    named: dict[str, datetime | None] = {}
    for arm in campaign.arms:
        if arm.role != "control":
            keys = resolve_control_arm(arm).variant_keys
            named[next((key for key in keys if key in held), keys[0])] = ordered(arm.named_at)
    joined = {arm.label for arm in campaign.arms}
    for planned in campaign.planned_arms:
        if planned.role != "control" and planned.replicate == 1 and planned.label not in joined:
            named[planned.label] = ordered(planned.named_at)
    versions = tuple(dict.fromkeys([*named, *(run.version for run in runs if run.version not in controls)]))
    read = {aspect.label: _first_read(aspect.runs, controls) for aspect in aspects}
    first = _earliest(read.values())
    if first is None:
        return Counting(versions, {aspect.label: frozenset() for aspect in aspects})

    began: dict[str, datetime] = {}
    for run in runs:
        if run.launched is not None:
            began[run.launch] = min(run.launched, began.get(run.launch, run.launched))

    def came(run: VersionRun) -> datetime | None:
        """When a run came: with its launch, or, where it had already ended by the first read or was launched since, when it
        was put in."""
        at = began.get(run.launch)
        put_in = run.joined is not None and run.ended is not None and run.ended <= run.joined
        return run.joined if put_in and (at is None or at > first or (run.ended or at) <= first) else at

    versions_came = {
        version: _earliest([named.get(version), *(came(run) for run in runs if run.version == version)])
        for version in versions
    }
    aspects_came = {aspect.label: _earliest([aspect.asked, *map(came, aspect.runs)]) for aspect in aspects}
    late = frozenset(version for version, at in versions_came.items() if at is None or at > first)
    timely = {label for label, at in aspects_came.items() if at is not None and at <= first}
    under_a_plan = any(
        aspect.label in timely and aspect.planned is not None and aspect.planned <= first for aspect in aspects
    )
    return Counting(
        versions,
        {
            aspect.label: frozenset()
            if not under_a_plan and aspect.planned is None
            else late
            if aspect.label in timely
            else frozenset(versions)
            for aspect in aspects
        },
        {
            label: {
                version: None if at is None or asked is None else max(first, at, asked)
                for version, at in versions_came.items()
            }
            for label, asked in aspects_came.items()
        },
        read,
    )


def _earliest(stamps: Iterable[datetime | None]) -> datetime | None:
    """The first of the times that are recorded; None where none is."""
    return min((at for at in stamps if at is not None), default=None)


def _first_read(runs: Sequence[VersionRun], controls: Collection[str]) -> datetime | None:
    """When an aspect's first comparison could be read: once its control and another version, or with no control any two
    versions, held a result; None where none could."""
    firsts: dict[str, datetime] = {}
    for run in runs:
        if run.first is not None:
            key = "" if run.version in controls else run.version
            firsts[key] = min(run.first, firsts.get(key, run.first))
    if controls:
        others = [at for key, at in firsts.items() if key]
        return max(firsts[""], min(others)) if others and "" in firsts else None
    return sorted(firsts.values())[1] if len(firsts) > 1 else None
