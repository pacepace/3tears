"""Comparison sets: which of a set of runs may honestly be compared with each other.

:func:`compute_comparison_sets` groups runs by context identity and case set, and badges every group whose
members differ in a way a reader must see (context, case set, roles, tool config, measurement windows,
cassette mode).
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import TYPE_CHECKING, NamedTuple

from pydantic import Field

from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.kernel.host.profile import HostProfile
from threetears.evals.kernel.identity import case_set_fingerprint, resolve_context_identity
from threetears.evals.kernel.metrics import holds_host_measure
from threetears.evals.kernel.scoring import (
    claim_cuts,
    claim_definitions,
    claims_mixed,
    claims_unrecorded,
    cut_unrecorded,
    definitions_unrecorded,
    ordered_cuts,
    remeasure_unfinished,
)
from threetears.evals.schema.logs import get_logger
from threetears.evals.analysis.reporting import (
    _subject_id_of,
    attested_served_models,
    pooled_as,
    served_reading,
    through_attestation,
)
from threetears.evals.analysis.measurement_windows import measurement_window, measurement_window_disclosure
from threetears.evals.analysis.cassette_mode import cassette_mode_disclosure

if TYPE_CHECKING:
    from threetears.evals.kernel.result_reading import ResultView
    from threetears.evals.schema.models import (
        EvalRun,
    )


log = get_logger(__name__)


class CaseSetIdentity(EvalBaseModel):
    """One distinct case set inside a group, and which runs executed it.

    A ``template_id`` does not establish case-set identity while templates are
    mutable in place: a template can gain or lose cases between runs, so two runs
    of "the same suite" may have scored different denominators. The identity is
    the run's own frozen case set: a digest of ``(template_id, sorted test_case_ids)``
    read off the run, which every run carries from launch. The context key does not
    hold it (a run over other cases of one condition pools with it), so this is where
    a reader sees how a group's denominators differ.

    ``n_cases`` is the size of the set this fingerprint stands for, which is the
    number the group's ``shared_test_case_ids`` intersection cannot give you: an
    intersection of 3 is equally consistent with runs of 3 cases and runs of 31.
    """

    #: Digest of the run's template id and its sorted frozen ``test_case_ids``, so the
    #: order the cases were resolved in cannot split one set.
    fingerprint: str
    n_cases: int
    run_ids: list[str]


#: The one origin value that means *this launch said so*. The other tiers — a value the
#: subject carried, or one inherited from a system default — supplied it from below the launch,
#: so a difference across them is one nobody asked this comparison for.
#:
#: The vocabulary of origins is a host's; what the engine owns is the RULE beneath it, and the
#: surface that renders a particular lever's sentence lives with that lever's vocabulary, in the host.
_DECLARED_INPUT_ORIGIN = "chosen"


class ComparisonSet(EvalBaseModel):
    """A group of runs that may be compared with each other, and on what basis.

    ``badges`` names every respect in which the group is *less* than fully
    comparable. An empty list means the group shares template, subject, context
    key, and test-case set — the only case where run-vs-run subtraction needs no
    caveat.

    ``shared_test_case_ids`` is the INTERSECTION across the group, and on its own
    it misleads in exactly the direction that matters: a sweep whose runs
    report 2 shared cases can have runs that each executed 6, and the intersection
    was small *because* the sets differed. ``case_sets`` names each distinct set
    and who ran it, so the reader sees how the group is split rather than only
    what survives the overlap.
    """

    subject_id: str
    subject_label: str = ""
    template_id: str | None = None
    run_ids: list[str]
    shared_test_case_ids: list[str]
    #: Distinct case sets within the group, most-used first. More than one entry is
    #: the ``case_set_differs`` badge's substance — the badge says *that* they
    #: differ, these say *how*.
    case_sets: list[CaseSetIdentity] = []
    badges: list[str]
    #: The ``measurement_windows_disjoint`` badge's substance: the sentence naming
    #: when each run was measured. The badge says the group did not share a clock;
    #: only this says whether that means four minutes or four hours, as a fact. ``None`` whenever the
    #: badge is absent — the two are derived from one predicate and cannot disagree.
    measurement_window_disclosure: str | None = None
    #: The ``cassette_mode_differs`` badge's substance: the sentence naming what each run
    #: recorded and what the span costs. The badge says the group's arms did not all
    #: record one mode; only this says whether that means a recording difference between
    #: two live arms or a replayed arm that never measured the third party at all.
    #: ``None`` whenever the badge is absent — one predicate, so the two cannot disagree.
    cassette_mode_disclosure: str | None = None
    #: The ``measure_definitions_differ`` badge's substance, and more: the host measures the group's runs recorded
    #: under two or more definitions and which runs read them together, the runs holding host measures that recorded
    #: no definitions, the runs whose host attested them, and the runs that were re-measured, each with what is and
    #: is not kept apart today. Present whenever the badge is; also present without it for a group whose only such
    #: fact is a silent, an attested or a re-measured run. ``None`` otherwise, and then left out of a dump, so a bundle over such runs serializes
    #: and fingerprints as it did before the field existed.
    measure_definition_disclosure: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The ``served_model_differs`` badge's substance, and more: which runs that asked for one model were answered by
    #: another, the runs some of whose responses named no model (``context_incomplete``: nothing says what answered
    #: them), and the runs whose host stated the model afterwards. ``None`` where the group's every response named its
    #: model and nothing was stated, and then left out of a dump, so such a group serializes as it did before.
    served_model_disclosure: str | None = Field(default=None, exclude_if=lambda value: value is None)
    #: The runs that share this group's (subject, template) and that the caller's scope
    #: left out. Empty when unscoped, which is every group's ordinary state.
    #:
    #: A scope makes the badges honest about the set under analysis, and in doing so it
    #: hides how much else the group holds — so a reader meeting a badge-clean scoped
    #: group cannot tell whether the group really is three replicates or three of seven runs
    #: spanning several days. Naming the excluded runs is what keeps the narrowing visible:
    #: the argument is that a set quietly reduced reads identically to a set that was always
    #: that size.
    out_of_scope_run_ids: list[str] = []


# Badge vocabulary. ``context_differs`` extends the existing ``comparison_basis``
# vocabulary used by run comparison; ``case_set_differs`` records the drift that
# makes a longitudinal series dishonest when a suite silently gained or lost
# cases between runs.
BADGE_CONTEXT_DIFFERS = "context_differs"
BADGE_CASE_SET_DIFFERS = "case_set_differs"
# The pinned roles: models held fixed so the candidate is the only thing varying.
# When they differ between runs, a quality delta is confounded by a judge or
# simulator change and the comparison measures two things at once.
BADGE_ROLES_DIFFER = "roles_differ"
# At least one run's measurement context could not be fully reconstructed — a role pin
# it never recorded. Distinct from every other badge here, which reports a difference
# that WAS observed: this one reports that the comparison cannot be decided. It has to
# exist separately because an unrecorded pin makes the other badges come out CLEAN —
# two runs that both stored a blank compare equal on the blank — so the group would
# otherwise render as the one case needing no caveat at all.
BADGE_CONTEXT_INCOMPLETE = "context_incomplete"
# The candidate's own resolved tool config (search depth, token budgets, call caps,
# the inner-agent model). Unlike the three above it is not a caveat on the
# comparison — sweeping it is usually the POINT — but it has to be said out loud,
# because it is invisible in the one place an operator looks for it: tool config
# composes the VARIANT key, so runs that differ across it still share a context key
# and, badged only on the conditions, render as one configuration — runs differing
# in three tool caps at once can read as one.
BADGE_TOOL_CONFIG_DIFFERS = "tool_config_differs"
# At least one pair of the group's runs was measured over spans that do not
# overlap: a plain fact, never a confound, since runs measured apart are one
# experiment while nothing that decides their result changed (owner, 2026-10-23).
# It is the one badge here whose evidence is not in the run documents at all — it
# is derived from the results' ``scored_at``, so a group whose results were not
# supplied cannot be asked and is silent rather than clean.
BADGE_MEASUREMENT_WINDOWS_DISJOINT = "measurement_windows_disjoint"
# The group's runs did not all record the same cassette mode. It sits with
# ``roles_differ`` and ``tool_config_differs`` as a per-component badge over a condition
# the context key already hashes but cannot name: ``cassette`` is a context component
# (``identity.py``), so a capture-versus-replay pair fires ``context_differs`` — "something
# about the conditions moved" — and the operator is left to bisect which. That is the exact
# opacity these badges exist to remove, and it went unnamed on the one condition where the
# arms may not have measured the same thing at all. Like the disjoint-window badge it is
# gated on its DISCLOSURE rather than on a predicate of its own, so the flag can never
# appear with no sentence naming the modes behind it: the flag cannot tell an
# ``off``/``capture`` recording difference from a live-versus-replayed substitution, and
# that distinction is the whole of what a reader needs.
BADGE_CASSETTE_MODE_DIFFERS = "cassette_mode_differs"
# The group's runs recorded two or more definitions of one host measure: the host changed what
# the measure counts and kept its key. ``measure_definitions`` is a context component, so such a
# pair fires ``context_differs`` too; this names the condition, and its disclosure names the
# measures. Only RECORDED definitions evidence a difference: a run whose results hold a host
# measure and that recorded none is ``context_incomplete``'s to carry, and the disclosure says
# which runs those are.
_BADGE_MEASURE_DEFINITIONS_DIFFER = "measure_definitions_differ"
# Runs of the group that asked for one model were answered by different models (a floating alias that moved, a
# router that sent them elsewhere). Runs that asked for different models are expected to be answered differently,
# which is the comparison and no caveat. A run some of whose responses named no model is undecidable, and is
# ``context_incomplete``'s to carry, unless its host stated the model (read through as a campaign's cells read it).
_BADGE_SERVED_MODEL_DIFFERS = "served_model_differs"

#: How many run ids a disclosure names before it says there are others: a group may hold hundreds of stored runs.
#: It states no count of the rest, so it decides no number's form; ``run_ids`` on the set holds every id.
_RUNS_NAMED_IN_A_DISCLOSURE = 5


def _listed(run_ids: Iterable[str]) -> str:
    """Run ids as a sentence lists them, sorted: the first few named, then "and others"."""
    ordered = sorted(run_ids)
    named = ", ".join(ordered[:_RUNS_NAMED_IN_A_DISCLOSURE])
    return f"{named} and others" if len(ordered) > _RUNS_NAMED_IN_A_DISCLOSURE else named


class MeasureDefinitionReading(NamedTuple):
    """What a group's runs recorded about their measures' definitions: their host measures', and the cuts their cells
    were counted under."""

    #: Two runs recorded different definitions, or claim tallies counted under different cuts
    #: (``measure_definitions_differ``).
    differ: bool
    #: A run's results hold a host measure and the run recorded no definitions, or hold a claim tally that recorded
    #: no cut (``context_incomplete``).
    silent: bool
    #: What a reader is told, or ``None`` when there is nothing to say.
    disclosure: str | None


def measure_definition_disclosure(
    runs: Sequence[EvalRun], results_by_run: Mapping[str, Sequence[ResultView]]
) -> MeasureDefinitionReading:
    """Whether a group's runs recorded differing definitions of a host measure, and what a reader is told.

    Read off what each run RECORDED (``EvalRun.measure_definitions``), never the host's registry as it is today, and
    off what its results hold: a run that recorded none is named only when one of its supplied results holds a host
    measure (:func:`~threetears.evals.kernel.metrics.holds_host_measure`), since a run with no host measure has no
    value a definition could have moved. A caller that supplies no results therefore hears of no silent run. The cuts
    a run's cells were counted under (``EvalResult.claim_cut``) are read off its results the same way: two cuts are two
    definitions of every claim reading, and a cell holding a claim tally whose cut was never recorded is a silence. So
    are the definitions its claim criteria were graded under (``EvalResult.claim_fingerprints``): two are two
    instruments, a run graded under two is no cell's, and a lost criterion that recorded none is a silence.

    **What it says is kept apart is what is kept apart**: the frontier's pass^k cells, and a campaign's own cells,
    where a host measure's definition is a dimension of the rig
    (:data:`~threetears.evals.analysis.cells.MEASURE_DEFINITIONS_DIMENSION`), so such runs share no cell and no
    contrast; the lenses that read runs outside a campaign's cells keep them apart the same way
    (:func:`~threetears.evals.analysis.bundle.observations.split_coordinates`): a history marks a boundary between
    them, a pivot withholds a cell that would pool them, and the frontier's composite, cost and latency read its
    headline pass^k cell.

    :param runs: One comparison group's runs.
    :param results_by_run: Each run's results, by run id; a run absent from it is read as holding no host measure.
    :return: The reading.
    """
    recorded = [run for run in runs if run.measure_definitions]
    cuts = {run.id: claim_cuts(results_by_run.get(run.id, ())) for run in runs}
    silent = [
        run.id
        for run in runs
        if definitions_unrecorded(
            run,
            holds_host_measures=any(
                holds_host_measure(result.host_measures) for result in results_by_run.get(run.id, ())
            ),
            # The host-measure silence alone: a cut or claim definition never recorded is its own sentence.
            cuts=(),
            claims={},
        )
    ]
    claims = {run.id: claim_definitions(results_by_run.get(run.id, ())) for run in runs}
    # Each run graded under one definition of each criterion, by what it says; one graded under two is named apart.
    graded = {
        run.id: tuple(
            sorted((name, *sorted(f for f in held if f is not None)) for name, held in claims[run.id].items())
        )
        for run in runs
        if claims[run.id] and not claims_mixed(claims[run.id]) and not claims_unrecorded(claims[run.id])
    }
    regraded = len(set(graded.values())) > 1
    mixed = sorted(run.id for run in runs if claims_mixed(claims[run.id]))
    unclaimed = sorted(run.id for run in runs if claims_unrecorded(claims[run.id]))
    uncut = sorted(run.id for run in runs if cut_unrecorded(cuts[run.id]))
    # A run's recorded cuts; one holding an unrecorded cut is named as a silence, never counted as another cut.
    known = {run.id: tuple(cut for cut in ordered_cuts(cuts[run.id]) if cut is not None) for run in runs}
    recut = len({held for held in known.values() if held}) > 1
    remeasured = [run.id for run in runs if run.measure_remeasures and not remeasure_unfinished(run)]
    unfinished = [run.id for run in runs if remeasure_unfinished(run)]
    attested = [run.id for run in runs if run.measure_attestation is not None]
    names = sorted({name for run in recorded for name in run.measure_definitions or {}})
    moved = [name for name in names if len({(run.measure_definitions or {}).get(name) for run in recorded}) > 1]
    sentences: list[str] = []
    if moved:
        by_definitions: dict[tuple[str | None, ...], list[str]] = {}
        for run in recorded:
            held = tuple((run.measure_definitions or {}).get(name) for name in moved)
            by_definitions.setdefault(held, []).append(run.id)
        groups = "; ".join(_listed(run_ids) for _held, run_ids in sorted(by_definitions.items(), key=lambda kv: kv[1]))
        sentences.append(
            f"The host defined {', '.join(moved)} in more than one way across these runs "
            f"(runs read under one definition together: {groups}), so their values are not one quantity. pass^k and "
            "a campaign's cells keep them apart, and no contrast is read between them; a history marks the change as "
            "a boundary, a pivot withholds a cell that would pool them, and the frontier reads one definition's runs. "
            "A re-measure reads a run again under the current definitions."
        )
    if recut:
        by_cut: dict[tuple[str, ...], list[str]] = {}
        for run in runs:
            if known[run.id]:
                by_cut.setdefault(known[run.id], []).append(run.id)
        groups = "; ".join(_listed(run_ids) for _held, run_ids in sorted(by_cut.items(), key=lambda kv: kv[1]))
        sentences.append(
            "The claims were cut into units in more than one way across these runs (runs counted under one cut "
            f"together: {groups}), so their per-unit readings, and every reading a host derives from a claim "
            "criterion, are not one quantity. They are kept apart as two definitions are. A re-measure re-cuts a run "
            "into its host's current cut, where its host can re-cut it."
        )
    if silent:
        sentences.append(
            f"{_listed(silent)} hold host measures and recorded no measure definitions, so nothing says which "
            "definition their values were read under. Each is a cell of its own, in pass^k and in a campaign, "
            "where it is pooled and compared with nothing. Their host states the definitions they ran under "
            "(runs_attest, coordinate measure_definition), or re-measures them (run_remeasure)."
        )
    if uncut:
        sentences.append(
            f"{_listed(uncut)} hold claim tallies stored before the cut they were counted under was recorded, so "
            "nothing on them says which definition of the per-unit readings they hold. Each is a cell of its own, in "
            "pass^k and in a campaign, where it is pooled and compared with nothing. A re-measure (run_remeasure) "
            "records each cell's cut from its trace."
        )
    if regraded:
        by_claims: dict[tuple[tuple[str, ...], ...], list[str]] = {}
        for run_id, said in graded.items():
            by_claims.setdefault(said, []).append(run_id)
        groups = "; ".join(_listed(run_ids) for _held, run_ids in sorted(by_claims.items(), key=lambda kv: kv[1]))
        sentences.append(
            "The claims were graded under more than one definition of a claim criterion across these runs (runs "
            f"graded under one definition together: {groups}), so their claim readings, and every reading a host "
            "derives from a claim criterion, are not one quantity. They are kept apart as two definitions are: an "
            "older run compares with none graded under today's definition until its cells are graded again under "
            "it (result_regrade_claims)."
        )
    if mixed:
        sentences.append(
            f"The cells of {_listed(mixed)} were graded under more than one definition of a claim criterion (graded "
            "again in part), so each is a cell of its own, in pass^k and in a campaign, until the rest of its cells "
            "are graded again under today's definition (result_regrade_claims)."
        )
    if unclaimed:
        sentences.append(
            f"{_listed(unclaimed)} lost a claim criterion on a cell that recorded no definition for it, so nothing "
            "says which instrument the loss was the loss of. Each is a cell of its own, in pass^k and in a campaign."
        )
    if attested:
        sentences.append(
            f"The measure definitions of {_listed(attested)} were stated by the host after the run, not recorded at "
            "launch."
        )
    if remeasured:
        sentences.append(
            f"{_listed(remeasured)} were re-measured: their values were read again from what their cells stored, "
            "under the definitions they now record."
        )
    if unfinished:
        sentences.append(
            f"A re-measure of {_listed(unfinished)} began and did not finish, so their results hold values read "
            "under two definitions and each is a cell of its own, in pass^k and in a campaign, until it is "
            "re-measured again."
        )
    return MeasureDefinitionReading(
        bool(moved or recut or regraded),
        bool(silent or uncut or unfinished or mixed or unclaimed),
        " ".join(sentences) or None,
    )


class _ServedModelGroupReading(NamedTuple):
    """What a group's runs' responses said about the models that answered their candidate calls."""

    #: Runs that asked for one model were answered by two or more (``served_model_differs``).
    differ: bool
    #: A run's responses named no model for some call, and its host stated none (``context_incomplete``).
    silent: bool
    #: What a reader is told, or ``None`` when there is nothing to say.
    disclosure: str | None


def _served_model_group_reading(
    runs: Sequence[EvalRun], results_by_run: Mapping[str, Sequence[ResultView]]
) -> _ServedModelGroupReading:
    """Whether a group's runs that asked for one model were answered by different ones, and what a reader is told.

    Read as a campaign's cells read it (:func:`~threetears.evals.analysis.reporting.pooled_as`): off the candidate
    usage rows, a silence its run's host stated the model of standing for that model. A caller that supplies no
    results hears of nothing.

    :param runs: One comparison group's runs.
    :param results_by_run: Each run's results, by run id.
    :return: The reading.
    """
    attested = attested_served_models(runs)
    by_requested: dict[str, dict[str, set[str]]] = {}
    silent: set[str] = set()
    stated: set[str] = set()
    for run in runs:
        for result in results_by_run.get(run.id, ()):
            if (reading := served_reading(result)) is None:
                continue
            models, unknown = pooled_as(through_attestation(reading, attested.get(result.id)))
            if unknown:
                silent.add(run.id)
            elif reading.unrecorded:
                stated.add(run.id)
            for model in models:
                by_requested.setdefault(reading.requested, {}).setdefault(model, set()).add(run.id)
    moved = {requested: answered for requested, answered in by_requested.items() if len(answered) > 1}
    sentences: list[str] = []
    for requested, answered in sorted(moved.items()):
        each = "; ".join(f"{model} ({_listed(run_ids)})" for model, run_ids in sorted(answered.items()))
        sentences.append(
            f"The runs that asked for {requested} were answered by more than one model ({each}), so their figures "
            "are not one model's. A campaign's cells and pass^k keep them apart; a history marks the change as a "
            "boundary, a pivot withholds a cell that would pool them, and the frontier reads one model's runs."
        )
    if silent:
        sentences.append(
            f"Some candidate calls of {_listed(silent)} were answered by a response that named no model, so nothing "
            "says which model answered them. A campaign's cells and pass^k pool them with nothing. Their host "
            "states the model (runs_attest, coordinate served_model)."
        )
    if stated:
        sentences.append(
            f"The model that answered the calls of {_listed(stated)} whose response named none was stated by the "
            "host after the run, not recorded: attested, not recorded."
        )
    return _ServedModelGroupReading(bool(moved), bool(silent), " ".join(sentences) or None)


class ComparisonSetsResult(EvalBaseModel):
    """Comparability groups plus the runs the caller's own scope left out.

    There is no blank-subject exclusion count, and its absence is the point: every run carries a
    non-blank subject key, so "a scope whose runs cannot be grouped" is not a state. A counter
    that could only ever read zero is worse than none — a reader takes zero as evidence.

    ``out_of_scope_run_ids`` names every supplied run the scope left out, so a reader meeting a
    small clean group can tell whether it is the whole story. Empty when unscoped.
    """

    comparison_sets: list[ComparisonSet] = []
    out_of_scope_run_ids: list[str] = []


def compute_comparison_sets(
    runs: list[EvalRun],
    *,
    results: Sequence[ResultView] = (),
    full_windows: bool = False,
    scope_run_ids: Iterable[str] | None = None,
    profile: HostProfile,
) -> ComparisonSetsResult:
    """Group runs into sets that may honestly be compared, badging every caveat.

    Runs are grouped by (subject, template): those are the two coordinates whose
    difference makes a comparison meaningless rather than merely noisy. Within a
    group, differences that weaken — but do not invalidate — the comparison are
    reported as badges, never by silently dropping runs.

    **A badge speaks for the runs it was computed over, and a reader is usually
    asking about a smaller set than the group holds.** A campaign can hold
    three runs on one template while the group holds seven, spanning several days,
    and badge ``cassette_mode_differs`` because some non-members recorded with a
    cassette while every member recorded ``off`` — a caveat earned by runs
    the analysed set does not contain. ``scope_run_ids`` is how a caller
    asks about the set actually under analysis: the grouping key is unchanged and
    the badge logic is unchanged, and only the population they run over narrows.

    Two badges are not "a difference was observed". ``tool_config_differs``
    reports one that usually IS the point of the runs — it is here because it
    lives in the *variant* key rather than the context key, so a swept set is
    otherwise badge-silent and reads as one configuration. ``context_incomplete``
    reports the opposite: a comparison that cannot be decided, because a run
    never recorded a role pin. That one cannot be inferred from the others —
    an unrecorded pin makes every value-equality here come out clean.

    ``measurement_windows_disjoint`` is the one badge whose evidence is not in the
    run documents: it says, as a fact, that two runs occupied non-overlapping spans
    of wall-clock time, never that they are less of one experiment. The spans come
    from the results' ``scored_at``, which is why
    ``results`` exists as a parameter at all.

    Runs with no captured subject identity are excluded, for the reason given in
    :func:`project_score_records`.

    :param runs: Runs to group. Order is irrelevant; output is sorted for stability.
    :param results: The results those runs produced, in any order and from any run —
        they are indexed by ``eval_run_id`` here. **A caller that omits them
        asks a narrower question**: the measurement-window badge cannot be
        decided without them, and an undecidable badge is silent, so a group
        reads as sharing a clock when nothing checked. Every production caller
        supplies the scope's results; the default exists for callers whose
        question really is only about the run documents.
    :param full_windows: List every measurement span rather than summarising above
        :data:`MAX_INLINE_MEASUREMENT_WINDOWS`. Off by default because this
        surface groups a whole scope — the group that most needs the
        disclosure is the one with the most runs, and so the one the listing
        form renders unreadable.
    :param scope_run_ids: Narrow every group to these runs before badging — the run
        ids of the set actually under analysis, typically a campaign's members
        resolved by the caller. ``None`` groups and badges every supplied run,
        which is the unscoped behaviour and is unchanged. **Run ids rather than
        a campaign id deliberately**: this module knows nothing about
        campaigns and must not learn — new eval machinery lands host-agnostic,
        and resolving a grouping concept
        to its members is the caller's one lookup. A scope naming runs that are
        not here is logged rather than refused: unlike an unknown run *status*,
        which names nothing that can exist, a member absent from the scope
        is a real and reachable state.
    :param profile: The host whose vocabulary this reads.
    :return: A :class:`ComparisonSetsResult` — one :class:`ComparisonSet` per
        (subject, template) group, sorted by subject then template, plus the
        count of runs excluded for having no captured subject identity, plus
        ``out_of_scope_run_ids`` naming what a scope left out — at the result
        level every supplied run the scope excluded, and per group the comparable
        runs it excluded from THAT group. Both are empty when unscoped. Under a
        scope, a group whose every member is out of scope is not emitted at all,
        because a group with no in-scope run has nothing to say about the set the
        caller asked about — its members are still named at the result level, so
        the narrowing stays visible rather than becoming a group that vanished.
    """
    results_by_run: dict[str, list[ResultView]] = {}
    for result in results:
        results_by_run.setdefault(result.eval_run_id, []).append(result)

    # Narrowed BEFORE grouping, so every derived quantity below — the shared case
    # intersection, the case-set fingerprints, every badge and both disclosures —
    # is computed over one population. Filtering afterwards would leave a badge
    # earned by a run the returned group no longer lists, which is the defect one
    # level down from the one this parameter exists to fix.
    scoped: frozenset[str] | None = frozenset(scope_run_ids) if scope_run_ids is not None else None
    # What the scope left out, captured BEFORE the narrowing and keyed the same way the
    # groups are, so a scoped group can say what a reader would otherwise have to re-read
    # the scope to discover. Grouped here rather than derived by the caller because
    # only this function knows the grouping rule, and a second derivation of it is how a
    # group and its own exclusion list come to disagree about which runs are comparable.
    out_of_scope_run_ids: list[str] = []
    out_of_scope_by_key: dict[tuple[str, str | None], list[str]] = {}
    if scoped is not None:
        present = {run.id for run in runs}
        out_of_scope = [run for run in runs if run.id not in scoped]
        out_of_scope_run_ids = sorted(run.id for run in out_of_scope)
        for run in out_of_scope:
            out_of_scope_by_key.setdefault((_subject_id_of(run), run.template_id), []).append(run.id)
        if missing := sorted(scoped - present):
            # Logged rather than raised, and never silent: a scope that resolves to
            # nothing returns no groups, which reads exactly like "these runs are
            # not comparable with anything".
            log.info(
                "comparison_sets scope named %d run(s) not among the supplied runs: %s",
                len(missing),
                ", ".join(missing),
            )
        runs = [run for run in runs if run.id in scoped]

    # No blank-subject exclusion, and nothing to count: every run carries a non-blank subject key,
    # because ``SubjectSnapshot`` refuses a blank one. A counter that could only ever read zero is
    # a disclosure that tells a reader the opposite of the truth.
    groups: dict[tuple[str, str | None], list[EvalRun]] = {}
    for run in runs:
        groups.setdefault((_subject_id_of(run), run.template_id), []).append(run)

    sets: list[ComparisonSet] = []
    for (subject_id, template_id), grouped in sorted(groups.items(), key=lambda kv: (kv[0][0], kv[0][1] or "")):
        member_case_sets = [set(run.test_case_ids) for run in grouped]
        shared = set.intersection(*member_case_sets) if member_case_sets else set()

        # Through the resolver, not off the raw field. `resolve_context_identity` is
        # the single place the stamped-or-derived decision is made, and reading
        # `run.context_key` directly would opt this surface out of it: a run stamped under
        # an older predicate would keep comparing on a key the current predicate does not
        # produce, and a run whose roles were never recorded would report a key as if it
        # were whole.
        identities = {run.id: resolve_context_identity(run, profile) for run in grouped}

        # The group's distinct case sets, keyed by each run's own frozen ids. Computed BEFORE
        # the badges because the case-set badge is derived from it: one notion of "the sets
        # differ", so the badge and the fingerprints cannot come apart. Deciding the badge
        # separately — over `set(test_case_ids)` — was a second derivation that really did
        # disagree, since a set comparison cannot see a duplicate id that the sorted-list
        # digest does.
        by_fingerprint: dict[str, list[EvalRun]] = {}
        for run in grouped:
            by_fingerprint.setdefault(case_set_fingerprint(run), []).append(run)

        badges: list[str] = []
        if len(by_fingerprint) > 1:
            badges.append(BADGE_CASE_SET_DIFFERS)
        if len({identities[run.id].context_key for run in grouped}) > 1:
            badges.append(BADGE_CONTEXT_DIFFERS)
        # Equality on the pins is only meaningful once both are recorded. Two runs that
        # each inherited a judge before the pin was resolved both carry None, and every
        # comparison here — the tuple below, the key above — comes out EQUAL, so the group
        # ships with no badge at all, which this surface defines as needing no caveat.
        # The absence has to be its own badge; nothing about the values can express it.
        if any(identities[run.id].partial for run in grouped):
            badges.append(BADGE_CONTEXT_INCOMPLETE)
        # Per-dim attribution joins the pins here for the same reason it joined the roles
        # component: two runs can agree on every pin and still have had their rubric scored
        # by different models, which is a difference in the apparatus wearing the appearance
        # of a replicate. Hashed rather than compared as a mapping so the tuple stays
        # hashable, and sorted so dim resolution order cannot fake a difference.
        #
        # RECORDED attribution only, via the same accessor ``derive_context_identity``
        # gates on, and compared SEPARATELY from the pins rather than folded into one
        # tuple per run. Both halves matter. Reading the map whenever it was merely
        # present let a DERIVED reconstruction speak with the authority of a record —
        # asserting or suppressing a comparability claim that ``identity.py`` refuses to
        # hash in the same breath. Folding it into the per-run tuple then reproduced the
        # absence-as-difference bug one level down: a run with no recorded attribution
        # contributes a different tuple element from one that has it, so merely MIXING
        # them fired the badge on the strength of what one run could not say. Only recorded
        # values evidence a difference, and the undecidable case is BADGE_CONTEXT_INCOMPLETE's
        # to carry.
        # The pinned CONFIG set is the third arm, on the argument above carried one step
        # further: two runs can agree on every pin AND on every effective judge model and
        # still have been scored by different judge PROMPTS, which is what a judge A/B is
        # made of. Without this arm such a pair fires only ``context_differs`` — "something
        # about the conditions moved" — which is precisely the opaque key mismatch the
        # per-component badges exist to save the operator from bisecting by hand.
        #
        # THE PINS COME FROM THE REGISTRY, through the declared readers, so this badge and the two
        # surfaces that print the delta cannot disagree about one pair of runs. It was a hand-built
        # ``{(run.judge_model, run.simulator_model)}``, which was wrong twice over: it spoke only
        # for the ENGINE's two roles, so a host that grades with code and declares its own role got
        # no arm at all however registry-driven everything upstream had become; and a tuple of raw
        # fields reproduced the absence-as-difference bug the attribution arm below had already
        # been fixed for — one arm recording a pin and another recording nothing is not an observed
        # difference, and ``BADGE_CONTEXT_INCOMPLETE`` is what carries it. ``comparability`` applies
        # that rule per input rather than per tuple.
        #
        # ``omits_apparatus`` takes every arm's VALUE rather than the declaration alone: a host that
        # left a seat unfilled and whose runs recorded one is contradicting itself, and the
        # runs win.
        #
        # **The two digest arms below stay, and are not redundant with it.** Both read a RUN-LEVEL
        # declaration that no ``Sweepable`` reads: ``judge_config_ids`` is declared here at launch,
        # while the core declaration of the same name reads the set the results were actually scored
        # WITH — the reader's own docstring says those are different questions. A judge A/B moves
        # the launch pin, and a run whose results were never scored would stop badging if this arm
        # were folded into the observed one. ``effective_judges`` is the same shape: the declaration
        # isolates DIVERGENCE from the pin, which is deliberately narrower than the whole map.
        sweepables = profile.sweepables
        pins_by_run = {run.id: sweepables.read_role_pins(run, results_by_run.get(run.id, ())) for run in grouped}
        pin_values = {name: [pins_by_run[run.id].get(name) for run in grouped] for name in sweepables.role_pins}
        pins_differ = any(
            sweepables.comparability(
                name,
                [profile.apparatus_level(run, name, value) for run, value in zip(grouped, values, strict=True)],
            )
            == "differs"
            for name, values in pin_values.items()
            if not profile.omits_apparatus(name, zip(grouped, values, strict=True))
        )
        recorded_attributions = {
            canonical_digest(dict(sorted(judges.items())))
            for run in grouped
            if (judges := run.hashable_effective_judges)
        }
        # ``is not None``, never truthiness: an empty set is the recording "no scored dim
        # carried a config", and two runs that both recorded it agree. Reading it as absent
        # would drop them out of the comparison and let a genuinely-differing third run in
        # the group pass unbadged.
        recorded_config_sets = {
            canonical_digest(dict(sorted(run.judge_config_ids.items())))
            for run in grouped
            if run.judge_config_ids is not None
        }
        if pins_differ or len(recorded_attributions) > 1 or len(recorded_config_sets) > 1:
            badges.append(BADGE_ROLES_DIFFER)
        # Digest the RESOLVED configs, not the overrides: an override restating the
        # subject's own value changes nothing the candidate faced, and comparing
        # overrides would badge that as a difference. This mirrors what the variant
        # key hashes, so the badge and the key can never disagree about what moved.
        if (
            len(
                {
                    canonical_digest(run.subject_snapshot.component_hashes().get("resolved_tool_configs"))
                    for run in grouped
                }
            )
            > 1
        ):
            badges.append(BADGE_TOOL_CONFIG_DIFFERS)
        # Only RESOLVED windows are collected, on the rule the attribution arm
        # already follows: a run that cannot say when it was
        # measured is not thereby evidence that it was measured somewhere else.
        # The badge is gated on the DISCLOSURE rather than on the predicate
        # directly, so a group can never carry the flag with no sentence naming
        # the spans behind it — the flag alone cannot tell four minutes from four
        # hours, and that judgement is the reader's.
        windows = [
            w for run in grouped if (w := measurement_window(run.id, results_by_run.get(run.id, ()))) is not None
        ]
        window_disclosure = measurement_window_disclosure(windows, full=full_windows)
        if window_disclosure:
            badges.append(BADGE_MEASUREMENT_WINDOWS_DISJOINT)
        # Gated on the disclosure, never on a predicate of its own — the discipline the
        # window arm above follows, and for a sharper reason here: the flag alone cannot
        # tell an `off`/`capture` recording difference from a live-versus-replayed
        # substitution, and only the second makes the group's QUALITY numbers a mixture.
        # A badge with no sentence behind it would be the less useful half of the pair.
        cassette_disclosure = cassette_mode_disclosure({run.id: run.cassette_mode for run in grouped})
        if cassette_disclosure:
            badges.append(BADGE_CASSETTE_MODE_DIFFERS)
        definitions = measure_definition_disclosure(grouped, results_by_run)
        if definitions.differ:
            badges.append(_BADGE_MEASURE_DEFINITIONS_DIFFER)
        if definitions.silent and BADGE_CONTEXT_INCOMPLETE not in badges:
            badges.append(BADGE_CONTEXT_INCOMPLETE)
        answered = _served_model_group_reading(grouped, results_by_run)
        if answered.differ:
            badges.append(_BADGE_SERVED_MODEL_DIFFERS)
        if answered.silent and BADGE_CONTEXT_INCOMPLETE not in badges:
            badges.append(BADGE_CONTEXT_INCOMPLETE)

        case_sets = [
            CaseSetIdentity(
                fingerprint=fingerprint,
                n_cases=len(set(members[0].test_case_ids)),
                run_ids=sorted(run.id for run in members),
            )
            # Most-used set first, so the group's dominant denominator leads and the
            # odd run out is visibly the exception rather than one row among equals.
            for fingerprint, members in sorted(by_fingerprint.items(), key=lambda kv: (-len(kv[1]), kv[0]))
        ]

        sets.append(
            ComparisonSet(
                subject_id=subject_id,
                subject_label=grouped[0].subject_snapshot.subject_label,
                template_id=template_id,
                run_ids=sorted(run.id for run in grouped),
                shared_test_case_ids=sorted(shared),
                case_sets=case_sets,
                badges=badges,
                measurement_window_disclosure=window_disclosure,
                cassette_mode_disclosure=cassette_disclosure,
                measure_definition_disclosure=definitions.disclosure,
                served_model_disclosure=answered.disclosure,
                out_of_scope_run_ids=sorted(out_of_scope_by_key.get((subject_id, template_id), [])),
            )
        )
    return ComparisonSetsResult(
        comparison_sets=sets,
        out_of_scope_run_ids=out_of_scope_run_ids,
    )


__all__ = [
    "BADGE_CASE_SET_DIFFERS",
    "BADGE_CASSETTE_MODE_DIFFERS",
    "BADGE_CONTEXT_DIFFERS",
    "BADGE_CONTEXT_INCOMPLETE",
    "BADGE_MEASUREMENT_WINDOWS_DISJOINT",
    "BADGE_ROLES_DIFFER",
    "BADGE_TOOL_CONFIG_DIFFERS",
    "CaseSetIdentity",
    "ComparisonSet",
    "ComparisonSetsResult",
    "compute_comparison_sets",
]
