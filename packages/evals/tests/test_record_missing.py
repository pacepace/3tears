"""A recording made before a release added a call: refused through the file door by name, then completed.

The recording here holds what a judge's answers were graded by and nothing for its examples, as one made before a
release graded ``Judge(examples=...)`` inside the run holds. The provider is a scripted transport in the eval file,
which notes each request it is sent, so what a run sent is counted and nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from threetears.evals.providers import Catalogue, Clients, Model
from threetears.evals.quick import EXIT_OK, EXIT_REFUSED, EXIT_RUN_DID_NOT_COMPLETE
from threetears.evals.quick.files import main
from threetears.evals.testing import RecordingRefused

from packages.evals.tests.recorded_model_support import record_model

#: An eval judged by a model on a recording, with one example of its judge's when ``EXAMPLES`` is set.
JUDGED = """\
import json
import os
from pathlib import Path

import httpx

from threetears.evals import Eval, Example, Judge, Model
from threetears.evals.providers import Catalogue

SENT = Path(__file__).with_name("sent.txt")


def respond(request):
    if request.method == "GET":
        return httpx.Response(200, json={"data": []})
    body = json.loads(request.content)
    graded = body["response_format"]["json_schema"]["schema"]["properties"]["criteria_scores"]["properties"]
    with SENT.open("a") as sent:
        sent.write("call\\n")
    said = json.dumps({"reasoning": "scripted", "criteria_scores": {name: "pass" for name in graded}})
    return httpx.Response(
        200,
        json={
            "model": "scripted/judge",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": said}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 40, "completion_tokens": 12, "cost": 0.00001, "is_byok": False},
        },
    )


http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
model = Model("scripted/judge", api_key="scripted", recording="judge.jsonl", http=http, catalogue=Catalogue(http=http))
examples = [Example("helpful", "no idea", "fail", "it answers nothing")] if os.environ.get("EXAMPLES") else []


async def shout(case):
    return case["q"].upper()


judged = Eval(
    [{"q": "one"}, {"q": "two"}],
    shout,
    Judge(model=model, rubric={"helpful": "The answer helps."}, examples=examples),
    k=2,
)
"""


@pytest.fixture(autouse=True)
def _working_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    # Loading a Python file puts its directory on sys.path for the process; the test's process gets its own back.
    monkeypatch.setattr(sys, "path", [*sys.path])
    monkeypatch.delenv("RECORD", raising=False)
    monkeypatch.delenv("EXAMPLES", raising=False)


def _sent() -> int:
    """How many calls reached the provider since the last count."""
    sent = Path("sent.txt")
    count = len(sent.read_text().splitlines()) if sent.exists() else 0
    sent.unlink(missing_ok=True)
    return count


def test_a_recording_without_the_judge_s_example_calls_is_refused_by_name_then_completed(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("judged.py").write_text(JUDGED, encoding="utf-8")
    assert main(["judged.py"]) == EXIT_OK
    assert _sent() == 4
    held = Path("judge.jsonl").read_bytes()
    capsys.readouterr()

    monkeypatch.setenv("EXAMPLES", "1")
    assert main(["judged.py"]) == EXIT_REFUSED
    said = capsys.readouterr().err
    assert "Traceback" not in said
    assert "a call 3tears-evals makes itself (a judge grading 'answer.helpful'" in said
    assert "as the grading of a Judge's examples is" in said and "RECORD=missing" in said
    assert _sent() == 0, "a miss with no recording mode set sends nothing"
    assert Path("judge.jsonl").read_bytes() == held

    monkeypatch.setenv("RECORD", "missing")
    assert main(["judged.py"]) == EXIT_OK
    assert _sent() == 2, "the example, once per repeat: the answers' grades are replayed"
    assert Path("judge.jsonl").read_bytes().startswith(held)

    monkeypatch.delenv("RECORD")
    capsys.readouterr()
    assert main(["judged.py"]) == EXIT_OK
    assert _sent() == 0


def _provider(sent: list[float | None]) -> httpx.MockTransport:
    """A scripted provider that notes the temperature of each request it is sent."""

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        sent.append(json.loads(request.content).get("temperature"))
        choice = {"index": 0, "message": {"role": "assistant", "content": "said"}, "finish_reason": "stop"}
        usage = {"prompt_tokens": 40, "completion_tokens": 12, "cost": 0.00001, "is_byok": False}
        return httpx.Response(200, json={"model": "scripted/judge", "choices": [choice], "usage": usage})

    return httpx.MockTransport(respond)


async def test_a_model_at_another_temperature_than_its_recording_s_is_refused_before_it_sends(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    sent: list[float | None] = []
    async with httpx.AsyncClient(transport=_provider(sent)) as http:

        def model(temperature: float) -> Model:
            return Model(
                "scripted/judge",
                api_key="scripted",
                recording="judge.jsonl",
                http=http,
                catalogue=Catalogue(http=http),
                temperature=temperature,
            )

        await model(0.7).text("held")
        monkeypatch.setenv("RECORD", "missing")
        with pytest.raises(RecordingRefused, match="at temperature 0.7, and this client asks for temperature 0.2"):
            await model(0.2).text("new")
        assert await model(0.7).text("new") == "said"

    assert sent == [0.7, 0.7]


async def test_a_role_s_model_completes_the_recording_its_factory_made_at_the_engine_s_temperature(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """The model a role is given as states no temperature and sends nothing: the ones built from it do, at the engine's."""
    sent: list[float | None] = []
    async with httpx.AsyncClient(transport=_provider(sent)) as http:

        async def judged(*asked: str, temperature: float = 0.0) -> list[str]:
            catalogue = Catalogue(http=http)
            judge = Model("scripted/judge", api_key="scripted", recording="judge.jsonl", http=http, catalogue=catalogue)
            clients = Clients(judge=judge, catalogue=catalogue)
            client = clients("judge", None, temperature=temperature)
            return [(await client.generate(system="Grade it.", user=user)).content for user in asked]

        await judged("held")
        held = Path("judge.jsonl").read_bytes()
        monkeypatch.setenv("RECORD", "missing")
        assert await judged("held", "new") == ["said", "said"]
        assert sent == [0.0, 0.0], "the held call is replayed and the new one sent once"
        assert Path("judge.jsonl").read_bytes().startswith(held)

        with pytest.raises(RecordingRefused, match="at temperature 0.0, and this client asks for temperature 0.7"):
            await judged("another", temperature=0.7)
        assert sent == [0.0, 0.0]

        monkeypatch.delenv("RECORD")
        assert await judged("held", "new") == ["said", "said"]
        assert sent == [0.0, 0.0]


def test_a_recording_refused_while_the_file_loads_is_a_refusal_too(capsys: pytest.CaptureFixture[str]) -> None:
    Path("judged.py").write_text(JUDGED, encoding="utf-8")
    Path("judge.jsonl").write_text("not a recorded call\n", encoding="utf-8")
    assert main(["judged.py"]) == EXIT_REFUSED
    said = capsys.readouterr().err
    assert "Traceback" not in said and "line 1 is not a recorded call" in said


#: An eval whose runner catches everything its model call raises.
CATCHING = """\
import asyncio

from threetears.evals import Eval, Model

model = Model("scripted/candidate", recording="candidate.jsonl")


{function}
    try:
        return {call}
    except Exception:
        {caught}


catching = Eval([{{"q": "one", "label": "one"}}], answer, ["label"], k=1)
"""


@pytest.mark.parametrize(
    ("function", "call", "caught"),
    [
        ("async def answer(case):", 'await model.text(case["q"])', 'return case["q"]'),
        ("async def answer(case):", 'await model.text(case["q"])', 'raise RuntimeError("no answer")'),
        ("def answer(case):", 'asyncio.run(model.text(case["q"]))', 'return case["q"]'),
    ],
    ids=["answers-anyway", "raises-its-own", "in-a-worker-thread"],
)
def test_a_miss_the_runner_catches_still_fails_the_run_naming_the_call(
    function: str, call: str, caught: str, capsys: pytest.CaptureFixture[str]
) -> None:
    asyncio.run(record_model(Path("candidate.jsonl"), "scripted/candidate", ["another question"], lambda _: "x"))
    Path("catching.py").write_text(CATCHING.format(function=function, call=call, caught=caught), encoding="utf-8")

    assert main(["catching.py"]) == EXIT_RUN_DID_NOT_COMPLETE

    said = capsys.readouterr().out
    assert "no call is recorded for the prompt 'one'" in said and "RECORD=missing" in said
    assert "passed" not in said


#: An eval whose runner replays something other than a completion, and catches everything that raises.
CATCHING_OTHER = """\
from threetears.evals import Eval
from threetears.evals.testing import RecordedTurns, RecordedWebSearch

{built}


async def answer(case):
    try:
        {call}
    except Exception:
        pass
    return case["q"]


catching = Eval([{{"q": "one", "label": "one"}}], answer, ["label"], k=1)
"""

#: One recorded search, of a query the runner does not make.
SEARCHED = '{"format": 1, "identity": "scripted", "query": "another", "pages": []}\n'

#: The turns of a session, asked of a recording that holds none.
SESSION = 'turns = RecordedTurns.replay("held.jsonl").turn_session("writer", snapshot="s1")'


@pytest.mark.parametrize(
    ("held", "built", "call", "named"),
    [
        (
            SEARCHED,
            'web = RecordedWebSearch.replay(__import__("pathlib").Path("held.jsonl"))',
            'await web.search(case["q"])',
            "it holds no search 'one'",
        ),
        ("", SESSION, 'await turns.turn(system="", messages=[], tools=[], max_tokens=1)', "its turn 1 was asked"),
        (
            "",
            SESSION,
            'turns.turn_price_ceiling(system="", messages=[], tools=[], max_tokens=1)',
            "no price ceiling for its turn 1",
        ),
    ],
    ids=["web-search", "tool-turn", "turn-ceiling"],
)
def test_a_search_or_turn_miss_the_runner_catches_fails_the_run_too(
    held: str, built: str, call: str, named: str, capsys: pytest.CaptureFixture[str]
) -> None:
    Path("held.jsonl").write_text(held, encoding="utf-8")
    Path("catching.py").write_text(CATCHING_OTHER.format(built=built, call=call), encoding="utf-8")

    assert main(["catching.py"]) == EXIT_RUN_DID_NOT_COMPLETE

    said = capsys.readouterr().out
    assert named in said and "passed" not in said


#: An eval whose live model is refused by its provider, and whose runner answers anyway.
PROVIDER_DOWN = """\
import httpx

from threetears.evals import Eval, Model
from threetears.evals.providers import Catalogue


def respond(request):
    if request.method == "GET":
        return httpx.Response(200, json={"data": []})
    return httpx.Response(400, json={"error": {"message": "bad request"}})


http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
model = Model("scripted/candidate", api_key="scripted", http=http, catalogue=Catalogue(http=http))


async def answer(case):
    try:
        return await model.text(case["q"])
    except Exception:
        return case["q"]


catching = Eval([{"q": "one", "label": "one"}], answer, ["label"], k=1)
"""


def test_a_provider_error_the_runner_catches_is_the_runner_s_to_answer(capsys: pytest.CaptureFixture[str]) -> None:
    Path("catching.py").write_text(PROVIDER_DOWN, encoding="utf-8")
    assert main(["catching.py"]) == EXIT_OK
    assert "1 of 1" in capsys.readouterr().out
