"""Re-grade one stored result from what its cell stored: its check dims from the trace, its failed judged dims by
asking its judge again.

The one door a stored verdict is graded again through. It reports first: with ``apply=False`` (the default) it
computes every new verdict it can without spending and writes nothing; ``apply=True`` writes them, and re-asks the
failed judged dims, which spends.

**Check dims re-grade from the trace.** A goal check reads three things about a finished cell, and the runner stores
all three exactly as the cell left them: the calls its candidate made (the trace's
:attr:`~threetears.evals.schema.models.EvalTrace.call_ledger`, read by ``called_before``, ``calls`` …), the world it
left behind (the trace's :attr:`~threetears.evals.schema.models.EvalTrace.end_state`, read by
``state.<dimension>``), and the triggered dimensions that fired (the result's
:attr:`~threetears.evals.schema.models.EvalResult.world_events`, read by ``fired()`` and ``fired_armed()``). So a
stored result is re-graded from what its candidate DID and what its world BECAME, through
:func:`~threetears.evals.run.runner.grade_goal_checks`, the function every kind grades a live cell with, and a change
to the goal language reaches results stored before it without re-running them. Nothing here is kind-shaped: no kind
replays its own trace, because each input was stored as the engine's own type. It establishes no more than the
original grading could: what fired is read through :meth:`~threetears.evals.schema.world_events.Firings.of` with the
provenance of the result's run, so a witnessed cell's ``fired_armed()`` stays *not established*.

It leaves as stored, and names, every outcome it cannot re-grade from what was stored: one reading the call ledger,
the calls a tool refused, world state, what fired or the case's variation, for a cell that stored none of it; one
reading a world path today's registry no longer resolves, or resolves to another dimension than the cell stored it
under (the vocabulary moved, which re-grading would score as the candidate's failure); one today's language refuses
although written in its words; and an outcome that is not a goal-state expression at all (a fact a kind computed and
reported in its own words). It re-grades nothing of a result whose checks were not graded at the cell's end (any
termination but ``completed``: a cell cut off carries unevaluated checks, and a replay must never turn those into
passes), or one of whose checks no longer evaluates.

**Lost claim criteria are graded again through the same door** (:func:`~threetears.evals.run.rejudge.claims_due_rejudge`:
each lost whole, and each whose web step alone was lost), on the run's judge, and a criterion with a web budget on the
web search the caller hands in; one with no search to search on is refused by name before anything is written. A
criterion still pending is no loss: applying settles it from its stored grade with no call, and no port is asked for.

**A stored cell is graded again under today's claim definition only when asked** (``claims_definition="current"``;
the default, ``"recorded"``, is everything above, unchanged). Then every claim criterion the result holds under
another fingerprint than today's (``EvalResult.claim_fingerprints``) is graded again whole, whether its grade
completed, lost its ground step or was lost whole, and one an earlier such re-grade lost, whole or a step; any
other already under today's is left as it is. It reads only what the
cell stored: its claim evidence and documents as its trace keeps them (counted under the cut its result records), its
case, and the run's recorded judge; anything today's definition needs that was not stored (no claim evidence, no
documents for a criterion that reads groundedness) refuses the criterion by name before anything is written or spent
(:func:`~threetears.evals.run.rejudge.current_claim_inputs`). **It searches nothing:** a live search would grade an
old cell against pages read today, so a criterion with a web budget re-reads, under today's prompts, the web checks the
cell stored: each claim today's grade nominates is read over the windows of the stored check made of a claim said at
its place, and one with no such check reads ``skipped_cap`` with ``web_unstored``, counted under ``web_skipped``
(:meth:`~threetears.evals.kernel.claims.web.WebChecker.recheck`); ``web_search`` is refused under ``"current"``. A
stored check keeps every window's text, title, address and snippet flag, so it is read again in full; a criterion whose
stored checks were made over other claim evidence than its trace stores is refused by name. **What such a web reading
rests on:** the original run's searches and windows, written and cut for the wording then (a check made of another
proposition at the place names it, ``searched_for``): a known input difference from a cell that searched live under
today's definition, so the grade and its tally record it (``web_stored``) and its definitions coordinate reads the
fingerprint marked apart (:func:`~threetears.evals.kernel.scoring.claim_definitions`): a re-graded web cell pools with
re-graded ones and never with a live search's. A claim with no stored check is the report's own
caveat (``claims_web_unstored``), which only a new run closes. **Report first:** without
``apply`` it names each criterion it would grade, its recorded and today's fingerprints, and its price ceiling, the
most grading it can cost, priced as the judge phase prices a criterion before admitting it
(:func:`~threetears.evals.kernel.claims.grading.criterion_ceiling`, each step under its own repair budget, the web step
on the stored windows with no search), and spends nothing: reading today's fingerprints and prices needs the host's
judge client, never a call. With ``apply`` the new grade, tally and
fingerprint are stored, the old ones kept on a ``ClaimRegrade`` on the result
(:func:`~threetears.evals.run.rejudge.apply_claim_regrade`), never read as current and never pooled, and the actual
cost is reported. A second apply finds every criterion under today's fingerprint, and changes nothing. The grade it
replaced stays on the trace (``EvalTrace.claim_grades_replaced``), written in the trace's write, which lands before the
result's: a result write that loses keeps the old grade, and a retry never records the lost write's grade as replaced.

**A cap admits it on its price** (``max_cost_usd``): the criteria's ceilings together must fit, every one priced,
before anything is written or spent; applied, each criterion is held to its own ceiling as the judge phase holds one
(``hold_exceeded`` past it). The ``result_regrade_claims`` action, a host's door to production, applies only so, as a
job, its claim criteria alone (``claims_only``: its check and judged dims are left as stored, a failed judged dim
included); ``result_regrade`` reports the ceiling first and never applies a claims re-grade.

**Judged dims are asked again, never re-scored from a guess.** A judge's reply is not stored, so a judged dim can be
graded again only by asking its judge. The dims re-asked are those the result's judging failed to answer
(:func:`~threetears.evals.run.rejudge.failed_judge_dims`: a can't-tell is an answer and is never re-asked), each held to
:func:`~threetears.evals.run.rejudge.reproducible_judge_inputs` (``JudgeInputStore``) before anything is written or
spent, so a dim whose apparatus the run did not record is refused rather than asked differently. Reporting names
them and calls nothing. Applying asks them through :func:`~threetears.evals.run.lifecycle.rejudge_result`, which lands
the outcomes where the judge phase would have put them (:func:`~threetears.evals.run.rejudge.apply_rejudge`) and
records a ``JudgeRescore``.

Every write is conditional on what was read, so a result something else wrote meanwhile is refused
(``ConflictError``), never overwritten, and an applied re-grade is idempotent: a second pass finds nothing to change.
"""

from __future__ import annotations

import math
from collections.abc import Mapping
from dataclasses import dataclass
from functools import partial
from typing import TYPE_CHECKING, Any, Literal

from pydantic import Field

from threetears.evals.kernel.capped_completion import refresh_prices
from threetears.evals.kernel.claims.grading import criterion_ceiling
from threetears.evals.kernel.errors import ConflictError, NotFoundError, ValidationFailedError
from threetears.evals.kernel.numbers import round_half_even
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.kernel.remedies import FIND_RESULT, FIND_RUN
from threetears.evals.run.judge_service import JudgeService, judge_clients_for_run
from threetears.evals.run.lifecycle import rejudge_result
from threetears.evals.run.rejudge import (
    ClaimsDefinition,
    claims_due_rejudge,
    current_claim_inputs,
    failed_judge_dims,
    judged_template,
    loss_graded_again,
    recorded_claim_fingerprint,
    recorded_judge_pins,
    refuse_unsearched_claims,
    reproducible_judge_inputs,
)
from threetears.evals.run.runner import GoalCheckUnevaluable, grade_goal_checks
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.call_ledger import CallLedger
from threetears.evals.schema.goal_grammar import (
    DSLError,
    extract_paths,
    reads_call_ledger,
    reads_refusals,
    referenced_fires,
    speaks_the_goal_language,
)
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.models import (
    CLAIM_PENDING,
    NON_TERMINAL_RUN_STATUSES,
    ApparatusProvenance,
    GoalStateOutcome,
)
from threetears.evals.schema.world_events import Firings

if TYPE_CHECKING:
    from threetears.evals.kernel.host.eval_host import EvalHost
    from threetears.evals.kernel.usage_capture import ExternalRateTable
    from threetears.evals.schema.web_search import WebSearch
    from threetears.evals.kernel.host.world import WorldRegistry
    from threetears.evals.kernel.storage import EvalStorage
    from threetears.evals.schema.models import EvalResult, EvalRun

log = get_logger(__name__)

#: The one termination whose checks were graded against the cell's end. Any other left them unevaluated (a deadline)
#: or never ran them (excluded before a turn).
GRADED_TERMINATION = "completed"


class RegradedDim(EvalBaseModel):
    """One dimension whose verdict a re-grade moved: a check's pass, or a failed judged dim's new answer."""

    dim: str = Field(description="A goal check's expression, or a judged dimension's id.")
    graded_by: Literal["check", "judge"] = Field(description="Re-graded from the trace, or asked of the judge again.")
    was: bool | int | None = Field(description="The stored verdict: a check's pass, or a judged dim's score (None).")
    now: bool | int | None = Field(
        description="The new verdict: a check's pass, or a judged dim's score (None: its judge answered can't tell)."
    )
    detail: str = Field(description="What the new verdict says: the check's detail, or the judge's answer.")


class RegradedCriterion(EvalBaseModel):
    """One claim criterion a re-grade under today's definition grades again, as the report names it."""

    criterion: str = Field(description="The claim criterion's name.")
    recorded_fingerprint: str | None = Field(
        description="The definition the cell was graded under (EvalResult.claim_fingerprints); None where it recorded "
        "none."
    )
    today_fingerprint: str = Field(description="Today's definition, which it is graded again under.")
    ceiling_usd: float | None = Field(
        description="The most grading it again can cost, priced as the judge phase prices a criterion before admitting "
        "it, its web step on the windows its cell stored, with no search; None when the judge's client cannot price a "
        "call."
    )


class LostCriterion(EvalBaseModel):
    """One claim criterion a re-grade under today's definition grades again because the cell lost it under today's
    definition: no redefinition, the same definition graded again."""

    criterion: str = Field(description="The claim criterion's name.")
    fingerprint: str = Field(description="Today's definition, which it was lost under and is graded again under.")
    lost: Literal["criterion", "ground", "web"] = Field(
        description="What was lost: the whole criterion (`criterion`), which then carries no reading, or else the "
        "first of its ground and web steps lost to a loss a re-grade takes again (`ground` before `web`), whose "
        "readings it then lacks; the criterion is graded again whole either way."
    )
    loss: str = Field(description="The loss, as the result records it (a ClaimLoss).")
    ceiling_usd: float | None = Field(
        description="The most grading it again can cost, priced as for `claims_redefined`; None when the judge's "
        "client cannot price a call."
    )


class Regrade(EvalBaseModel):
    """What re-grading one stored result found, and whether it was written."""

    result_id: str
    run_id: str
    applied: bool = Field(description="Whether the new verdicts were stored; False reports and writes nothing.")
    claims_definition: ClaimsDefinition = Field(
        default="recorded",
        description="Which definition its claim criteria are graded again under: the one the cell recorded "
        "(`recorded`), or today's (`current`).",
    )
    changes: list[RegradedDim] = Field(
        default_factory=list, description="Every dimension whose verdict moved, checks first; empty when none did."
    )
    checks_regraded: int = Field(default=0, description="Stored check outcomes re-graded from the trace, moved or not.")
    kept_as_stored: dict[str, str] = Field(
        default_factory=dict, description="Each check outcome left as stored, by expression, with why."
    )
    checks_not_regraded: str | None = Field(
        default=None, description="Why no check outcome was re-graded; None when they were."
    )
    judge_dims: list[str] = Field(
        default_factory=list,
        description="The judged dims whose judging failed: asked again when applied, otherwise what applying asks.",
    )
    judge_errors: dict[str, str] = Field(
        default_factory=dict, description="Each re-asked judged dim whose judging failed again, with its error."
    )
    judges_not_regraded: str | None = Field(
        default=None, description="Why no judged dim is asked again; None when some is (or, unapplied, would be)."
    )
    claim_criteria: list[str] = Field(
        default_factory=list,
        description="The claim criteria the result lost, whole or their web step alone (under `current`: every one "
        "graded under another definition than today's): graded again when applied, otherwise what applying grades "
        "again. A criterion lost to the trace's cap is never among them under `recorded`.",
    )
    claims_redefined: list[RegradedCriterion] = Field(
        default_factory=list,
        description="Under `current`, each claim criterion graded under another definition than today's and graded "
        "again under today's, with its recorded and today's fingerprints and its price ceiling; empty under "
        "`recorded`. A criterion lost under today's definition is in `claims_lost`, never here.",
    )
    claims_lost: list[LostCriterion] = Field(
        default_factory=list,
        description="Under `current`, each claim criterion the cell lost under today's definition, with its loss and "
        "its price ceiling: graded again under the same definition, by the same route as `claims_redefined`; empty "
        "under `recorded`.",
    )
    claim_ceiling_usd: float | None = Field(
        default=None,
        description="Under `current`, the most grading every criterion of `claims_redefined` and `claims_lost` again "
        "can cost, together; None when there is none, or one cannot be priced.",
    )
    claims_pending: list[str] = Field(
        default_factory=list,
        description="The claim criteria whose tally still waits on the stored grade: no loss, and settled from that "
        "grade with no call when applied (lost as trace_lost where no trace was ever stored), never graded again.",
    )
    claim_cost_usd: float | None = Field(
        default=None,
        description="What grading the claim criteria again cost, searches included (the ClaimRescore's, or under "
        "`current`, which searches nothing, the ClaimRegrade's); None when nothing was graded or it is unpriced.",
    )
    judge_cost_usd: float | None = Field(
        default=None, description="What asking the judge again cost; None when nothing was asked or it is unpriced."
    )


async def regrade(
    host: EvalHost,
    result_id: str,
    scope_id: str,
    *,
    checks: bool = True,
    judges: bool = True,
    apply: bool = False,
    web_search: WebSearch | None = None,
    external_rates: ExternalRateTable | None = None,
    claims_definition: ClaimsDefinition = "recorded",
    max_cost_usd: float | None = None,
    claims_only: bool = False,
) -> Regrade:
    """Grade one stored result again from what its cell stored, and report every verdict that moved.

    Check dims (goal checks) are re-graded from the result's trace through the function the cell was graded with;
    judged dims whose judging failed, and claim criteria the result lost (whole, or their web step alone), are named
    and, applied, asked of the run's judge again. Nothing is written unless ``apply``; then the moved check verdicts
    are stored, conditional on the result as read, and the judged dims and claim criteria are asked and stored through
    ``rejudge_result``, in that order. A claim criterion with a web budget searches live on ``web_search``, and one
    with no search to search on is refused by name before anything is written or spent.

    Under ``claims_definition="current"`` the claim criteria named are instead every one the result holds under
    another definition than today's, completed or lost, each with its recorded and today's fingerprints and its price
    ceiling (``claims_redefined``, ``claim_ceiling_usd``), and every one the cell lost under today's definition, with
    what it lost and the loss (``claims_lost``), since grading it again changes no definition; reading them needs the
    host's judge client, and calls nothing. Applied, each is graded again whole under today's definition from what its
    cell stored, its web step included, which searches nothing, and the grade it replaced is kept on a
    ``ClaimRegrade`` (the module docstring).

    **A cap admits the re-grade on its price** (``max_cost_usd``, under ``"current"``), as the judge phase admits a
    criterion against a run's cap: the criteria's price ceilings together must fit it, every one priced, before
    anything is written or spent, reported or applied; applied, each criterion is held to its own ceiling, so a call
    that would take it past is refused and the criterion lost as ``hold_exceeded``, and the re-grade spends at most the
    cap wherever a call's price ceiling bounds what it is billed (a call billed above its price passes its hold by that
    excess alone, as in the judge phase). A failed judged dim is refused beside a cap, since re-asking it spends outside
    the ceiling, unless ``claims_only`` leaves it as stored. The ``result_regrade_claims`` action applies through this,
    its cap required, ``claims_only``.

    :param host: The host: the result's store, the world registry a ``state.*`` check resolves through
        (``profile.world``), and, to apply a judged re-ask, the judge clients.
    :param result_id: The stored result (one trial) to re-grade.
    :param scope_id: The scope it lives in.
    :param checks: Re-grade its check dims from its trace.
    :param judges: Name its failed judged dims, and ask them again when applying.
    :param apply: Store the new verdicts and ask the judge; ``False`` (the default) reports and spends nothing.
    :param web_search: Under ``"recorded"``, the web search a lost claim criterion with a web budget is graded again
        on, or a lost web step is finished on, live: the run's own port, or a recording of it for a replay
        (``rejudge_result``). ``None`` refuses such a criterion by name when applying, before anything is written.
        Under ``"current"``, which searches nothing, it is refused.
    :param external_rates: The run's rate table, which prices a search its port reports no cost for, as the run did;
        ``None`` declares none. Unread under ``"current"``.
    :param claims_definition: Which definition the claim criteria are graded again under
        (:data:`~threetears.evals.run.rejudge.ClaimsDefinition`): ``"recorded"`` (the default, unchanged) or
        ``"current"``, today's.
    :param max_cost_usd: Under ``"current"``, the most the re-grade may spend, in dollars, which admits and holds it
        (above); ``None`` admits it unpriced and holds nothing, as before.
    :param claims_only: Grade its claim criteria alone: its check dims and judged dims are left as stored, untouched,
        and a failed judged dim is neither named nor refused (it has a re-judge of its own). ``checks`` and ``judges``
        are then unread. False (the default) is everything above.
    :return: What moved, what was left as stored and why, and whether it was written.
    :raises NotFoundError: No such result, or its run, in the scope.
    :raises ValidationFailedError: Its run is still pending or running; or a failed judged dim's apparatus cannot be
        reproduced from what the run recorded (:func:`~threetears.evals.run.rejudge.reproducible_judge_inputs`
        names it), before anything is written or spent; ask with ``judges=False`` to re-grade its checks alone. Also,
        when applying, a lost claim criterion with a web budget and no ``web_search``, before anything is written.
        Under ``"current"``, also reporting, a criterion to grade again whose stored inputs today's definition cannot
        grade from (:func:`~threetears.evals.run.rejudge.current_claim_inputs` names it), before anything is written.
        With ``max_cost_usd``, also reporting: the criteria's ceilings together pass it, one cannot be priced, or a
        judged dim failed (unless ``claims_only``), before anything is written or spent. ``web_search`` given under
        ``"current"``, before anything is read.
    :raises ValueError: Applying a judged re-ask on a host that supplies no completion clients, before anything is
        written; under ``"current"``, any claims re-grade, reported or applied, on such a host.
    :raises ConflictError: Something else wrote the result since it was read: nothing of the checks was stored. Raised
        by the judged re-ask too, after the checks were stored.
    """
    current = claims_definition == "current"
    if current and web_search is not None:
        raise ValidationFailedError(
            f"result '{result_id}' is graded again under today's claim definition, which searches nothing: its web "
            "step reads the web checks its cell stored, so a grade of an old cell is never made against pages read "
            "today, and a web search would be used for nothing",
            remedy="grade it again with no web_search",
        )
    if claims_only:
        checks, judges = False, True
    read = await run_blocking(
        host.blocking_executor,
        partial(_read, judges=judges, claims_recorded=not current, judged_dims=not claims_only),
        host.storage,
        result_id,
        scope_id,
    )
    result, etag, run, failed = read.result, read.etag, read.run, read.failed_judge_dims
    report = Regrade(result_id=result.id, run_id=run.id, applied=apply, claims_definition=claims_definition)
    outcomes: list[GoalStateOutcome] | None = None
    if checks:
        outcomes = _regrade_checks(report, result, read, world=host.profile.world, provenance=run.apparatus_provenance)
    elif claims_only:
        report.checks_not_regraded = "only its claim criteria were asked for (claims_only=True)"
    else:
        report.checks_not_regraded = "checks were not asked for (checks=False)"
    report.judge_dims = failed
    report.judges_not_regraded = read.judges_not_regraded
    claims = list(read.claim_criteria)
    if judges and current:
        # Read before anything is written, so a criterion today's definition cannot grade from what was stored is
        # refused by name with nothing stored, whether reported or applied.
        due = await _claims_off_today(host, result, run, scope_id)
        report.claims_redefined = [line for line in due if isinstance(line, RegradedCriterion)]
        report.claims_lost = [line for line in due if isinstance(line, LostCriterion)]
        claims = [line.criterion for line in due]
        ceilings = [line.ceiling_usd for line in due]
        if ceilings and None not in ceilings:
            report.claim_ceiling_usd = math.fsum(ceiling for ceiling in ceilings if ceiling is not None)
    holds: dict[str, float] | None = None
    if current and max_cost_usd is not None:
        if failed:
            raise ValidationFailedError(
                f"result '{result.id}' has judged dims whose judging failed ({', '.join(failed)}); asking them again "
                "spends outside the claim criteria's price, which a cap admits alone",
                remedy="re-ask its judged dims first, then grade its claim criteria again under the cap",
            )
        if claims:
            holds = _admitted(report, max_cost_usd)
    report.claim_criteria = claims
    report.claims_pending = list(read.claims_pending)
    if apply and (failed or claims):
        # Refused here, before the checks are written, rather than after.
        host.completion_clients("a re-grade's judged dims and claim criteria")
    if apply and claims and not current:
        # Under today's definition nothing is searched, so only the recorded one asks for a web search.
        template = await run_blocking(host.blocking_executor, judged_template, host.storage, run, scope_id)
        refuse_unsearched_claims(template, claims, web=web_search)
    if apply and outcomes is not None:
        updated = result.model_copy(update={"goal_state_outcomes": outcomes})
        try:
            await run_blocking(host.blocking_executor, host.storage.replace_eval_result, updated, if_match=etag)
        except ConflictError as raced:
            raise ConflictError(
                f"result '{result.id}' changed while it was being re-graded; nothing was stored",
                remedy="re-grade it again",
            ) from raced
    if apply and (failed or claims or report.claims_pending):
        # A pending criterion alone asks nothing: the re-judge settles it from the stored grade and returns.
        rejudged = await rejudge_result(
            host,
            result.id,
            scope_id,
            web_search=web_search,
            external_rates=external_rates,
            claims_definition=claims_definition,
            claim_holds=holds,
            claims_only=claims_only,
        )
        # The record this pass appended, never one an earlier pass left.
        records = rejudged.claim_regrades if current else rejudged.claim_rescores
        if claims and len(records) > len(result.claim_regrades if current else result.claim_rescores):
            report.claim_cost_usd = records[-1].cost_usd
    if apply and failed:
        rescore = rejudged.judge_rescores[-1]
        report.judge_cost_usd = rescore.cost_usd
        report.judge_errors = dict(rescore.errors)
        report.changes += [
            RegradedDim(dim=dim, graded_by="judge", was=None, now=rescore.scores[dim], detail="scored")
            for dim in rescore.dims
            if dim in rescore.scores
        ]
        report.changes += [
            RegradedDim(dim=dim, graded_by="judge", was=None, now=None, detail=f"can't tell: {reason}")
            for dim, reason in rescore.cannot_tell.items()
        ]
    log.info(
        "eval.regrade result=%s run=%s applied=%s changed=%d kept=%d judge_dims=%s",
        result.id,
        run.id,
        apply,
        len(report.changes),
        len(report.kept_as_stored),
        ",".join(failed) or "-",
    )
    if claims:
        log.info(
            "eval.regrade result=%s claim_criteria=%s claims_definition=%s applied=%s",
            result.id,
            ",".join(claims),
            claims_definition,
            apply,
        )
    return report


def _admitted(report: Regrade, max_cost_usd: float) -> dict[str, float]:
    """Each criterion's hold, once the re-grade's price ceilings together fit ``max_cost_usd``.

    :raises ValidationFailedError: A criterion cannot be priced, or the ceilings together pass the cap.
    """
    due: list[RegradedCriterion | LostCriterion] = [*report.claims_redefined, *report.claims_lost]
    if unpriced := [line.criterion for line in due if line.ceiling_usd is None]:
        raise ValidationFailedError(
            f"result '{report.result_id}''s claim criteria {', '.join(map(repr, unpriced))} cannot be priced: the "
            "judge's client or the web search names no price ceiling for a call, and a cap cannot hold what it cannot "
            "count",
            remedy="give the host's judge client a rate for the run's judge model, so it prices each call, then admit "
            "the re-grade again",
        )
    holds = {line.criterion: line.ceiling_usd for line in due if line.ceiling_usd is not None}
    ceiling = math.fsum(holds.values())
    if ceiling > max_cost_usd:
        raise ValidationFailedError(
            f"grading result '{report.result_id}''s claim criteria again under today's definition can cost up to "
            f"${round_half_even(ceiling, 6)}, more than its cap of ${max_cost_usd}",
            remedy=f"admit it with a cap at or above ${round_half_even(ceiling, 6)}, or leave it as graded",
        )
    return holds


async def _claims_off_today(
    host: EvalHost, result: EvalResult, run: EvalRun, scope_id: str
) -> list[RegradedCriterion | LostCriterion]:
    """Each claim criterion of ``result`` a re-grade under today's definition grades again, in the order it grades
    them, with the most grading it again can cost; no call is made. One graded under another definition than today's
    is a :class:`RegradedCriterion`, with both fingerprints; one the cell lost under today's definition is a
    :class:`LostCriterion`, with its loss, since grading it again changes no definition.

    Today's fingerprints and the prices are read through the run's recorded judge, on the host's judge client, as the
    judge phase reads them before admitting a criterion: the client's prices brought up to date, and each criterion
    priced per step under its own repair budget, its web step on the windows its cell stored, with no search
    (:func:`~threetears.evals.kernel.claims.grading.criterion_ceiling`). A criterion that cannot be priced reads None.

    :raises ValidationFailedError: A criterion to grade again cannot be graded from what the cell stored
        (:func:`~threetears.evals.run.rejudge.current_claim_inputs`), or the run recorded no judge.
    :raises ValueError: The host supplies no completion clients.
    """
    clients = host.completion_clients("a re-grade under today's claim definition, which reads the judge's prices")
    judge_model = recorded_judge_pins(run, request_settings="today", claims_only=True)
    service = JudgeService(
        client_factory=judge_clients_for_run(clients, judge_model), configs={}, failure_describer=host.failure_describer
    )
    lines: list[RegradedCriterion | LostCriterion] = []
    async with service:
        client = service.default_client()
        inputs = await run_blocking(
            host.blocking_executor, partial(current_claim_inputs, client=client), host.storage, result, run, scope_id
        )
        if inputs is None:
            return lines
        today = inputs.today
        assert today is not None  # current_claim_inputs names today's fingerprint of each criterion it grades again
        await refresh_prices(client)
        criteria = {criterion.name: criterion for criterion in inputs.template.claim_criteria}
        stored_web = inputs.stored_web or {}
        for name in inputs.regrade:
            ceiling: float | None
            try:
                ceiling = criterion_ceiling(
                    criteria[name],
                    inputs.claim_evidence,
                    key=inputs.test_case.reference,
                    client=client,
                    stored_web=stored_web.get(name) if criteria[name].web is not None else None,
                )
            except Exception as e:  # prawduct:ok-broad-except — the judge's client prices; an unpriced one reads None
                # NOSILENT: the report says the criterion is unpriced, as the judge phase admits it unpriced.
                contain(e, log=log, what=f"Claim criterion {name} of result {result.id} could not be priced")
                ceiling = None
            recorded = recorded_claim_fingerprint(result, name)
            if recorded != today[name]:
                lines.append(
                    RegradedCriterion(
                        criterion=name,
                        recorded_fingerprint=recorded,
                        today_fingerprint=today[name],
                        ceiling_usd=ceiling,
                    )
                )
                continue
            # Under today's definition already: current_claim_inputs grades it again because a re-grade lost it.
            graded_again = loss_graded_again(result, name)
            assert graded_again is not None  # current_claim_inputs takes a criterion under today's for this alone
            lost, loss = graded_again
            lines.append(
                LostCriterion(criterion=name, fingerprint=today[name], lost=lost, loss=loss, ceiling_usd=ceiling)
            )
    return lines


@dataclass(frozen=True, slots=True)
class _Read:
    """What a re-grade reads before it writes or spends anything."""

    result: EvalResult
    etag: str | None
    run: EvalRun
    ledger: CallLedger | None
    end_state: dict[str, Any] | None
    variation: dict[str, Any] | None
    failed_judge_dims: list[str]
    judges_not_regraded: str | None
    claim_criteria: tuple[str, ...]
    claims_pending: tuple[str, ...]


def _read(
    storage: EvalStorage,
    result_id: str,
    scope_id: str,
    *,
    judges: bool,
    claims_recorded: bool,
    judged_dims: bool = True,
) -> _Read:
    """The result, its etag, its run, what its cell stored, and its failed judged dims held to reproducibility.

    ``claims_recorded``: whether the claim criteria due are the ones the recorded definition grades again (a lost one,
    or a lost web step); under today's definition they are read once today's fingerprints are (:func:`regrade`).
    ``judged_dims``: whether its judged dims are read at all; False when its claim criteria alone are asked for.

    :raises NotFoundError: No such result or run.
    :raises ValidationFailedError: The run is still being written, or a failed judged dim cannot be reproduced.
    """
    result, etag = storage.load_eval_result_with_etag(result_id, scope_id)
    if result is None:
        raise NotFoundError("result", result_id, remedy=FIND_RESULT)
    run = storage.load_eval_run(result.eval_run_id, scope_id)
    if run is None:
        raise NotFoundError("run", result.eval_run_id, remedy=FIND_RUN)
    if run.status in NON_TERMINAL_RUN_STATUSES:
        raise ValidationFailedError(
            f"run '{run.id}' is {run.status}: its cells are still being written",
            remedy=f"re-grade once it has finished (job_poll run:{run.id})",
        )
    trace = storage.load_eval_trace(result.id, scope_id) if result.has_trace else None
    case = storage.load_test_case(result.test_case_id, scope_id)
    failed, why_not = (
        _failed_judge_dims(storage, result, run, scope_id)
        if judges and judged_dims
        else (
            [],
            "judged dims were not asked for (judges=False)"
            if not judges
            else "only its claim criteria were asked for (claims_only=True): its judged dims are left as stored",
        )
    )
    return _Read(
        result=result,
        etag=etag,
        run=run,
        ledger=trace.call_ledger if trace is not None else None,
        end_state=dict(trace.end_state) if trace is not None and trace.end_state is not None else None,
        variation=dict(case.variation_params) if case is not None else None,
        failed_judge_dims=failed,
        judges_not_regraded=why_not,
        claim_criteria=tuple(dict.fromkeys(name for names in claims_due_rejudge(result) for name in names))
        if judges and claims_recorded
        else (),
        claims_pending=tuple(name for name, loss in result.claim_failures.items() if loss == CLAIM_PENDING)
        if judges
        else (),
    )


def _failed_judge_dims(
    storage: EvalStorage, result: EvalResult, run: EvalRun, scope_id: str
) -> tuple[list[str], str | None]:
    """The judged dims whose judging failed, each reproducible as the run recorded it; or why there are none.

    :raises ValidationFailedError: A failed dim's apparatus cannot be reproduced (the check a re-judge makes).
    """
    if result.judge_error is None:
        return [], "no judged dim failed: each holds a score or a can't-tell, or the result was not judged"
    failed = failed_judge_dims(result, list(run.effective_judges or {}))
    inputs = reproducible_judge_inputs(
        storage, result, run, scope_id, request_settings="today", config_dims=failed, same_judge_dims=failed
    )
    # Narrowed to the dims this result was judged on, as a re-judge narrows them: a document's run attributes the two
    # conversation axes, which its cell was never asked.
    failed = [dim for dim in failed if dim in inputs.dims]
    if not failed:
        return [], "it carries a judge_error, and holds a score or a can't-tell for every dim its run judged"
    return failed, None


def _regrade_checks(
    report: Regrade,
    result: EvalResult,
    read: _Read,
    *,
    world: WorldRegistry | None,
    provenance: ApparatusProvenance,
) -> list[GoalStateOutcome] | None:
    """Re-grade one result's goal checks against what its cell stored, recording each on ``report``.

    :return: The outcomes to store, or ``None`` when no verdict moved, so only a moved result is rewritten. An outcome
        that did not move is kept verbatim, detail included.
    """
    if not result.goal_state_outcomes:
        report.checks_not_regraded = "it carries no goal-state outcomes"
        return None
    if result.termination != GRADED_TERMINATION:
        report.checks_not_regraded = f"its checks were not graded at the cell's end (termination={result.termination})"
        return None
    ledger, end_state, variation = read.ledger, read.end_state, read.variation
    stored_inputs = _StoredInputs(
        has_ledger=ledger is not None,
        has_refusals=ledger is not None and ledger.refused is not None,
        has_end_state=end_state is not None,
        has_world=world is not None,
        has_events=result.world_events is not None,
        has_variation=variation is not None,
    )
    fired = Firings.of(result.world_events, provenance=provenance) if result.world_events is not None else None
    outcomes: list[GoalStateOutcome] = []
    moved: list[RegradedDim] = []
    kept: dict[str, str] = {}
    for stored in result.goal_state_outcomes:
        reason = _kept_reason(stored.expression, stored_inputs) or _vocabulary_moved(
            stored.expression, end_state=end_state, world=world
        )
        if reason is not None:
            kept[stored.expression] = reason
            outcomes.append(stored)
            continue
        try:
            # An input this expression does not read is passed empty: ``_kept_reason`` has already kept every
            # expression reading an input that was not stored.
            (regraded,) = grade_goal_checks(
                [stored.expression],
                ledger=ledger if ledger is not None else CallLedger(),
                end_state=end_state if end_state is not None else {},
                fired=fired,
                variation=variation or {},
                world=world,
            )
        except GoalCheckUnevaluable as unevaluable:
            report.checks_not_regraded = f"a check no longer evaluates: {unevaluable}"
            return None
        if regraded.passed == stored.passed:
            outcomes.append(stored)
            continue
        moved.append(
            RegradedDim(
                dim=stored.expression, graded_by="check", was=stored.passed, now=regraded.passed, detail=regraded.detail
            )
        )
        outcomes.append(regraded)
    report.changes += moved
    report.checks_regraded = len(result.goal_state_outcomes) - len(kept)
    report.kept_as_stored = kept
    return outcomes if moved else None


class _StoredInputs(EvalBaseModel):
    """Which of a goal check's inputs one stored result can supply."""

    has_ledger: bool
    has_refusals: bool
    has_end_state: bool
    has_world: bool
    has_events: bool
    has_variation: bool


def _kept_reason(expression: str, inputs: _StoredInputs) -> str | None:
    """Why a stored outcome cannot be re-graded from what its cell stored, or None when it can."""
    try:
        paths = extract_paths(expression)
        reads_calls = reads_call_ledger(expression)
        reads_refused = reads_refusals(expression)
        reads_fired = bool(referenced_fires(expression))
    except DSLError as refused:
        if speaks_the_goal_language(expression):
            return f"a goal check today's language refuses, so it cannot be re-graded under today's rules: {refused}"
        return "not a goal-state expression — a fact its kind computed and reported in its own words"
    if reads_calls and not inputs.has_ledger:
        return "it reads the call ledger, and no call ledger is stored for its cell — its kind keeps none"
    if reads_refused and not inputs.has_refusals:
        return (
            "it reads the calls a tool refused, and its cell's ledger keeps no refusal record — its kind records "
            "none, or it was stored before refusals were recorded"
        )
    if paths.world and not inputs.has_end_state:
        return "it reads world state, and its cell's end state was not stored"
    if paths.world and not inputs.has_world:
        return "it reads world state, and the host declares no world registry to resolve it through"
    if reads_fired and not inputs.has_events:
        return "it reads what fired, and its cell recorded no world events"
    if paths.variation and not inputs.has_variation:
        return "it reads the case's variation, and the test case no longer resolves"
    return None


def _vocabulary_moved(
    expression: str, *, end_state: Mapping[str, Any] | None, world: WorldRegistry | None
) -> str | None:
    """Why a world-reading check cannot be re-graded against today's vocabulary, or None when it can.

    Re-grading reads ``state.<path>`` through today's registry. When the dimension a path resolves to today differs
    from the one the cell stored it under (the path names no declared dimension any more, or names one other than the
    stored end state's key for it), re-grading would read Missing and rewrite the stored verdict as a check the
    candidate did not establish, when what changed was the host's vocabulary: the outcome is kept as stored. A path
    today's registry resolves, whose dimension the stored end state never held under any name, is NOT a vocabulary
    change: the cell never had the value, and re-grading it as not established is the language's rule reaching it.
    """
    if end_state is None or world is None:
        return None
    for path in extract_paths(expression).world:
        today = world.resolve_path(path)
        stored = max((name for name in end_state if path == name or path.startswith(f"{name}.")), key=len, default=None)
        if today is None:
            return (
                f"it reads state.{path}, which names no dimension today's world declares — renamed or removed "
                "since the cell was graded, so its stored verdict stands"
            )
        if stored is not None and stored != today:
            return (
                f"it reads state.{path}, which its cell stored under {stored} and today's world resolves to "
                f"{today} — the vocabulary moved since the cell was graded, so its stored verdict stands"
            )
    return None


__all__ = ["GRADED_TERMINATION", "LostCriterion", "Regrade", "RegradedCriterion", "RegradedDim", "regrade"]
