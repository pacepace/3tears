"""The A/A check: an arm set up twice, its second set-up read against its first, as a check of the test setup.

An arm launched again with ``replicate`` above 1 (the control run twice, or a candidate) is the same arm under a test
setup set up again: whatever separates the two is the rig's, never the arm's. So the two are read against each other on
every reading the aspect's contrasts read, through the functions those contrasts are read by
(:func:`~threetears.evals.analysis.bundle.comparisons.identical_arms_readings`), paired by case, and every reading of a
pair on every aspect is corrected together (:func:`aa_checks`). Each reading's result is a
:class:`~threetears.evals.analysis.checks.Check` of the rig (``instrument`` ``rig``, ``against`` ``identical_arms``):

- ``met``: the two are shown equivalent at the reading's declared margin (``paired_equivalence``); never without one.
- ``undecided``: they did not separate, and equivalence is not shown.
- ``not_met``, ``identical_arms_separated``: they separated. Every ``improved`` contrast the check covers on that
  reading is set aside for it, since the setup alone moved the reading that far.

**They separate by the rule that calls arms** (:mod:`~threetears.evals.analysis.shown`), over the readings each aspect is
decided on and at the part of the 5% this read of it may spend: a check read more strictly than the calls it speaks for
would stay quiet on a gap that is called. Where one reading decides one aspect, a gap that would be called between two arms
is never one the check stays quiet on; over several readings or aspects it can be. Each time it is read, it raises an alarm
by luck at most 1 time in 20 for each arm set up again. A reading that decides nothing is called nothing, so it never
separates: it keeps its figures, and may be ``met``.
Past the looks the design plans, and while a run of the arm has trials to come, nothing separates.
The other results:

- ``insufficient``, ``not_recorded``: the candidate was launched in another launch group than the arm set up again,
  so the check does not speak for its contrasts.
- ``insufficient``, ``identity_unrecorded``: either side's identity is unrecorded on a coordinate (a response named no
  answering model, or a run recorded no definition of the host measures it holds), which matches nothing. Its difference and interval are shown, it
  sets nothing aside, and it is never read as quiet.
- ``insufficient`` with the state ``not_available``, ``replayed``: both sides replayed a recording, so there is no
  setup to check.

**What a check covers.** The control set up again covers every candidate launched in its launch group; a candidate
set up again covers that candidate only. A candidate outside the group is named by a check that does not cover it
(``not_recorded``), never left out.

**The set-up a replicate is read against.** The arm's first set-ups under the same measurement context, the replicate
left out of it. Where there is none the pair is read against nothing, in one ``insufficient`` check: ``split`` on the
rig where the arm's first set-ups ran under a rig that differs in anything else (rerun them on one rig), and
``not_recorded`` where the arm has no first set-up at all (run it).
"""

from __future__ import annotations

from collections import Counter
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass
from typing import Literal

from threetears.evals.analysis.bundle.comparisons import (
    IdenticalArmsReadings,
    identical_arms_family,
    identical_arms_readings,
)
from threetears.evals.analysis.bundle.counted import run_elsewhere
from threetears.evals.analysis.bundle.deciding import DecidedOn
from threetears.evals.analysis.bundle.observations import measure_definition_levels
from threetears.evals.analysis.bundle.schema import FamilyComparison, JudgedMeasure
from threetears.evals.analysis.checks import Check
from threetears.evals.analysis.reporting import ScoreRecord
from threetears.evals.analysis.luck import luck_misled, luck_p
from threetears.evals.analysis.aspects import AspectDeclaration
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.scoring import PassStandard
from threetears.evals.kernel.evidence_tiers import CriterionState
from threetears.evals.kernel.identity import derive_context_identity
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.schema.models import EvalRun, first_setup_settings, replicate_of
from threetears.evals.schema.reading_states import Coordinate, Reason, StateOf

__all__ = ["AaPair", "aa_checks", "aa_pairs", "check_reading"]


def check_reading(kind: str, name: str) -> str:
    """The reading a check of the rig names: a contrast's reading kind and name, as every check is spelled.

    :param kind: The reading's kind (``measure``, ``judged`` or ``trial``).
    :param name: The measure or judged dimension.
    :return: The reading as a check names it.
    """
    return f"{kind}:{name}"


def _variant(results: Sequence[ResultView]) -> str | None:
    return next((result.variant_key for result in results), None)


def _context(run: EvalRun, profile: HostProfile) -> str:
    """The run's measurement context with its replicate left out, derived afresh under this build's predicate: the
    context its first set-up holds where the two differ in nothing else. A component the run never recorded is left
    out of both alike, as the cells pool them."""
    first = run.model_copy(
        update={
            "apparatus_settings": first_setup_settings(run.apparatus_settings),
            "context_key": None,
            "context_components": None,
        }
    )
    return derive_context_identity(first, profile).context_key


def _unrecorded(
    runs: Sequence[EvalRun], results_by_run: Mapping[str, Sequence[ResultView]], served: Mapping[str, str | None]
) -> Coordinate | None:
    """The coordinate either side left unrecorded, which matches nothing; None where every one is recorded: a response
    that named no answering model, or a run holding host measures that recorded no definition of them."""
    results = [result for run in runs for result in results_by_run.get(run.id, ())]
    if any(result.id in served and served[result.id] is None for result in results):
        return "served_model"
    definitions = measure_definition_levels(runs, {run.id: list(results_by_run.get(run.id, ())) for run in runs})
    if any(level is None for level in definitions.values()):
        return "measure_definition"
    return None


def _result(
    comparison: FamilyComparison, *, unrecorded: Coordinate | None, replayed: bool
) -> tuple[CriterionState, Reason | None, Coordinate | None, StateOf | None]:
    """The check's result on one reading: its result, reason, coordinate and state."""
    if replayed:
        return "insufficient", "replayed", None, StateOf(state="not_available", reason="replayed")
    if unrecorded is not None:
        return "insufficient", "identity_unrecorded", unrecorded, None
    if comparison.verdict in ("improved", "regressed"):
        return "not_met", "identical_arms_separated", None, None
    if comparison.verdict == "equivalent":
        return "met", None, None, None
    if comparison.verdict == "untested":
        few = comparison.control.n_cases < 2 or comparison.contrast.n_cases < 2
        return "insufficient", "too_few" if few else None, None, None
    return "undecided", None, None, None


@dataclass(frozen=True)
class AaPair:
    """One arm set up again on one aspect, tested against its first set-up and not yet corrected: what
    :func:`aa_checks` corrects with the same pair's readings on every other aspect.

    :ivar variant: The arm, by variant key.
    :ivar replicate: Which set-up of it was read against the first.
    :ivar covered: The arms, by key, whose contrasts the check speaks for.
    :ivar uncovered: The candidates it names but does not speak for (launched in another group).
    :ivar readings: The pair's tests; None where there is no first set-up to read it against.
    :ivar missing: Why there is none: ``split`` (the arm's first set-ups ran under another rig) or ``not_recorded``
        (the arm has no first set-up); None where ``readings`` holds the tests.
    :ivar unrecorded: The coordinate either side left unrecorded, or None.
    :ivar replayed: Whether both sides replayed a recording.
    """

    variant: str
    replicate: int
    covered: tuple[str, ...]
    uncovered: tuple[str, ...]
    readings: IdenticalArmsReadings | None
    missing: Literal["split", "not_recorded"] | None = None
    unrecorded: Coordinate | None = None
    replayed: bool = False


def aa_pairs(
    declared: AspectDeclaration | None,
    *,
    control: str | None,
    first: Sequence[EvalRun],
    again: Sequence[EvalRun],
    results_by_run: Mapping[str, Sequence[ResultView]],
    class_of_run: Mapping[str, str],
    records: Sequence[ScoreRecord],
    served: Mapping[str, str | None],
    catalog: dict[str, MetricDescriptor],
    measures_judged: list[JudgedMeasure],
    profile: HostProfile,
    run_margins: Mapping[str, float] | None,
    standard: PassStandard,
    deciding: DecidedOn,
    unfinished: Collection[str],
) -> list[AaPair]:
    """Every arm an aspect's runs set up again, each tested against its first set-up on every reading, uncorrected.

    :param declared: What the campaign declared, as the aspect reads it: its question decides the readings.
    :param control: The control arm's variant key, or None where no control resolved.
    :param first: The aspect's first set-ups: every run whose replicate is 1, the arms' readings.
    :param again: Its runs set up again, replicate above 1, read here and nowhere else.
    :param results_by_run: Each run's results, of both.
    :param class_of_run: Each run's apparatus class, of both.
    :param records: The score projection rows of both, where judged scores live.
    :param served: The model that answered each result's candidate calls, by result id, None where a response named
        none; a result whose candidate made no call is absent.
    :param catalog: The bundle's measure catalog.
    :param measures_judged: The bundle's judged measures.
    :param profile: The host whose vocabulary this reads.
    :param run_margins: The margins every member run declared alike on a core rate measure.
    :param standard: What the aspect holds a trial to.
    :param deciding: What the aspect is decided on (:func:`~threetears.evals.analysis.bundle.deciding.what_decides`).
    :param unfinished: The arms a first run of which has trials to come.
    :return: One pair per arm and set-up, in that order.
    """
    first_of: dict[str, list[EvalRun]] = {}
    for run in first:
        if (variant := _variant(results_by_run.get(run.id, ()))) is not None:
            first_of.setdefault(variant, []).append(run)
    sets: dict[tuple[str, int], list[EvalRun]] = {}
    for run in again:
        if (variant := _variant(results_by_run.get(run.id, ()))) is not None:
            sets.setdefault((variant, replicate_of(run.apparatus_settings)), []).append(run)
    pairs: list[AaPair] = []
    for (variant, replicate), runs in sorted(sets.items()):
        contexts = {_context(run, profile) for run in runs}
        firsts = [run for run in first_of.get(variant, []) if _context(run, profile) in contexts]
        groups = {run.launch_group_id for run in runs if run.launch_group_id is not None}
        if variant == control:
            candidates = sorted(set(first_of) - {variant})
            covered = [arm for arm in candidates if any(run.launch_group_id in groups for run in first_of[arm])]
            uncovered = [arm for arm in candidates if arm not in covered]
        else:
            shares = any(run.launch_group_id in groups for run in first_of.get(variant, []))
            covered, uncovered = ([variant], []) if shares else ([], [variant])
        if not firsts:
            # No A/A to read: the arm's first set-ups ran under a rig that differs in more than the replicate (a
            # split, rerun on one rig), or the arm has no first set-up at all (not recorded: run it).
            missing: Literal["split", "not_recorded"] = "split" if first_of.get(variant) else "not_recorded"
            pairs.append(AaPair(variant, replicate, tuple(covered), tuple(uncovered), None, missing))
            continue
        tested = identical_arms_readings(
            declared,
            ((variant, class_of_run[firsts[0].id]), [r for run in firsts for r in results_by_run.get(run.id, ())]),
            ((variant, class_of_run[runs[0].id]), [r for run in runs for r in results_by_run.get(run.id, ())]),
            records,
            catalog=catalog,
            measures_judged=measures_judged,
            profile=profile,
            run_margins=run_margins,
            standard=standard,
            deciding=deciding,
            waits=variant in unfinished or _to_come(runs, results_by_run),
        )
        pairs.append(
            AaPair(
                variant,
                replicate,
                tuple(covered),
                tuple(uncovered),
                tested,
                unrecorded=_unrecorded([*firsts, *runs], results_by_run, served),
                replayed=all(run.cassette_mode == "replay" for run in (*firsts, *runs)),
            )
        )
    return pairs


def _to_come(runs: Sequence[EvalRun], results_by_run: Mapping[str, Sequence[ResultView]]) -> bool:
    """Whether the second set-up has trials to come: a run of it did not finish, and the others did not run its cases."""
    ran = Counter(result.test_case_id for run in runs for result in results_by_run.get(run.id, ()))
    return any(run.status != "completed" and not run_elsewhere(run, ran) for run in runs)


def aa_checks(aspects: Sequence[Sequence[AaPair]], looks: Sequence[tuple[int | None, int | None]]) -> list[list[Check]]:
    """Every A/A check of a campaign, each aspect's in its order: the one place the A/A readings are corrected.

    **One family per pair over every aspect** (design-judges C-8; owner ruling 2026-12-15). An arm set up again is one
    pair wherever the campaign reads it, so its readings on every aspect are corrected together, once
    (:func:`~threetears.evals.analysis.bundle.comparisons.identical_arms_family`), and apart from the rows the campaign
    is decided on.

    :param aspects: Each aspect's pairs (:func:`aa_pairs`), in the campaign's order; empty for an aspect with none.
    :param looks: The looks each aspect's calls are read at: those the plan in force allows, None where none is, and those
        taken, a late version's left out. The calls' own, never the aspect's: a check that had spent more than them would
        stay quiet on a gap they call.
    :return: Each aspect's checks, in the order given: per pair, in the order of the arm, its set-up and the reading;
        for the control set up again, one per reading for the candidates it covers and one for those it does not.
    """
    families: dict[tuple[str, int], list[tuple[AaPair, IdenticalArmsReadings]]] = {}
    for pairs, (planned, taken) in zip(aspects, looks, strict=True):
        for pair in pairs:
            if pair.readings is not None:
                read = pair.readings._replace(planned=planned, taken=taken)
                families.setdefault((pair.variant, pair.replicate), []).append((pair, read))
    corrected: dict[int, list[FamilyComparison]] = {}
    for members in families.values():
        called = identical_arms_family([read for _, read in members])
        for (pair, _), comparisons in zip(members, called, strict=True):
            corrected[id(pair)] = comparisons
    return [[check for pair in pairs for check in _pair_checks(pair, corrected.get(id(pair), []))] for pairs in aspects]


def _pair_checks(pair: AaPair, comparisons: Sequence[FamilyComparison]) -> list[Check]:
    """One pair's checks, off its corrected comparisons."""
    covered, uncovered = list(pair.covered), list(pair.uncovered)
    if pair.missing is not None:
        return [
            Check(
                instrument="rig",
                against="identical_arms",
                result="insufficient",
                reason=pair.missing,
                coordinate="rig" if pair.missing == "split" else None,
                covers_arms=[*covered, *uncovered],
            )
        ]
    if pair.readings is None:
        return []
    checks: list[Check] = []
    for comparison, samples in zip(comparisons, pair.readings.samples, strict=True):
        result, reason, coordinate, state = _result(comparison, unrecorded=pair.unrecorded, replayed=pair.replayed)
        read = Check(
            instrument="rig",
            against="identical_arms",
            result=result,
            reason=reason,
            coordinate=coordinate,
            state=state,
            covers_arms=covered,
            delta=comparison.delta,
            interval=comparison.interval,
            p_adjusted=comparison.p_adjusted,
            luck=None
            if comparison.failed_left_out
            or (comparison.case_observations is not None and luck_misled(*comparison.case_observations))
            else luck_p(*samples, paired=comparison.test == "paired"),
            reading=check_reading(comparison.reading, comparison.name),
            sample_cases=comparison.contrast.n_cases,
        )
        if covered or not uncovered:
            checks.append(read)
        if uncovered:
            # Its figures, beside a result that says it does not speak for these arms' contrasts.
            checks.append(
                read.model_copy(
                    update={
                        "result": "insufficient",
                        "reason": "not_recorded",
                        "coordinate": None,
                        "state": None,
                        "covers_arms": uncovered,
                    }
                )
            )
    return checks
