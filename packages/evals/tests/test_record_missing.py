"""A recording made before a release added a call: refused through the file door by name, then completed.

The recording here holds what a judge's answers were graded by and nothing for its examples, as one made before a
release graded ``Judge(examples=...)`` inside the run holds. The provider is a scripted transport in the eval file,
which notes each request it is sent, so what a run sent is counted and nothing leaves the process.
"""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

from threetears.evals.quick import EXIT_OK, EXIT_REFUSED
from threetears.evals.quick.files import main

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


def test_a_recording_refused_while_the_file_loads_is_a_refusal_too(capsys: pytest.CaptureFixture[str]) -> None:
    Path("judged.py").write_text(JUDGED, encoding="utf-8")
    Path("judge.jsonl").write_text("not a recorded call\n", encoding="utf-8")
    assert main(["judged.py"]) == EXIT_REFUSED
    said = capsys.readouterr().err
    assert "Traceback" not in said and "line 1 is not a recorded call" in said
