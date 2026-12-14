"""The judge temperature comparison (#633): a run's borderline cases re-judged at the pinned temperature and at the
provider's default, read side by side — the measurement the temperature policy is to rest on.

Every cell here runs through the real runner and the real storage, so the evidence the comparison re-judges is the
one the runner wrote, and the stored scores it selects on are the ones the judge phase stored.

What is pinned:

* a judge deterministic at temperature 0 and noisy at the provider's default shows exactly that: zero variance,
  no unstable case and full self-agreement on the pinned side; variance, unstable cases and lost agreement on the
  default side;
* the pinned side's calls are requested at ``DEFAULT_JUDGE_TEMPERATURE`` and the default side's are sent none,
  whatever a dim's config asks;
* only borderline dims are re-judged by default (a stored score at an end of the scale is skipped unless a recorded
  repeat disagreed on it); ``all`` takes every scored dim;
* a judge whose stored scores all record a model that refuses a temperature is refused before anything is spent; a
  client that drops the temperature at call time, or reports none, makes the comparison NOT comparable, its
  off-setting scores counted and left out;
* every call is priced and admitted against the out-of-run cap before the first is made, each one a ledger row under
  ``judge`` stamped with the run; a cent under the cap nothing is called; the estimate answers what it would do;
* nothing is written to the results;
* the command line runs it in one command, under a cap it names.
"""

from __future__ import annotations

import asyncio
import json
import re
from dataclasses import dataclass, field
from typing import Any

import pytest

from threetears.evals.kernel.candidate_kind import CandidateOutput, CellSink, CellSpanWindow, VariantConfig
from threetears.evals.kernel.cassettes import CellCassettes
from threetears.evals.kernel import JobLeases
from threetears.evals.kernel.errors import ValidationFailedError
from threetears.evals.kernel.host.eval_host import EvalHost
from threetears.evals.kernel.identity import resolve_variant_identity
from threetears.evals.kernel.provider import withhold_failure_detail
from threetears.evals.quick import run_cli
from threetears.evals.analysis import JudgeTemperatureComparison, read_judge_temperatures
from threetears.evals.kernel.judge_temperature import JudgeTemperatureAnswers, TemperatureAnswer, TemperatureCaseAnswers
from threetears.evals.run import (
    estimate_judge_repeat,
    EvalJudgeTemperatureCheck,
    estimate_judge_temperature_comparison,
    judge_temperature_work,
    run_job_work,
)
from threetears.evals.run.judge import JUDGE_CALL_ATTEMPTS, JUDGE_REQUEST_SETTINGS
from threetears.evals.run.judge_service import JudgeService
from threetears.evals.run.launch import build_judge_service
from threetears.evals.run.runner import RunnerOptions, run_one_result
from threetears.evals.schema.models import (
    DEFAULT_JUDGE_TEMPERATURE,
    MODEL_DEFAULT_TEMPERATURE,
    EvalResult,
    EvalTemplate,
    EvalTestCase,
    JudgedArtifact,
    JudgeEvidence,
    JudgeRepeat,
    RepeatedScore,
    RubricDim,
    RubricScore,
)
from packages.evals.tests.bound_client_support import ClientDouble
from packages.evals.tests.factories import make_eval_run
from packages.evals.tests.fixtures.toyhost.host import toyhost_host
from packages.evals.tests.off_loop import off_loop

_SCOPE = "scope-temperature"
_KIND = "temperature-probe"
_JUDGE = "judge/scripted"
_DIM = "doc.faithful"
_CEILING = 0.01

_EVIDENCE = JudgeEvidence(
    subject="The game master. Rules as written.",
    case_material="GM ONLY: the third flagstone is a trap.",
    artifact="Player: I check the floor.\nGM: Roll Perception.",
)

#: A client's completions carry no ``temperature`` attribute when it is built with this — a client that reports none.
_UNREPORTED = object()


@dataclass(frozen=True)
class _Completion:
    content: str
    temperature: float | None
    stop_reason: str = "end_turn"
    input_tokens: int = 10
    output_tokens: int = 5
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.001
    model: str = _JUDGE
    served_model: str | None = _JUDGE


@dataclass(frozen=True)
class _SilentCompletion:
    """A completion from a client that does not say what temperature it sent."""

    content: str
    stop_reason: str = "end_turn"
    input_tokens: int = 10
    output_tokens: int = 5
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.001
    model: str = _JUDGE
    served_model: str | None = _JUDGE


@dataclass
class _Judge:
    """The judge behind every client: deterministic at temperature 0, noisy when sent none.

    A case's score is read off the ``party=`` value its prompt carries (2 + party % 4, so parties 0-3 score 2, 3, 4
    and 5). Sent no temperature, each call moves that score by -1, 0 or +1 in turn — a judge whose borderline answers
    wander when it samples at the provider's default.
    """

    #: What every client sends whatever it is asked: ``None`` a model refusing a temperature (sends none and says
    #: so), ``_UNREPORTED`` a client that reports nothing; unset, each client sends what it was built for.
    sends: object = "as_asked"
    calls: list[tuple[float | None, str]] = field(default_factory=list)
    requested: list[float | None] = field(default_factory=list)
    _noise: int = 0

    def client(self, temperature: float | None) -> _Client:
        self.requested.append(temperature)
        return _Client(self, temperature)

    def answer(self, sent: object, system: str, user: str) -> Any:
        dim = re.search(r'the single key "(.+?)"', system).group(1)  # type: ignore[union-attr]
        party = int(re.search(r"party: p(\d+)", user).group(1))  # type: ignore[union-attr]
        score = 2 + party % 4
        if sent is None or sent is _UNREPORTED:
            self._noise += 1
            score = max(1, min(5, score + (self._noise % 3) - 1))
        self.calls.append((None if sent is _UNREPORTED else sent, user))  # type: ignore[arg-type]
        content = json.dumps({"reasoning": "read it", "criteria_scores": {dim: score}})
        if sent is _UNREPORTED:
            return _SilentCompletion(content=content)
        return _Completion(content=content, temperature=sent)  # type: ignore[arg-type]


@dataclass
class _Client(ClientDouble):
    """One judge client, built for one temperature, priced at :data:`_CEILING` a call."""

    judge: _Judge
    temperature: float | None
    model_name: str = _JUDGE

    def price_ceiling(self, *, system: str, user: str, response_format: Any = None) -> float | None:
        return _CEILING

    async def generate(self, *, system: str, user: str, response_format: Any = None) -> Any:
        sent = self.temperature if self.judge.sends == "as_asked" else self.judge.sends
        return self.judge.answer(sent, system, user)


@dataclass
class _StallingJudge(_Judge):
    """A judge that stops answering once it has answered :attr:`stall_after` calls — ``None`` never stops."""

    stall_after: int | None = None

    def client(self, temperature: float | None) -> _Client:
        self.requested.append(temperature)
        return _StallingClient(self, temperature)


@dataclass
class _StallingClient(_Client):
    """A judge client whose call never returns once its judge has stalled."""

    async def generate(self, *, system: str, user: str, response_format: Any = None) -> Any:
        judge = self.judge
        assert isinstance(judge, _StallingJudge)
        if judge.stall_after is not None and len(judge.calls) >= judge.stall_after:
            await asyncio.Event().wait()
        return await super().generate(system=system, user=user, response_format=response_format)


class _Kind:
    """A kind rendering :data:`_EVIDENCE` for its one output, as a document."""

    judged_artifact = JudgedArtifact.DOCUMENT
    max_concurrent_cells: int | None = 1

    async def prepare(
        self,
        *,
        subject_snapshot: Any,
        variant_config: VariantConfig,
        world_seed: Any,
        span_window: CellSpanWindow,
        cassettes: CellCassettes | None,
        world: Any,
    ) -> None:
        """Nothing to build."""

    async def invoke(self, instance: None, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        """Hand back one output and the evidence a judge reads of it."""
        return CandidateOutput(output=[{"rendered": "elsewhere"}], judge_evidence=_EVIDENCE)


async def _judged_run(judge: _Judge, *, cases: int = 4, **run_fields: Any) -> tuple[EvalHost, str]:
    """Run ``cases`` judged cells through the real runner, stored as a finished run would be."""
    host = toyhost_host(clients=lambda role, model, *, temperature=None: judge.client(temperature))
    template = EvalTemplate(
        scope_id=_SCOPE,
        name="temperature",
        intent="run a fair encounter",
        candidate_kind=_KIND,
        rubric=[RubricDim(name=_DIM, description="the GM rules what the dice say", scale="ordinal", judge="builtin")],
    )
    off_loop(host.storage.save_template, template)
    test_cases = [
        EvalTestCase(template_id=template.id, scope_id=_SCOPE, variation_params={"party": f"p{index}"})
        for index in range(cases)
    ]
    for case in test_cases:
        off_loop(host.storage.save_test_case, case)
    built = off_loop(build_judge_service, host, template, _JUDGE, judged_artifact=JudgedArtifact.DOCUMENT)
    run = make_eval_run(
        scope_id=_SCOPE,
        template_id=template.id,
        candidate_kind=_KIND,
        candidate_model="candidate/m",
        test_case_ids=[case.id for case in test_cases],
        judge_model=_JUDGE,
        status="completed",
        effective_judges=built.effective_judges,
        **{"judge_asked_settings": JUDGE_REQUEST_SETTINGS, **run_fields},
    )
    off_loop(host.storage.save_eval_run, run)
    for case in test_cases:
        outcome = await run_one_result(
            host,
            template=template,
            test_case=case,
            subject_id="subject-1",
            model=run.candidate_model,
            k_iteration=1,
            eval_run_id=run.id,
            scope_id=_SCOPE,
            judge_service=JudgeService(
                client_factory=lambda _model, temperature: judge.client(temperature),
                failure_describer=withhold_failure_detail,
            ),
            judge_model=_JUDGE,
            options=RunnerOptions(candidate_kinds={_KIND: lambda _cell: _Kind()}),
            variant=resolve_variant_identity(run=run, profile=host.profile),
        )
        off_loop(host.storage.save_eval_result, outcome.result, outcome.trace)
    judge.calls.clear()
    judge.requested.clear()
    return host, run.id


async def compare_judge_temperatures(
    host: EvalHost, run_id: str, scope_id: str, **options: Any
) -> JudgeTemperatureComparison:
    """Ask at the two temperatures in the foreground and read the answers off the comparison's own record.

    What the ``judge_temperature`` operation's job does, awaited here as a script awaits it; the record is also
    checked to hold what was read, so every comparison these tests make shows it was kept.
    """
    leases = JobLeases(host.storage)
    try:
        work = await judge_temperature_work(host, run_id, scope_id, **options)
        ended = await run_job_work(work, store=host.storage, executor=host.blocking_executor, leases=leases)
    finally:
        await leases.shut_down()
    stored, _ = off_loop(host.storage.load_job_record, EvalJudgeTemperatureCheck, ended.id, scope_id)
    assert stored is not None and stored.outcome == "completed" and stored.answers is not None, ended.detail
    assert stored.answers == ended.answers
    return read_judge_temperatures(stored.answers)


def _results(host: EvalHost, run_id: str) -> list[EvalResult]:
    return sorted(host.storage.query_eval_results_by_run(run_id, _SCOPE), key=lambda result: result.id)


def _party(result: EvalResult) -> int:
    score = result.judge_score(_DIM)
    assert score is not None
    return score.score - 2


class TestTheComparisonShowsWhatTemperatureDoes:
    async def test_a_judge_deterministic_at_zero_and_noisy_at_default_reads_so_side_by_side(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)

        comparison = await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=4)

        assert comparison.comparable and comparison.incomparable is None
        # Parties 0-2 stored 2, 3 and 4 (borderline); party 3 stored a 5, an end of the scale.
        assert (comparison.results, comparison.cases) == (3, 3)
        (row,) = comparison.dimensions
        assert row.rubric_dim == _DIM
        assert (row.pinned.cases, row.pinned.mean_variance, row.pinned.unstable_cases) == (3, 0.0, 0)
        assert row.pinned.exact_agreement == 1.0
        assert row.provider_default.cases == 3
        assert row.provider_default.mean_variance is not None and row.provider_default.mean_variance > 0
        assert row.provider_default.unstable_cases == 3
        assert row.provider_default.exact_agreement is not None and row.provider_default.exact_agreement < 1.0
        pinned, default = comparison.settings
        assert (pinned.setting, pinned.requested, pinned.recorded) == ("pinned", DEFAULT_JUDGE_TEMPERATURE, ["0"])
        assert (default.setting, default.requested, default.recorded) == (
            "provider_default",
            None,
            [MODEL_DEFAULT_TEMPERATURE],
        )
        assert all(len(case.scores) == 4 for read in comparison.settings for case in read.cases)
        rendered = comparison.render()
        assert "temperature 0" in rendered and "provider default" in rendered and "NOT COMPARABLE" not in rendered

    async def test_each_side_is_sent_its_own_temperature(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)

        await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)

        assert set(judge.requested) == {DEFAULT_JUDGE_TEMPERATURE, None}
        sent = [temperature for temperature, _ in judge.calls]
        assert sent.count(DEFAULT_JUDGE_TEMPERATURE) == sent.count(None) == 3 * 2

    async def test_nothing_is_written_to_the_results(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)
        before = off_loop(_results, host, run_id)

        await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)

        assert off_loop(_results, host, run_id) == before


class TestEveryAnswerPaidForIsKept:
    async def test_a_comparison_cancelled_part_way_keeps_every_answer_it_had(self) -> None:
        """The answers were kept only in the final write, so a cancel or a failure lost every paid answer."""
        judge = _StallingJudge()
        host, run_id = await _judged_run(judge)
        judge.stall_after = 3
        leases = JobLeases(host.storage)
        work = await judge_temperature_work(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)
        running = asyncio.create_task(
            run_job_work(work, store=host.storage, executor=host.blocking_executor, leases=leases)
        )

        def kept() -> int:
            stored, _ = host.storage.load_job_record(EvalJudgeTemperatureCheck, work.record_id, _SCOPE)
            answers = None if stored is None else stored.answers
            return 0 if answers is None else sum(len(case.answers) for case in answers.answers)

        async with asyncio.timeout(5):
            while off_loop(kept) < 3:
                await asyncio.sleep(0.01)
        running.cancel()
        with pytest.raises(asyncio.CancelledError):
            await running
        await leases.shut_down()

        stored, _ = off_loop(host.storage.load_job_record, EvalJudgeTemperatureCheck, work.record_id, _SCOPE)
        assert stored is not None and stored.outcome == "cancelled" and stored.answers is not None
        assert off_loop(kept) == 3 and stored.answers.calls_made == 3, "every answer paid for before the cancel is kept"


class TestWhichCasesAreReJudged:
    async def test_a_stored_score_at_an_end_of_the_scale_is_skipped_and_named(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)
        (top,) = [result for result in off_loop(_results, host, run_id) if _party(result) == 3]

        comparison = await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)

        assert [skip.result_id for skip in comparison.skipped] == [top.id]
        assert "borderline" in comparison.skipped[0].reason

    async def test_a_recorded_repeat_that_disagreed_makes_an_end_of_scale_score_borderline(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)
        (top,) = [result for result in off_loop(_results, host, run_id) if _party(result) == 3]
        before = await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)
        assert [skip.result_id for skip in before.skipped] == [top.id], "an end-of-scale score alone is no borderline"
        disagreed = top.model_copy(
            update={
                "judge_repeats": [
                    JudgeRepeat(
                        judge_model=_JUDGE,
                        scores=[
                            RepeatedScore(
                                dim=_DIM,
                                scale="ordinal",
                                first_score=5,
                                first_served_model=_JUDGE,
                                first_judge_config_id=None,
                                repeat=RubricScore(
                                    dim=_DIM,
                                    scale="ordinal",
                                    score=4,
                                    served_model=_JUDGE,
                                    axis="capability",
                                    judge_temperature=0.0,
                                ),
                                first_judge_temperature=0.0,
                            )
                        ],
                    )
                ]
            }
        )
        _, etag = off_loop(host.storage.load_eval_result_with_etag, top.id, _SCOPE)
        off_loop(host.storage.replace_eval_result, disagreed, if_match=etag)

        comparison = await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)

        assert comparison.skipped == [] and comparison.cases == 4

    async def test_all_takes_every_scored_dim(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)

        comparison = await compare_judge_temperatures(
            host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2, selection="all"
        )

        assert (comparison.cases, comparison.skipped) == (4, [])

    async def test_a_run_with_no_borderline_case_is_refused_naming_the_way_out(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)
        (top,) = [result for result in off_loop(_results, host, run_id) if _party(result) == 3]

        with pytest.raises(ValidationFailedError, match="selection='all'"):
            await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, result_ids=[top.id])
        assert judge.calls == []

    async def test_fewer_than_two_repeats_is_refused(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)

        with pytest.raises(ValidationFailedError, match="repeats 1"):
            await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=1)
        assert judge.calls == []


class TestAClientThatIgnoresTemperature:
    async def test_a_judge_whose_stored_scores_record_no_temperature_sent_is_refused_before_any_spend(self) -> None:
        judge = _Judge(sends=None)
        host, run_id = await _judged_run(judge)
        assert {result.judge_score(_DIM).judge_temperature for result in off_loop(_results, host, run_id)} == {  # type: ignore[union-attr]
            MODEL_DEFAULT_TEMPERATURE
        }

        with pytest.raises(ValidationFailedError, match="refuses one"):
            await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=1.0)
        assert judge.calls == []
        assert off_loop(host.storage.query_out_of_run_spend, _SCOPE, purpose="judge") == []

    async def test_a_client_that_drops_the_temperature_at_call_time_makes_the_comparison_not_comparable(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)
        judge.sends = None  # from here the client sends none whatever it is asked, and says so

        comparison = await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)

        assert not comparison.comparable
        assert comparison.incomparable is not None and "pinned" in comparison.incomparable
        pinned, default = comparison.settings
        assert pinned.off_setting == 3 * 2 and default.off_setting == 0
        assert pinned.recorded == [MODEL_DEFAULT_TEMPERATURE]
        assert all(case.scores == [] for case in pinned.cases), "an off-setting score is never read as the setting's"
        (row,) = comparison.dimensions
        assert (row.pinned.cases, row.pinned.mean_variance) == (0, None)
        assert "NOT COMPARABLE" in comparison.render()

    @pytest.mark.expect_contained(
        TypeError,
        why="the test drives a completion with no temperature into the comparison job: CompletionProtocolDefect, a TypeError, is the failure it asserts",
    )
    async def test_a_client_that_reports_no_temperature_fails_the_comparison_naming_the_protocol(self) -> None:
        """Not two "unrecorded" settings read as a comparison, nor every call failed one by one: the host's completion
        type breaks the protocol, so the comparison's job fails at the first call, naming the check."""
        judge = _Judge()
        host, run_id = await _judged_run(judge)
        judge.sends = _UNREPORTED

        leases = JobLeases(host.storage)
        try:
            work = await judge_temperature_work(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)
            ended = await run_job_work(work, store=host.storage, executor=host.blocking_executor, leases=leases)
        finally:
            await leases.shut_down()

        assert ended.outcome == "failed"
        assert ended.detail is not None and "check_completion_conformance" in ended.detail
        # The call it made was billed, and is on the out-of-run ledger like any other.
        assert len(off_loop(host.storage.query_out_of_run_spend, _SCOPE, purpose="judge")) >= 1


#: The judge request settings a run recorded before ``strict_output`` joined the engine's defaults.
_PRE_STRICT_SETTINGS = JUDGE_REQUEST_SETTINGS.model_copy(update={"strict_output": False})


class TestARunAskedWithOtherSettingsIsReplayedAsRecorded:
    """A run whose judge was asked with other request settings than today's.

    That does not matter to this comparison: it forces its own temperature on both sides and pairs nothing with the
    run's scores. A judge REPEAT, whose answers pair with the run's, still refuses such a run.
    """

    async def test_a_run_with_older_settings_is_compared_at_the_forced_temperatures(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge, judge_asked_settings=_PRE_STRICT_SETTINGS)
        with pytest.raises(ValidationFailedError):
            await estimate_judge_repeat(host, run_id, _SCOPE, out_of_run_cap_usd=None)

        comparison = await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)

        assert comparison.comparable and comparison.cases == 3
        assert set(judge.requested) == {DEFAULT_JUDGE_TEMPERATURE, None}
        sent = [temperature for temperature, _ in judge.calls]
        assert sent.count(DEFAULT_JUDGE_TEMPERATURE) == sent.count(None) == 3 * 2
        assert [read.recorded for read in comparison.settings] == [["0"], [MODEL_DEFAULT_TEMPERATURE]]

    async def test_a_run_whose_template_was_edited_since_is_still_refused(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge, judge_asked_settings=_PRE_STRICT_SETTINGS)
        run = off_loop(host.storage.load_eval_run, run_id, _SCOPE)
        assert run is not None
        assert run.template_id is not None
        template = off_loop(host.storage.load_template, run.template_id, _SCOPE)
        assert template is not None
        off_loop(
            host.storage.save_template,
            template.model_copy(update={"intent": "a different encounter", "updated_at": "9999"}),
        )

        with pytest.raises(ValidationFailedError, match="edited"):
            await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)
        assert judge.calls == []

    async def test_a_run_that_recorded_no_request_settings_is_still_refused(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge, judge_asked_settings=None)

        with pytest.raises(ValidationFailedError, match="request settings"):
            await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=None, repeats=2)
        assert judge.calls == []


class TestEveryCallIsMetered:
    async def test_every_call_is_a_ledger_row_under_judge_stamped_with_the_run(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)

        comparison = await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=1.0, repeats=3)

        rows = off_loop(host.storage.query_out_of_run_spend, _SCOPE, purpose="judge")
        assert len(rows) == len(judge.calls) == comparison.calls_made == 2 * 3 * 3
        assert {(row.run_id, row.purpose, row.outcome, row.priced_ceiling_usd) for row in rows} == {
            (run_id, "judge", "completed", _CEILING)
        }
        assert comparison.cost_usd == pytest.approx(sum(row.cost_usd or 0 for row in rows))
        assert comparison.cap_usd == 1.0

    async def test_the_estimate_prices_every_attempt_of_both_sides_and_calls_nothing(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)

        estimate = await estimate_judge_temperature_comparison(host, run_id, _SCOPE, out_of_run_cap_usd=1.0, repeats=3)

        assert judge.calls == []
        assert (estimate.results, estimate.cases) == (3, 3)
        assert estimate.max_calls == 2 * 3 * 3 * JUDGE_CALL_ATTEMPTS
        assert estimate.ceiling_usd == pytest.approx(estimate.max_calls * _CEILING)
        assert estimate.would_start and estimate.refusal is None
        assert "would start" in estimate.render()

    async def test_a_cent_under_the_cap_nothing_is_called_and_nothing_is_ledgered(self) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)
        total = 2 * 3 * 2 * JUDGE_CALL_ATTEMPTS * _CEILING

        estimate = await estimate_judge_temperature_comparison(
            host, run_id, _SCOPE, out_of_run_cap_usd=total - 0.01, repeats=2
        )
        assert not estimate.would_start and estimate.refusal is not None
        with pytest.raises(ValidationFailedError):
            await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=total - 0.01, repeats=2)

        assert judge.calls == []
        assert off_loop(host.storage.query_out_of_run_spend, _SCOPE, purpose="judge") == []
        comparison = await compare_judge_temperatures(host, run_id, _SCOPE, out_of_run_cap_usd=total, repeats=2)
        assert comparison.calls_made == 2 * 3 * 2


class TestTheCommandLine:
    async def test_one_command_prices_it_then_runs_it_under_the_cap_it_names(
        self, capsys: pytest.CaptureFixture[str]
    ) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)
        argv = ["judge-temperature", run_id, "--scope", _SCOPE, "--max-cost-usd", "1", "--repeats", "2"]

        assert await _cli([*argv, "--estimate"], host) == 0
        assert judge.calls == []
        assert "would start" in capsys.readouterr().out

        assert await _cli([*argv, "--json"], host) == 0
        printed = json.loads(capsys.readouterr().out)
        assert printed["comparable"] is True and printed["calls_made"] == 2 * 3 * 2
        assert len(off_loop(host.storage.query_out_of_run_spend, _SCOPE, purpose="judge")) == 2 * 3 * 2

    async def test_a_cap_is_named_or_waived_out_loud(self, capsys: pytest.CaptureFixture[str]) -> None:
        judge = _Judge()
        host, run_id = await _judged_run(judge)

        with pytest.raises(SystemExit) as no_cap:
            await _cli(["judge-temperature", run_id, "--scope", _SCOPE], host)
        assert no_cap.value.code == 2
        assert await _cli(["judge-temperature", run_id, "--scope", _SCOPE, "--max-cost-usd", "0"], host) == 2
        assert judge.calls == []


async def _cli(argv: list[str], host: EvalHost) -> int:
    """Run the command line in a worker thread — it runs its own event loop, which cannot nest in the test's."""
    import asyncio

    return await asyncio.to_thread(run_cli, argv, host_factory=lambda: host)


class TestASideThatOnlyCouldNotTellMeasuredNothing:
    """Every answer at one setting "cannot tell": they agree, but with no score there is no spread and no agreement."""

    @staticmethod
    def _answers(*, pinned: list[TemperatureAnswer]) -> JudgeTemperatureAnswers:
        scored = [
            TemperatureAnswer(
                score=RubricScore(
                    dim=_DIM,
                    score=score,
                    scale="ordinal",
                    judge_temperature=MODEL_DEFAULT_TEMPERATURE,
                    axis="capability",
                ),
                config_id="builtin:aaaaaaaaaaaa",
            )
            for score in (3, 4)
        ]
        cases = [
            TemperatureCaseAnswers(
                result_id="res-1", rubric_dim=_DIM, scale="ordinal", stored_score=3, setting="pinned", answers=pinned
            ),
            TemperatureCaseAnswers(
                result_id="res-1",
                rubric_dim=_DIM,
                scale="ordinal",
                stored_score=3,
                setting="provider_default",
                answers=scored,
            ),
        ]
        return JudgeTemperatureAnswers(
            run_id="run-1",
            judge_model="judge/model",
            selection="all",
            repeats=2,
            results=1,
            cases=1,
            answers=cases,
            skipped=[],
            calls_made=4,
            cost_usd=None,
            cap_usd=None,
        )

    def test_answering_only_cannot_tell_reads_not_comparable(self) -> None:
        unsure = [TemperatureAnswer(cannot_tell="the answer is cut off") for _ in range(2)]
        comparison = read_judge_temperatures(self._answers(pinned=unsure))
        assert not comparison.comparable
        assert comparison.incomparable is not None
        assert f"on {_DIM}, the pinned setting scored no case it answered twice" in comparison.incomparable
        assert "2 could not tell, 0 scored" in comparison.incomparable

    def test_a_score_beside_a_cannot_tell_is_a_measurement_of_instability(self) -> None:
        mixed = [
            TemperatureAnswer(
                score=RubricScore(
                    dim=_DIM, score=3, scale="ordinal", judge_temperature=DEFAULT_JUDGE_TEMPERATURE, axis="capability"
                ),
                config_id="builtin:aaaaaaaaaaaa",
            ),
            TemperatureAnswer(cannot_tell="the answer is cut off"),
        ]
        comparison = read_judge_temperatures(self._answers(pinned=mixed))
        assert comparison.comparable, comparison.incomparable
