"""The A/A check: an arm set up twice, its second set-up read against its first, as a check of the test setup.

An arm launched again with ``replicate`` above 1 (the control run twice, or a candidate) is the same arm under a test
setup set up again: whatever separates the two is the rig's, never the arm's. So the two are read against each other on
every reading the aspect's contrasts read, through the functions those contrasts are read by
(:func:`~threetears.evals.analysis.bundle.comparisons.identical_arms_family`), paired by case, as one two-sided family over
every aspect (Holm's method within an aspect, each aspect at α over their number), and each reading's result is a :class:`~threetears.evals.analysis.checks.Check` of the rig
(``instrument`` ``rig``, ``against`` ``identical_arms``):

- ``met``: the two are shown equivalent at the reading's declared margin (``paired_equivalence``); never without one.
- ``undecided``: they did not separate, and equivalence is not shown.
- ``not_met``, ``identical_arms_separated``: they separated. Every ``improved`` contrast the check covers on that
  reading is set aside for it, since the setup alone moved the reading that far.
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
left out of it: a second set-up whose rig differs from every first set-up in anything else is no A/A and is read
against nothing, its check ``insufficient``, split on the rig.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence

from threetears.evals.analysis.bundle.comparisons import identical_arms_family
from threetears.evals.analysis.bundle.observations import measure_definition_levels
from threetears.evals.analysis.bundle.schema import FamilyComparison, JudgedMeasure
from threetears.evals.analysis.checks import Check
from threetears.evals.analysis.reporting import ScoreRecord
from threetears.evals.analysis.aspects import AspectDeclaration
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.evidence_tiers import CriterionState
from threetears.evals.kernel.identity import derive_context_identity
from threetears.evals.kernel.metrics import MetricDescriptor
from threetears.evals.kernel.result_reading import ResultView
from threetears.evals.schema.models import REPLICATE, EvalRun, replicate_of
from threetears.evals.schema.reading_states import Coordinate, Reason, StateOf

__all__ = ["aa_checks", "check_reading"]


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
            "apparatus_settings": {name: value for name, value in run.apparatus_settings.items() if name != REPLICATE},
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


def aa_checks(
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
    rubric_threshold: int,
    aspects: int = 1,
) -> list[Check]:
    """Every A/A check an aspect's runs hold: each arm set up again, read against its first set-up on every reading.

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
    :param rubric_threshold: The 1–5 level a judged dimension must reach for a trial to pass.
    :param aspects: The campaign's aspects: the check is one family over every aspect, so each aspect's reading of
        it is held at α over their number (:func:`~threetears.evals.analysis.bundle.comparisons.identical_arms_family`).
    :return: One check per reading per arm set up again, in the order of the arm, its set-up and the reading; for the
        control set up again, one per reading for the candidates it covers and one for those it does not.
    """
    first_of: dict[str, list[EvalRun]] = {}
    for run in first:
        if (variant := _variant(results_by_run.get(run.id, ()))) is not None:
            first_of.setdefault(variant, []).append(run)
    sets: dict[tuple[str, int], list[EvalRun]] = {}
    for run in again:
        if (variant := _variant(results_by_run.get(run.id, ()))) is not None:
            sets.setdefault((variant, replicate_of(run.apparatus_settings)), []).append(run)
    checks: list[Check] = []
    for (variant, _replicate), runs in sorted(sets.items()):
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
            # Its rig differs from every first set-up's in more than its replicate: no A/A to read.
            checks.append(
                Check(
                    instrument="rig",
                    against="identical_arms",
                    result="insufficient",
                    reason="split",
                    coordinate="rig",
                    covers_arms=[*covered, *uncovered],
                )
            )
            continue
        family = identical_arms_family(
            declared,
            ((variant, class_of_run[firsts[0].id]), [r for run in firsts for r in results_by_run.get(run.id, ())]),
            ((variant, class_of_run[runs[0].id]), [r for run in runs for r in results_by_run.get(run.id, ())]),
            records,
            catalog=catalog,
            measures_judged=measures_judged,
            profile=profile,
            run_margins=run_margins,
            rubric_threshold=rubric_threshold,
            aspects=aspects,
        )
        unrecorded = _unrecorded([*firsts, *runs], results_by_run, served)
        replayed = all(run.cassette_mode == "replay" for run in (*firsts, *runs))
        for comparison in family.comparisons:
            result, reason, coordinate, state = _result(comparison, unrecorded=unrecorded, replayed=replayed)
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
