"""A run's judge agreeing with itself: its repeats read back as per-dimension agreement, with no call made.

:func:`~threetears.evals.ops.judge_repeat` asks a finished run's judge to score its results again and records each
answer beside the first score. This reads those records: the agreement every other surface reads off repeats
(:func:`~threetears.evals.analysis.judge_self_agreement`), and on a pass/fail dimension how many of the paired scores
passed and failed on each side, so a reader sees a kappa beside the base rates it was computed from.
"""

from __future__ import annotations

from collections.abc import Sequence

from pydantic import Field

from threetears.evals.analysis.agreement import (
    JudgeKey,
    JudgeSelfAgreement,
    judge_key_of,
    self_agreement_of_repeats,
    sent_settings_key,
)
from threetears.evals.kernel.errors import NotFoundError, ValidationFailedError
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.remedies import FIND_RESULT, FIND_RUN
from threetears.evals.kernel.run_pages import iter_keyed_results
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.models import PASS_FAIL_SCORES, JudgeRepeat, JudgeTemperature


class PassFailSides(EvalBaseModel):
    """A pass/fail dimension's paired scores counted on each side: the first score, and the repeat of it.

    One per pass/fail row of :attr:`JudgeRepeatAgreement.agreement`, naming the same judge, over the same pairs, so
    ``first_pass + first_fail`` and ``repeat_pass + repeat_fail + repeat_cannot_tell`` are each that row's ``n``.
    """

    rubric_dim: str = Field(min_length=1, description="The judged dimension.")
    judge_model: str | None = Field(description="The model that served both scores, as the agreement row names it.")
    judge_config_id: str | None = Field(description="The config that asked both times, as the agreement row names it.")
    judge_temperature: JudgeTemperature | None = Field(
        description="The temperature both calls were sent at, as the agreement row names it."
    )
    first_pass: int = Field(ge=0, description="Pairs whose first score was pass.")
    first_fail: int = Field(ge=0, description="Pairs whose first score was fail.")
    repeat_pass: int = Field(ge=0, description="Pairs whose repeat was pass.")
    repeat_fail: int = Field(ge=0, description="Pairs whose repeat was fail.")
    repeat_cannot_tell: int = Field(ge=0, description="Pairs whose repeat answered it could not tell.")


class JudgeRepeatAgreement(EvalBaseModel):
    """What a run's judge repeats say about the judge: per-dimension agreement with its first scores."""

    run_id: str = Field(description="The run.")
    results_read: int = Field(ge=0, description="The run's results read: every one, or those named.")
    results_repeated: int = Field(ge=0, description="Of those, the results holding at least one repeat.")
    agreement: JudgeSelfAgreement = Field(
        description=(
            "Per dimension and judge: n, exact agreement, kappa (and quadratic-weighted kappa on 1-5), the "
            "can't-tell repeats, and the repeated scores that could not be paired, with why. No dimension when "
            "nothing was repeated: the judge's consistency is then unmeasured, which is not a zero."
        )
    )
    pass_fail: list[PassFailSides] = Field(
        description="Each pass/fail row of `agreement`, in its order, with the scores on each side of its pairs."
    )


def judge_repeat_agreement(
    host: EvalHost, run_id: str, scope_id: str, *, result_ids: Sequence[str] | None = None
) -> JudgeRepeatAgreement:
    """Read how a run's judge agreed with itself, over the repeats its results hold — blocking, so off the loop.

    Reads the run's results a page at a time and makes no model call. A repeat whose judge, config, temperature or
    request settings differ from the first score's is not paired, and is listed with why in
    ``agreement.unpaired``; the pass/fail counts are over the paired scores alone.

    :param host: The host: its store.
    :param run_id: The run.
    :param scope_id: The scope it lives in.
    :param result_ids: The results to read; ``None`` for every result of the run.
    :return: The agreement, and each pass/fail dimension's counts.
    :raises NotFoundError: No run with that id.
    :raises ValidationFailedError: ``result_ids`` names a result not in the run.
    """
    storage = host.storage
    run = storage.load_eval_run(run_id, scope_id)
    if run is None:
        raise NotFoundError("run", run_id, remedy=FIND_RUN)
    keys = storage.query_eval_result_keys_by_run(run.id, scope_id)
    if result_ids is not None:
        if stray := sorted(set(result_ids) - {key.id for key in keys}):
            raise ValidationFailedError(
                f"result(s) {stray} are not results of run '{run_id}' in this scope",
                remedy=f"name results of run '{run_id}' ({FIND_RESULT})",
            )
        wanted = set(result_ids)
        keys = [key for key in keys if key.id in wanted]
    repeats: list[tuple[str, list[JudgeRepeat]]] = []
    read = 0
    for result in iter_keyed_results(storage, scope_id, keys):
        read += 1
        if result.judge_repeats:
            repeats.append((result.id, list(result.judge_repeats)))
    agreement = self_agreement_of_repeats(repeats)
    return JudgeRepeatAgreement(
        run_id=run.id,
        results_read=read,
        results_repeated=len(repeats),
        agreement=agreement,
        pass_fail=_pass_fail_sides(repeats, agreement),
    )


def _pass_fail_sides(
    repeats: Sequence[tuple[str, Sequence[JudgeRepeat]]], agreement: JudgeSelfAgreement
) -> list[PassFailSides]:
    """Count each pass/fail pair's two scores, over exactly the pairs ``agreement`` read.

    The pairing is :func:`~threetears.evals.analysis.agreement.self_agreement_of_repeats`'s own: every repeated score
    is a pair unless the agreement lists it unpaired, by result, dimension and round, rounds numbered as it numbers
    them; and a pair counts under the judge its first score names. Each row's counts are checked against its ``n`` and
    its can't-tell count, so a pairing rule that moved in the agreement and not here fails rather than misreports.

    :raises RuntimeError: A row's counts do not add up to its pairs — this reading and the agreement's disagree.
    """
    unpaired = {(entry.result_id, entry.rubric_dim, entry.round) for entry in agreement.unpaired}
    counts: dict[JudgeKey, list[int]] = {}
    for result_id, judge_repeats in repeats:
        rounds: dict[str, int] = {}
        for repeat in judge_repeats:
            for entry in repeat.scores:
                rounds[entry.dim] = rounds.get(entry.dim, 0) + 1
                if entry.scale != "pass_fail" or (result_id, entry.dim, f"repeat {rounds[entry.dim]}") in unpaired:
                    continue
                key = JudgeKey(
                    entry.dim,
                    entry.scale,
                    entry.first_served_model,
                    entry.first_judge_config_id,
                    entry.first_judge_temperature,
                    sent_settings_key(entry.first_judge_sent_settings),
                )
                # first pass, first fail, repeat pass, repeat fail, repeat can't tell
                tally = counts.setdefault(key, [0, 0, 0, 0, 0])
                tally[0 if entry.first_score == PASS_FAIL_SCORES["pass"] else 1] += 1
                if entry.repeat is None:
                    tally[4] += 1
                else:
                    tally[2 if entry.repeat.score == PASS_FAIL_SCORES["pass"] else 3] += 1
    sides = []
    for row in agreement.dimensions:
        if row.scale != "pass_fail":
            continue
        first_pass, first_fail, repeat_pass, repeat_fail, cannot_tell = counts.get(judge_key_of(row), [0, 0, 0, 0, 0])
        if (first_pass + first_fail, repeat_pass + repeat_fail + cannot_tell, cannot_tell) != (
            row.n,
            row.n,
            row.n_cannot_tell,
        ):
            raise RuntimeError(
                f"the pass/fail counts of {row.rubric_dim!r} under judge {row.judge_model!r} ({first_pass}+{first_fail} "
                f"first, {repeat_pass}+{repeat_fail}+{cannot_tell} repeated) do not add up to its {row.n} pairs "
                f"({row.n_cannot_tell} can't tell): this count's pairing and judge_self_agreement's have diverged"
            )
        sides.append(
            PassFailSides(
                rubric_dim=row.rubric_dim,
                judge_model=row.judge_model,
                judge_config_id=row.judge_config_id,
                judge_temperature=row.judge_temperature,
                first_pass=first_pass,
                first_fail=first_fail,
                repeat_pass=repeat_pass,
                repeat_fail=repeat_fail,
                repeat_cannot_tell=cannot_tell,
            )
        )
    return sides


__all__ = ["JudgeRepeatAgreement", "PassFailSides", "judge_repeat_agreement"]
