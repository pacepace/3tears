"""Re-judge the dimensions a result's judge phase failed to score.

A judge call can fail after the trial it scores has finished — a reply cut off at its output
cap, an unparseable score — and the cell then stores that dimension as missing and carries a
``judge_error`` that excludes the whole result from scoring. Re-running the trial to recover
one score would re-buy the candidate, the simulated user and every judge call that succeeded,
and would measure a different conversation. A re-judge asks the same judge the same question
again instead, from the evidence the cell's kind rendered for its first judge, which the cell's
trace stores — never by re-rendering it, which would need the kind's renderer as it was then.

This module holds which dims failed, how a re-judge's outcomes land on the result, and the one
answer to "can this result's judge input be rebuilt from what its run recorded?"
(:func:`reproducible_judge_inputs`) — asked by :func:`~threetears.evals.run.lifecycle.rejudge_result` before it pays
for a call and by the judge freeze before it renders one. Every refusal exists because a re-score
under an apparatus the run did not record would be a different measurement filed under the old one.

**Claim criteria** are re-judged beside the dims, by the same rule (:func:`reproducible_claim_inputs`): from the claim
evidence the cell's trace stores, by the run's judge pin, and only under the definition the cell recorded for each
criterion (``EvalResult.claim_fingerprints``), refused by name when today's fingerprints otherwise. A lost criterion
is graded again whole; a completed grade is never asked again, a lost ground step on it included, since its truth
stands. The one exception is a completed grade whose web step was lost alone (its tally's ``web_loss``): that step,
and only that step, is finished, over the claims it left lost, and the checks it made are never searched again. A
criterion or web step lost to the trace's cap (``evidence_over_cap``) is never graded again: its evidence is the
same, so the grade would outgrow the trace again, and a re-judge with nothing else to do refuses it by name. A
criterion whose tally waited on its trace (``trace_pending``) costs no call and passes no apparatus check
(:func:`settled_pending_claims`): its tally is recomputed from the grade the trace stores
(:func:`~threetears.evals.kernel.claims.grading.grade_tally`), and once the cell's writes are done a pending criterion
whose trace was never stored is lost (``trace_lost``). A run settles its own pending rows when a holding of it ends and
when one takes it up (:func:`settle_pending_claims`), and a re-judge settles any left. Claims calls bind no inputs, so a
replay keys each by its prompt: a document changed since the recording is another call, and misses.

**Grading under today's definition is asked for, never fallen back to** (:data:`ClaimsDefinition`, ``"current"``):
every criterion recorded under another fingerprint than today's is graded again whole from what its cell stored
(:func:`current_claim_inputs`), completed or lost, and the grade, tally and fingerprint it replaced are kept on a
``ClaimRegrade`` (:func:`apply_claim_regrade`), never read as current. **It searches nothing:** a live search would
grade an old cell against pages read today, so a criterion with a web budget reads the web checks the cell stored
(``stored_web``), and a claim today's grade nominates with no stored check of it reads unchecked (``web_unstored``).
"""

from __future__ import annotations

from collections.abc import Collection, Mapping, Sequence
from typing import TYPE_CHECKING, Final, Literal, NamedTuple, Protocol

from threetears.evals.kernel.claims.derived import ClaimDerivation
from threetears.evals.kernel.claims.grading import (
    CriterionLoss,
    GradedCriterion,
    claim_evidence_digest,
    claim_payload_bytes,
    criterion_fingerprints,
    grade_tally,
    refuse_web_without_search,
    stored_claim_evidence,
    stored_claim_tallies,
)
from threetears.evals.kernel.claims.web import StoredCheck, stored_checks
from threetears.evals.kernel.errors import ConflictError, NotFoundError, StorageError, ValidationFailedError
from threetears.evals.kernel.run_pages import iter_stored_results
from threetears.evals.schema.logs import get_logger
from threetears.evals.schema.web_search import WebSearch
from threetears.evals.kernel.scoring import boundary_dim_names
from threetears.evals.kernel.template_content import template_edited_since
from threetears.evals.schema.models import (
    CLAIM_PENDING,
    CLAIM_TRACE_BYTES,
    DEFAULT_JUDGE_TEMPERATURE,
    NON_TERMINAL_RUN_STATUSES,
    OUTCOME_DIM_ID,
    TRANSCRIPT_DIM_ID,
    ClaimRegrade,
    ClaimRegradePrior,
    ClaimRescore,
    JudgedArtifact,
    JudgeRescore,
    judge_config_of,
    scored_dim_ids,
)
from threetears.evals.run.judge import JUDGE_REQUEST_SETTINGS
from threetears.evals.run.judge_service import fold_judge_outcomes, judge_config_ids_for
from threetears.evals.kernel.remedies import FIND_JUDGE_CONFIG, FIND_TEMPLATE, FIND_TEST_CASE, RELAUNCH_TO_REJUDGE

log = get_logger(__name__)

if TYPE_CHECKING:
    from threetears.evals.kernel.storage import EvalStorage
    from threetears.evals.schema.completion import CompletionClient
    from threetears.evals.schema.models import (
        ClaimCut,
        ClaimEvidence,
        ClaimGrade,
        ClaimLoss,
        ClaimLossRecord,
        ClientRequestSettings,
        RoleUsage,
        EvalResult,
        EvalRun,
        EvalTemplate,
        EvalTestCase,
        EvalTrace,
        JudgeConfig,
        JudgeEvidence,
    )
    from threetears.evals.run.judge_service import JudgeOutcome

#: How a caller treats the run's recorded judge request settings. ``"today"``: the judge will be
#: CALLED, so the settings the client sends now must be the ones the run recorded, or the call
#: would be asked differently from the rest of the run. ``"as_recorded"``: nothing is sent (a
#: freeze renders prompts), so the recorded settings are honoured as they are and only their
#: absence refuses.
RequestSettingsPolicy = Literal["today", "as_recorded"]

#: Which definition a stored result's claim criteria are graded again under. ``"recorded"`` (the default): the one the
#: cell recorded for each (``EvalResult.claim_fingerprints``), so only a lost criterion, or a lost web step, is graded
#: again, and one whose definition moved is refused by name (:func:`reproducible_claim_inputs`). ``"current"``:
#: today's, so every criterion recorded under another fingerprint than today's is graded again whole, completed or
#: lost, and one already under today's is left as it is, unless an earlier such re-grade lost it
#: (:func:`current_claim_inputs`).
ClaimsDefinition = Literal["recorded", "current"]


class JudgeInputStore(Protocol):
    """The reads :func:`reproducible_judge_inputs` makes, and no more.

    Structural, so a host's own storage satisfies it by having the methods. The scope parameters
    are positional-only, which lets this port say ``scope_id`` — the engine's word for a partition
    it never interprets — while an implementation names what it partitions by.
    """

    def load_template(self, template_id: str, scope_id: str, /) -> EvalTemplate | None:
        """One template within a scope, or ``None`` when it does not resolve."""
        ...

    def load_judge_config(self, config_id: str, scope_id: str, /) -> JudgeConfig | None:
        """One versioned judge config within a scope, or ``None`` when it does not resolve."""
        ...

    def load_test_case(self, test_case_id: str, scope_id: str, /) -> EvalTestCase | None:
        """One test case within a scope, or ``None`` when it does not resolve."""
        ...

    def load_eval_trace(self, result_id: str, scope_id: str, /) -> EvalTrace | None:
        """One result's stored trace within a scope, or ``None`` when none is stored."""
        ...


class ReproducibleJudgeInputs(NamedTuple):
    """The stored records a result's judge calls are rebuilt from, each the one its run recorded."""

    template: EvalTemplate
    test_case: EvalTestCase
    #: What the first judge read, as the cell's kind rendered it — stored on the cell's trace.
    judge_evidence: JudgeEvidence
    #: The kind's declaration that picked the first judge's axes, stored beside the evidence.
    judged_artifact: JudgedArtifact
    #: The versioned config per dim, for the dims asked for that have one.
    configs: dict[str, JudgeConfig]
    #: Every dim this result was judged on, in the order the judge phase calls them.
    dims: list[str]
    #: The run's judge pin, which the check refuses a run without.
    judge_model: str
    #: The cell's claim evidence, whose units its unit dimensions were judged on; None for a cell that stores none.
    claim_evidence: ClaimEvidence | None = None


def reproducible_judge_inputs(
    storage: JudgeInputStore,
    result: EvalResult,
    run: EvalRun,
    scope_id: str,
    *,
    request_settings: RequestSettingsPolicy,
    config_dims: Collection[str] | None = None,
    same_judge_dims: Collection[str] = (),
) -> ReproducibleJudgeInputs:
    """Load what a result's judge calls read, refusing any input its run did not record.

    The one check behind both a re-judge and a judge freeze: each input a re-render needs — the
    scored dim set, the judge pin, the versioned config per dim, the request settings, the
    template's intent and rubric, the test case, and the evidence the cell's kind rendered for
    its judge — must be the one the run recorded, or the result is refused naming it. Falling
    back to today's value for any of them would render a different question and file it under
    the old one.

    :param storage: The eval store the result lives in.
    :param result: The result whose judge input is rebuilt.
    :param run: Its run.
    :param scope_id: The partition they live in.
    :param request_settings: How the run's recorded judge request settings are treated — see
        :data:`RequestSettingsPolicy`.
    :param config_dims: The dims whose recorded configs must load; ``None`` for every dim the run judged.
    :param same_judge_dims: The dims the caller asks again AS the judge that first asked them (a re-judge, a judge
        repeat), rather than as a judge of its own choosing (a second judge, a freeze). Each must have been
        asked by the prompt the judge sends it today — the built-in prompt, or its recorded config with the
        engine's reply-format suffix: the result must record that prompt's identity for it, and it must be
        today's.
    :return: The records.
    :raises ValidationFailedError: An input the run recorded cannot be reproduced, naming it.
    :raises NotFoundError: A record the run names (template, judge config, test case) does not load.
    """
    if run.status in NON_TERMINAL_RUN_STATUSES:
        raise ValidationFailedError(
            f"run '{run.id}' is {run.status} — its results are still being written",
            remedy=f"wait for it to end (job_poll run:{run.id}), then ask again",
        )
    judge_model = recorded_judge_pins(run, request_settings=request_settings)
    template = judged_template(storage, run, scope_id)
    # What the first judge read, and the declaration that picked its axes, as the cell stored
    # them. Read before anything is derived from the dim set, because the declaration picks it.
    trace = storage.load_eval_trace(result.id, scope_id)
    if trace is None or trace.judge_evidence is None or trace.judged_artifact is None:
        raise ValidationFailedError(
            f"result '{result.id}' stores no judge evidence, so what its judge read cannot be sent again",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    dims = recorded_judged_dims(run, template, trace.judged_artifact)
    # A result scored under a config its run did not record read a prompt nothing else names. A configured judge's
    # recorded identity names its config before the reply format's fingerprint, and a built-in prompt's identity
    # is the run's "no config" for its dim.
    assert run.judge_config_ids is not None  # recorded_judge_pins refuses a run without
    for dim, config_id in result.judge_config_ids.items():
        recorded = run.judge_config_ids.get(dim)
        if recorded != judge_config_of(config_id):
            raise ValidationFailedError(
                f"result '{result.id}' was scored on {dim} by config '{config_id}' while its run recorded "
                f"{recorded!r}, so which prompt the judge read is ambiguous",
                remedy=RELAUNCH_TO_REJUDGE,
            )
    _refuse_another_judge_prompt(
        result,
        run.judge_config_ids,
        [dim for dim in dims if dim in same_judge_dims],
        judge_config_ids_for(template.rubric, run.judge_config_ids, judged_artifact=trace.judged_artifact),
    )
    configs = recorded_judge_configs(
        storage, run, dims if config_dims is None else [dim for dim in dims if dim in config_dims], scope_id
    )
    test_case = storage.load_test_case(result.test_case_id, scope_id)
    if test_case is None:
        raise NotFoundError("test_case", result.test_case_id, remedy=FIND_TEST_CASE)
    return ReproducibleJudgeInputs(
        template=template,
        test_case=test_case,
        judge_evidence=trace.judge_evidence,
        judged_artifact=trace.judged_artifact,
        configs=configs,
        dims=dims,
        judge_model=judge_model,
        claim_evidence=trace.claim_evidence,
    )


#: What a re-grade under today's definition takes again of a criterion already graded under it: the whole criterion,
#: or its ground or web step, with the loss (:func:`_loss_graded_again`).
_LostUnderToday = tuple[Literal["criterion", "ground", "web"], str]


class _UnderToday(NamedTuple):
    """What grading claim criteria again under today's definition reads beside the stored records, for each criterion
    it grades again (:func:`current_claim_inputs`), and why each is due."""

    #: Each criterion's fingerprint today.
    today: Mapping[str, str]
    #: The definition the result records each criterion under (:func:`_recorded_claim_fingerprint`): a grade the trace
    #: holds under today's fingerprint while the result records another is a lost result write's, which a re-grade
    #: replaces without keeping (:func:`_kept_when_regraded`).
    recorded: Mapping[str, str | None]
    #: Each criterion with a web budget -> the web checks its cell's trace stores, which its web step reads instead of
    #: searching (empty where none was stored).
    stored_web: Mapping[str, tuple[StoredCheck, ...]]
    #: Each criterion due because an earlier re-grade under today's definition lost it, whole or a step, with what it
    #: lost and the loss (:func:`_regrade_lost_under_today`); every other criterion is due because the result records
    #: it under another definition than today's.
    lost: Mapping[str, _LostUnderToday]


class ReproducibleClaimInputs(NamedTuple):
    """What a re-judge of a result's lost claim criteria reads, each as its run recorded it, and what it grades again."""

    template: EvalTemplate
    test_case: EvalTestCase
    #: The run's judge pin, which every claims call is sent on.
    judge_model: str
    #: The cell's trace as stored, whose claim evidence a criterion is graded again from.
    trace: EvalTrace
    #: The lost criteria to grade again whole, in the template's order.
    regrade: tuple[str, ...]
    #: The completed criteria whose lost web step alone is finished, in the template's order.
    web_steps: tuple[str, ...] = ()
    #: The cut the cell's tallies are counted under (``EvalResult.claim_cut``): a criterion graded again is graded from
    #: the trace's evidence and counted under this cut, so a re-judge of a re-cut cell keeps it counted under the re-cut.
    cut: ClaimCut | None = None
    #: What ``regrade`` is graded again under today's definition from, and why each is due
    #: (:func:`current_claim_inputs`); None when they are graded under the one the cell recorded, whose web step
    #: searches live.
    current: _UnderToday | None = None

    @property
    def claim_evidence(self) -> ClaimEvidence:
        """The claim evidence the cell's trace stores, that each criterion is graded again from."""
        evidence = self.trace.claim_evidence
        assert evidence is not None  # reproducible_claim_inputs refuses a trace without it
        return evidence


#: The loss a criterion, or its web step, is never graded again from: the trace's cap. The evidence a re-judge reads is
#: the evidence the cell graded, so the grade would outgrow the trace again, and the calls would be paid to fail.
_UNCHANGED_EVIDENCE_LOSS: Final = "evidence_over_cap"


def claims_due_rejudge(result: EvalResult) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What a re-judge of ``result`` grades again of its claim criteria, paying for it: each lost one, whole, and each
    completed one whose web step was lost alone (its tally's ``web_loss``), that step alone; neither one lost to the
    trace's cap. A criterion still pending (``trace_pending``) is none of them: it is no loss, and is settled from its
    stored grade with no call (:func:`settled_pending_claims`).

    :param result: The stored result.
    :return: The criteria to grade again whole, and those whose web step is finished, each in the result's order.
    """
    whole = tuple(
        name for name, loss in result.claim_failures.items() if loss not in (_UNCHANGED_EVIDENCE_LOSS, CLAIM_PENDING)
    )
    web = tuple(
        name
        for name, tally in result.claim_tallies.items()
        if tally.web_loss is not None and tally.web_loss != _UNCHANGED_EVIDENCE_LOSS
    )
    return whole, web


def _claims_over_the_trace(result: EvalResult) -> tuple[str, ...]:
    """The claim criteria ``result`` lost, whole or their web step, to the trace's cap, which no re-judge grades again.

    :param result: The stored result.
    :return: Their names, in the result's order.
    """
    lost = [name for name, loss in result.claim_failures.items() if loss == _UNCHANGED_EVIDENCE_LOSS]
    webbed = [name for name, tally in result.claim_tallies.items() if tally.web_loss == _UNCHANGED_EVIDENCE_LOSS]
    return tuple([*lost, *webbed])


def refuse_claims_over_the_trace(result: EvalResult) -> None:
    """Refuse a claims re-judge whose only criteria to grade again were lost to the trace's cap, before any call.

    :param result: The stored result.
    :raises ValidationFailedError: It holds such a criterion and nothing else of its claims to grade again.
    """
    if any(claims_due_rejudge(result)) or not (over := _claims_over_the_trace(result)):
        return
    raise ValidationFailedError(
        f"result '{result.id}' lost claim criteria {', '.join(map(repr, over))} to the trace's cap "
        f"({_UNCHANGED_EVIDENCE_LOSS}), and a re-judge grades the same evidence: the grade would outgrow the trace "
        "again, so it is never graded again",
        remedy="have the kind truncate the documents it hands the claims grader so the evidence fits, and run the "
        "cell again",
    )


def reproducible_claim_inputs(
    storage: JudgeInputStore,
    result: EvalResult,
    run: EvalRun,
    scope_id: str,
    *,
    client: CompletionClient,
    web: WebSearch | None = None,
) -> ReproducibleClaimInputs:
    """Load what a re-judge of ``result``'s lost claim criteria reads, refusing any input its run did not record.

    The claims half of :func:`reproducible_judge_inputs`, by the same rule: the run has ended, its judge pin and its
    request settings are today's (``request_settings="today"``, since a call is sent), its template was not edited
    since it launched, and its case loads. Each lost criterion is graded again whole from the claim evidence the trace
    stores, only under the definition the cell recorded for it (``EvalResult.claim_fingerprints``): today's
    fingerprint otherwise, or none recorded, refuses it by name, as a dim asked by another prompt is refused. A
    completed grade is never asked again, except that a grade whose web step was lost alone has that step finished,
    under the same rule, from the grade the trace stores (:func:`claims_due_rejudge`). One lost to the trace's cap is
    left as it is, and refused by name when it is all there is (:func:`refuse_claims_over_the_trace`). A pending
    criterion (``trace_pending``) is settled with no call and under none of these checks
    (:func:`settle_pending_claims`) before this is asked; one still pending here holds no stored grade, and is graded
    again.

    :param storage: The eval store the result lives in.
    :param result: The result whose claim criteria are re-judged.
    :param run: Its run.
    :param scope_id: The partition they live in.
    :param client: The judge's client every claims call would be sent on, which names its model; today's
        fingerprints are read through it.
    :param web: The web search a lost criterion with a web budget, or a lost web step, is graded again on, live, as
        the run's launch required; ``None`` refuses such a criterion by name, before any call.
    :return: The records, and the criteria to grade again.
    :raises ValidationFailedError: The result lost no criterion and no web step, or only to the trace's cap; the run
        is still running or recorded no judge; a criterion it lost is no longer the template's, declares a web budget
        and no web search is given, would grade under another definition than the cell recorded, or has no stored
        claim evidence (or, for a web step, no stored grade) to be graded again from.
    :raises NotFoundError: The template or the case does not load.
    """
    refuse_claims_over_the_trace(result)
    whole, webbed = claims_due_rejudge(result)
    if not whole and not webbed:
        raise ValidationFailedError(
            f"result '{result.id}' lost no claim criterion and no web step, so there is none to re-judge",
            remedy="read its claim readings as they are",
        )
    if run.status in NON_TERMINAL_RUN_STATUSES:
        raise ValidationFailedError(
            f"run '{run.id}' is {run.status} — its results are still being written",
            remedy=f"wait for it to end (job_poll run:{run.id}), then ask again",
        )
    judge_model = recorded_judge_pins(run, request_settings="today", claims_only=True)
    template = judged_template(storage, run, scope_id)
    criteria = {criterion.name: criterion for criterion in template.claim_criteria}
    if strays := sorted({*whole, *webbed} - set(criteria)):
        raise ValidationFailedError(
            f"result '{result.id}' lost claim criteria {', '.join(map(repr, strays))}, which template "
            f"'{template.id}' no longer declares",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    regrade = tuple(name for name in criteria if name in whole)
    web_steps = tuple(name for name in criteria if name in webbed)
    refuse_unsearched_claims(template, (*regrade, *web_steps), web=web)
    trace = storage.load_eval_trace(result.id, scope_id)
    if trace is None or trace.claim_evidence is None:
        raise ValidationFailedError(
            f"result '{result.id}' lost claim criteria {', '.join(map(repr, (*regrade, *web_steps)))}, and its trace "
            "stores no claim evidence to grade them again from",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    if unstored := [
        name
        for name in web_steps
        if name not in trace.claim_grades or trace.claim_grades[name].web_loss != result.claim_tallies[name].web_loss
    ]:
        raise ValidationFailedError(
            f"result '{result.id}' lost the web step of claim criteria {', '.join(map(repr, unstored))}, and its "
            "trace stores no grade of theirs that lost it, to finish the step from",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    today = criterion_fingerprints(template, client)
    for name in (*regrade, *web_steps):
        recorded = result.claim_fingerprints.get(name)
        if recorded is None:
            raise ValidationFailedError(
                f"result '{result.id}' records no fingerprint for claim criterion {name!r}, so the definition it would "
                "be graded again under cannot be told to be the one its run graded",
                remedy=RELAUNCH_TO_REJUDGE,
            )
        if recorded != today[name]:
            raise ValidationFailedError(
                f"result '{result.id}' was due claim criterion {name!r} under fingerprint {recorded[:12]}, and it would "
                f"now be graded under {today[name][:12]}; a new grade would be a different instrument's",
                remedy=RELAUNCH_TO_REJUDGE,
            )
    test_case = storage.load_test_case(result.test_case_id, scope_id)
    if test_case is None:
        raise NotFoundError("test_case", result.test_case_id, remedy=FIND_TEST_CASE)
    return ReproducibleClaimInputs(
        template=template,
        test_case=test_case,
        judge_model=judge_model,
        trace=trace,
        regrade=regrade,
        web_steps=web_steps,
        cut=result.claim_cut,
    )


def _recorded_claim_fingerprint(result: EvalResult, name: str) -> str | None:
    """The definition ``result`` records it graded claim criterion ``name`` under.

    :param result: The stored result.
    :param name: The criterion.
    :return: Its ``claim_fingerprints`` entry, else its tally's fingerprint; None where it records neither.
    """
    recorded = result.claim_fingerprints.get(name)
    if recorded is None and (tally := result.claim_tallies.get(name)) is not None:
        return tally.criterion_fingerprint
    return recorded


#: The losses a re-grade under today's definition leaves standing, never retried: the trace's cap (the same evidence
#: outgrows it again), a pending tally (no loss), undeclared documents (nothing the cell stored changes), and the
#: unresolved ceiling (the grader's own reading of the cell, which is what it measures).
_REGRADE_LOSSES_KEPT: Final[frozenset[str]] = frozenset(
    {_UNCHANGED_EVIDENCE_LOSS, CLAIM_PENDING, "documents_undeclared", "unresolved_over_ceiling"}
)


def _regrade_lost_under_today(result: EvalResult, today: Mapping[str, str]) -> frozenset[str]:
    """The claim criteria a re-grade under today's definition moved to today's fingerprint and lost: whole, or its
    ground or web step, to anything but :data:`_REGRADE_LOSSES_KEPT`. A re-grade that fails (a provider error, a
    reply cut short, a hold its calls outgrew) still records today's fingerprint, since that is the definition it
    was graded under, and its loss pools as any loss under today's does; so it is graded again under today's by the
    same route, from what the cell stored, rather than left with no route back.

    :param result: The stored result.
    :param today: Today's fingerprint of each criterion the template declares.
    :return: Their names.
    """
    moved_by_a_regrade = {
        name
        for record in result.claim_regrades
        for name, fingerprint in record.fingerprints.items()
        if fingerprint == today.get(name)
    }
    return frozenset(
        name
        for name in moved_by_a_regrade
        if _recorded_claim_fingerprint(result, name) == today[name] and _loss_graded_again(result, name) is not None
    )


def _loss_graded_again(result: EvalResult, name: str) -> _LostUnderToday | None:
    """What of claim criterion ``name`` the result lost that a re-grade takes again: the whole criterion, or its ground
    or web step, with the loss, the first of them not in :data:`_REGRADE_LOSSES_KEPT`; None where it lost nothing a
    re-grade takes.

    :param result: The stored result.
    :param name: The criterion.
    :return: What was lost and the loss, or None.
    """
    tally = result.claim_tallies.get(name)
    losses: list[tuple[Literal["criterion", "ground", "web"], str | None]] = (
        [("criterion", result.claim_failures.get(name))]
        if tally is None
        else [("ground", tally.ground_loss), ("web", tally.web_loss)]
    )
    return next(((lost, loss) for lost, loss in losses if loss is not None and loss not in _REGRADE_LOSSES_KEPT), None)


def _refuse_a_regrade_past_the_trace(result_id: str, inputs: ReproducibleClaimInputs) -> None:
    """Refuse, before anything is spent, a re-grade whose trace would outgrow :data:`CLAIM_TRACE_BYTES` with the old
    grades it keeps: the claim evidence, the grades it leaves, every grade it keeps as replaced (those kept before and
    each it replaces), and room for each new grade, sized as the grade it replaces. The old grade is never dropped to
    make room (owner, 2026-12-11: the old grade is kept), so a cell with no room for both is refused by name rather
    than graded and then lost, its calls paid, when the store refuses the trace.

    :raises ValidationFailedError: It would not fit.
    """
    trace, moved = inputs.trace, inputs.regrade
    # Each new grade sized as the grade it replaces: the same claim evidence, graded again.
    held = claim_payload_bytes(inputs.claim_evidence, trace.claim_grades, kept_after_regrade(inputs))
    if held <= CLAIM_TRACE_BYTES:
        return
    raise ValidationFailedError(
        f"result '{result_id}''s claim criteria {', '.join(map(repr, moved))} would be graded again beside the grades "
        f"they replace, which the trace keeps: with a new grade the size of each old one, its claims payload would "
        f"take {held} bytes, and CLAIM_TRACE_BYTES allows {CLAIM_TRACE_BYTES}, so the grade could not be stored "
        "after it was paid for",
        remedy="run the cell again, which grades it under today's definition in a trace of its own",
    )


def current_claim_inputs(
    storage: JudgeInputStore,
    result: EvalResult,
    run: EvalRun,
    scope_id: str,
    *,
    client: CompletionClient,
) -> ReproducibleClaimInputs | None:
    """Load what grading ``result``'s claim criteria again under today's definition reads, refusing by name, before
    anything is written or spent, any input today's definition needs that the cell did not store.

    The criteria graded again are every one the template declares that the result holds (tallied or lost) under
    another fingerprint than today's (:func:`~threetears.evals.kernel.claims.grading.criterion_fingerprints`), or
    under none recorded, whether its grade completed, lost a step, or was lost whole; and every one an earlier re-grade
    under today's definition lost, whole or a step (:func:`_regrade_lost_under_today`). Any other already under today's
    is left as it is. Each is graded again whole from what the cell stored and nothing else: the claim evidence and
    documents its trace keeps (counted under the cut the result records, so a cell a re-measure re-cut stays counted
    under the re-cut), its case's reference key, and the run's recorded judge, asked as the run asked it
    (``request_settings="today"``); its template must not have been edited since the run launched. A criterion that
    reads groundedness (``grounded_in``) needs the documents the candidate was given: a cell whose evidence declares
    none is refused naming it.

    **A criterion with a web budget searches nothing**: its web step reads the web checks the cell's trace stores for
    it (``stored_web``): its grade's and every grade it replaced (``EvalTrace.claim_grades_replaced``), newest first.
    Each stored check keeps what a reading call is shown (every window's text, title, address and whether it was the
    snippet only), so it is read again in full under today's prompts; what is not stored is the pages beyond their
    windows, so no new window is cut and nothing is searched. A claim today's grade nominates with no stored check made
    of a claim said at its place reads unchecked (``web_unstored``). A stored check is read only against the claim
    evidence its grade graded: a grade holding checks of other claim evidence than the trace stores places its claims
    in a text the cell no longer holds, so the criterion is refused naming it. A criterion lost to the trace's cap
    (``evidence_over_cap``) is graded again too, unlike a re-judge under the recorded definition: today's grade cites by
    id and may fit where the old one did not; one that outgrows the trace again is lost again, its calls paid.

    :param storage: The eval store the result lives in.
    :param result: The stored result.
    :param run: Its run.
    :param scope_id: The partition they live in.
    :param client: The judge's client the calls would be sent on, which names its model; today's fingerprints are
        read through it.
    :return: The records and the criteria to grade again, each with today's fingerprint (``today``); None when every
        criterion the result holds is already under today's definition and no earlier re-grade under it lost one.
    :raises ValidationFailedError: The run is still running or recorded no judge, its template was edited since it
        launched, or a criterion to grade again has no stored claim evidence, reads groundedness and the cell stored
        no documents, or has a web budget and a stored grade holding web checks of other claim evidence than the trace
        stores; or the trace has no room for the old grades it keeps beside new ones of their size
        (:data:`CLAIM_TRACE_BYTES`).
    :raises NotFoundError: The template or the case does not load.
    """
    if run.status in NON_TERMINAL_RUN_STATUSES:
        raise ValidationFailedError(
            f"run '{run.id}' is {run.status} — its results are still being written",
            remedy=f"wait for it to end (job_poll run:{run.id}), then ask again",
        )
    judge_model = recorded_judge_pins(run, request_settings="today", claims_only=True)
    template = judged_template(storage, run, scope_id)
    today = criterion_fingerprints(template, client)
    held = {*result.claim_tallies, *result.claim_failures}
    retried = _regrade_lost_under_today(result, today)
    moved = tuple(
        name
        for name in today
        if name in held and (_recorded_claim_fingerprint(result, name) != today[name] or name in retried)
    )
    if not moved:
        return None
    trace = storage.load_eval_trace(result.id, scope_id)
    if trace is None or trace.claim_evidence is None:
        raise ValidationFailedError(
            f"result '{result.id}' was graded on claim criteria {', '.join(map(repr, moved))} under an earlier "
            "definition, and its trace stores no claim evidence to grade them again from under today's",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    evidence = trace.claim_evidence
    criteria = {criterion.name: criterion for criterion in template.claim_criteria}
    undocumented = [name for name in moved if criteria[name].grounded_in is not None]
    if evidence.segments and evidence.documents is None and undocumented:
        raise ValidationFailedError(
            f"result '{result.id}''s claim criteria {', '.join(map(repr, undocumented))} read groundedness against the "
            "documents its candidate was given, and its cell stored none (its claim evidence declares no documents), "
            "so today's definition cannot grade them from what was stored",
            remedy="run the cell again with a kind that declares the documents its candidate was given",
        )
    digest = claim_evidence_digest(evidence)
    stored_web: dict[str, tuple[StoredCheck, ...]] = {}
    lost: dict[str, _LostUnderToday] = {}
    for name in (name for name in retried if name in moved):
        graded_again = _loss_graded_again(result, name)
        assert graded_again is not None  # _regrade_lost_under_today takes a criterion for this loss alone
        lost[name] = graded_again
    for name in (name for name in moved if criteria[name].web is not None):
        graded = trace.claim_grades.get(name)
        grades = [*([] if graded is None else [graded]), *reversed(trace.claim_grades_replaced.get(name, []))]
        if elsewhere := [grade for grade in grades if grade.web and grade.claim_evidence_digest != digest]:
            raise ValidationFailedError(
                f"result '{result.id}''s claim criterion {name!r} is graded again from the web checks its cell "
                f"stored, and {len(elsewhere)} of its stored grades holding them graded other claim evidence "
                f"({', '.join(sorted({grade.claim_evidence_digest[:12] for grade in elsewhere}))}) than its trace "
                f"stores ({digest[:12]}): the claims those checks were made of were said in a text the cell no longer "
                "holds, so what was stored cannot be read again for a claim today's definition lists",
                remedy="run the cell again, which searches live",
            )
        stored_web[name] = stored_checks(grades)
    test_case = storage.load_test_case(result.test_case_id, scope_id)
    if test_case is None:
        raise NotFoundError("test_case", result.test_case_id, remedy=FIND_TEST_CASE)
    inputs = ReproducibleClaimInputs(
        template=template,
        test_case=test_case,
        judge_model=judge_model,
        trace=trace,
        regrade=moved,
        cut=result.claim_cut,
        current=_UnderToday(
            today={name: today[name] for name in moved},
            recorded={name: _recorded_claim_fingerprint(result, name) for name in moved},
            stored_web=stored_web,
            lost=lost,
        ),
    )
    _refuse_a_regrade_past_the_trace(result.id, inputs)
    return inputs


def kept_after_regrade(inputs: ReproducibleClaimInputs) -> dict[str, list[ClaimGrade]]:
    """Every grade a claims re-judge's trace keeps as replaced once it is written: those it kept before, and, under
    today's definition (``inputs.current``), each grade a criterion graded again replaces, appended after them. The
    one rule for both what the trace's cap counts before anything is spent and what :func:`apply_claim_regrade`
    writes, so the two never drift apart.

    :param inputs: What the re-judge read.
    :return: criterion -> the grades kept, oldest first.
    """
    kept = {name: list(grades) for name, grades in inputs.trace.claim_grades_replaced.items()}
    if (current := inputs.current) is not None:
        for name in inputs.regrade:
            old = inputs.trace.claim_grades.get(name)
            if old is not None and _kept_when_regraded(old, current.today[name], current.recorded[name]):
                kept.setdefault(name, []).append(old)
    return kept


def _kept_when_regraded(old: ClaimGrade, today: str, recorded: str | None) -> bool:
    """Whether a re-grade under today's definition keeps the grade the trace holds as one it replaced.

    It does, unless the grade is under today's fingerprint while the result records another: then a result write lost
    after its trace's landed, the grade that write replaced is already kept, and this one replaced nothing the result
    ever read (:func:`apply_claim_regrade`). The cap check counts the kept grades by the same rule, so it neither
    counts that grade twice nor refuses a cell that fits.

    :param old: The grade the trace holds for the criterion.
    :param today: The criterion's fingerprint today.
    :param recorded: The fingerprint the result records for it.
    :return: True where the grade is kept.
    """
    return not (old.criterion_fingerprint == today != recorded)


def apply_claim_regrade(
    result: EvalResult,
    inputs: ReproducibleClaimInputs,
    regraded: Mapping[str, GradedCriterion | CriterionLoss],
    *,
    usage: list[RoleUsage],
    cost_usd: float | None,
    losses: Mapping[str, ClaimLossRecord] | None = None,
) -> tuple[EvalResult, EvalTrace]:
    """Land a re-grade under today's definition on the result and its trace, keeping what it replaced.

    Each criterion graded again lands its new tally on the result and its grade on the trace, or, lost under today's
    definition, its loss on the result with its old tally and grade taken from where readers read them; either way
    the result records today's fingerprint for it. What the result held for it before (its fingerprint, and tally or
    loss) is kept on a :class:`~threetears.evals.schema.models.ClaimRegrade` appended to the result, and the grade the
    trace held for it is appended to the trace's ``claim_grades_replaced``, in the trace's own write, which lands
    first: no reading reads either. Every other criterion is left as it stands.

    **A result write that lost after its trace's landed is no prior.** Then the trace holds a grade under today's
    fingerprint (the lost write's, and the grade it replaced is already on ``claim_grades_replaced``) while the result
    still records another; that grade replaced nothing the result ever read, so it is dropped rather than kept as the
    one this re-grade replaced, and the record's ``prior`` names what the result still holds.

    :param result: The stored result. Not mutated.
    :param inputs: What the re-grade read (:func:`current_claim_inputs`).
    :param regraded: criterion -> its new grade, or its loss with the claim step that raised it, for each of
        ``inputs.regrade``. A criterion graded again drops the step its earlier loss named.
    :param usage: The re-grade's judge-role usage rows.
    :param cost_usd: What it cost; ``None`` when any call went unpriced.
    :param losses: criterion -> the re-grade's own record of its calls and the failure that lost it, or a step of it;
        each criterion graded again drops the record the trace held for it and takes this one where given.
    :return: The result as it now stands, and the trace to store before it.
    :raises ValueError: ``inputs`` holds no today's fingerprints, ``result`` records a criterion under another
        definition than ``inputs`` read, ``regraded`` does not name exactly the criteria it grades again, a new tally
        is not under today's fingerprint, or ``losses`` names a criterion not graded again.
    """
    current = inputs.current
    if current is None:
        raise ValueError("a re-grade under today's definition reads today's fingerprints (current_claim_inputs)")
    today = current.today
    if moved := sorted(
        name for name in inputs.regrade if _recorded_claim_fingerprint(result, name) != current.recorded[name]
    ):
        raise ValueError(
            f"result '{result.id}' records claim criteria {moved} under another definition than its re-grade read"
        )
    if set(regraded) != set(inputs.regrade):
        raise ValueError(
            f"a claims re-grade grades again {sorted(inputs.regrade)}, and its outcomes name {sorted(regraded)}"
        )
    if stray := sorted(set(losses or {}) - set(regraded)):
        raise ValueError(f"a claims re-grade records losses for claim criteria {stray}, which it did not grade again")
    tallies = dict(result.claim_tallies)
    failures = dict(result.claim_failures)
    steps = dict(result.claim_failure_steps)
    fingerprints = dict(result.claim_fingerprints)
    grades = {name: grade for name, grade in inputs.trace.claim_grades.items() if name not in regraded}
    replaced = kept_after_regrade(inputs)
    prior: dict[str, ClaimRegradePrior] = {}
    lost: dict[str, ClaimLoss] = {}
    for name in inputs.regrade:
        prior[name] = ClaimRegradePrior(
            fingerprint=current.recorded[name],
            tally=result.claim_tallies.get(name),
            loss=result.claim_failures.get(name),
        )
        fingerprints[name] = today[name]
        outcome = regraded[name]
        # The step that lost it before goes with the loss it named; a new loss names its own, where a step raised it.
        steps.pop(name, None)
        if isinstance(outcome, CriterionLoss):
            tallies.pop(name, None)
            failures[name] = lost[name] = outcome.loss
            if outcome.step is not None:
                steps[name] = outcome.step
            continue
        if (graded_under := outcome.tally.criterion_fingerprint) != today[name]:
            raise ValueError(
                f"claim criterion {name!r} was graded again under fingerprint {graded_under[:12]}, and today's is "
                f"{today[name][:12]}"
            )
        failures.pop(name, None)
        tallies[name] = outcome.tally
        grades[name] = outcome.grade
    # A stored record described the grade a criterion graded again replaces, so it goes with it.
    records = {name: record for name, record in inputs.trace.claim_losses.items() if name not in regraded}
    records.update(losses or {})
    # Its room was checked without the documents' text maps; where the trace would not also hold them, they are
    # dropped as a whole and the drop recorded on the evidence and every tally.
    evidence = stored_claim_evidence(inputs.claim_evidence, grades, replaced)
    tallies = stored_claim_tallies(tallies, evidence)
    trace = inputs.trace.model_copy(
        update={
            "claim_evidence": evidence,
            "claim_grades": grades,
            "claim_losses": records,
            "claim_grades_replaced": replaced,
        }
    )
    record = ClaimRegrade(
        criteria=list(inputs.regrade),
        prior=prior,
        fingerprints={name: today[name] for name in inputs.regrade},
        lost=lost,
        judge_model=inputs.judge_model,
        usage=usage,
        cost_usd=cost_usd,
    )
    updated = result.model_copy(
        update={
            "claim_tallies": tallies,
            "claim_failures": failures,
            "claim_failure_steps": steps,
            "claim_fingerprints": fingerprints,
            "claim_regrades": [*result.claim_regrades, record],
        }
    )
    return updated, trace


def apply_claim_rejudge(
    result: EvalResult,
    inputs: ReproducibleClaimInputs,
    regraded: dict[str, GradedCriterion | CriterionLoss],
    *,
    usage: list[RoleUsage],
    cost_usd: float | None,
    losses: Mapping[str, ClaimLossRecord] | None = None,
) -> tuple[EvalResult, EvalTrace | None]:
    """Land a claims re-judge on the result and its trace where the claims phase would have put it.

    Each criterion graded again lands its tally on the result and its grade on the trace, or its loss again. A
    criterion whose web step was finished lands its grade and tally the same way, its web step's loss again, if any,
    on the tally and in the rescore's ``lost``: it is never lost whole. Every other criterion, tallied or lost, is left
    as it stands. A :class:`~threetears.evals.schema.models.ClaimRescore` recording it is appended, naming in
    ``skipped`` each criterion or web step lost to the trace's cap that it left as stored.

    :param result: The stored result. Not mutated.
    :param inputs: What the re-judge read (:func:`reproducible_claim_inputs`).
    :param regraded: criterion -> its new grade, or its loss with the claim step that raised it, for each of
        ``inputs.regrade`` (a criterion graded again drops the step its earlier loss named); and its grade with its
        web step finished for each of ``inputs.web_steps``.
    :param usage: The re-judge's judge-role usage rows.
    :param cost_usd: What it cost; ``None`` when any call went unpriced.
    :param losses: criterion -> the re-judge's own record of its calls and the failure that lost it, for each
        criterion it graded again that lost the cell or a step again. Each criterion graded again or finished drops
        the record the trace held for it, which described the grade it replaces, and takes this one where given.
    :return: The result as it now stands, and the trace to store first when a grade moved on it (``None`` when none
        did).
    :raises ValueError: ``regraded`` does not name exactly the criteria ``inputs`` grades again, names a loss for
        a criterion whose web step alone was finished, or ``losses`` names a criterion it did not grade again.
    """
    if set(regraded) != {*inputs.regrade, *inputs.web_steps}:
        raise ValueError(
            f"a claims re-judge grades again {sorted({*inputs.regrade, *inputs.web_steps})}, and its outcomes name "
            f"{sorted(regraded)}"
        )
    if whole := sorted(name for name in inputs.web_steps if isinstance(regraded[name], CriterionLoss)):
        raise ValueError(f"claim criteria {whole} had their web step finished, which never loses a criterion whole")
    if stray := sorted(set(losses or {}) - set(regraded)):
        raise ValueError(f"a claims re-judge records losses for claim criteria {stray}, which it did not grade again")
    tallies = dict(result.claim_tallies)
    failures = dict(result.claim_failures)
    steps = dict(result.claim_failure_steps)
    lost: dict[str, ClaimLoss] = {}
    grades: dict[str, ClaimGrade] = {}
    for name, outcome in regraded.items():
        # The step that lost it before goes with the loss it named; a new loss names its own, where a step raised it.
        steps.pop(name, None)
        if isinstance(outcome, CriterionLoss):
            failures[name] = lost[name] = outcome.loss
            if outcome.step is not None:
                steps[name] = outcome.step
            continue
        failures.pop(name, None)
        tallies[name] = outcome.tally
        grades[name] = outcome.grade
        if name in inputs.web_steps and outcome.tally.web_loss is not None:
            lost[name] = outcome.tally.web_loss
    trace: EvalTrace | None = None
    # A stored record described the grade a criterion graded again replaces, so it goes with it.
    records = {name: record for name, record in inputs.trace.claim_losses.items() if name not in regraded}
    records.update(losses or {})
    if grades or set(regraded) & set(inputs.trace.claim_grades) or records != inputs.trace.claim_losses:
        kept = {name: grade for name, grade in inputs.trace.claim_grades.items() if name not in regraded}
        held = {**kept, **grades}
        # As a re-grade's: the maps yield where the trace would not also hold them, the drop recorded.
        evidence = stored_claim_evidence(inputs.claim_evidence, held, inputs.trace.claim_grades_replaced)
        tallies = stored_claim_tallies(tallies, evidence)
        trace = inputs.trace.model_copy(
            update={"claim_evidence": evidence, "claim_grades": held, "claim_losses": records}
        )
    order = [name for name in (criterion.name for criterion in inputs.template.claim_criteria) if name in regraded]
    prior: dict[str, ClaimLoss] = {}
    for name in order:
        before = result.claim_tallies[name].web_loss if name in inputs.web_steps else result.claim_failures[name]
        assert before is not None  # a web step is finished only where its tally carries the loss
        prior[name] = before
    rescore = ClaimRescore(
        criteria=order,
        prior=prior,
        lost=lost,
        web_steps=list(inputs.web_steps),
        # Left as stored, never graded again: named, so a reader of the rescore sees what it did not re-judge and why.
        skipped={name: _UNCHANGED_EVIDENCE_LOSS for name in _claims_over_the_trace(result)},
        judge_model=inputs.judge_model,
        usage=usage,
        cost_usd=cost_usd,
    )
    # Every criterion moved is in exactly one of the two maps, and each new tally carries the fingerprint the cell
    # recorded for it (a regraded one was refused otherwise).
    updated = result.model_copy(
        update={
            "claim_tallies": tallies,
            "claim_failures": failures,
            "claim_failure_steps": steps,
            "claim_rescores": [*result.claim_rescores, rescore],
        }
    )
    return updated, trace


def settled_pending_claims(
    result: EvalResult,
    trace: EvalTrace | None,
    template: EvalTemplate,
    *,
    derivations: Mapping[str, ClaimDerivation],
    lose_untraced: bool = True,
) -> EvalResult | None:
    """``result`` with each criterion pending its trace (``trace_pending``) settled from what is stored, with no call.

    A pending criterion's tally is recomputed from the grade its trace stores and nothing else
    (:func:`~threetears.evals.kernel.claims.grading.grade_tally`: the grade records its ground step's loss, so a lost
    groundedness stays exactly that, and truth stands). Where its trace was never stored, or holds no claim evidence,
    it is lost (``trace_lost``) unless ``lose_untraced`` is False: lose one only once every write of the cell is done
    (its holding has ended), when a trace absent is a trace that never landed. A pending criterion whose trace holds its
    evidence and no grade for it, or that its template no longer declares, is left pending, for a re-judge.

    Read under no apparatus check: nothing is asked, so an edited template or moved request settings change nothing.
    The template is read for each criterion's ``grounded_in`` alone, which the grade's own claims are held to (a
    grade that disagrees with it is refused, never read as no groundedness).

    :param result: The stored result.
    :param trace: Its trace as stored, or ``None`` when none is.
    :param template: Its run's template.
    :param derivations: The host's readings of each criterion (``claim_derivations(profile)``), made with each tally.
    :param lose_untraced: Whether a criterion whose trace is absent is lost (``trace_lost``); False leaves it pending,
        for when the trace's write may still land (a take-up's start: an earlier holder's trace write is not fenced).
    :return: The result as it then stands, or ``None`` when no pending criterion was settled.
    :raises ValueError: A stored grade does not give a tally under its criterion.
    """
    pending = [name for name, loss in result.claim_failures.items() if loss == CLAIM_PENDING]
    if not pending:
        return None
    criteria = {criterion.name: criterion for criterion in template.claim_criteria}
    evidence = None if trace is None else trace.claim_evidence
    tallies = dict(result.claim_tallies)
    failures = dict(result.claim_failures)
    # A pending criterion was tallied when it was held back, so no claim step lost it; and a trace that never landed
    # is lost by none either.
    steps = {name: step for name, step in result.claim_failure_steps.items() if name not in pending}
    for name in pending:
        if evidence is None:
            if lose_untraced:
                failures[name] = "trace_lost"
            continue
        assert trace is not None
        if name not in trace.claim_grades or name not in criteria:
            continue
        tallies[name] = grade_tally(
            trace.claim_grades[name],
            evidence,
            criteria[name],
            derivation=derivations.get(name),
            # Counted under the cut the result records, as its other tallies are.
            cut=result.claim_cut,
        )
        failures.pop(name)
    if failures == result.claim_failures:
        return None
    return result.model_copy(
        update={"claim_tallies": tallies, "claim_failures": failures, "claim_failure_steps": steps}
    )


def settle_pending_claims(
    storage: EvalStorage,
    run_id: str,
    scope_id: str,
    template: EvalTemplate,
    *,
    through_epoch: int,
    derivations: Mapping[str, ClaimDerivation],
    lose_untraced: bool = True,
) -> list[str]:
    """Settle every row of a run whose claim criteria are pending their trace, written at or before a holding.

    Each row a holding at ``through_epoch`` or before wrote is settled as :func:`settled_pending_claims` settles it,
    conditionally on the row as read, so a row another writer moved meanwhile is left as it stands. A row a later
    holding wrote is never touched: its writes may still be in flight. Asked when a holding of the run ends, for its
    own rows and every earlier holding's, and when a holding takes the run up, for the earlier holdings' rows. A
    take-up recovers only rows whose grade is stored (``lose_untraced=False``): an earlier holder's trace write is not
    fenced by its lease, so it may still land, and only the holding's end loses a row whose trace is absent.

    **It never raises a row's failure**: a grade that gives no tally, a lost race or a store that fails leaves that
    row pending, logged, and the rest are settled; a re-judge settles it later. The host's claim reader failing is no
    row's failure: the row is settled with its derived readings marked unread. Blocking: called off the event loop.

    :param storage: The run's store.
    :param run_id: The run.
    :param scope_id: Its scope.
    :param template: The run's template, whose criteria name what each grade is held to.
    :param through_epoch: The latest holding whose rows are settled.
    :param derivations: The host's readings of each criterion, made with each tally; a reader's defect is raised.
    :param lose_untraced: Whether a row whose trace is absent is lost (``trace_lost``), or left pending.
    :return: The ids of the rows settled.
    :raises StorageError: The run's rows could not be listed.
    """
    if not template.claim_criteria:
        return []
    settled: list[str] = []
    for row in iter_stored_results(storage, run_id, scope_id):
        if row.lease_epoch > through_epoch or CLAIM_PENDING not in row.claim_failures.values():
            continue
        try:
            result, etag = storage.load_eval_result_with_etag(row.id, scope_id)
            if result is None or result.lease_epoch > through_epoch:
                continue
            updated = settled_pending_claims(
                result,
                storage.load_eval_trace(row.id, scope_id),
                template,
                derivations=derivations,
                lose_untraced=lose_untraced,
            )
            if updated is None:
                continue
            storage.replace_eval_result(updated, if_match=etag)
        except (ValueError, ConflictError, StorageError) as unsettled:
            # NOSILENT: the row stands with its criteria pending, which it records itself; a re-judge settles it.
            log.error(
                "eval_result %s (run %s, scope %s) keeps claim criteria pending their trace: %s",
                row.id,
                run_id,
                scope_id,
                unsettled,
            )
            continue
        settled.append(row.id)
    if settled:
        log.info("eval.settle_pending_claims run=%s scope=%s settled %d row(s)", run_id, scope_id, len(settled))
    return settled


def _refuse_another_judge_prompt(
    result: EvalResult, run_configs: dict[str, str], dims: list[str], today: dict[str, str]
) -> None:
    """Refuse re-asking a dim with today's prompt when it is not the one that first asked it.

    What a judge reads is an instrument with an identity: the built-in wording
    (:func:`~threetears.evals.schema.models.builtin_judge_config_id`), and a config's prompt with the reply-format
    suffix the engine appends to it (:func:`~threetears.evals.schema.models.configured_judge_config_id`). Asked
    again under another wording, a dim's new score is a different judge's, filed beside its run's other scores as
    if it were the same one.

    :param result: The result whose dims are re-asked.
    :param run_configs: The config set its run recorded; a dim with none in it is asked with the built-in prompt.
    :param dims: The dims re-asked as the judge that first asked them.
    :param today: What each dim would be asked by now
        (:func:`~threetears.evals.run.judge_service.judge_config_ids_for`).
    :raises ValidationFailedError: A dim's recorded prompt is not today's, or the result records none for it.
    """
    for dim in dims:
        recorded = result.judge_config_ids.get(dim)
        if recorded is None:
            raise ValidationFailedError(
                f"result '{result.id}' records no judge for {dim}: no judge phase of its run asked it, so there is no "
                "first judge to ask it again as",
                remedy=RELAUNCH_TO_REJUDGE,
            )
        if recorded != today[dim]:
            raise ValidationFailedError(
                f"result '{result.id}' was judged on {dim} by prompt '{recorded}', and the judge would now ask it "
                f"with '{today[dim]}'; a new score would be a different judge's",
                remedy=RELAUNCH_TO_REJUDGE,
            )


def request_settings_drift(recorded: ClientRequestSettings | None) -> str:
    """How the judge request settings a run recorded it asked for differ from the ones a judge call asks now, in words.

    Two settings can differ where this build cannot see: a run a newer build judged may record a field of the
    settings this build does not know, which its read keeps, so the two compare unequal while every field this
    build declares agrees — and printing both would show two identical values. That case, and only that case, is
    named as a field this build does not know: settings that are merely read from a newer minor's run, with nothing
    kept on them, compare equal to today's and are said to match.

    :param recorded: The judge request settings the run recorded it asked for (``judge_asked_settings``; ``None`` when
        it recorded none).
    :return: A clause for a refusal: "asked its judge for request settings ... and a judge call now asks for ...".
    """
    if recorded == JUDGE_REQUEST_SETTINGS:
        return f"asked its judge for the request settings a judge call now asks for ({JUDGE_REQUEST_SETTINGS!r})"
    # Unequal, yet equal in every declared field: the difference is a field a newer build wrote, which equality
    # compares (the minor a shape was read at is not compared, so a run a newer minor wrote is not this case).
    if recorded is not None and recorded.model_dump() == JUDGE_REQUEST_SETTINGS.model_dump():
        return (
            "asked its judge for request settings that match the ones a judge call now asks for "
            f"({JUDGE_REQUEST_SETTINGS!r}) "
            "in every field this build knows, and carry a field it does not, which a newer build recorded"
        )
    return f"asked its judge for request settings {recorded!r} and a judge call now asks for {JUDGE_REQUEST_SETTINGS!r}"


def recorded_judge_pins(run: EvalRun, *, request_settings: RequestSettingsPolicy, claims_only: bool = False) -> str:
    """The run's judge pin, refusing a run whose judging apparatus it did not record.

    One check behind every path that scores a result under a run's recorded judge — a re-judge, a
    freeze, and the judging of a witnessed cell as it is recorded — so a score is never filed under a
    judge, a config set or request settings the run does not name.

    :param run: The run.
    :param request_settings: How the run's recorded request settings are treated — see :data:`RequestSettingsPolicy`.
    :param claims_only: Whether the judge is asked only its template's claim criteria, which the pin grades on the
        built-in prompts: then an attribution naming no dimension is the record of a judge that scores none.
    :return: The run's judge pin.
    :raises ValidationFailedError: The run names no judge, recorded no attribution, no config set or no
        request settings, or (``"today"``) recorded settings, or a judge temperature, other than the ones
        a call sends now.
    """
    if run.judge_model is None:
        raise ValidationFailedError(
            f"run '{run.id}' was not judged, so there is no judgement to reproduce",
            remedy="name a judged run, or launch the template with a judge (run_launch with judge_model)",
        )
    if not run.effective_judges and not (claims_only and run.effective_judges is not None):
        raise ValidationFailedError(
            f"run '{run.id}' recorded no judge attribution, so which judge scored which dim cannot be reproduced",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    if run.judge_config_ids is None:
        raise ValidationFailedError(
            f"run '{run.id}' recorded no judge config set, so which prompt scored each dim is unknown",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    if run.judge_asked_settings is None:
        raise ValidationFailedError(
            f"run '{run.id}' recorded no judge request settings, so how the judge was asked is unknown",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    if request_settings == "today" and run.judge_asked_settings != JUDGE_REQUEST_SETTINGS:
        raise ValidationFailedError(
            f"run '{run.id}' {request_settings_drift(run.judge_asked_settings)}; a new call would be asked "
            "differently from the rest of the run",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    # The judge service asks every dim with no config for DEFAULT_JUDGE_TEMPERATURE. A run that recorded
    # another would have its new scores sampled by a different judge from the rest of it (#633).
    if request_settings == "today" and run.judge_temperature != DEFAULT_JUDGE_TEMPERATURE:
        raise ValidationFailedError(
            f"run '{run.id}' was judged at temperature {run.judge_temperature} and a judge call now asks for "
            f"{DEFAULT_JUDGE_TEMPERATURE}; a new score would be sampled differently from the rest of the run",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    return run.judge_model


def refuse_unsearched_claims(template: EvalTemplate, names: Sequence[str], *, web: WebSearch | None) -> None:
    """Refuse, by name and before any call, grading again claim criteria of ``template`` that would search the web
    with no web search to search on: a lost criterion is graded again whole, its web step included, and a lost web
    step is finished, so either searches live. Every door that grades a stored result's claims again holds to it
    before it writes or spends anything.

    :param template: The run's template.
    :param names: The criteria to be graded again, whole or their web step; one the template does not declare is
        passed over (refused by name where its inputs are read).
    :param web: The web search, or ``None``.
    :raises ValidationFailedError: A named criterion declares a web budget, and ``web`` is None or names no identity.
    """
    criteria = {criterion.name: criterion for criterion in template.claim_criteria}
    try:
        refuse_web_without_search(
            [criteria[name] for name in names if name in criteria], template=template.name, web=web
        )
    except ValueError as unsearched:
        raise ValidationFailedError(
            str(unsearched), remedy="pass the run's web search to the re-judge (web_search)"
        ) from unsearched


def judged_template(storage: JudgeInputStore, run: EvalRun, scope_id: str) -> EvalTemplate:
    """The template whose intent and rubric a run's judge reads, as the run was judged against it.

    :param storage: The eval store.
    :param run: The run.
    :param scope_id: The partition it lives in.
    :return: The template.
    :raises ValidationFailedError: The run names no template; the template was edited since the run launched
        (:func:`~threetears.evals.kernel.template_content.template_edited_since`), so its intent is not the one the
        run was judged against; or its rubric names one dim twice.
    :raises NotFoundError: The template does not load.
    """
    if run.template_id is None:
        raise ValidationFailedError(
            f"run '{run.id}' is ad hoc, so there is no template to read its intent from",
            remedy="name a run launched from a template",
        )
    template = storage.load_template(run.template_id, scope_id)
    if template is None:
        raise NotFoundError("template", run.template_id, remedy=FIND_TEMPLATE)
    # The judge reads the template's intent (and a config-less dim's own text), so an edit since the launch would
    # change the question.
    if template_edited_since(template, run):
        # A run that froze what its template measures was compared with it, so the stamp says nothing the reader can use:
        # an archive or a reset by an older build moves it too.
        edited = (
            f"was edited at {template.updated_at}, after run '{run.id}' launched at {run.created_at}"
            if run.template_digest is None
            else f"was edited in what run '{run.id}' measured since the run launched at {run.created_at}"
        )
        raise ValidationFailedError(
            f"template '{template.id}' {edited}, so the judge would read an intent the run was not judged against",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    # Scores, configs and errors are keyed by dim NAME everywhere a result stores them, so a
    # rubric naming one dim twice cannot say which of the two a stored score belongs to.
    names = [dim.name for dim in template.rubric]
    if duplicated := sorted({name for name in names if names.count(name) > 1}):
        raise ValidationFailedError(
            f"template '{template.id}' names rubric dim(s) {', '.join(duplicated)} more than once, so which "
            "of them a stored score belongs to cannot be told apart",
            remedy="name each rubric dim once in the template, and launch it again",
        )
    return template


def recorded_judged_dims(run: EvalRun, template: EvalTemplate, judged_artifact: JudgedArtifact) -> list[str]:
    """Every dim a cell of this kind is judged on once, whole, under the run's recorded attribution, in judge-phase order.

    A template's unit dimensions are recorded beside them, since a launch asks their judge too, and are not among them:
    they are asked once per unit, and no reader of this asks a unit's call again.

    :param run: The run, whose ``effective_judges`` a caller has checked is recorded.
    :param template: Its template.
    :param judged_artifact: The kind's declaration, which picks the axes.
    :return: The dims.
    :raises ValidationFailedError: The run recorded a judge for a dim a cell of this kind is not scored on.
    """
    # The dims a cell of this kind is scored on, in judge-phase order — the rule the launch
    # attributed judges by, so a run that recorded a judge for a dim outside it is refused.
    order = scored_dim_ids([dim.name for dim in template.rubric], judged_artifact)
    recorded = run.effective_judges or {}
    if strays := sorted(set(recorded) - set(order) - {dim.name for dim in template.unit_rubric}):
        raise ValidationFailedError(
            f"run '{run.id}' judged {', '.join(strays)}, which a {judged_artifact.value} cell of its "
            "template is not scored on",
            remedy=RELAUNCH_TO_REJUDGE,
        )
    return [dim for dim in order if dim in recorded]


def recorded_judge_configs(
    storage: JudgeInputStore, run: EvalRun, dims: Collection[str], scope_id: str
) -> dict[str, JudgeConfig]:
    """The versioned judge config the run recorded for each of ``dims`` that has one, loaded.

    :param storage: The eval store.
    :param run: The run, whose ``judge_config_ids`` a caller has checked is recorded.
    :param dims: The dims whose configs to load.
    :param scope_id: The partition they live in.
    :return: ``{dim_id: config}`` over the dims the run recorded a config for.
    :raises NotFoundError: A recorded config does not load.
    """
    configs: dict[str, JudgeConfig] = {}
    for dim in dims:
        if (recorded_id := (run.judge_config_ids or {}).get(dim)) is None:
            continue
        config = storage.load_judge_config(recorded_id, scope_id)
        if config is None:
            raise NotFoundError("judge_config", recorded_id, remedy=FIND_JUDGE_CONFIG)
        configs[dim] = config
    return configs


def failed_judge_dims(result: EvalResult, scored_dims: list[str]) -> list[str]:
    """The dims a result's judging failed to answer, in the order given.

    A dim is failed when it holds neither a score nor a recorded "can't tell". **A can't-tell is an
    answer, not a failure**: the judge worked and said the evidence does not decide the dim, so it
    holds no score by contract (:class:`~threetears.evals.run.judge_service.JudgeOutcome`) and is
    never re-asked. Re-asking it would pay for a call nothing failed, and storing the fresh sample
    over it would file a second measurement under the first judge's record.

    Derived from what the result holds, never by parsing ``judge_error``: that field is a display
    string joined from per-dim messages, and a message may itself contain the separator.

    :param result: The result whose judging is being inspected.
    :param scored_dims: Every dim the run scores, as its launch recorded them.
    :return: Each dim in ``scored_dims`` with no stored score and no recorded can't-tell.
    """
    answered = {score.dim for score in result.rubric_scores} | set(result.judge_cannot_tell)
    if result.transcript_score is not None:
        answered.add(TRANSCRIPT_DIM_ID)
    if result.outcome_score is not None:
        answered.add(OUTCOME_DIM_ID)
    return [dim for dim in scored_dims if dim not in answered]


def apply_rejudge(
    result: EvalResult,
    template: EvalTemplate,
    outcomes: list[tuple[str, JudgeOutcome]],
    *,
    judge_model: str,
) -> EvalResult:
    """Land a re-judge's outcomes on a result where the judge phase would have put them.

    A score goes to its axis slot, or into ``rubric_scores`` in the template's rubric order;
    the configs, errors and spend are folded exactly as the phase folds them
    (:func:`~threetears.evals.run.judge_service.fold_judge_outcomes`); ``judge_error`` is recomposed
    from the dims that failed again, in the phase's own ``"<dim>: <error>"`` form, and cleared
    when none did; ``judge_cut_short`` drops every re-asked dim's old entry and records the ones cut off
    again. A :class:`~threetears.evals.schema.models.JudgeRescore` recording all of it is appended.

    ``cost_usd`` and ``usage`` are left as they are — see ``JudgeRescore`` for why.

    :param result: The stored result. Not mutated.
    :param template: The run's template, whose rubric order the scores are kept in.
    :param outcomes: ``(dim_id, outcome)`` for every dim re-asked, in dimension order.
    :param judge_model: The run's judge pin, recorded on the rescore.
    :return: The result as it now stands.
    :raises ValueError: ``outcomes`` is empty, or ``result`` carries no ``judge_error`` to record
        as the prior one — both are states the caller refuses before paying for a call.
    """
    if not outcomes:
        raise ValueError("a re-judge with no outcomes records nothing")
    if result.judge_error is None:
        raise ValueError(f"result {result.id!r} has no judge_error, so nothing failed to re-judge")

    folded = fold_judge_outcomes(outcomes)
    rubric_order = {dim.name: index for index, dim in reversed(list(enumerate(template.rubric)))}
    transcript_score = result.transcript_score
    outcome_score = result.outcome_score
    judge_reasoning = result.judge_reasoning
    rubric_scores = list(result.rubric_scores)
    scores: dict[str, int] = {}
    for dim_id, outcome in outcomes:
        score = outcome.score
        if score is None:
            continue
        scores[dim_id] = score.score
        if dim_id == TRANSCRIPT_DIM_ID:
            transcript_score = score
        elif dim_id == OUTCOME_DIM_ID:
            outcome_score = score
            # The result's ``judge_reasoning`` mirrors the outcome axis, as the phase sets it.
            judge_reasoning = score.reasoning
        else:
            rubric_scores.append(score)

    rubric_scores.sort(key=lambda s: rubric_order.get(s.dim, len(rubric_order)))
    asked = {dim_id for dim_id, _ in outcomes}
    config_ids = {**result.judge_config_ids, **folded.config_ids}
    errors = dict(folded.errors)
    rescore = JudgeRescore(
        dims=[dim_id for dim_id, _ in outcomes],
        prior_judge_error=result.judge_error,
        scores=scores,
        errors=errors,
        cannot_tell=folded.cannot_tell,
        judge_model=judge_model,
        judge_config_ids=folded.config_ids,
        usage=folded.usage,
        cost_usd=folded.cost_usd,
    )
    return result.model_copy(
        update={
            "transcript_score": transcript_score,
            "outcome_score": outcome_score,
            "judge_reasoning": judge_reasoning,
            "rubric_scores": rubric_scores,
            "judge_config_ids": config_ids,
            "judge_error": "; ".join(f"{dim_id}: {error}" for dim_id, error in folded.errors) or None,
            # A recorded can't-tell is never re-asked (``failed_judge_dims``), so it stands; a dim
            # that failed before and is now answered "can't tell" leaves the errors and joins it.
            "judge_cannot_tell": {**result.judge_cannot_tell, **folded.cannot_tell},
            # Every dim re-asked leaves its old cut-off behind, whatever became of it now; one cut off again is
            # recorded afresh, with what THIS call was sent.
            "judge_cut_short": {
                **{dim: cut for dim, cut in result.judge_cut_short.items() if dim not in asked},
                **folded.cut_short,
            },
            # Stamped from the template's definitions, as the phase stamps them, so a guardrail's can't-tell
            # never drops the trial from the capability measures.
            "judge_cannot_tell_boundary": sorted(
                set(result.judge_cannot_tell_boundary)
                | {dim for dim in folded.cannot_tell if dim in boundary_dim_names(template.rubric)}
            ),
            "judge_rescores": [*result.judge_rescores, rescore],
            # Every dim the cost cap kept from being asked has been asked now; any it left unscored is this call's.
            "judging_set_aside": False,
        }
    )


if TYPE_CHECKING:

    def _eval_storage_satisfies_the_port(storage: EvalStorage) -> None:
        """Hold the engine's own store to this consumer's port, so a drifted signature fails typecheck."""
        store: JudgeInputStore = storage
        del store


__all__ = [
    "ClaimsDefinition",
    "JudgeInputStore",
    "ReproducibleClaimInputs",
    "ReproducibleJudgeInputs",
    "RequestSettingsPolicy",
    "apply_claim_regrade",
    "apply_claim_rejudge",
    "apply_rejudge",
    "claims_due_rejudge",
    "current_claim_inputs",
    "failed_judge_dims",
    "judged_template",
    "recorded_judge_configs",
    "recorded_judge_pins",
    "recorded_judged_dims",
    "refuse_claims_over_the_trace",
    "reproducible_claim_inputs",
    "reproducible_judge_inputs",
    "request_settings_drift",
    "settle_pending_claims",
    "settled_pending_claims",
]
