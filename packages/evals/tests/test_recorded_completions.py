"""``RecordedCompletions`` records what a client answered once and replays it exactly, refusing what it cannot serve.

Every test records through a scripted inner client, so no provider is called. The recording is read back as the
file it is (one JSON object per line), and every refusal is held to naming what was asked and the remedy.
"""

from __future__ import annotations

import ast
import asyncio
import inspect
import json
import re
from dataclasses import dataclass, replace
from datetime import datetime
from pathlib import Path
from typing import Any, Self

import pytest
from pydantic import BaseModel, ConfigDict

import threetears.evals
from threetears.evals.kernel import CallUsage, OutOfRunBudget, PlannedCall
from threetears.evals.kernel.eval_scope import eval_running
from threetears.evals.kernel.host import ReplayMiss
from threetears.evals.providers import describe_failure
from threetears.evals.kernel import RECORD_ENV
from threetears.evals.run import run_judge_llm
from threetears.evals.schema import (
    CellIdentity,
    ClientRequestSettings,
    CompletionResult,
    OutOfRunSpend,
    StopReason,
    bind_cell_identity,
)
from threetears.evals.schema.call_inputs import bind_call_inputs
from threetears.evals.testing import (
    CompletionConformanceFailure,
    ReplayedCompletion,
    RecordedCompletions,
    RecordedPrompt,
    RecordingRefused,
    check_completion_conformance,
)

SYSTEM = "You answer support tickets in one sentence."
SCHEMA = {"type": "json_schema", "json_schema": {"name": "reply", "strict": True, "schema": {"type": "object"}}}

#: The settings a reasoning judge is built with, and the same judge asked for reasoning by an effort level instead.
BUDGETED = ClientRequestSettings(max_tokens=16000, reasoning_max_tokens=8192, strict_output=True)
BY_EFFORT = ClientRequestSettings(max_tokens=16000, reasoning_effort="high", strict_output=True)


@dataclass(frozen=True, kw_only=True)
class _Reply:
    """A provider-shaped completion: the ten members, and one attribute of the host's own beyond them."""

    content: str
    input_tokens: int | None = 120
    output_tokens: int | None = 30
    cost_usd: float | None = 0.00042
    price_source: str | None = "openrouter:models@2026-10-13T09:00:00Z"
    model: str = "acme/large"
    served_model: str | None = "acme/large-2026-09"
    reasoning_tokens: int | None = 4
    temperature: float | None = 0.0
    stop_reason: StopReason = "end_turn"
    served_provider: str | None = "Acme Cloud"


# parity-with: threetears.evals.schema.CompletionClient
class _FakeInner:
    """A scripted client: each call returns the next reply, and every prompt and release is counted."""

    def __init__(self, *replies: _Reply) -> None:
        self.replies = list(replies)
        self.asked: list[tuple[str, str, dict[str, Any] | None]] = []
        self.aclose_calls = 0

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> CompletionResult:
        self.asked.append((system, user, response_format))
        await asyncio.sleep(0)
        return self.replies.pop(0)

    async def aclose(self) -> None:
        self.aclose_calls += 1

    async def __aenter__(self) -> Self:
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        await self.aclose()


def _lines(path: Path) -> list[dict[str, Any]]:
    return [json.loads(line) for line in path.read_text(encoding="utf-8").splitlines()]


async def _record(
    path: Path,
    *calls: tuple[str, _Reply],
    settings: ClientRequestSettings | None = BUDGETED,
    replace: bool = False,
) -> None:
    """Record one call per (user, reply), in order, through a fresh recording client built with ``settings``."""
    inner = _FakeInner(*(reply for _, reply in calls))
    async with RecordedCompletions.record(inner, path, settings=settings, replace=replace) as client:
        for user, _ in calls:
            await client.generate(system=SYSTEM, user=user)


async def test_recording_appends_one_line_per_call_and_hands_back_the_inner_completion(tmp_path: Path) -> None:
    path = tmp_path / "recordings" / "triage.jsonl"
    first, second, other = _Reply(content="Refund it."), _Reply(content="Escalate it."), _Reply(content="Close it.")
    inner = _FakeInner(first, second, other)
    client = RecordedCompletions.record(inner, path, settings=BUDGETED)
    assert client.mode == "record"

    got = [
        await client.generate(system=SYSTEM, user="My order never came.", response_format=SCHEMA),
        await client.generate(system=SYSTEM, user="My order never came.", response_format=SCHEMA),
        await client.generate(system=SYSTEM, user="How do I reset my password?"),
    ]

    assert got[0] is first and got[1] is second and got[2] is other, "the inner completion is handed back unchanged"
    assert inner.asked[0] == (SYSTEM, "My order never came.", SCHEMA)
    lines = _lines(path)
    assert [line["index"] for line in lines] == [0, 1, 0], "an identical prompt's calls are numbered under its key"
    assert lines[0]["key"] == lines[1]["key"] != lines[2]["key"]
    assert len(lines[0]["key"]) == 64
    assert lines[0]["result"] == {
        "content": "Refund it.",
        "input_tokens": 120,
        "output_tokens": 30,
        "cost_usd": 0.00042,
        "price_source": "openrouter:models@2026-10-13T09:00:00Z",
        "model": "acme/large",
        "served_model": "acme/large-2026-09",
        "reasoning_tokens": 4,
        "temperature": 0.0,
        "stop_reason": "end_turn",
    }
    assert lines[0]["extra"] == {"served_provider": "Acme Cloud"}
    assert lines[0]["user_head"] == "My order never came."
    assert all(line["settings"] == BUDGETED.model_dump(mode="json") for line in lines), "every line carries them"
    assert all(line["recorder_version"] == RecordedCompletions.FORMAT_VERSION for line in lines)
    assert all(datetime.fromisoformat(line["recorded_at"]).tzinfo is not None for line in lines)


@pytest.mark.parametrize(
    ("second", "named"),
    [
        (_Reply(content="b", model="acme/small"), "answered by 'acme/small' at 0.0"),
        (_Reply(content="c", temperature=0.7), "answered by 'acme/large' at 0.7"),
    ],
    ids=["another-model", "another-temperature"],
)
async def test_a_recording_holds_one_model_at_one_temperature(tmp_path: Path, second: _Reply, named: str) -> None:
    """A second model or temperature is another client, recorded into a file of its own: onto this one it is refused."""
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Same prompt.", _Reply(content="a")))
    with pytest.raises(RecordingRefused, match="a recording holds one model at one temperature") as refused:
        await _record(path, ("Same prompt.", second))
    assert named in str(refused.value) and refused.value.remedy == "record this client into a file of its own"
    assert len(_lines(path)) == 1, "the refused call left no line"

    with path.open("a", encoding="utf-8") as recording:
        recording.write(json.dumps(_good_line(key="f" * 64, result={**_good_line()["result"], "model": "m"})) + "\n")
    with pytest.raises(RecordingRefused, match="line 2 is not a recorded call: it holds a call of model 'm'"):
        RecordedCompletions.replay(path, settings=BUDGETED)


@pytest.mark.parametrize(
    ("told", "named"),
    [(0.2, "this client asks for temperature 0.2"), (None, "this client names no temperature")],
    ids=["another-temperature", "names-none"],
)
@pytest.mark.parametrize("build", ["record", "record_missing"])
async def test_a_recorder_told_its_client_s_temperature_refuses_another_before_it_sends(
    tmp_path: Path, build: str, told: float | None, named: str
) -> None:
    """Appending to a file sent at 0.7, plain recording and recording what is missing alike. Flips if a client the
    recorder was told asks for 0.2, or names none, is sent, billed and only then refused, or leaves a line."""
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Held prompt.", _Reply(content="a", temperature=0.7)))
    held = path.read_bytes()
    inner = _FakeInner(_Reply(content="b", temperature=told))
    builder = getattr(RecordedCompletions, build)
    client = builder(inner, path, settings=BUDGETED, temperature=told)

    with pytest.raises(RecordingRefused, match=named) as refused:
        await client.generate(system=SYSTEM, user="A prompt the file lacks.")

    assert inner.asked == [] and refused.value.paid is None
    assert path.read_bytes() == held
    # the temperature is the one of the calls this client holds, so the refusal says what to do if the file moved
    assert refused.value.remedy == (
        "build the client at temperature 0.7, or record it into a file of its own; if the file was removed or "
        "replaced since this client was built, build the client again"
    )


async def test_a_temperature_given_as_text_is_read_as_its_number_or_refused_never_as_unstated(tmp_path: Path) -> None:
    """Only the word "unstated" says nothing: a number typed as text is held to the file as that number, and a
    misspelling is refused when the client is built, where reading either as untold would serve another
    temperature's answers without a word."""
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Held prompt.", _Reply(content="a", temperature=0.7)))

    typed: Any = "0.2"  # Any: a caller's mistake the signature does not admit
    client = RecordedCompletions.replay(path, settings=BUDGETED, temperature=typed)
    with pytest.raises(RecordingRefused, match="a recording holds one model at one temperature"):
        await client.generate(system=SYSTEM, user="Held prompt.")

    misspelt: Any = "unstatd"
    with pytest.raises(ValueError, match="unstatd"):
        RecordedCompletions.replay(path, settings=BUDGETED, temperature=misspelt)

    held = path.read_bytes()
    with pytest.raises(ValueError, match="unstatd"):
        RecordedCompletions.record(_FakeInner(), path, settings=BUDGETED, replace=True, temperature=misspelt)
    assert path.read_bytes() == held, "a misspelt temperature is refused before the paid recording is removed"


async def test_a_recorder_told_nothing_sends_and_the_refusal_carries_what_was_paid(tmp_path: Path) -> None:
    """A host's client the recorder is told nothing of is held to the file by what its answer reports, as it always
    was. Flips if the paid completion stops riding on the refusal, where whoever reports the client's spend reads it."""
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Held prompt.", _Reply(content="a", temperature=0.7)))
    paid = _Reply(content="b", temperature=0.2)
    inner = _FakeInner(paid)
    client = RecordedCompletions.record(inner, path, settings=BUDGETED)

    with pytest.raises(RecordingRefused, match="a recording holds one model at one temperature") as refused:
        await client.generate(system=SYSTEM, user="A prompt the file lacks.")

    assert len(inner.asked) == 1 and refused.value.paid is paid
    assert len(_lines(path)) == 1


async def test_a_client_s_own_temperature_attribute_is_not_read(tmp_path: Path) -> None:
    """A client may hold one temperature and send another (a provider that requires 1 beside thinking). Flips if the
    recorder takes an attribute named ``temperature`` for what the client sends and refuses it its own recording."""

    # parity-exempt: _FakeInner with the one attribute this test is about, which no protocol declares
    class _FakeHolding(_FakeInner):
        temperature = 0.0

    path = tmp_path / "rec.jsonl"
    inner = _FakeHolding(_Reply(content="a", temperature=1.0), _Reply(content="b", temperature=1.0))
    client = RecordedCompletions.record(inner, path, settings=BUDGETED)
    await client.generate(system=SYSTEM, user="First.")
    await client.generate(system=SYSTEM, user="Second.")
    assert [line["result"]["temperature"] for line in _lines(path)] == [1.0, 1.0]


async def test_concurrent_identical_calls_are_numbered_without_a_gap(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    client = RecordedCompletions.record(
        _FakeInner(*(_Reply(content=str(n)) for n in range(4))), path, settings=BUDGETED
    )
    await asyncio.gather(*(client.generate(system=SYSTEM, user="Roll a die.") for _ in range(4)))
    assert sorted(line["index"] for line in _lines(path)) == [0, 1, 2, 3]
    assert [line["index"] for line in _lines(path)] == [0, 1, 2, 3], "indexes are given in the order lines are written"


async def test_a_replayed_call_whose_recorded_reply_named_no_model_is_answered_by_its_recording(tmp_path: Path) -> None:
    """#1187: a replay knows what answers it. Where the recorded reply named a model it is that model; where it named
    none it is the recording itself, alike on every replay of the file and unlike another recording's."""
    path, other = tmp_path / "rec.jsonl", tmp_path / "other.jsonl"
    await _record(path, ("Named.", _Reply(content="a")), ("Silent.", _Reply(content="b", served_model=None)))
    await _record(other, ("Silent.", _Reply(content="c", served_model=None)))

    async def answered(recording: Path, user: str) -> str | None:
        client = RecordedCompletions.replay(recording, settings=BUDGETED)
        return (await client.generate(system=SYSTEM, user=user)).served_model

    assert await answered(path, "Named.") == "acme/large-2026-09"
    silent = await answered(path, "Silent.")
    assert silent is not None and silent.startswith("recording:") and len(silent) == len("recording:") + 12
    assert await answered(path, "Silent.") == silent, "two replays of one recording are answered alike"
    assert await answered(other, "Silent.") != silent, "another recording is another answer"


async def test_replay_serves_repeats_in_order_and_refuses_the_call_past_the_recording(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Roll a die.", _Reply(content="4")), ("Roll a die.", _Reply(content="2")))
    client = RecordedCompletions.replay(path, settings=BUDGETED)
    assert client.mode == "replay"

    served = [(await client.generate(system=SYSTEM, user="Roll a die.")).content for _ in range(2)]
    assert served == ["4", "2"]
    with pytest.raises(RecordingRefused) as refused:
        await client.generate(system=SYSTEM, user="Roll a die.")
    message = str(refused.value)
    assert "'Roll a die.'" in message and "recorded 2 time(s)" in message and "call 2" in message
    assert f"re-record {path} with the client it stands in for" in message, "no command given: the generic remedy"
    assert f"{RECORD_ENV}=1" not in message, "no convention is named that the caller did not pass"
    assert refused.value.remedy in message


async def test_a_cell_s_repeat_is_served_the_call_of_its_own_index_whatever_order_the_repeats_ask_in(
    tmp_path: Path,
) -> None:
    """A run's cells start in an order shuffled by its id, several at once, so serving a prompt's calls in the order
    they are asked gave a recorded answer to a different repeat on each replay. Repeat ``i`` is served call ``i``."""
    path = tmp_path / "rec.jsonl"
    await _record(path, *(("Roll a die.", _Reply(content=face)) for face in ("4", "2", "6")))

    async def served(order: list[int]) -> dict[int, str]:
        client = RecordedCompletions.replay(path, settings=BUDGETED)
        got: dict[int, str] = {}
        for repeat in order:
            with bind_cell_identity(
                CellIdentity(run_id="r", test_case_id="t", subject_id="s", cell_id=f"c{repeat}", k_iteration=repeat)
            ):
                got[repeat] = (await client.generate(system=SYSTEM, user="Roll a die.")).content
        return got

    assert await served([2, 0, 1]) == await served([0, 1, 2]) == {0: "4", 1: "2", 2: "6"}


def _cell(arm: str, repeat: int, case: str = "t") -> CellIdentity:
    """A cell of arm ``arm`` (its subject and variant), with a fresh run id and cell id as every run mints."""
    return CellIdentity(
        run_id=f"run-{arm}-{repeat}",
        test_case_id=case,
        subject_id=arm,
        cell_id=f"{arm}-{case}-{repeat}",
        k_iteration=repeat,
        variant_key=f"variant-{arm}",
    )


async def test_each_cell_is_served_the_call_recorded_for_it_when_two_arms_ask_one_prompt(tmp_path: Path) -> None:
    """Two arms that send a judge one prompt share its key, and their repeats share call indexes: a cell is served the
    call recorded for that very cell, whichever arm asks first, and its second ask of the prompt its second call."""
    path = tmp_path / "rec.jsonl"
    asked = [("a", 0), ("b", 0), ("b", 1), ("a", 1), ("a", 1)]
    inner = _FakeInner(
        *(_Reply(content=f"{arm}{repeat}") for arm, repeat in asked[:4]),
        _Reply(content="a1 again"),
        _Reply(content="outside"),
    )
    async with RecordedCompletions.record(inner, path, settings=BUDGETED) as client:
        for arm, repeat in asked:
            with bind_cell_identity(_cell(arm, repeat)):
                await client.generate(system=SYSTEM, user="Grade it.")
        await client.generate(system=SYSTEM, user="Grade it.")  # outside every cell
    cells = [line["cell"] for line in _lines(path)]
    assert cells[0] == {"subject": "a", "variant": "variant-a", "case": "t", "repeat": 0, "ask": 0}
    assert [cell["ask"] for cell in cells[:5]] == [0, 0, 0, 0, 1] and cells[5] is None
    assert all(line["recorder_version"] == RecordedCompletions.FORMAT_VERSION == 4 for line in _lines(path))

    async def served(order: list[tuple[str, int]]) -> list[tuple[str, int, str]]:
        replay = RecordedCompletions.replay(path, settings=BUDGETED)
        got = []
        for arm, repeat in order:
            with bind_cell_identity(_cell(arm, repeat)):
                got.append((arm, repeat, (await replay.generate(system=SYSTEM, user="Grade it.")).content))
        return sorted(got)

    expected = sorted([("a", 0, "a0"), ("b", 0, "b0"), ("b", 1, "b1"), ("a", 1, "a1"), ("a", 1, "a1 again")])
    assert await served(asked) == expected
    assert await served(list(reversed(asked))) == expected, "whichever arm asks first, each is served its own call"


async def test_a_format_2_line_names_no_cell_and_is_served_by_repeat_index_then_first_left(tmp_path: Path) -> None:
    """A recording made before format 3 noted no cell: it is still read, and replays as it did, by repeat index."""
    path = tmp_path / "rec.jsonl"
    await _record(path, *(("Roll a die.", _Reply(content=face)) for face in ("4", "2")))
    lines = _lines(path)
    for line in lines:
        line["recorder_version"] = 2
        del line["cell"], line["inputs"], line["prompt_key"]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    client = RecordedCompletions.replay(path, settings=BUDGETED)
    with bind_cell_identity(_cell("a", 1)):
        assert (await client.generate(system=SYSTEM, user="Roll a die.")).content == "2"
    assert (await client.generate(system=SYSTEM, user="Roll a die.")).content == "4", "outside a cell: the first left"
    # Recording onto it appends lines of this build's format beside the format-2 ones, and the file is read whole.
    await _record(path, ("Roll a die.", _Reply(content="6")))
    assert [line["recorder_version"] for line in _lines(path)] == [2, 2, 4]
    RecordedCompletions.check_covers(path, [RecordedPrompt(SYSTEM, "Roll a die.")] * 3, settings=BUDGETED)


#: What a judge call over one page is asked about, as the judge service names it: the page by its stored document,
#: the criterion by its prompt's digest.
PAGE_INPUTS = {
    "judge_prompt": "j" * 64,
    "intent": "Write the report.",
    "evidence": {"document": "d1", "snapshot": "s1"},
}


async def test_a_call_named_by_its_inputs_is_keyed_by_them_so_its_reworded_prompt_replays(tmp_path: Path) -> None:
    """A call whose caller binds its inputs is keyed by them in place of its prompt, and the line keeps them (format
    4): the same inputs asked over a reworded page are served the recorded answer; with none bound, the reworded
    prompt is a miss, as any prompt-keyed call's is."""
    path = tmp_path / "judge.jsonl"
    inner = _FakeInner(_Reply(content="4"))
    async with RecordedCompletions.record(inner, path, settings=BUDGETED) as client:
        with bind_call_inputs(PAGE_INPUTS):
            await client.generate(system=SYSTEM, user="Page: the total is 3.", response_format=SCHEMA)
    (line,) = _lines(path)
    assert line["recorder_version"] == 4 and line["inputs"] == PAGE_INPUTS
    assert line["user_head"] == "Page: the total is 3.", "the prompt's head is kept, for inspection only"
    by_prompt = tmp_path / "by-prompt.jsonl"
    async with RecordedCompletions.record(_FakeInner(_Reply(content="4")), by_prompt, settings=BUDGETED) as client:
        await client.generate(system=SYSTEM, user="Page: the total is 3.", response_format=SCHEMA)
    assert _lines(by_prompt)[0]["key"] != line["key"] and _lines(by_prompt)[0]["inputs"] is None
    # The line keeps the key its prompt had; a call keyed by its prompt keeps none beside it.
    assert line["prompt_key"] == _lines(by_prompt)[0]["key"] and _lines(by_prompt)[0]["prompt_key"] is None

    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    with bind_call_inputs(PAGE_INPUTS):
        served = await replay.generate(system=SYSTEM, user="Page: teh total is 3, reworded.", response_format=SCHEMA)
    assert served.content == "4"
    assert replay.served_over_changed_prompts == 1, "served over a page rendered otherwise since, and counted"
    same = RecordedCompletions.replay(path, settings=BUDGETED)
    with bind_call_inputs(PAGE_INPUTS):
        await same.generate(system=SYSTEM, user="Page: the total is 3.", response_format=SCHEMA)
    assert same.served_over_changed_prompts == 0, "the prompt it was recorded with is no changed prompt"
    with pytest.raises(RecordingRefused, match="no call is recorded for the prompt 'Page: teh total"):
        await RecordedCompletions.replay(path, settings=BUDGETED).generate(
            system=SYSTEM, user="Page: teh total is 3, reworded.", response_format=SCHEMA
        )


async def test_a_call_whose_inputs_moved_is_refused_naming_each_input_that_differs(tmp_path: Path) -> None:
    """A miss of a call keyed by its inputs names what was asked, then each input that differs from the recorded call
    sharing the most of them, by its path, with the asked and recorded values, and the inputs that agree."""
    path = tmp_path / "judge.jsonl"
    async with RecordedCompletions.record(_FakeInner(_Reply(content="4")), path, settings=BUDGETED) as client:
        with bind_call_inputs(PAGE_INPUTS):
            await client.generate(system=SYSTEM, user="Page one.")
    moved = {**PAGE_INPUTS, "evidence": {"document": "d2", "snapshot": "s1"}}

    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    with bind_call_inputs(moved), pytest.raises(RecordingRefused) as refused:
        await replay.generate(system=SYSTEM, user="Page one.")
    said = str(refused.value)
    assert "no call is recorded for the inputs {evidence: sha256:" in said and 'intent: "Write the report."' in said
    assert re.search(r"\(call 0, key [0-9a-f]{12}, prompt 'Page one\.'\)", said), said
    assert (
        'the inputs differ at evidence.document (asked "d2", recorded "d1"), and agree on intent, judge_prompt' in said
    )
    assert said.endswith(refused.value.remedy) and refused.value.remedy.startswith("re-record")
    # Two inputs moved: each is named.
    both = {**PAGE_INPUTS, "intent": "Grade it.", "evidence": {"document": "d1", "snapshot": "s2"}}
    with bind_call_inputs(both), pytest.raises(RecordingRefused) as refused:
        await replay.generate(system=SYSTEM, user="Page one.")
    assert 'differ at evidence.snapshot (asked "s2", recorded "s1"); intent (asked "Grade it."' in str(refused.value)


async def test_a_format_3_recording_replays_a_call_that_now_names_its_inputs_by_its_prompt(tmp_path: Path) -> None:
    """A recording made before its caller named a call's inputs keyed it by its prompt: a call naming its inputs now is
    served by that prompt, so the file replays as it did, and a changed prompt is still a miss, which says the
    recording keys none of its calls by inputs."""
    path = tmp_path / "judge.jsonl"
    await _record(path, ("Page one.", _Reply(content="4")))
    lines = _lines(path)
    for line in lines:
        line["recorder_version"] = 3
        del line["inputs"], line["prompt_key"]
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")

    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    with bind_call_inputs(PAGE_INPUTS):
        assert (await replay.generate(system=SYSTEM, user="Page one.")).content == "4"
        assert replay.served_over_changed_prompts == 0, "served by its own prompt, which has not changed"
        with pytest.raises(RecordingRefused, match="the recording keeps no call keyed by its inputs, only by prompt"):
            await replay.generate(system=SYSTEM, user="Page one, reworded.")


async def test_lines_under_one_key_that_carry_other_inputs_refuse_the_file(tmp_path: Path) -> None:
    path = tmp_path / "judge.jsonl"
    async with RecordedCompletions.record(
        _FakeInner(_Reply(content="4"), _Reply(content="5")), path, settings=BUDGETED
    ) as client:
        with bind_call_inputs(PAGE_INPUTS):
            await client.generate(system=SYSTEM, user="Page one.")
            await client.generate(system=SYSTEM, user="Page one.")
    lines = _lines(path)
    lines[1]["inputs"] = {**PAGE_INPUTS, "intent": "edited"}
    path.write_text("".join(json.dumps(line) + "\n" for line in lines), encoding="utf-8")
    with pytest.raises(RecordingRefused, match="line 2 is not a recorded call: its inputs are not the ones"):
        RecordedCompletions.replay(path, settings=BUDGETED)


def _arm(arm: str, repeat: int, case: str = "t") -> CellIdentity:
    """A cell of arm ``arm`` of one eval: every arm shares the run's subject, and is told apart by its variant."""
    return CellIdentity(
        run_id=f"run-{arm}",
        test_case_id=case,
        subject_id="invoices",
        cell_id=f"{arm}-{case}-{repeat}",
        k_iteration=repeat,
        variant_key=f"variant-{arm}",
    )


async def _record_arms(path: Path, arms: list[str], *, own_prompt: bool) -> None:
    """Record, for each repeat 0 and 1 and each arm, the arm's own prompt (when ``own_prompt``) and the judge's prompt
    every arm shares, each answer naming the arm and repeat it was recorded for."""
    asked = [(arm, repeat) for repeat in (0, 1) for arm in arms]
    replies = [
        _Reply(content=f"{arm}{repeat} {what}")
        for arm, repeat in asked
        for what in (("answer", "grade") if own_prompt else ("grade",))
    ]
    async with RecordedCompletions.record(_FakeInner(*replies), path, settings=BUDGETED) as client:
        for arm, repeat in asked:
            with bind_cell_identity(_arm(arm, repeat)):
                if own_prompt:
                    await client.generate(system=SYSTEM, user=f"Answer as {arm}.")
                await client.generate(system=SYSTEM, user="Grade it.")


async def test_an_arm_renamed_since_a_format_3_recording_replays_its_own_calls_in_any_order(tmp_path: Path) -> None:
    """A cell matching no recorded cell (its arm renamed) was served the first call left in recorded order, which
    turned on the order cells asked in and took calls recorded for other arms. It now stands for the one recorded
    line that asked its own prompt, and is served that line's calls, the judge's shared prompt included."""
    path = tmp_path / "rec.jsonl"
    await _record_arms(path, ["a", "b"], own_prompt=True)
    asked = [(arm, repeat) for repeat in (0, 1) for arm in ("a", "b")]

    async def served(order: list[tuple[str, int]]) -> dict[tuple[str, int], tuple[str, str]]:
        replay = RecordedCompletions.replay(path, settings=BUDGETED)
        got = {}
        for arm, repeat in order:
            asking = "a-renamed" if arm == "a" else arm  # its prompt unchanged, its name (and so its identity) not
            with bind_cell_identity(_arm(asking, repeat)):
                answer = (await replay.generate(system=SYSTEM, user=f"Answer as {arm}.")).content
                grade = (await replay.generate(system=SYSTEM, user="Grade it.")).content
            got[(asking, repeat)] = (answer, grade)
        return got

    expected = {
        ("a-renamed", 0): ("a0 answer", "a0 grade"),
        ("a-renamed", 1): ("a1 answer", "a1 grade"),
        ("b", 0): ("b0 answer", "b0 grade"),
        ("b", 1): ("b1 answer", "b1 grade"),
    }
    assert await served(asked) == expected
    assert await served(list(reversed(asked))) == expected, "the same on every replay, whichever cell asks first"


@pytest.mark.parametrize("unmatched_first", [True, False])
async def test_a_cell_matching_no_recorded_cell_never_takes_a_call_a_matching_cell_asks_for(
    tmp_path: Path, unmatched_first: bool
) -> None:
    """Two recorded arms share the judge's prompt; a third arm the recording never saw asks it. Which recorded cell
    it stands for cannot be told, so it is refused, in either order, and both recorded arms get their own grades."""
    path = tmp_path / "rec.jsonl"
    await _record_arms(path, ["a", "b"], own_prompt=False)
    replay = RecordedCompletions.replay(path, settings=BUDGETED)

    async def grade(arm: str) -> str:
        with bind_cell_identity(_arm(arm, 0)):
            return (await replay.generate(system=SYSTEM, user="Grade it.")).content

    async def unmatched() -> None:
        with pytest.raises(RecordingRefused, match="could stand for .*which is its own cannot be told"):
            await grade("c")

    if unmatched_first:
        await unmatched()
    assert await grade("b") == "b0 grade"
    if not unmatched_first:
        await unmatched()
    assert await grade("a") == "a0 grade"


@pytest.mark.parametrize("order", [["a", "b"], ["b", "a"]])
async def test_a_case_reminted_in_a_fresh_store_replays_each_arm_its_own_calls_of_a_prompt_every_arm_shares(
    tmp_path: Path, order: list[str]
) -> None:
    """A case seeded into a fresh store is minted a new id, so no recorded cell names the replay's cells; two arms
    sending the judge one prompt each fit both recorded lines by their shared subject, and were refused as ambiguous.
    A renamed cell now stands for the recorded line sharing the most of its subject, arm and case: its own arm's."""
    path = tmp_path / "rec.jsonl"
    await _record_arms(path, ["a", "b"], own_prompt=False)
    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    got = {}
    for arm in order:
        for repeat in (0, 1):
            with bind_cell_identity(_arm(arm, repeat, case="t-reminted")):
                got[(arm, repeat)] = (await replay.generate(system=SYSTEM, user="Grade it.")).content
    assert got == {(arm, repeat): f"{arm}{repeat} grade" for arm in ("a", "b") for repeat in (0, 1)}


async def test_a_cell_matching_none_is_refused_the_one_recorded_cell_it_fits_once_that_cell_asked(
    tmp_path: Path,
) -> None:
    """The one recorded line an unmatched cell fits has asked as itself: its calls are its own, and the unmatched
    cell is refused rather than served one."""
    path = tmp_path / "rec.jsonl"
    await _record_arms(path, ["a"], own_prompt=False)
    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    with bind_cell_identity(_arm("a", 0)):
        assert (await replay.generate(system=SYSTEM, user="Grade it.")).content == "a0 grade"
    with bind_cell_identity(_arm("c", 1)), pytest.raises(RecordingRefused, match="is asking as itself"):
        await replay.generate(system=SYSTEM, user="Grade it.")
    with bind_cell_identity(_arm("a", 1)):
        assert (await replay.generate(system=SYSTEM, user="Grade it.")).content == "a1 grade"


async def test_a_cell_matching_none_that_no_recorded_cell_fits_is_refused_saying_so(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record_arms(path, ["a"], own_prompt=False)
    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    with bind_cell_identity(_arm("c", 5)), pytest.raises(RecordingRefused, match="no recorded cell it could stand for"):
        await replay.generate(system=SYSTEM, user="Grade it.")


# parity-with: threetears.evals.schema.CompletionClient
class _FakeFirstLandsLast(_FakeInner):
    """A client whose first call's answer lands only after its second's: the first asked is the last written."""

    def __init__(self) -> None:
        super().__init__(_Reply(content="asked first"), _Reply(content="asked second"))
        self.second_landed = asyncio.Event()
        self.calls = 0

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> CompletionResult:
        self.calls += 1
        if self.calls == 1:
            reply = self.replies.pop(0)
            await self.second_landed.wait()
            return reply
        reply = self.replies.pop(0)
        self.second_landed.set()
        return reply


async def test_two_concurrent_asks_of_one_prompt_by_one_cell_are_numbered_as_asked_recording_and_replaying(
    tmp_path: Path,
) -> None:
    """Recording numbered a cell's asks as their answers landed, and a replay as they were asked: two asks at once,
    the first answered last, replayed swapped. Both number an ask when it is asked now."""
    path = tmp_path / "rec.jsonl"
    async with RecordedCompletions.record(_FakeFirstLandsLast(), path, settings=BUDGETED) as client:
        with bind_cell_identity(_arm("a", 0)):
            recorded = await asyncio.gather(*(client.generate(system=SYSTEM, user="Grade it.") for _ in range(2)))
    assert [reply.content for reply in recorded] == ["asked first", "asked second"]
    lines = _lines(path)
    assert [(line["result"]["content"], line["cell"]["ask"]) for line in lines] == [
        ("asked second", 1),
        ("asked first", 0),
    ], "written as the answers landed, each numbered as it was asked"

    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    with bind_cell_identity(_arm("a", 0)):
        replayed = await asyncio.gather(*(replay.generate(system=SYSTEM, user="Grade it.") for _ in range(2)))
    assert [reply.content for reply in replayed] == ["asked first", "asked second"]


@pytest.mark.parametrize(
    ("cell", "problem"),
    [
        ("a0", "its cell is a JSON str, not an object or null"),
        ({"subject": "a", "variant": None, "case": "t", "repeat": 0}, "its cell lacks ask"),
        ({"subject": "a", "variant": None, "case": "t", "repeat": -1, "ask": 0}, "is not a cell"),
        ({"subject": "a", "variant": 7, "case": "t", "repeat": None, "ask": 0}, "is not a cell"),
    ],
)
async def test_a_malformed_cell_refuses_the_recording_by_its_line(tmp_path: Path, cell: Any, problem: str) -> None:
    path = tmp_path / "rec.jsonl"
    path.write_text(json.dumps(_good_line(cell=cell)) + "\n", encoding="utf-8")
    with pytest.raises(RecordingRefused, match="line 1 is not a recorded call") as refused:
        RecordedCompletions.replay(path, settings=BUDGETED)
    assert problem in str(refused.value)


async def test_a_call_another_eval_s_run_took_is_refused_naming_that_eval_and_never_says_to_record_again(
    tmp_path: Path,
) -> None:
    """A replay serves each recorded call once per client: a second eval on the same client finds them spent. The
    cause is the shared client, so the refusal names the eval that took them and the remedy is a client per eval;
    recording again would spend money on a recording that is whole."""
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Roll a die.", _Reply(content="4")))
    client = RecordedCompletions.replay(path, settings=BUDGETED)
    with eval_running("compare"):
        assert (await client.generate(system=SYSTEM, user="Roll a die.")).content == "4"
    with eval_running("margin"), pytest.raises(RecordingRefused) as refused:
        await client.generate(system=SYSTEM, user="Roll a die.")
    message = str(refused.value)
    assert "every one was already served to another eval's run in this process ('compare')" in message
    assert refused.value.remedy == "build a Model per eval; the recording is whole, so record nothing again"
    assert "re-record" not in message

    # The same eval's run asking past the recording is the code asking more often: there, recording again is the cure.
    again = RecordedCompletions.replay(path, settings=BUDGETED)
    with eval_running("compare"):
        await again.generate(system=SYSTEM, user="Roll a die.")
        with pytest.raises(RecordingRefused, match="the code asks it more often") as more:
            await again.generate(system=SYSTEM, user="Roll a die.")
    assert more.value.remedy.startswith(f"re-record {path}")


async def test_a_prompt_the_recording_does_not_hold_is_refused_by_name(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("My order never came.", _Reply(content="Refund it.")))
    client = RecordedCompletions.replay(path, settings=BUDGETED, rerecord=f"{RECORD_ENV}=1 python llm_judge.py")

    long_user = "My parcel never came. " * 10
    with pytest.raises(RecordingRefused) as refused:
        await client.generate(system=SYSTEM, user=long_user)
    message = str(refused.value)
    assert repr(long_user[:80] + "…") in message, "the prompt is named by its first 80 characters"
    assert "call 0" in message and f"`{RECORD_ENV}=1 python llm_judge.py`" in message
    assert isinstance(refused.value, ReplayMiss), "a replay miss is the rig's fault, so the run fails naming it"

    changes: tuple[dict[str, Any], ...] = ({"system": "Another system prompt."}, {"response_format": SCHEMA})
    for changed in changes:
        with pytest.raises(RecordingRefused, match="no call is recorded for the prompt 'My order never came.'"):
            await client.generate(**{"system": SYSTEM, "user": "My order never came.", **changed})


async def test_a_missed_prompt_names_its_key_and_where_it_parts_from_the_recorded_ones(tmp_path: Path) -> None:
    """Two judge prompts open on the same 80 characters, as every page-reading prompt does. A third that moved past
    them is named with its key and the two recorded keys sharing its opening; one that moved within them is named with
    the nearest recorded key and the character it parts at."""
    path = tmp_path / "rec.jsonl"
    opening = "# Scenario\n**Intent:** Write the report (writer).\n\n# Variation params\n(none)\n\n# Page"
    await _record(path, (opening + " one", _Reply(content="4")), (opening + " two", _Reply(content="3")))
    keys = sorted({line["key"][:12] for line in _lines(path)})
    client = RecordedCompletions.replay(path, settings=BUDGETED)

    with pytest.raises(RecordingRefused) as past:
        await client.generate(system=SYSTEM, user=opening + " one, moved")
    message = str(past.value)
    asked = re.search(r"\(call 0, key ([0-9a-f]{12})\)", message)
    assert asked is not None and asked[1] not in keys, message
    assert f"2 recorded key(s) open on the same 80 characters ({keys[0]}, {keys[1]})" in message

    with pytest.raises(RecordingRefused) as within:
        await client.generate(system=SYSTEM, user="# Scenario\n**Intent:** Grade the reply.")
    message = str(within.value)
    # Both part from it after "# Scenario\n**Intent:** ", 23 characters: the first key in order is named.
    assert f"the nearest recorded key, {keys[0]}, parts from it at character 24 " in message


async def test_a_miss_whose_whole_user_message_is_recorded_says_only_the_system_prompt_or_format_moved(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Short and kept whole.", _Reply(content="ok")))
    key = _lines(path)[0]["key"][:12]
    client = RecordedCompletions.replay(path, settings=BUDGETED)
    with pytest.raises(RecordingRefused) as moved:
        await client.generate(system="Another system prompt.", user="Short and kept whole.")
    message = str(moved.value)
    assert f"1 recorded key(s) hold the same user message ({key}), so what changed is the system prompt or the " in (
        message
    )
    assert "in the user message" not in message


async def test_a_judge_call_its_replay_does_not_hold_raises_rather_than_failing_the_call(tmp_path: Path) -> None:
    """The judge once caught the miss as a failed call, its text withheld, and a pass read its share off the calls
    left. Now the miss leaves the judge, naming the call."""
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Report A then B.", _Reply(content='{"reasoning": "B", "criteria_scores": {"preferred": 4}}')))
    replay = RecordedCompletions.replay(path, settings=BUDGETED)

    with pytest.raises(RecordingRefused, match=r"no call is recorded for the prompt 'Report A then B, moved\.'"):
        await run_judge_llm(
            replay,
            SYSTEM,
            "Report A then B, moved.",
            [{"name": "preferred", "weight": 1.0}],
            "Judge",
            "case-1",
            failure_describer=describe_failure,
        )


async def test_a_replayed_completion_names_the_upstream_its_recording_kept_and_its_usage_row_does_too(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(
        path, ("Served by whom?", _Reply(content="ok")), ("And now?", _Reply(content="ok", served_provider=None))
    )
    replay = RecordedCompletions.replay(path, settings=BUDGETED)

    named = await replay.generate(system=SYSTEM, user="Served by whom?")
    unnamed = await replay.generate(system=SYSTEM, user="And now?")

    assert (named.served_provider, unnamed.served_provider) == ("Acme Cloud", None)  # type: ignore[attr-defined]
    assert CallUsage.billed(named).served_provider == "Acme Cloud"
    assert CallUsage.billed(unnamed).served_provider is None


async def test_a_replayed_completion_is_the_recorded_ten_members_and_conforms(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    reply = _Reply(content="Refund it.", cost_usd=None, price_source=None, reasoning_tokens=None, temperature=None)
    await _record(path, ("My order never came.", reply))

    replayed = await RecordedCompletions.replay(path, settings=BUDGETED).generate(
        system=SYSTEM, user="My order never came."
    )

    check_completion_conformance(replayed)
    assert isinstance(replayed, ReplayedCompletion)
    assert replayed == ReplayedCompletion(
        content="Refund it.",
        input_tokens=120,
        output_tokens=30,
        cost_usd=None,
        price_source=None,
        model="acme/large",
        served_model="acme/large-2026-09",
        reasoning_tokens=None,
        temperature=None,
        stop_reason="end_turn",
        sent_settings=None,
        extra={"served_provider": "Acme Cloud"},
    )
    with pytest.raises(TypeError):
        replayed.extra["served_provider"] = "elsewhere"  # type: ignore[index]


async def test_a_truncated_completion_round_trips_as_truncated(tmp_path: Path) -> None:
    """Output cut short for an unnamed cause is recorded and replayed as such, never as a failed call or a finish."""
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Summarise the thread.", _Reply(content='{"summary": "The cust', stop_reason="truncated")))

    assert _lines(path)[0]["result"]["stop_reason"] == "truncated"
    replayed = await RecordedCompletions.replay(path, settings=BUDGETED).generate(
        system=SYSTEM, user="Summarise the thread."
    )
    check_completion_conformance(replayed)
    assert (replayed.stop_reason, replayed.content) == ("truncated", '{"summary": "The cust')


async def test_a_price_is_replayed_as_recorded(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Price me.", _Reply(content="ok", cost_usd=0, temperature=0)))
    replayed = await RecordedCompletions.replay(path, settings=BUDGETED).generate(system=SYSTEM, user="Price me.")
    assert (replayed.cost_usd, replayed.price_source) == (0.0, "openrouter:models@2026-10-13T09:00:00Z")
    assert isinstance(replayed.cost_usd, float) and isinstance(replayed.temperature, float)


async def test_recording_onto_an_existing_file_appends_and_replace_starts_afresh(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Roll a die.", _Reply(content="4")))
    await _record(path, ("Roll a die.", _Reply(content="2")))
    assert [(line["index"], line["result"]["content"]) for line in _lines(path)] == [(0, "4"), (1, "2")]
    client = RecordedCompletions.replay(path, settings=BUDGETED)
    assert [(await client.generate(system=SYSTEM, user="Roll a die.")).content for _ in range(2)] == ["4", "2"]

    await _record(path, ("Roll a die.", _Reply(content="6")), replace=True)
    assert [(line["index"], line["result"]["content"]) for line in _lines(path)] == [(0, "6")]


async def test_two_recording_clients_on_one_file_number_one_key_together(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    first = RecordedCompletions.record(_FakeInner(_Reply(content="a"), _Reply(content="c")), path, settings=BUDGETED)
    second = RecordedCompletions.record(_FakeInner(_Reply(content="b")), path, settings=BUDGETED)
    await first.generate(system=SYSTEM, user="Same.")
    await second.generate(system=SYSTEM, user="Same.")
    await first.generate(system=SYSTEM, user="Same.")
    assert [line["index"] for line in _lines(path)] == [0, 1, 2]


async def test_aclose_closes_the_inner_client_recording_and_nothing_replaying(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    inner = _FakeInner(_Reply(content="ok"))
    async with RecordedCompletions.record(inner, path, settings=BUDGETED) as client:
        await client.generate(system=SYSTEM, user="Hello.")
    assert inner.aclose_calls == 1

    replaying = RecordedCompletions.replay(path, settings=BUDGETED)
    async with replaying:
        pass
    await replaying.aclose()
    assert (await replaying.generate(system=SYSTEM, user="Hello.")).content == "ok", "closing a replay releases nothing"


async def test_check_covers_names_every_prompt_the_recording_no_longer_covers(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Roll a die.", _Reply(content="4")), ("Pick a card.", _Reply(content="7")))

    RecordedCompletions.check_covers(
        path, [RecordedPrompt(SYSTEM, "Roll a die."), RecordedPrompt(SYSTEM, "Pick a card.")], settings=BUDGETED
    )
    with pytest.raises(RecordingRefused) as refused:
        RecordedCompletions.check_covers(
            path,
            [
                RecordedPrompt(SYSTEM, "Roll a die."),
                RecordedPrompt(SYSTEM, "Roll a die."),
                RecordedPrompt(SYSTEM, "Pick a card, any card."),
            ],
            settings=BUDGETED,
            rerecord=f"{RECORD_ENV}=1 python dice.py",
        )
    message = str(refused.value)
    assert "no longer covers 2 prompt(s)" in message
    assert "'Roll a die.' is asked 2 time(s) and recorded 1" in message
    assert "'Pick a card, any card.' is asked 1 time(s) and recorded 0" in message
    assert message.endswith("re-record " + str(path) + f" with `{RECORD_ENV}=1 python dice.py`, the provider's key set")


async def test_check_covers_counts_prompts_that_carry_a_response_format(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    inner = _FakeInner(_Reply(content="{}"), _Reply(content="{}"))
    async with RecordedCompletions.record(inner, path, settings=BUDGETED) as client:
        for _ in range(2):
            await client.generate(system=SYSTEM, user="Shape it.", response_format=SCHEMA)
    reordered = json.loads(json.dumps(SCHEMA, sort_keys=True))  # the same directive, its keys in another order

    RecordedCompletions.check_covers(
        path,
        [RecordedPrompt(SYSTEM, "Shape it.", SCHEMA), RecordedPrompt(SYSTEM, "Shape it.", reordered)],
        settings=BUDGETED,
    )
    with pytest.raises(RecordingRefused, match="'Shape it.' is asked 3 time\\(s\\) and recorded 2"):
        RecordedCompletions.check_covers(path, [RecordedPrompt(SYSTEM, "Shape it.", SCHEMA)] * 3, settings=BUDGETED)
    with pytest.raises(RecordingRefused, match="'Shape it.' is asked 1 time\\(s\\) and recorded 0"):
        RecordedCompletions.check_covers(path, [RecordedPrompt(SYSTEM, "Shape it.")], settings=BUDGETED)


async def test_replay_refuses_a_missing_or_empty_recording_with_the_remedy(tmp_path: Path) -> None:
    with pytest.raises(RecordingRefused, match="there is no recording at this path; re-record .* with the client it"):
        RecordedCompletions.replay(tmp_path / "never.jsonl", settings=BUDGETED)
    (empty := tmp_path / "empty.jsonl").write_text("", encoding="utf-8")
    with pytest.raises(RecordingRefused, match="holds no calls"):
        RecordedCompletions.replay(empty, settings=BUDGETED)


def _good_line(**overrides: Any) -> dict[str, Any]:
    line: dict[str, Any] = {
        "recorder_version": RecordedCompletions.FORMAT_VERSION,
        "recorded_at": "2026-10-13T09:00:00+00:00",
        "key": "0" * 64,
        "index": 0,
        "user_head": "Hello.",
        "settings": None,
        "sent_settings": None,
        "result": {
            "content": "ok",
            "input_tokens": 1,
            "output_tokens": 1,
            "cost_usd": None,
            "price_source": None,
            "model": "acme/large",
            "served_model": None,
            "reasoning_tokens": None,
            "temperature": 0.0,
            "stop_reason": "end_turn",
        },
        "extra": {},
        "cell": None,
        "inputs": None,
        "prompt_key": None,
    }
    return {**line, **overrides}


@pytest.mark.parametrize(
    ("third", "problem"),
    [
        ("{not json", "it is not JSON"),
        ("[1, 2]", "it holds a JSON list"),
        ("", "it is not JSON"),
        (json.dumps(_good_line(index=1)), "its call index is 1, and the lines before it hold 0 call(s)"),
        (json.dumps(_good_line(key="f" * 64, index=2)), "its call index is 2, and the lines before it hold 0"),
        (json.dumps({k: v for k, v in _good_line().items() if k != "extra"}), "it lacks extra"),
        (json.dumps(_good_line(note="hand-edited")), "it adds note"),
        (json.dumps(_good_line(recorder_version="1")), "its recorder_version is '1'"),
        (json.dumps(_good_line(result={**_good_line()["result"], "input_tokens": "12"})), "`input_tokens` holds '12'"),
        (json.dumps(_good_line(result={**_good_line()["result"], "stop_reason": "length"})), "`stop_reason` holds"),
        (json.dumps(_good_line(result={"content": "ok"})), "its result lacks cost_usd"),
        (json.dumps(_good_line(recorded_at="yesterday")), "its recorded_at 'yesterday' is not an ISO 8601 time"),
        (json.dumps({k: v for k, v in _good_line().items() if k != "settings"}), "it lacks settings"),
        (json.dumps(_good_line(settings="high")), "its settings are a JSON str, not an object or null"),
        (
            json.dumps(_good_line(settings={"max_tokens": "16000"})),
            "its settings are not request settings this build reads",
        ),
        (
            json.dumps(
                _good_line(settings={"max_tokens": 16000, "reasoning_max_tokens": 8192, "reasoning_effort": "high"})
            ),
            "not both",
        ),
        (json.dumps(_good_line(settings={"max_tokens": 16000, "seed": 7})), "seed"),
        (json.dumps({k: v for k, v in _good_line().items() if k != "sent_settings"}), "it lacks sent_settings"),
        (json.dumps(_good_line(sent_settings="high")), "its sent_settings are a JSON str, not an object or null"),
        (json.dumps(_good_line(inputs="page 3")), "its inputs are a JSON str, not an object or null"),
        (json.dumps({k: v for k, v in _good_line().items() if k != "inputs"}), "it lacks inputs"),
        (json.dumps({k: v for k, v in _good_line().items() if k != "prompt_key"}), "it lacks prompt_key"),
        (json.dumps(_good_line(prompt_key="abc")), "its prompt_key 'abc' is not a sha256 hex digest or null"),
        (json.dumps(_good_line(inputs={"document": "d1"})), "it carries inputs and no prompt_key"),
        (json.dumps(_good_line(prompt_key="c" * 64)), "it carries inputs and no prompt_key, or a prompt_key and no"),
        (
            json.dumps(_good_line(sent_settings={"max_tokens": 0})),
            "its sent_settings are not request settings this build reads",
        ),
    ],
)
async def test_a_malformed_line_refuses_the_recording_by_its_number(tmp_path: Path, third: str, problem: str) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Hello.", _Reply(content="a")), ("Hello.", _Reply(content="b")))
    with path.open("a", encoding="utf-8") as recording:
        recording.write(third + "\n")

    with pytest.raises(RecordingRefused, match="line 3 is not a recorded call") as refused:
        RecordedCompletions.replay(path, settings=BUDGETED)
    assert problem in str(refused.value)
    with pytest.raises(RecordingRefused, match="line 3 is not a recorded call"):
        RecordedCompletions.record(_FakeInner(), path, settings=BUDGETED)


async def test_a_line_from_a_newer_recording_format_is_refused_with_the_remedy(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Hello.", _Reply(content="a")))
    with path.open("a", encoding="utf-8") as recording:
        recording.write(json.dumps(_good_line(recorder_version=RecordedCompletions.FORMAT_VERSION + 1)) + "\n")

    newer = f"line 2 was written in recording format {RecordedCompletions.FORMAT_VERSION + 1}, newer than this build's"
    with pytest.raises(RecordingRefused, match=newer) as refused:
        RecordedCompletions.replay(path, settings=BUDGETED)
    assert refused.value.remedy.startswith("upgrade 3tears-evals to the build that recorded it, or re-record")
    with pytest.raises(RecordingRefused, match=newer):
        RecordedCompletions.record(_FakeInner(), path, settings=BUDGETED)


async def test_a_line_from_an_older_recording_format_is_refused_by_name(tmp_path: Path) -> None:
    """Format 1 kept no sent settings, so its calls cannot say what they were sent with: re-recorded, never guessed."""
    path = tmp_path / "rec.jsonl"
    older = {k: v for k, v in _good_line(recorder_version=1).items() if k != "sent_settings"}
    path.write_text(json.dumps(older) + "\n", encoding="utf-8")

    with pytest.raises(
        RecordingRefused, match="line 1 was written in recording format 1, older than the oldest this build reads, 2"
    ) as refused:
        RecordedCompletions.replay(path, settings=BUDGETED)
    assert "kept no sent_settings" in str(refused.value)
    assert refused.value.remedy.startswith("re-record")
    with pytest.raises(RecordingRefused, match="older than the oldest this build reads"):
        RecordedCompletions.record(_FakeInner(), path, settings=BUDGETED)


@dataclass(frozen=True, kw_only=True)
class _ReportingReply(_Reply):
    """A completion whose client reports what its request carried: the optional ``sent_settings`` member."""

    sent_settings: ClientRequestSettings | None = None


async def test_what_a_call_was_sent_with_is_recorded_and_replayed_never_the_settings_asked(tmp_path: Path) -> None:
    """The client was built with a budget and sent an effort word: the line keeps both, the key only what was asked."""
    path = tmp_path / "rec.jsonl"
    reply = _ReportingReply(content="Refund it.", sent_settings=BY_EFFORT)
    await _record(path, ("My order never came.", reply))

    (line,) = _lines(path)
    assert line["settings"] == BUDGETED.model_dump(mode="json")
    assert line["sent_settings"] == BY_EFFORT.model_dump(mode="json")
    assert "sent_settings" not in line["extra"], "an optional member is first-class, never an extra"

    replayed = await RecordedCompletions.replay(path, settings=BUDGETED).generate(
        system=SYSTEM, user="My order never came."
    )
    assert isinstance(replayed, ReplayedCompletion) and replayed.sent_settings == BY_EFFORT
    check_completion_conformance(replayed, require_sent_settings=True)


async def test_a_call_whose_client_does_not_report_what_it_sent_replays_unverified(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Hello.", _Reply(content="ok")))

    assert _lines(path)[0]["sent_settings"] is None
    replayed = await RecordedCompletions.replay(path, settings=BUDGETED).generate(system=SYSTEM, user="Hello.")
    assert isinstance(replayed, ReplayedCompletion) and replayed.sent_settings is None


async def test_a_completion_whose_sent_settings_are_not_request_settings_is_refused_when_recorded(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rec.jsonl"
    reply = _ReportingReply(content="ok", sent_settings={"max_tokens": 10240})  # type: ignore[arg-type]
    with pytest.raises(CompletionConformanceFailure, match="sent_settings holds a dict"):
        await _record(path, ("Hello.", reply))
    assert not path.exists() or not path.read_text(encoding="utf-8"), "nothing is written for a refused completion"


async def test_a_completion_the_recording_could_not_replay_is_refused_when_recorded(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"

    @dataclass(frozen=True, kw_only=True)
    class _WithRawMessage(_Reply):
        raw: object = None

    cases: list[tuple[CompletionResult, str]] = [
        (_WithRawMessage(content="ok", raw=object()), "`raw` holds a value of type object, which JSON cannot hold"),
        (replace(_Reply(content="ok"), input_tokens="12"), "`input_tokens` holds '12' (str)"),  # type: ignore[arg-type]
        (replace(_Reply(content="ok"), stop_reason="length"), "stop_reason 'length' is not one of"),  # type: ignore[arg-type]
        (replace(_Reply(content="ok"), cost_usd=float("nan")), "`cost_usd` holds nan, a number JSON cannot hold"),
        (replace(_Reply(content="ok"), temperature=float("inf")), "`temperature` holds inf, a number JSON cannot hold"),
    ]
    for completion, problem in cases:
        inner = _FakeInner()
        inner.replies.append(completion)  # type: ignore[arg-type]
        with pytest.raises(CompletionConformanceFailure, match=re.escape(problem)):
            await RecordedCompletions.record(inner, path, settings=BUDGETED).generate(system=SYSTEM, user="Hello.")
    assert not path.exists(), "nothing is written for a completion the recording refused"


class _PlainReply:
    """A completion as a plain object: its instance attributes are what it declares."""

    def __init__(self, **members: Any) -> None:
        for name, value in members.items():
            setattr(self, name, value)


class _ModelReply(BaseModel):
    """A completion as a frozen Pydantic model: its fields are what it declares."""

    model_config = ConfigDict(frozen=True)

    content: str
    input_tokens: int | None
    output_tokens: int | None
    cost_usd: float | None
    price_source: str | None
    model: str
    served_model: str | None
    reasoning_tokens: int | None
    temperature: float | None
    stop_reason: StopReason
    served_provider: str


async def test_every_attribute_a_completion_type_declares_beyond_the_ten_is_kept(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    ten = {name: value for name, value in vars(_Reply(content="ok")).items() if name != "served_provider"}
    plain = _PlainReply(**ten, served_provider="Plain Cloud", _cache="internal")
    model = _ModelReply(**ten, served_provider="Model Cloud")
    await _record(path, ("Plain.", plain), ("Model.", model))  # type: ignore[arg-type]

    assert [line["extra"] for line in _lines(path)] == [
        {"served_provider": "Plain Cloud"},
        {"served_provider": "Model Cloud"},
    ]
    replayed = await RecordedCompletions.replay(path, settings=BUDGETED).generate(system=SYSTEM, user="Model.")
    assert isinstance(replayed, ReplayedCompletion)
    assert replayed.extra == {"served_provider": "Model Cloud"}


async def test_a_recording_replays_under_the_settings_it_was_made_with_and_refuses_others_by_name(
    tmp_path: Path,
) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Score this answer.", _Reply(content="4")), settings=BUDGETED)

    same = ClientRequestSettings(max_tokens=16000, reasoning_max_tokens=8192, strict_output=True)
    served = await RecordedCompletions.replay(path, settings=same).generate(system=SYSTEM, user="Score this answer.")
    assert served.content == "4", "settings equal to the recorded ones are the recorded ones"

    asked_other = [
        (
            BY_EFFORT,
            "recorded with reasoning_max_tokens=8192, reasoning_effort=None, "
            "asked with reasoning_max_tokens=None, reasoning_effort='high'",
        ),
        (
            BUDGETED.model_copy(update={"max_tokens": 4096}),
            "recorded with max_tokens=16000, asked with max_tokens=4096",
        ),
        (
            None,
            "recorded with max_tokens=16000, reasoning_max_tokens=8192, reasoning_effort=None, strict_output=True, "
            "asked with no request settings",
        ),
    ]
    for settings, drift in asked_other:
        client = RecordedCompletions.replay(path, settings=settings, rerecord=f"{RECORD_ENV}=1 python llm_judge.py")
        with pytest.raises(RecordingRefused) as refused:
            await client.generate(system=SYSTEM, user="Score this answer.")
        message = str(refused.value)
        assert "'Score this answer.' is recorded only under other request settings" in message
        assert f"({drift})" in message, message
        assert message.endswith(
            "re-record " + str(path) + f" with `{RECORD_ENV}=1 python llm_judge.py`, the provider's key set"
        )

    with pytest.raises(RecordingRefused, match="no call is recorded for the prompt 'Another answer.'"):
        await RecordedCompletions.replay(path, settings=BY_EFFORT).generate(system=SYSTEM, user="Another answer.")


@pytest.mark.parametrize(
    ("first", "second"), [(None, BUDGETED), (BUDGETED, BY_EFFORT)], ids=["none-and-settings", "two-settings"]
)
async def test_one_prompt_recorded_under_two_settings_shares_a_file_and_each_client_replays_its_own(
    tmp_path: Path, first: ClientRequestSettings | None, second: ClientRequestSettings | None
) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Same prompt.", _Reply(content="first")), settings=first)
    await _record(path, ("Same prompt.", _Reply(content="second")), settings=second)

    lines = _lines(path)
    assert lines[0]["key"] != lines[1]["key"], "settings are part of the key"
    assert [line["index"] for line in lines] == [0, 0]
    assert [line["settings"] for line in lines] == [
        None if settings is None else settings.model_dump(mode="json") for settings in (first, second)
    ]
    for settings, answer in ((first, "first"), (second, "second")):
        client = RecordedCompletions.replay(path, settings=settings)
        assert (await client.generate(system=SYSTEM, user="Same prompt.")).content == answer

    neither = ClientRequestSettings(max_tokens=2048)
    with pytest.raises(RecordingRefused, match="recorded only under other request settings") as refused:
        await RecordedCompletions.replay(path, settings=neither).generate(system=SYSTEM, user="Same prompt.")
    assert str(refused.value).count("recorded with") == 2, "each settings value the prompt is held under is named"


async def test_check_covers_names_a_prompt_held_only_under_other_settings(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Roll a die.", _Reply(content="4")), settings=BUDGETED)
    await _record(path, ("Pick a card.", _Reply(content="7")), settings=BY_EFFORT)

    prompts = [RecordedPrompt(SYSTEM, "Roll a die."), RecordedPrompt(SYSTEM, "Pick a card.")]
    with pytest.raises(RecordingRefused) as refused:
        RecordedCompletions.check_covers(path, prompts, settings=BUDGETED)
    message = str(refused.value)
    assert "no longer covers 1 prompt(s)" in message
    assert (
        "'Pick a card.' is recorded only under other request settings (recorded with reasoning_max_tokens=None, "
        "reasoning_effort='high', asked with reasoning_max_tokens=8192, reasoning_effort=None)"
    ) in message


async def test_a_line_whose_settings_differ_from_its_keys_earlier_lines_refuses_the_recording(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Hello.", _Reply(content="a")), settings=BUDGETED)
    (first,) = _lines(path)
    with path.open("a", encoding="utf-8") as recording:
        recording.write(json.dumps({**first, "index": 1, "settings": BY_EFFORT.model_dump(mode="json")}) + "\n")

    with pytest.raises(RecordingRefused, match="line 2 is not a recorded call: its settings are not the ones") as e:
        RecordedCompletions.replay(path, settings=BUDGETED)
    assert "they carry reasoning_max_tokens=8192" in str(e.value) and "the file was edited" in str(e.value)


def test_settings_are_a_required_keyword_with_no_default(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    with pytest.raises(TypeError, match="settings"):
        RecordedCompletions.record(_FakeInner(), path)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="settings"):
        RecordedCompletions.replay(path)  # type: ignore[call-arg]
    with pytest.raises(TypeError, match="settings"):
        RecordedCompletions.check_covers(path, [])  # type: ignore[call-arg]
    assert not path.exists(), "the signature refuses the call before anything is read or written"


# --- standing in for a bound client: an analysis writer, an out-of-run call ------------------------------


# parity-with: threetears.evals.schema.BoundCompletionClient
class _FakeBoundInner(_FakeInner):
    """A scripted client that names its model and prices each call, as a role factory's client does."""

    model_name = "acme/large"

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        return 0.25


# parity-with: threetears.evals.schema.out_of_run_spend.OutOfRunSpendStore
class _FakeLedger:
    """Keeps every out-of-run row the budget writes."""

    def __init__(self) -> None:
        self.rows: list[OutOfRunSpend] = []

    def save_out_of_run_spend(self, spend: OutOfRunSpend, /) -> None:
        self.rows.append(spend)


async def _analysis_call(client: Any) -> tuple[list[float | None], Any, _FakeLedger]:
    """One analysis call through the engine's out-of-run budget: priced, then made."""
    ledger = _FakeLedger()
    budget = OutOfRunBudget(ledger, scope_id="s", cap_usd=1.0, blocking_executor=None)
    [admitted] = budget.admit(client, "analysis", [PlannedCall(system=SYSTEM, user="Write the analysis.")])
    made = await budget.generate(client, admitted)
    return [admitted.ceiling_usd], made, ledger


async def test_a_recorder_of_a_bound_client_stands_in_for_an_analysis_client(tmp_path: Path) -> None:
    path = tmp_path / "analysis.jsonl"
    inner = _FakeBoundInner(_Reply(content="The analysis."))
    recorder = RecordedCompletions.record(inner, path, settings=None)
    assert recorder.model_name == "acme/large", "the inner client's model, read through"
    assert recorder.price_ceiling(system=SYSTEM, user="u") == 0.25, "the inner client's ceiling: every call goes to it"
    ceilings, made, ledger = await _analysis_call(recorder)
    assert ceilings == [0.25] and made.result.content == "The analysis." and len(ledger.rows) == 1
    assert len(_lines(path)) == 1


async def test_a_replay_stands_in_for_an_analysis_client_and_costs_nothing(tmp_path: Path) -> None:
    path = tmp_path / "analysis.jsonl"
    await _record(path, ("Write the analysis.", _Reply(content="The analysis.")), settings=None)
    replay = RecordedCompletions.replay(path, settings=None)
    assert replay.model_name == "acme/large", "the one model the recording holds"
    assert replay.price_ceiling(system=SYSTEM, user="anything") == 0.0, "a replay sends nothing and costs nothing"
    ceilings, made, _ = await _analysis_call(replay)
    assert ceilings == [0.0] and made.result.content == "The analysis."


def test_a_recorder_of_a_plain_client_names_no_model_and_prices_nothing(tmp_path: Path) -> None:
    """A plain ``CompletionClient`` has neither member, so its recorder says so by name rather than inventing one."""
    recorder = RecordedCompletions.record(_FakeInner(), tmp_path / "plain.jsonl", settings=None)
    with pytest.raises(AttributeError, match="model_name: the recorded client _FakeInner names no model"):
        _ = recorder.model_name
    with pytest.raises(AttributeError, match="price_ceiling: the recorded client _FakeInner prices no call"):
        recorder.price_ceiling(system=SYSTEM, user="u")


# --- recording only what is missing --------------------------------------------------------------------------------


# parity-with: threetears.evals.schema.CompletionClient
class _FakeAnswering(_FakeInner):
    """A client that answers every call with its number, so a test need not say in advance how many are sent."""

    async def generate(
        self, *, system: str, user: str, response_format: dict[str, Any] | None = None
    ) -> CompletionResult:
        self.asked.append((system, user, response_format))
        return _Reply(content=f"sent {len(self.asked)}")


async def test_record_missing_replays_every_held_call_and_sends_and_appends_only_the_misses(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Held.", _Reply(content="a")), ("Twice.", _Reply(content="b")))
    held = path.read_bytes()
    asked = ("Held.", "New.", "Twice.", "Twice.")
    inner = _FakeInner(_Reply(content="c"), _Reply(content="d"))

    async with RecordedCompletions.record_missing(inner, path, settings=BUDGETED) as client:
        assert client.mode == "missing"
        got = [(await client.generate(system=SYSTEM, user=user)).content for user in asked]

    assert got == ["a", "c", "b", "d"]
    assert [user for _, user, _ in inner.asked] == ["New.", "Twice."], "only what the recording lacked was sent"
    assert inner.aclose_calls == 1
    assert path.read_bytes().startswith(held), "no held line is rewritten"
    assert [(line["user_head"], line["index"]) for line in _lines(path)[2:]] == [("New.", 0), ("Twice.", 1)]
    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    assert [(await replay.generate(system=SYSTEM, user=user)).content for user in asked] == got

    filled = path.read_bytes()
    again = RecordedCompletions.record_missing(_FakeInner(), path, settings=BUDGETED)  # it has no reply to give
    assert [(await again.generate(system=SYSTEM, user=user)).content for user in asked] == got
    assert path.read_bytes() == filled


async def test_record_missing_on_a_recording_that_is_not_there_records_every_call(tmp_path: Path) -> None:
    path = tmp_path / "recordings" / "new.jsonl"
    client = RecordedCompletions.record_missing(_FakeAnswering(), path, settings=BUDGETED)
    for _ in range(2):
        await client.generate(system=SYSTEM, user="Hello.")
    assert [line["index"] for line in _lines(path)] == [0, 1]


async def test_record_missing_sends_what_is_recorded_only_under_other_request_settings(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Think.", _Reply(content="budgeted")))
    client = RecordedCompletions.record_missing(_FakeAnswering(), path, settings=BY_EFFORT)
    assert (await client.generate(system=SYSTEM, user="Think.")).content == "sent 1"
    for settings, content in ((BUDGETED, "budgeted"), (BY_EFFORT, "sent 1")):
        replay = RecordedCompletions.replay(path, settings=settings)
        assert (await replay.generate(system=SYSTEM, user="Think.")).content == content


async def test_record_missing_refuses_a_client_of_another_model_before_anything_is_sent(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Held.", _Reply(content="a", model="acme/small")))
    inner = _FakeBoundInner()
    with pytest.raises(RecordingRefused, match="holds calls of model 'acme/small', and this client is 'acme/large'"):
        RecordedCompletions.record_missing(inner, path, settings=BUDGETED)
    assert inner.asked == []


async def test_record_missing_prices_a_call_as_its_inner_client_does(tmp_path: Path) -> None:
    """A call may be sent, so a cost cap admits each at what sending it could cost."""
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Held.", _Reply(content="a")))
    client = RecordedCompletions.record_missing(_FakeBoundInner(), path, settings=BUDGETED)
    assert (client.price_ceiling(system=SYSTEM, user="Held."), client.model_name) == (0.25, "acme/large")


async def _ask_arms(
    client: RecordedCompletions, asked: list[tuple[str, int]], *, own_prompt: bool, check: bool = False
) -> dict[tuple[str, int, str], str]:
    """Each cell's answers, by arm, repeat and prompt: its own prompt (when ``own_prompt``), the judge's every arm
    shares, and, with ``check``, one more of its own that the recording never held."""
    got = {}
    for arm, repeat in asked:
        prompts = [f"Answer as {arm}."] if own_prompt else []
        prompts += ["Grade it."] + ([f"Check {arm}."] if check else [])
        with bind_cell_identity(_arm(arm, repeat)):
            for user in prompts:
                got[(arm, repeat, user)] = (await client.generate(system=SYSTEM, user=user)).content
    return got


@pytest.mark.parametrize("own_prompt", [True, False], ids=["own-prompts", "identical-answers"])
@pytest.mark.parametrize("arms", [["a", "c"], ["c", "a"]], ids=["recorded-first", "added-first"])
async def test_record_missing_for_an_added_arm_leaves_a_recording_every_cell_replays(
    tmp_path: Path, arms: list[str], own_prompt: bool
) -> None:
    """An added arm that sends the judge a recorded arm's prompt cannot be told from that arm renamed until the
    recorded one asks too. Whichever asks first, every cell is served on the replay what it got while recording."""
    path = tmp_path / "rec.jsonl"
    await _record_arms(path, ["a"], own_prompt=own_prompt)
    held = path.read_bytes()
    asked = [(arm, repeat) for arm in arms for repeat in (0, 1)]
    client = RecordedCompletions.record_missing(_FakeAnswering(), path, settings=BUDGETED)

    got = await _ask_arms(client, asked, own_prompt=own_prompt)

    assert path.read_bytes().startswith(held)
    assert all(got[("a", repeat, "Grade it.")] == f"a{repeat} grade" for repeat in (0, 1)), "held calls are replayed"
    for order in (asked, list(reversed(asked))):
        replay = RecordedCompletions.replay(path, settings=BUDGETED)
        assert await _ask_arms(replay, order, own_prompt=own_prompt) == got


async def test_record_missing_for_a_renamed_arm_with_nothing_missing_leaves_the_file_as_it_was(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record_arms(path, ["a"], own_prompt=False)
    held = path.read_bytes()
    client = RecordedCompletions.record_missing(_FakeInner(), path, settings=BUDGETED)
    await _ask_arms(client, [("renamed", 0), ("renamed", 1)], own_prompt=False)
    assert path.read_bytes() == held


@pytest.mark.parametrize("new_first", [False, True], ids=["held-first", "new-first"])
async def test_record_missing_for_a_renamed_arm_keeps_its_held_calls_reachable(tmp_path: Path, new_first: bool) -> None:
    """A renamed arm is served the calls recorded for its old name. Once one of its own is appended, the recording
    names it, so the ones it was served are kept under its name too: nothing is sent twice."""
    path = tmp_path / "rec.jsonl"
    await _record_arms(path, ["a"], own_prompt=False)
    held = path.read_bytes()
    inner = _FakeAnswering()
    client = RecordedCompletions.record_missing(inner, path, settings=BUDGETED)
    prompts = ["New check.", "Grade it."] if new_first else ["Grade it.", "New check."]
    got = {}
    for repeat in (0, 1):
        with bind_cell_identity(_arm("renamed", repeat)):
            for user in prompts:
                got[(repeat, user)] = (await client.generate(system=SYSTEM, user=user)).content

    assert [user for _, user, _ in inner.asked] == ["New check.", "New check."]
    assert [got[(repeat, "Grade it.")] for repeat in (0, 1)] == ["a0 grade", "a1 grade"]
    assert path.read_bytes().startswith(held)
    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    for repeat in (1, 0):
        with bind_cell_identity(_arm("renamed", repeat)):
            for user in reversed(prompts):
                assert (await replay.generate(system=SYSTEM, user=user)).content == got[(repeat, user)]


@pytest.mark.parametrize("rerecord", [None, f"{RECORD_ENV}=1 python llm_judge.py"])
async def test_a_miss_names_the_mode_that_records_only_what_is_missing(tmp_path: Path, rerecord: str | None) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("My order never came.", _Reply(content="Refund it.")))
    client = RecordedCompletions.replay(path, settings=BUDGETED, rerecord=rerecord)
    with pytest.raises(RecordingRefused) as refused:
        await client.generate(system=SYSTEM, user="Another question.")
    message = str(refused.value)
    assert "record_missing" in message and f"{RECORD_ENV}=missing" in message
    assert "3tears-evals makes itself" not in message, "a call the host's code asks is not called the package's"
    with pytest.raises(RecordingRefused) as past:
        for _ in range(2):
            await client.generate(system=SYSTEM, user="My order never came.")
    assert "record_missing" in str(past.value)
    with pytest.raises(RecordingRefused) as uncovered:
        RecordedCompletions.check_covers(
            path, [RecordedPrompt(SYSTEM, "Another question.")], settings=BUDGETED, rerecord=rerecord
        )
    assert "record_missing" in str(uncovered.value)


def _package_schema_names() -> list[str]:
    """Every strict schema name the package's own calls send, read off its source."""
    names = set()
    for source in Path(inspect.getfile(threetears.evals)).parent.rglob("*.py"):
        for node in ast.walk(ast.parse(source.read_text(encoding="utf-8"))):
            if (
                isinstance(node, ast.Call)
                and getattr(node.func, "id", None) in {"strict_response_format", "_response_format"}
                and isinstance(first := node.args[0], ast.Constant)
                and isinstance(first.value, str)
            ):
                names.add(first.value)
    assert {"judge_reply", "claim_truth", "simulated_user_reply"} <= names, "the scan found the package's calls"
    return sorted(names)


@pytest.mark.parametrize("name", _package_schema_names())
async def test_a_missed_call_of_the_package_s_own_is_named_as_one(tmp_path: Path, name: str) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Held.", _Reply(content="ok")))
    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    directive = {"type": "json_schema", "json_schema": {"name": name, "schema": {"type": "object"}}}
    with pytest.raises(RecordingRefused) as refused:
        await replay.generate(system=SYSTEM, user="Never asked.", response_format=directive)
    message = str(refused.value)
    assert "a call 3tears-evals makes itself" in message and "not one your code writes" in message
    assert "the code now asks something" not in message and f"{RECORD_ENV}=missing" in message


async def test_a_missed_judge_call_names_the_judge_and_the_dimension_it_grades(tmp_path: Path) -> None:
    path = tmp_path / "rec.jsonl"
    await _record(path, ("Held.", _Reply(content="ok")))
    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    with pytest.raises(RecordingRefused) as refused:
        await run_judge_llm(replay, SYSTEM, "An example.", [{"name": "answer.helpful"}], "Judge", "case-1")
    message = str(refused.value)
    assert "a judge grading 'answer.helpful'" in message
    assert "as the grading of a Judge's examples is" in message, "it was asked outside every cell"


async def test_a_package_call_asked_more_often_than_recorded_is_not_blamed_on_the_code(tmp_path: Path) -> None:
    """A judge asks again when a reply does not parse, so one recorded call can be asked for twice."""
    path = tmp_path / "rec.jsonl"
    inner = _FakeInner(_Reply(content='{"reasoning": "r", "criteria_scores": {"preferred": "4"}}'))
    async with RecordedCompletions.record(inner, path, settings=BUDGETED) as client:
        await run_judge_llm(client, SYSTEM, "A report.", [{"name": "preferred"}], "Judge", "case-1")
    replay = RecordedCompletions.replay(path, settings=BUDGETED)
    with pytest.raises(RecordingRefused) as refused:
        for _ in range(2):
            await run_judge_llm(replay, SYSTEM, "A report.", [{"name": "preferred"}], "Judge", "case-1")
    message = str(refused.value)
    assert "a judge grading 'preferred'" in message and "when its reply does not parse" in message
    assert "the code asks it more often" not in message
