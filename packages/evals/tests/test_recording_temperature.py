"""A recording holds one model at one temperature, and a client asking for another is refused before it costs anything.

Each test runs an eval file through the file door. Its provider is a scripted transport in the file that notes the
temperature of every request it is sent, so what a run sent is counted and nothing leaves the process.
"""

from __future__ import annotations

import asyncio
import json
import sys
from pathlib import Path

import httpx
import pytest

from threetears.evals.kernel import RECORD_ENV
from threetears.evals.providers import Catalogue, Clients, Model
from threetears.evals.quick import EXIT_OK, EXIT_RUN_DID_NOT_COMPLETE
from threetears.evals.quick.files import main
from threetears.evals.testing import RecordingRefused

#: An eval whose runner asks a model on a recording, at the temperature ``TEMPERATURE`` names (none when unset), of the
#: cases ``CASES`` names. The model answers each question with the question, which is its label.
TEMPERED = """\
import json
import os
from pathlib import Path

import httpx

from threetears.evals import Eval, Model
from threetears.evals.providers import Catalogue

SENT = Path(__file__).with_name("sent.txt")


def respond(request):
    if request.method == "GET":
        return httpx.Response(200, json={{"data": []}})
    body = json.loads(request.content)
    with SENT.open("a") as sent:
        sent.write(f"{{body.get('temperature')}}\\n")
    asked = next(message["content"] for message in body["messages"] if message["role"] == "user")
    return httpx.Response(
        200,
        json={{
            "model": "scripted/candidate",
            "choices": [{{"index": 0, "message": {{"role": "assistant", "content": asked}}, "finish_reason": "stop"}}],
            "usage": {{"prompt_tokens": 40, "completion_tokens": 12, "cost": 0.00001, "is_byok": False}},
        }},
    )


http = httpx.AsyncClient(transport=httpx.MockTransport(respond))
stated = os.environ.get("TEMPERATURE")
model = Model(
    "scripted/candidate",
    api_key="scripted",
    recording="candidate.jsonl",
    http=http,
    catalogue=Catalogue(http=http),
    temperature=None if stated is None else float(stated),
)


async def answer(case):
    {body}


tempered = Eval([{{"q": q, "label": q}} for q in os.environ["CASES"].split(",")], answer, ["label"], k=1)
"""

ASKS = 'return await model.text(case["q"])'
CATCHES = """try:
        return await model.text(case["q"])
    except Exception:
        return case["q"]"""


@pytest.fixture(autouse=True)
def _working_directory(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.chdir(tmp_path)
    # Loading a Python file puts its directory on sys.path for the process; the test's process gets its own back.
    monkeypatch.setattr(sys, "path", [*sys.path])
    for name in (RECORD_ENV, "TEMPERATURE"):
        monkeypatch.delenv(name, raising=False)
    monkeypatch.setenv("CASES", "one")


def _sent() -> list[str]:
    """The temperature of each request that reached the provider since the last count, as the request carried it."""
    sent = Path("sent.txt")
    temperatures = sent.read_text().splitlines() if sent.exists() else []
    sent.unlink(missing_ok=True)
    return temperatures


def _recorded_at(temperature: str | None, monkeypatch: pytest.MonkeyPatch, body: str = ASKS) -> bytes:
    """Write the eval file and record its one case at ``temperature``; the recording's bytes."""
    Path("tempered.py").write_text(TEMPERED.format(body=body), encoding="utf-8")
    if temperature is not None:
        monkeypatch.setenv("TEMPERATURE", temperature)
    assert main(["tempered.py"]) == EXIT_OK
    assert _sent() == [str(None if temperature is None else float(temperature))]
    monkeypatch.delenv("TEMPERATURE", raising=False)
    return Path("candidate.jsonl").read_bytes()


@pytest.mark.parametrize("body", [ASKS, CATCHES], ids=["raises", "runner-catches-it"])
def test_a_replay_refuses_a_client_asking_for_another_temperature(
    body: str, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flips if a call recorded at 0.7 is served to a model built at 0.2 and scored as the 0.2 model's, or if a runner
    that catches the refusal turns it into an answer."""
    held = _recorded_at("0.7", monkeypatch, body)
    capsys.readouterr()

    monkeypatch.setenv("TEMPERATURE", "0.2")
    assert main(["tempered.py"]) == EXIT_RUN_DID_NOT_COMPLETE

    said = capsys.readouterr().out
    assert "it holds calls sent at temperature 0.7, and this client asks for temperature 0.2" in said
    assert "build the client at temperature 0.7, or record it into a file of its own" in said
    assert "passed" not in said
    assert _sent() == []
    assert Path("candidate.jsonl").read_bytes() == held


def test_recording_what_is_missing_refuses_another_temperature_before_it_sends(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flips if ``THREETEARS_EVALS_RECORD=missing`` serves the held call across temperatures, or sends the call the file lacks, is
    billed for it, and only then refuses it."""
    held = _recorded_at("0.7", monkeypatch)
    capsys.readouterr()

    monkeypatch.setenv("TEMPERATURE", "0.2")
    monkeypatch.setenv(RECORD_ENV, "missing")
    monkeypatch.setenv("CASES", "one,two")
    assert main(["tempered.py"]) == EXIT_RUN_DID_NOT_COMPLETE

    assert "this client asks for temperature 0.2" in capsys.readouterr().out
    assert _sent() == [], "neither the held call nor the missing one reaches the provider"
    assert Path("candidate.jsonl").read_bytes() == held


def test_a_client_naming_no_temperature_replays_a_recording_sent_at_one_and_sends_nothing_it_could_not_keep(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """Flips if a model built with no temperature stops replaying a recording made at one (it is held to the file),
    or if, recording what is missing, it sends a call whose answer the file would refuse once paid for."""
    held = _recorded_at("0.7", monkeypatch)

    assert main(["tempered.py"]) == EXIT_OK
    assert _sent() == []
    capsys.readouterr()

    monkeypatch.setenv(RECORD_ENV, "missing")
    monkeypatch.setenv("CASES", "one,two")
    assert main(["tempered.py"]) == EXIT_RUN_DID_NOT_COMPLETE

    said = capsys.readouterr().out
    assert "it holds calls sent at temperature 0.7, and this client names no temperature" in said
    assert _sent() == []
    assert Path("candidate.jsonl").read_bytes() == held


def test_a_call_billed_and_then_refused_by_the_recording_is_in_the_run_s_spend(
    monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """A file sent no temperature takes a client asking for one only by sending: the answer reports 0.2, the file
    refuses it, and the call was paid for. Flips if that call is missing from the run's spend, which then reads as the
    one replayed call's alone."""
    held = _recorded_at(None, monkeypatch)
    capsys.readouterr()

    monkeypatch.setenv("TEMPERATURE", "0.2")
    monkeypatch.setenv(RECORD_ENV, "missing")
    monkeypatch.setenv("CASES", "one,two")
    assert main(["tempered.py"]) == EXIT_RUN_DID_NOT_COMPLETE

    said = capsys.readouterr().out
    assert "this call was answered by 'scripted/candidate' at 0.2" in said
    assert "total spend: under $0.01" in said, "the replayed call's recorded cost and the refused call's"
    assert _sent() == ["0.2"]
    assert Path("candidate.jsonl").read_bytes() == held


@pytest.mark.parametrize("template_states", [None, 0.3], ids=["states-none", "states-its-own"])
def test_a_role_s_template_completes_the_recording_its_factory_made_at_the_engine_s_temperature(
    template_states: float | None, monkeypatch: pytest.MonkeyPatch
) -> None:
    """The model a role is given as sends nothing: the ones built from it do, at the temperature the engine asks for.
    Flips if the template is refused for the temperature it states or lacks, or if a derived client at another
    temperature than the file's is served or sent."""
    sent: list[float | None] = []

    def respond(request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        body = json.loads(request.content)
        sent.append(body.get("temperature"))
        asked = next(message["content"] for message in body["messages"] if message["role"] == "user")
        return httpx.Response(
            200,
            json={
                "model": "scripted/judge",
                "choices": [{"index": 0, "message": {"role": "assistant", "content": asked}, "finish_reason": "stop"}],
                "usage": {"prompt_tokens": 40, "completion_tokens": 12, "cost": 0.00001, "is_byok": False},
            },
        )

    async def judged(*asked: str, temperature: float) -> list[str]:
        async with httpx.AsyncClient(transport=httpx.MockTransport(respond)) as http:
            template = Model(
                "scripted/judge",
                api_key="scripted",
                recording="judge.jsonl",
                http=http,
                catalogue=Catalogue(http=http),
                temperature=template_states,
            )
            client = Clients(judge=template)("judge", None, temperature=temperature)
            return [(await client.generate(system="", user=prompt)).content for prompt in asked]

    assert asyncio.run(judged("held", temperature=0.0)) == ["held"]
    assert sent == [0.0]

    monkeypatch.setenv(RECORD_ENV, "missing")
    assert asyncio.run(judged("held", "lacked", temperature=0.0)) == ["held", "lacked"]
    assert sent == [0.0, 0.0], "only the call the file lacked is sent, at the engine's temperature"

    with pytest.raises(RecordingRefused, match="sent at temperature 0.0, and this client asks for temperature 0.7"):
        asyncio.run(judged("held", temperature=0.7))
    assert sent == [0.0, 0.0]
