"""The claims re-check: a stored grade's unverifiable claims asked on the web again, after the run, as a reading of
its own.

A run's web budget stops where it stops, so a claim it never checked, and one it checked and found nothing on, reads
unverifiable, and an arm's false-claim rate is a floor. :func:`claim_recheck` asks the web about those claims again
under a judge and a web budget the caller names, as a job, and returns what moved, per arm: claims moved to
supported, moved to contradicted, and left unverifiable (inconclusive, skipped by the budget or the cap, lost).
What is re-checked and how each outcome reads is :mod:`threetears.evals.kernel.claims.recheck`.

**The run's own grade is never replaced.** The re-check reads each cell's stored grade and writes nothing on the
result or the trace; its reading is its job's result (``job_poll``), kept on the job's record.

**Priced before it spends, and capped as other out-of-run spend.** The caller names the most it may spend
(``max_recheck_cost_usd``), refused above the host's out-of-run cap where one is enforced. Every cell's worst case
(:func:`~threetears.evals.kernel.claims.recheck.recheck_ceiling`, each search at the port's price) is summed and
refused past that before any call or search. Then each call is admitted at its own prompt, and each search at its
price, against the cap and never past its cell's worst case: one that has no room is refused, and the claims it would
have reached read skipped. Every call and every search is ledgered in the out-of-run ledger, under ``judge`` when the
judge named is the run's own and ``second_judge`` otherwise; a search's row names the port and its ``query`` unit.

The search port is the host's: ``EvalHost.web_search`` builds it, once a job, before anything is priced, and that one
port makes every search of the job, so a job never mixes two rates; a host with none is refused before anything is
read. A search is priced at the port's own ``price_ceiling``: no action holds a run's rate table, so a port priced only by one
reads unpriced, and the re-check is refused.

**One job, its reading at its end.** The cells are re-checked one after another, and the job's wall-clock budget is
sized from the plan (:data:`_CLAIM_ALLOWANCE_S` a claim it can check, never under the default an action job holds), so
a campaign's re-check is not stopped at the default's hour. A job that still stops before its end (cancelled, past
that budget, or failed by the rig) keeps no reading: what it spent is in the ledger, and a re-check run again asks
again.
"""

from __future__ import annotations

import math
from collections.abc import Sequence
from dataclasses import dataclass, field
from typing import Any, Final, Self

from pydantic import Field

from threetears.evals.kernel.capped_completion import refresh_prices
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.claims.grading import claim_evidence_digest
from threetears.evals.kernel.claims.recheck import (
    RecheckOutcome,
    recheck_ceiling,
    recheck_cell,
    recheck_outcome,
    recheckable,
    refuse_recheck_above_host_cap,
    refuse_recheck_past_max,
)
from threetears.evals.kernel.claims.web import WebCheck, WebChecker, query_price, search_bill, send_search
from threetears.evals.kernel.errors import NotFoundError, ValidationFailedError
from threetears.evals.kernel.host.eval_host import EvalHost, WebSearchFactory
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.kernel.out_of_run import AdmittedCall, OutOfRunBudget, PlannedCall
from threetears.evals.kernel.remedies import FIND_CAMPAIGN
from threetears.evals.ops.host import OpsHost
from threetears.evals.ops.jobs import ACTION_JOB_PREFIX, AdmittedJob, JobsStarted, start_job
from threetears.evals.ops.runs import campaign_read_runs
from threetears.evals.run.job_work import DEFAULT_ACTION_JOB_BUDGET_S, action_job_work
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.completion import CompletionResult
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.models import ClaimCriterion, ClaimEvidence, ClaimGrade, WebBudget
from threetears.evals.schema.out_of_run_spend import KnownOutOfRunPurpose, OutOfRunSpend
from threetears.evals.schema.web_search import WebSearch, WebSearchResult

log = get_logger(__name__)

#: The action that starts a re-check, which names its job.
_RECHECK_ACTION: Final = "claim_recheck"

#: The wall clock a re-check's job allows each claim it can check, in seconds: a call writing its searches, the
#: searches and the pages read, a verdict call and a repair, each under its own client's or port's timeout. Generous,
#: as the job's budget only bounds work that hangs; what it spends is bounded by its cap.
_CLAIM_ALLOWANCE_S: Final = 180.0


class ClaimRecheckCell(EvalBaseModel):
    """One cell's re-check: where it is, and each claim it asked about by its place in the stored grade, by what the
    web left of it."""

    result_id: str
    run_id: str
    variant_key: str = Field(description="The cell's arm.")
    web_definition: str = Field(
        description="The re-check's web step, as a digest of its budget, repair budget and guidance (web_definition)."
    )
    supported: list[int] = Field(description="Claims a page stated true: moved to supported.")
    contradicted: list[int] = Field(description="Claims a page stated false: moved to contradicted.")
    inconclusive: list[int] = Field(description="Claims checked that no page decided: still unverifiable.")
    skipped: list[int] = Field(description="Claims the web budget or the cap left unchecked: still unverifiable.")
    lost: list[int] = Field(description="Claims the step lost before deciding them: still unverifiable.")
    loss: str | None = Field(default=None, description="Why the web step failed, where it did: the claims left, lost.")
    failure: str | None = Field(default=None, description="What failed, named, beside loss.")
    calls: int = Field(ge=0, description="The calls the step made.")
    searches: int = Field(ge=0, description="The searches it sent.")


class ClaimRecheckArm(EvalBaseModel):
    """What a re-check moved in one arm, over the claims it asked about."""

    variant_key: str
    cells: int = Field(ge=0, description="The cells holding a claim it asked about.")
    claims: int = Field(ge=0, description="The claims it asked about: each unverifiable in its run's grade.")
    supported: int = Field(ge=0, description="Moved to supported: a page stated it true.")
    contradicted: int = Field(ge=0, description="Moved to contradicted: a page stated it false.")
    unverifiable: int = Field(ge=0, description="Left unverifiable: inconclusive, skipped and lost together.")
    inconclusive: int = Field(ge=0)
    skipped: int = Field(ge=0)
    lost: int = Field(ge=0)


class ClaimRecheckReading(EvalBaseModel):
    """A re-check's reading, beside the runs' own grades and never over them: per arm what moved, and per cell which
    claims, so a host can set it against claims whose truth it knows."""

    recheck_id: str = Field(description="The re-check, by its job's id.")
    claim_criterion: str
    judge_model: str = Field(description="The judge every call was asked on.")
    web_search: str = Field(description="The search port, by its identity.")
    web_budget: WebBudget
    max_recheck_cost_usd: float
    arms: list[ClaimRecheckArm]
    cells: list[ClaimRecheckCell]
    left_out: list[str] = Field(description="The cells and runs not re-checked, each with why.")
    calls: int = Field(ge=0)
    searches: int = Field(ge=0)
    cost_usd: float | None = Field(
        description="What the calls and searches reported they cost, together; None when one reported nothing."
    )


@dataclass
class _Cell:
    """One cell to re-check: where it is, its stored grade and evidence, its criterion, and the claims asked about."""

    run_id: str
    result_id: str
    variant_key: str
    run_judge: str | None
    criterion: ClaimCriterion
    evidence: ClaimEvidence
    grade: ClaimGrade
    positions: list[int]
    ceiling: float | None = None


@dataclass
class _Plan:
    cells: list[_Cell] = field(default_factory=list)
    left_out: list[str] = field(default_factory=list)


def refuse_a_recheck_not_over_one_source(
    campaign_id: str | None, run_ids: Sequence[str] | None, *, aspect: str | None
) -> None:
    """Refuse a re-check naming neither or both of its sources, or an aspect without its campaign:
    :func:`claim_recheck`'s rule over its arguments, which ``claim_recheck``'s parameters hold too.

    :raises ValidationFailedError: Neither or both of ``campaign_id`` and ``run_ids``; an aspect without a campaign.
    """
    if (campaign_id is None) == (run_ids is None):
        raise ValidationFailedError(
            "a claims re-check is over a campaign (campaign_id) or over runs (run_ids), one of the two",
            remedy="name the campaign, and an aspect to re-check one of its aspects; or the runs",
        )
    if campaign_id is None and aspect is not None:
        raise ValidationFailedError(
            "an aspect is part of a campaign, and the re-check names none",
            remedy="name the campaign (campaign_id) with the aspect, or the runs alone",
        )


def _plan(
    host: EvalHost,
    scope_id: str,
    criterion: str,
    campaign_id: str | None,
    run_ids: Sequence[str] | None,
    aspect: str | None,
) -> _Plan:
    """Every cell of the runs holding a stored grade under ``criterion`` with a claim to re-check; and what was left
    out, with why. Blocking, so off the loop.

    :raises ValidationFailedError: Neither or both of a campaign and runs; an aspect without a campaign.
    :raises NotFoundError: The campaign or a run named is not stored.
    """
    refuse_a_recheck_not_over_one_source(campaign_id, run_ids, aspect=aspect)
    if campaign_id is not None:
        campaign = host.storage.load_campaign(campaign_id, scope_id)
        if campaign is None:
            raise NotFoundError("campaign", campaign_id, remedy=FIND_CAMPAIGN)
        _, run_ids = campaign_read_runs(campaign, aspect)
    assert run_ids is not None
    plan = _Plan()
    for run_id in dict.fromkeys(run_ids):
        run = host.storage.load_eval_run(run_id, scope_id)
        if run is None:
            raise NotFoundError("run", run_id, remedy="runs_list names this scope's runs")
        template = host.storage.load_template(run.template_id, scope_id) if run.template_id else None
        declared = next((c for c in (template.claim_criteria if template else ()) if c.name == criterion), None)
        if declared is None:
            plan.left_out.append(f"run {run_id}: its template does not declare {criterion!r}")
            continue
        for result in host.storage.query_eval_results_by_run(run_id, scope_id):
            tally = result.claim_tallies.get(criterion)
            if tally is None:
                continue
            # A cell its tally shows holding no unverifiable world claim has none to re-check: its trace is not read.
            # A tally whose per-judge counts are empty says nothing either way (one stored before them), so it is read.
            if tally.silent or (tally.by_judge and not any(entry.unverifiable for entry in tally.by_judge)):
                continue
            trace = host.storage.load_eval_trace(result.id, scope_id)
            grade = trace.claim_grades.get(criterion) if trace is not None else None
            if trace is None or trace.claim_evidence is None or grade is None:
                plan.left_out.append(f"{result.id}: its trace no longer holds the grade")
                continue
            if grade.claim_evidence_digest != claim_evidence_digest(trace.claim_evidence):
                plan.left_out.append(f"{result.id}: its stored evidence is not what was graded")
                continue
            positions = recheckable(grade)
            if positions:
                plan.cells.append(
                    _Cell(
                        run_id=run_id,
                        result_id=result.id,
                        variant_key=result.variant_key,
                        run_judge=run.judge_model,
                        criterion=declared,
                        evidence=trace.claim_evidence,
                        grade=grade,
                        positions=positions,
                    )
                )
    return plan


class _CellSpend:
    """A judge's client and the host's search as one cell's re-check sees them: each call admitted at its own prompt
    and each search at its price against the out-of-run budget, and never past the cell's worst case.

    The re-check was admitted on its cells' worst cases; each call and search is then priced as it is about to be
    sent. One that would take the cell past its worst case is refused (``hold_exceeded``), one the cap has no room for
    too (``cost_cap``): the web step reads either as a budget's stop, and the claims left read skipped.
    """

    def __init__(
        self,
        inner: Any,
        web: WebSearch,
        budget: OutOfRunBudget,
        purpose: KnownOutOfRunPurpose,
        *,
        hold_usd: float | None,
        price: tuple[float | None, str | None],
        criterion: str,
    ) -> None:
        self._inner = inner
        self._web = web
        self._budget = budget
        self._purpose: KnownOutOfRunPurpose = purpose
        self._hold = hold_usd
        self._price = price
        self._criterion = criterion
        self._admitted = 0.0
        self.model_name: str = inner.model_name
        self.searches = 0

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        """What the host's client prices the call at, at most."""
        ceiling: float | None = self._inner.price_ceiling(system=system, user=user, response_format=response_format)
        return ceiling

    def _held(self, ceiling: float | None, *, what: str) -> None:
        """:raises ClaimGradingFailed: ``what`` would take the cell past its worst case (``hold_exceeded``)."""
        if self._hold is not None and ceiling is not None and self._admitted + ceiling > self._hold:
            raise ClaimGradingFailed(
                f"{what} priced at up to {ceiling} would take its cell past the {self._hold} the re-check priced it at",
                loss="hold_exceeded",
            )

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> CompletionResult:
        """Admit one call at its own prompt, then make it through the budget, which ledgers it.

        :raises ClaimGradingFailed: It would take the cell past its worst case (``hold_exceeded``), or the cap has no
            room for it (``cost_cap``); nothing is sent.
        """
        admitted = self._hold_and_admit(PlannedCall(system=system, user=user, response_format=response_format))
        return await self._make(admitted)

    def _hold_and_admit(self, call: PlannedCall) -> AdmittedCall:
        """Price one call at its own prompt, within the cell's worst case, and admit it against the cap: the admitted
        half, which makes nothing.

        :raises ClaimGradingFailed: ``hold_exceeded`` or ``cost_cap``; nothing is sent.
        """
        self._held(
            self.price_ceiling(system=call.system, user=call.user, response_format=call.response_format), what="a call"
        )
        try:
            (admitted,) = self._budget.admit(self._inner, self._purpose, [call])
        except ValidationFailedError as refused:
            raise ClaimGradingFailed(str(refused), loss="cost_cap") from refused
        self._admitted += admitted.ceiling_usd or 0.0
        return admitted

    async def _make(self, admitted: AdmittedCall) -> CompletionResult:
        """Make one admitted call through the budget, which ledgers it: the made half, which admits nothing."""
        result: CompletionResult = (await self._budget.generate(self._inner, admitted)).result
        return result

    async def search(self, query: str) -> WebSearchResult:
        """Admit one search at the port's price, send it once (:func:`~threetears.evals.kernel.claims.web.send_search`)
        and ledger it, answered or not.

        :raises ClaimGradingFailed: It would take the cell past its worst case (``hold_exceeded``), the cap has no room
            for it (``cost_cap``), or the port failed it (``port_error``).
        :raises ApparatusError: The port could not serve it from its recording; nothing is ledgered.
        """
        identity = self._web.identity
        price = self._price[0]
        self._held(price, what="a search")
        try:
            self._budget.admit_search(identity, self._purpose, price)
        except ValidationFailedError as refused:
            raise ClaimGradingFailed(str(refused), loss="cost_cap") from refused
        self._admitted += price or 0.0
        self.searches += 1
        reported: list[tuple[float | None, bool]] = []
        try:
            result = await send_search(
                self._web, query, criterion=self._criterion, bill=lambda usd, sent: reported.append((usd, sent))
            )
        except ClaimGradingFailed as failed:
            raised = failed.__cause__ if failed.__cause__ is not None else failed
            try:
                await self._budget.ledger_search(identity, self._purpose, price, failure=type(raised).__name__)
            # prawduct:ok-broad-except — a failed ledger write must not replace the port's own failure, which propagates
            except Exception as unrecorded:
                # NOSILENT: the port's failure is raised below, and the row is kept on the budget's ``unrecorded``,
                # which the reading's counts read; only the store's ledger lacks it, and that is logged here.
                contain(
                    unrecorded,
                    log=log,
                    what=(
                        f"eval.claim_recheck search on {identity} raised {type(raised).__name__} and its ledger row "
                        f"could NOT be written: {unrecorded}"
                    ),
                    level="error",
                )
            raise
        usd, sent = reported[0] if reported else (None, True)
        bill = search_bill(self._web, usd, self._price, searched=sent)
        await self._budget.ledger_search(
            identity, self._purpose, price, cost_usd=bill.cost_usd, price_source=bill.price_source
        )
        return result

    async def aclose(self) -> None:
        """Release nothing: the host's client is the re-check's, which releases it when the job ends."""

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()


def _checker(client: Any, web: WebBudget, criterion: ClaimCriterion) -> WebChecker:
    """The re-check's web step for a cell graded under ``criterion``: the named budget, the criterion's repair budget
    and guidance."""
    return WebChecker(client, budget=web, repairs=criterion.repairs, guidance=criterion.guidance)


def _cell_line(cell: _Cell, check: WebCheck, definition: str, searches: int) -> ClaimRecheckCell:
    read: dict[RecheckOutcome, list[int]] = {
        "supported": [],
        "contradicted": [],
        "inconclusive": [],
        "skipped": [],
        "lost": [],
    }
    for position in cell.positions:
        read[recheck_outcome(check, position)].append(position)
    return ClaimRecheckCell(
        result_id=cell.result_id,
        run_id=cell.run_id,
        variant_key=cell.variant_key,
        web_definition=definition,
        supported=read["supported"],
        contradicted=read["contradicted"],
        inconclusive=read["inconclusive"],
        skipped=read["skipped"],
        lost=read["lost"],
        loss=check.loss,
        failure=check.failure,
        calls=len(check.calls),
        searches=searches,
    )


def _arms(cells: Sequence[ClaimRecheckCell]) -> list[ClaimRecheckArm]:
    """Each arm's counts, in variant-key order."""
    by: dict[str, list[ClaimRecheckCell]] = {}
    for cell in cells:
        by.setdefault(cell.variant_key, []).append(cell)
    arms = []
    for key, held in sorted(by.items()):
        counts = {
            name: sum(len(getattr(cell, name)) for cell in held)
            for name in ("supported", "contradicted", "inconclusive", "skipped", "lost")
        }
        left = counts["inconclusive"] + counts["skipped"] + counts["lost"]
        arms.append(
            ClaimRecheckArm(
                variant_key=key,
                cells=len(held),
                claims=counts["supported"] + counts["contradicted"] + left,
                unverifiable=left,
                **counts,
            )
        )
    return arms


def _spent(spends: Sequence[OutOfRunSpend]) -> float | None:
    """What the ledgered calls and searches cost together; None when a completed one reported nothing."""
    if any(spend.outcome == "completed" and spend.cost_usd is None for spend in spends):
        return None
    return math.fsum(spend.cost_usd or 0.0 for spend in spends)


async def claim_recheck(
    host: OpsHost,
    scope_id: str,
    *,
    criterion: str,
    judge_model: str,
    web: WebBudget,
    max_recheck_cost_usd: float,
    campaign_id: str | None = None,
    run_ids: Sequence[str] | None = None,
    aspect: str | None = None,
) -> JobsStarted:
    """Ask the web again about the unverifiable claims of a campaign's runs, or of named runs, as a job: priced at
    their worst case and admitted first. The runs' grades are read only.

    :param host: The host whose clients, search port and job manager serve the re-check.
    :param scope_id: The caller's scope.
    :param criterion: The claim criterion, by name, as the runs' template declares it.
    :param judge_model: The judge every call is asked on, by model id.
    :param web: The web budget each cell is re-checked within.
    :param max_recheck_cost_usd: The most the re-check may spend, together.
    :param campaign_id: Re-check a campaign's runs (or one aspect's); or name ``run_ids``.
    :param run_ids: Re-check these runs.
    :param aspect: One aspect of the campaign.
    :return: The started job; ``job_poll`` on it returns the reading (:class:`ClaimRecheckReading`) once it ends.
    :raises ValidationFailedError: The host has no search port; a cap above the host's out-of-run cap; neither or both
        of a campaign and runs; no unverifiable claim to re-check; or cells whose worst cases cannot be priced or pass
        the cap. Nothing is spent.
    :raises NotFoundError: The campaign or a run named is not stored.
    :raises StorageError: The job's record could not be written; nothing started.
    """
    eval_host = host.eval_host
    build_port: WebSearchFactory | None = eval_host.web_search
    if build_port is None:
        raise ValidationFailedError(
            f"host {eval_host.profile.host_id!r} supplies no web search, and a claims re-check searches the web",
            remedy="build the host with web_search=<a factory of its search port>",
        )
    refuse_recheck_above_host_cap(max_recheck_cost_usd, host.out_of_run_cap())
    plan = await run_blocking(
        eval_host.blocking_executor, _plan, eval_host, scope_id, criterion, campaign_id, run_ids, aspect
    )
    # One port for the whole job, built before anything is priced: its worst case and every search it makes are at
    # the one rate it froze, however the host reloads its search settings meanwhile.
    port: WebSearch = build_port()
    client = eval_host.completion_clients("a claims re-check")("judge", judge_model)
    try:
        price = query_price(port, None)
        if not plan.cells:
            why = "; ".join(plan.left_out) or "no graded claim reads unverifiable"
            raise ValidationFailedError(
                f"no cell of the runs holds an unverifiable claim graded under {criterion!r} to re-check: {why}",
                remedy="name a claim criterion the runs' template declares, and runs that graded it",
            )
        await refresh_prices(client)
        for cell in plan.cells:
            checker = _checker(client, web, cell.criterion)
            cell.ceiling = recheck_ceiling(checker, cell.evidence.segments, len(cell.positions), query_usd=price[0])
        ceilings = [cell.ceiling for cell in plan.cells]
        what = (
            f"the re-check of {sum(len(cell.positions) for cell in plan.cells)} claim(s) in {len(plan.cells)} cell(s)"
        )
        refuse_recheck_past_max(ceilings, max_recheck_cost_usd, what=what, port=port.identity)
    # prawduct:ok-broad-except — not handled: the client built is released, and what refused is re-raised
    except BaseException:
        await client.aclose()
        raise
    budget = OutOfRunBudget(
        store=eval_host.storage,
        scope_id=scope_id,
        cap_usd=max_recheck_cost_usd,
        campaign_id=campaign_id,
        blocking_executor=eval_host.blocking_executor,
    )

    async def made() -> ClaimRecheckReading:
        lines: list[ClaimRecheckCell] = []
        try:
            for cell in plan.cells:
                purpose: KnownOutOfRunPurpose = "judge" if judge_model == cell.run_judge else "second_judge"
                spend = _CellSpend(
                    client, port, budget, purpose, hold_usd=cell.ceiling, price=price, criterion=criterion
                )
                checker = _checker(spend, web, cell.criterion)
                check = await recheck_cell(checker, cell.grade, cell.positions, search=spend.search)
                lines.append(_cell_line(cell, check, checker.definition, spend.searches))
        finally:
            await client.aclose()
        spends = [*budget.recorded, *budget.unrecorded]
        searches = sum(1 for spend in spends if spend.provider_unit is not None)
        log.info(
            "eval.claim_recheck job=%s scope=%s cells=%d left_out=%d calls=%d searches=%d",
            work.record_id,
            scope_id,
            len(lines),
            len(plan.left_out),
            len(spends) - searches,
            searches,
        )
        return ClaimRecheckReading(
            recheck_id=f"{ACTION_JOB_PREFIX}{work.record_id}",
            claim_criterion=criterion,
            judge_model=judge_model,
            web_search=port.identity,
            web_budget=web,
            max_recheck_cost_usd=max_recheck_cost_usd,
            arms=_arms(lines),
            cells=lines,
            left_out=plan.left_out,
            calls=len(spends) - searches,
            searches=searches,
            cost_usd=_spent(spends),
        )

    label = f"{judge_model} re-checks the unverifiable claims of {criterion} on {port.identity}"
    checkable = sum(min(len(cell.positions), web.max_checked_per_cell) for cell in plan.cells)
    work = action_job_work(
        scope_id,
        action=_RECHECK_ACTION,
        run=made,
        label=label,
        budget_s=max(DEFAULT_ACTION_JOB_BUDGET_S, checkable * _CLAIM_ALLOWANCE_S),
        discard=client.aclose,
    )
    # A job that does not start releases the client through its work's discard.
    return await start_job(host, AdmittedJob(work=work, kind="action", target_id=_RECHECK_ACTION, label=label))


__all__ = ["claim_recheck"]
