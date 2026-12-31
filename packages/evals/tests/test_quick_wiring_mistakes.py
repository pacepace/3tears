"""Wiring mistakes the quick path tells its author about, rather than scoring as the product's failure.

Each of these once ran to the end and printed a rate: a runner whose annotations ran code when its signature was read,
a runner with no name for its arm, a grader that raised on every trial, a graded field hidden behind a stored
``repr``, a runner that forgot its ``return`` under a function grader, and advice beside too few cases to give any.
"""

from __future__ import annotations

import asyncio
import functools
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from pathlib import Path
from typing import Any

import pytest

from threetears.evals.kernel import RECORD_ENV
from threetears.evals import Answer, Eval, World
from threetears.evals.analysis.report.verdict import MIN_CASES
from threetears.evals.run import list_results
from threetears.evals.storage import InMemoryDocumentStore
from packages.evals.tests.off_loop import off_loop

CASES = [
    {"id": "1", "text": "hello", "label": "greet"},
    {"id": "2", "text": "bye", "label": "leave"},
    {"id": "3", "text": "hi", "label": "greet"},
]


def _right(case: Mapping[str, Any]) -> str:
    return "leave" if case["text"] == "bye" else "greet"


# --- a declaration is read, never evaluated -------------------------------------------------------------------------


def _annotated_with(evaluated: list[str], source: str) -> Any:
    """The runner ``source`` defines, whose annotations run code when they are evaluated (``note``)."""

    def note(name: str) -> type:
        evaluated.append(name)
        return str

    namespace: dict[str, Any] = {"note": note}
    # Not under this file's own "from __future__ import annotations", which would store each one as text.
    exec(compile(source, "<runner>", "exec", dont_inherit=True), namespace)
    return namespace["classify"]


_PLAIN = "def classify(case: note('case'), *, effort: note('effort') = 'low') -> note('return'):\n    return 'greet'\n"
_OBJECT = (
    "class Held:\n    def __call__(self, case: note('case')) -> note('return'):\n        return 'greet'\n"
    "    ask = __call__\nclassify = Held()\n"
)


@pytest.mark.parametrize(
    "runner_of",
    [
        lambda noted: _annotated_with(noted, _PLAIN),
        lambda noted: functools.partial(_annotated_with(noted, _PLAIN), effort="high"),
        lambda noted: _annotated_with(noted, _OBJECT),
        lambda noted: _annotated_with(noted, _OBJECT).ask,
    ],
    ids=["function", "partial", "callable object", "bound method"],
)
def test_reading_a_runner_s_signature_evaluates_none_of_its_annotations(
    runner_of: Callable[[list[str]], Any],
) -> None:
    evaluated: list[str] = []
    Eval(CASES, {"mine": runner_of(evaluated)}, ["label"])
    assert evaluated == []


def test_a_runner_that_cannot_take_a_case_is_refused_by_its_parameters_and_defaults() -> None:
    evaluated: list[str] = []
    two = _annotated_with(evaluated, "def classify(case: note('case'), extra: note('extra'), k=3):\n    return 1\n")
    with pytest.raises(ValueError, match=r"^the runner classify\(case, extra, k=3\) cannot be called"):
        Eval(CASES, two, ["label"], name="two")
    assert evaluated == []


# --- a runner with no name for its arm ------------------------------------------------------------------------------


class _Classifier:
    def __call__(self, case: Mapping[str, Any]) -> str:
        return _right(case)


def _two(case: Mapping[str, Any], extra: str) -> str:
    return _right(case)


async def _agent(case: Mapping[str, Any], tools: Any, extra: str) -> str:
    return _right(case)


def _look(query: str) -> str:
    """Look something up."""
    return query


@pytest.mark.parametrize(
    "runner",
    [
        _Classifier(),
        functools.partial(_two, extra="x"),
        World(tools=[_look])(functools.partial(_agent, extra="x")),
    ],
    ids=["callable object", "partial", "a world's agent"],
)
def test_one_runner_with_no_name_is_refused_when_the_eval_is_built_and_named_as_an_arm_is_taken(runner: Any) -> None:
    with pytest.raises(ValueError, match=r"has no __name__ to label its arm by; name the arm \(\{'<name>': runner\}\)"):
        Eval(CASES, runner, ["label"], name="nameless")
    Eval(CASES, {"mine": runner}, ["label"])


# --- a grader that raises the same way on many trials ---------------------------------------------------------------


async def test_a_grader_raising_alike_on_many_trials_is_printed_once_with_its_count() -> None:
    def reads_a_missing_key(case: Mapping[str, Any], out: str) -> bool:
        return bool(out == "leave" if case["text"] == "bye" else case["answer"])

    result = await Eval(CASES, _right, [reads_a_missing_key], k=2, name="raises").run(store=":memory:")

    raised = "the grader reads_a_missing_key raised KeyError: 'answer'"
    # The first line says what the trials came to; every line under it that names the raise is one.
    for printed in (result.render(), result.render(full=True)):
        said = [line for line in printed.splitlines()[1:] if line.startswith("  ") and raised in line]
        assert len(said) == 1 and f"4 x {raised}" in said[0], printed
    # The data keeps each trial's own.
    assert result.summary.errors == [f"case {case}: {raised}" for case in ("1", "1", "3", "3")]


async def test_a_grader_raising_on_every_repeat_of_one_case_names_the_case_once() -> None:
    def reads(case: Mapping[str, Any], out: str) -> bool:
        return bool(out) if case["text"] != "bye" else bool(case["answer"])

    printed = (await Eval(CASES, _right, [reads], k=3, name="one").run(store=":memory:")).render().splitlines()
    raised = "the grader reads raised KeyError: 'answer'"
    assert [line for line in printed[1:] if raised in line] == [
        f"  error: case 2: {raised}",
        f"  excluded: 3 x {raised}",
    ]


async def test_errors_that_differ_are_each_printed() -> None:
    def reads(case: Mapping[str, Any], out: str) -> bool:
        raise ValueError(f"cannot grade {case['text']}")

    printed = (await Eval(CASES, _right, [reads], k=1, name="differs").run(store=":memory:")).render()
    for case in CASES:
        assert f"  error: case {case['id']}: the grader reads raised ValueError: cannot grade {case['text']}" in printed


# --- a graded field the answers do not carry, whatever form they are stored in --------------------------------------


@dataclass(frozen=True)
class _Labelled:
    label: str


@dataclass(frozen=True)
class _Urgent:
    label: str
    urgent: str


URGENT = [{**case, "urgent": "no"} for case in CASES]


async def test_a_field_missing_from_answers_stored_as_their_repr_is_refused() -> None:
    """A dataclass is stored as its ``repr``, a string like any other: only its grading saw that it holds no such
    field."""

    def labelled(case: Mapping[str, Any]) -> _Labelled:
        return _Labelled(_right(case))

    with pytest.raises(ValueError, match=r"no answer has a field 'urgent', .*objects without it, such as _Labelled\("):
        await Eval(URGENT, labelled, ["label", "urgent"], k=1).run(store=":memory:")


async def test_each_result_says_which_graded_fields_its_answer_carried() -> None:
    def labelled(case: Mapping[str, Any]) -> Any:
        return _Labelled(_right(case)) if case["text"] == "bye" else _Urgent(_right(case), "no")

    store = InMemoryDocumentStore()
    ev = Eval(URGENT, labelled, ["label", "urgent"], k=1, name="mixed")
    result = await ev.run(store=store)
    held = {"1": {"label": True, "urgent": True}, "2": {"label": True, "urgent": False}}
    held["3"] = held["1"]
    assert {each.case: each.fields_present for each in result.results()} == held
    # Recorded on the stored result as it was graded, so a comparison continued later reads the same.
    kept = off_loop(list_results, result.host.storage, result.run_id, result.scope_id)
    assert sorted(str(each.kind_payload) for each in kept) == sorted(
        str({"fields_present": fields}) for fields in held.values()
    )


async def test_an_eval_that_grades_no_field_records_none() -> None:
    def right(case: Mapping[str, Any], out: str) -> bool:
        return bool(out == case["label"])

    result = await Eval(CASES, _right, [right], k=1).run(store=":memory:")
    assert all(each.fields_present is None and "fields_present" not in each.model_dump() for each in result.results())
    kept = off_loop(list_results, result.host.storage, result.run_id, result.scope_id)
    assert all(each.kind_payload is None for each in kept)


@pytest.mark.parametrize("answer", ["nonsense", {"urgent": None, "label": "greet"}], ids=["plain", "null"])
async def test_a_plain_answer_is_its_own_field_and_a_null_field_is_carried(answer: Any) -> None:
    def answers(case: Mapping[str, Any]) -> Any:
        return answer

    result = await Eval(URGENT, answers, ["label", "urgent"], k=1).run(store=":memory:")
    assert all(each.fields_present == {"label": True, "urgent": True} for each in result.results())


async def test_a_list_has_no_field_named_like_one_of_its_methods() -> None:
    def answers(case: Mapping[str, Any]) -> list[str]:
        return ["three"]

    with pytest.raises(ValueError, match="no answer has a field 'count'"):
        await Eval([{**case, "count": "3"} for case in CASES], answers, ["count"], k=1).run(store=":memory:")


# --- every answer None under a function grader ----------------------------------------------------------------------


def _is_right(case: Mapping[str, Any], out: Any) -> bool:
    return bool(out == case["label"])


NOTHING = "every answer was None"


async def test_a_runner_that_forgets_its_return_under_a_function_grader_is_said_on_the_first_line() -> None:
    def forgets(case: Mapping[str, Any]) -> None:
        _right(case)

    alone = await Eval(CASES, forgets, [_is_right], k=1).run(store=":memory:")
    first, second, *_ = alone.render().splitlines()
    assert first.startswith(f"forgets: {NOTHING}") and "return" in first
    assert second.startswith("forgets: forgets passed 0 of 3 cases"), "scored, never refused: it may be the product's"
    assert alone.exit_code() == 0

    both = await Eval(CASES, {"v1": forgets, "v2": lambda case: None}, [_is_right], k=1, name="pair").run(
        store=":memory:"
    )
    assert both.render().splitlines()[0].startswith(f"pair: {NOTHING}")


async def test_nothing_is_said_where_an_answer_is_there_or_a_field_is_graded_or_a_world_was_acted_on() -> None:
    def sometimes(case: Mapping[str, Any]) -> str | None:
        return None if case["text"] == "bye" else "greet"

    def never(case: Mapping[str, Any]) -> str | None:
        return None if case else "greet"

    async def acts(case: Mapping[str, Any], tools: Any) -> None:
        await tools["_look"](query=case["text"])

    for ev in (
        Eval(CASES, sometimes, [_is_right], k=1),
        Eval(CASES, {"never": never, "sometimes": sometimes}, [_is_right], k=1, name="one-arm"),
        Eval(CASES, never, ["label"], k=1),
        Eval(CASES, World(tools=[_look])(acts), [_acted], k=1),
    ):
        assert NOTHING not in (await ev.run(store=":memory:")).render(), ev


def _acted(case: Mapping[str, Any], out: Any) -> bool:
    return bool(out.calls)


async def test_an_answer_wrapping_none_is_none() -> None:
    result = await Eval(CASES, lambda case: Answer(None), [_is_right], k=1, name="wrapped").run(store=":memory:")
    assert result.render().splitlines()[0].startswith(f"wrapped: {NOTHING}")


# --- advice under the case floor ------------------------------------------------------------------------------------


@pytest.mark.parametrize("cases", [MIN_CASES - 1, 12])
async def test_the_rows_carry_advice_exactly_where_the_print_gives_it(cases: int) -> None:
    def v1(case: Mapping[str, Any]) -> bool:
        return False

    def v2(case: Mapping[str, Any]) -> bool:
        return True

    def right(case: Mapping[str, Any], out: bool) -> bool:
        return out

    result = await Eval([{"n": n} for n in range(cases)], {"v1": v1, "v2": v2}, [right], k=1, name="floor").run(
        store=":memory:"
    )
    (row,) = result.contrasts("right")
    printed = result.render()
    if cases < MIN_CASES:
        assert row["advice"] is None and "Advice" not in printed
    else:
        assert row["advice"] == "switch" and "Advice: switch to v2." in printed


# --- a cell's time limit --------------------------------------------------------------------------------------------


@pytest.mark.parametrize("given", [0, -1, float("nan"), float("inf"), True, "60"])
def test_a_time_limit_that_is_no_positive_finite_number_is_refused(given: Any) -> None:
    with pytest.raises(ValueError, match=r"cell_timeout_s= is the most one cell may take, in seconds: a positive"):
        Eval(CASES, _right, ["label"], name="limits", cell_timeout_s=given)


async def _slowly(case: Mapping[str, Any]) -> str:
    await asyncio.sleep(0.4)
    return _right(case)


async def test_a_cell_that_outlasts_the_default_finishes_under_a_longer_limit_every_arm_stores(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    monkeypatch.setattr("threetears.evals.run.launch.DEFAULT_CELL_TIMEOUT_S", 0.05)
    one = CASES[:1]
    short = await Eval(one, _slowly, ["label"], k=1).run(store=":memory:")
    (cut,) = off_loop(list_results, short.host.storage, short.run_id, short.scope_id)
    assert cut.termination == "cell_timeout"

    long = await Eval(one, {"a": _slowly, "b": _slowly}, ["label"], k=1, name="long", cell_timeout_s=700).run(
        store=":memory:"
    )
    for arm, run_id in long.run_ids.items():
        assert [each.outcome for each in long.results(arm)] == ["scored"]
        run = off_loop(long.host.storage.load_eval_run, run_id, long.scope_id)
        assert run is not None and (run.cell_timeout_s, run.cell_timeout_s_origin) == (700, "launch")


async def test_another_time_limit_continues_the_comparison_it_is_added_to() -> None:
    store = InMemoryDocumentStore()

    def under(cases: int, limit: float | None) -> Eval:
        return Eval(
            [{"id": str(n), "text": "hi", "label": "greet"} for n in range(cases)],
            {"a": _right, "b": _right},
            ["label"],
            k=1,
            name="continued",
            cell_timeout_s=limit,
        )

    await under(6, None).run(store=store)
    second = await under(8, 900).run(store=store)
    assert any(said.startswith("Continues the comparison run before under this name") for said in second.disclosures)
    (row,) = second.contrasts("accuracy")
    assert row["cases"] == "8 paired"


# --- how the tools' answers were come by ----------------------------------------------------------------------------


@pytest.mark.parametrize("asked", ["1", None, "missing"])
async def test_the_line_on_a_world_s_recording_claims_only_what_the_run_was_asked_to_do(
    asked: str | None, tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A mode that may both replay and record names the file and says neither, since either could be false."""
    recording = tmp_path / "tools.jsonl"

    async def looks(case: Mapping[str, Any], tools: Any) -> str:
        await tools["_look"](query=case["text"])
        return _right(case)

    ev = Eval(CASES, World(tools=[_look], recording=recording)(looks), ["label"], k=1)
    monkeypatch.setenv(RECORD_ENV, "1")
    await ev.run(store=":memory:")
    if asked is None:
        monkeypatch.delenv(RECORD_ENV)
    else:
        monkeypatch.setenv(RECORD_ENV, asked)
    result = await ev.run(store=":memory:")

    (said,) = [line for line in result.disclosures if str(recording) in line]
    assert said.endswith("every arm faced the same answers")
    assert ("recorded to" in said, "replayed from" in said) == (asked == "1", asked is None)
