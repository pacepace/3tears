"""A comparison run again after an edit never gives the old version's result as the new one's.

Someone iterating on a prompt edits it and runs the same command again. Known by its name alone, the edited arm looked
like the arm that ran: no call was made and the old prompt's "switch to v2" printed again, or, with cases added, the two
prompts' answers were pooled. Held here:

- where the package holds what an arm is (``Model.prompt``, a ``Log``, a judge's model), an edit starts a new comparison,
  which runs every case on every arm and says what changed;
- where it cannot know (a plain function), a change it can see opens the print and both pages, and one it cannot is not
  claimed either way;
- nothing is said where nothing changed: a comment, a reformatting, a counter a runner keeps;
- a comparison stored before runs recorded their arms is read as neither changed nor the same;
- no gate passes on results about code that changed since, through any door, and one that cannot know says so;
- nothing a process holds (a key, the hour, what an object came to hold) is ever called an edit, nor is it digested;
- what a runner was built with is read as it is written, however it is written, and where it cannot be found that is said;
- reading it costs a run one look at the caller's own modules, a file is parsed once while its text stands, and nothing a
  library loads when first used is loaded by it.
"""

from __future__ import annotations

import ast
import asyncio
import functools
import importlib.util
import json
import operator
import os
import sys
from collections.abc import Callable, Mapping
from pathlib import Path
from types import CodeType, ModuleType
from typing import Any

import httpx
import pytest
from pydantic import BaseModel

from packages.evals.tests.off_loop import off_loop
from threetears.evals import Eval, Judge, Log, Result, World
from threetears.evals.analysis import campaign_report_html
from threetears.evals.analysis.report.blocks import DisclosureBlock
from threetears.evals.providers import Model
from threetears.evals.quick import EXIT_GATE_FAILED, EXIT_OK, run_cli
from threetears.evals.quick.files import main
from threetears.evals.quick.ran import record_of
from threetears.evals.quick.source import ITSELF, pieces_moved, pieces_unread
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.run import list_runs
from threetears.evals.storage import InMemoryDocumentStore

CASES = [{"id": f"c{n}", "n": n} for n in range(6)]


class Provider:
    """An offline provider: it answers ``yes`` (or a schema's every field), and counts and keeps what it was sent."""

    def __init__(self) -> None:
        self.sent: list[str] = []

    def __call__(self, request: httpx.Request) -> httpx.Response:
        if request.method == "GET":
            return httpx.Response(200, json={"data": []})
        body = json.loads(request.content)
        self.sent.append(body["messages"][-1]["content"])
        asked = body.get("response_format", {}).get("json_schema", {}).get("schema", {}).get("properties")
        said = (
            "yes"
            if asked is None
            else json.dumps({k: "yes" if v.get("type") == "string" else 1 for k, v in asked.items()})
        )
        reply = {
            "model": "x/y",
            "choices": [{"index": 0, "message": {"role": "assistant", "content": said}, "finish_reason": "stop"}],
            "usage": {"prompt_tokens": 4, "completion_tokens": 1, "cost": 0.00001},
        }
        return httpx.Response(200, json=reply)

    def model(self, id: str = "x/y", **settings: Any) -> Model:
        return Model(id, api_key="unused", transport=httpx.MockTransport(self), **settings)


class Reply(BaseModel):
    text: str


class Longer(BaseModel):
    text: str
    why: str


def right(case: Mapping[str, Any], out: Any) -> bool:
    """Whether the answer is yes."""
    return (out if isinstance(out, str) else out.text) == "yes"


async def _run(
    store: InMemoryDocumentStore, arms: Mapping[str, Any], grader: Any = right, cases: Any = CASES
) -> Result:
    return await Eval(cases, arms, grader, k=1, name="edits", question="Is v2 better?").run(store=store, scope="s")


def _how_it_ran(result: Result) -> str:
    (line,) = [line for line in result.disclosures if line.startswith(("Continues the comparison", "A new comparison"))]
    return line


def _forget_what_ran(store: InMemoryDocumentStore, result: Result) -> None:
    """Store every run as one stored before runs recorded what they ran."""

    def rewrite() -> None:
        for listed in list_runs(result.host, "s"):
            run = result.host.storage.load_eval_run(listed.id, "s")
            assert run is not None and "ran" in run.host_payload
            payload = {key: held for key, held in run.host_payload.items() if key != "ran"}
            result.host.storage.save_eval_run(run.model_copy(update={"host_payload": payload}))

    off_loop(rewrite)


# --- what the package holds -------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    ("edit", "changed"),
    [
        (lambda p: p.model().prompt("Answer every message: {n}", system="Be brief."), "v2's prompt"),
        (lambda p: p.model().prompt("Answer: {n}", system="Be long."), "v2's system message"),
        (lambda p: p.model().prompt("Answer: {n}", Reply, system="Be brief."), "v2's answer schema"),
        (lambda p: p.model("x/z").prompt("Answer: {n}", system="Be brief."), "v2's model"),
        (lambda p: p.model(temperature=0.5).prompt("Answer: {n}", system="Be brief."), "v2's model settings"),
        (
            lambda p: p.model(effort="low").prompt("Say: {n}", system="Be brief."),
            "v2's prompt and model settings",
        ),
    ],
    ids=["template", "system", "schema", "model", "settings", "two"],
)
async def test_an_edited_prompt_runs_every_case_again_and_says_what_changed(
    edit: Callable[[Provider], Any], changed: str
) -> None:
    """The audit's fault: v2 edited and run again made no call and printed v2's old advice."""
    store, provider = InMemoryDocumentStore(), Provider()
    v1 = provider.model().prompt("Reply: {n}")
    await _run(store, {"v1": v1, "v2": provider.model().prompt("Answer: {n}", system="Be brief.")})
    assert len(provider.sent) == 12

    again = await _run(store, {"v1": v1, "v2": edit(provider)})
    assert len(provider.sent) == 24, "every case on both arms: the control's answers were seen before the edit"
    assert _how_it_ran(again) == (
        f"A new comparison: {changed} changed since the comparison run before under this name, so every case ran and "
        "the earlier readings are not continued."
    )
    assert {arm: summary.n_results for arm, summary in again.arms.items()} == {"v1": 6, "v2": 6}
    assert again.changed_since is None


async def test_the_same_prompt_built_again_continues_and_an_edit_with_cases_added_pools_nothing() -> None:
    store, provider = InMemoryDocumentStore(), Provider()

    def arms(v2: str) -> dict[str, Any]:
        # Built anew each time, as a file run again builds them, over another key and transport.
        return {"v1": provider.model().prompt("Reply: {n}"), "v2": provider.model().prompt(v2, Longer)}

    await _run(store, arms("Answer: {n}"), cases=CASES[:4])
    assert _how_it_ran(await _run(store, arms("Answer: {n}"), cases=CASES[:4])).startswith("Continues")
    assert len(provider.sent) == 8
    grown = await _run(store, arms("Answer better: {n}"))
    assert _how_it_ran(grown).startswith("A new comparison: v2's prompt changed")
    assert len(provider.sent) == 8 + 12 and grown.arms["v2"].n_results == 6


async def test_the_page_shows_what_each_version_was_sent() -> None:
    store, provider = InMemoryDocumentStore(), Provider()
    arms = {
        "v1": provider.model().prompt("Reply: {n}"),
        "v2": provider.model().prompt("Answer <b>well</b>: {n}", system="Be brief."),
    }
    page = campaign_report_html((await _run(store, arms)).page)
    assert (
        "What each version was sent" in page and "Answer &lt;b&gt;well&lt;/b&gt;: {n}" in page and "Be brief." in page
    )


async def test_a_judge_asked_at_other_settings_is_another_judge() -> None:
    store, provider = InMemoryDocumentStore(), Provider()
    arms = {"v1": provider.model().prompt("Reply: {n}"), "v2": provider.model().prompt("Answer: {n}")}

    def judge(**settings: Any) -> Judge:
        return Judge(provider.model("j/j", **settings), {"kind": "Is it kind?"})

    await _run(store, arms, judge(effort="low"))
    assert _how_it_ran(await _run(store, arms, judge(effort="low"))).startswith("Continues")
    assert "the judge's model settings changed" in _how_it_ran(await _run(store, arms, judge(effort="high")))


async def test_a_log_whose_graded_outputs_moved_is_graded_afresh_and_one_only_extended_continues(
    tmp_path: Path,
) -> None:
    store = InMemoryDocumentStore()

    def log(name: str, outputs: list[str]) -> Log:
        path = tmp_path / f"{name}.jsonl"
        lines = [json.dumps({"id": f"c{n}", "output": out, "served_model": "m"}) for n, out in enumerate(outputs)]
        path.write_text("\n".join(lines), encoding="utf-8")
        return Log(path)

    v1 = log("v1", ["yes"] * 6)
    await _run(store, {"v1": v1, "v2": log("v2", ["no"] * 4)}, cases=CASES[:4])
    # Two outputs logged for two cases added: the four graded before are as they were.
    extended = await _run(store, {"v1": v1, "v2": log("v2", ["no"] * 6)})
    assert _how_it_ran(extended).startswith("Continues") and extended.arms["v2"].n_results == 6
    remade = await _run(store, {"v1": v1, "v2": log("v2", ["yes"] * 6)})
    assert _how_it_ran(remade).startswith("A new comparison: v2's logged outputs changed")
    assert all(result.answer == "yes" for result in remade.results("v2"))


# --- what it cannot be sure of ----------------------------------------------------------------------------------------

SOURCE = '''
PROMPT = "Answer: "
STYLES = {"short": "in a word"}


def fill(case):
    return PROMPT + STYLES["short"] + str(case["n"])


async def answer(case):
    """Answer one case."""
    return "yes" if fill(case) else "no"


def right(case, out) -> bool:
    return out == "yes"
'''


def _written(folder: Path, name: str, source: str) -> ModuleType:
    """A file as its author would run it: written, then imported."""
    path = folder / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(name, path)
    assert spec is not None and spec.loader is not None
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def steady(case: Mapping[str, Any]) -> str:
    return "yes"


@pytest.mark.parametrize(
    ("was", "now", "said"),
    [
        ('"yes" if fill(case) else "no"', '"no" if fill(case) else "yes"', "v2's code"),
        ('PROMPT = "Answer: "', 'PROMPT = "Answer everyone: "', "v2's code (PROMPT)"),
        ('"in a word"', '"at length"', "v2's code (STYLES)"),
        ('+ str(case["n"])', '+ repr(case["n"])', "v2's code (fill)"),
        ('return out == "yes"', 'return out != "yes"', "the grader right's code"),
    ],
    ids=["itself", "a-constant", "a-table", "a-helper", "the-grader"],
)
async def test_a_function_whose_code_changed_opens_the_print_and_the_pages_with_it(
    tmp_path: Path, was: str, now: str, said: str
) -> None:
    store = InMemoryDocumentStore()
    before, after = _written(tmp_path, "before", SOURCE), _written(tmp_path, "after", SOURCE.replace(was, now))
    await _run(store, {"v1": steady, "v2": before.answer}, before.right, CASES[:4])

    again = await _run(store, {"v1": steady, "v2": after.answer}, after.right, CASES[:4])
    line = (
        f"{said} changed after these 4 cases ran, and they were not run or graded again: the advice and every figure "
        "here are about the code as it was. To test it as it is now, give the eval a new name (name=)."
    )
    assert again.changed_since == line
    assert str(again).splitlines()[0] == f"edits: {line}"
    assert again.render(full=True).startswith(f"edits: {line}")
    for opening in (again.page.blocks[0], again.report.blocks[0]):
        assert isinstance(opening, DisclosureBlock) and opening.text == line
    assert 'class="flag report-caveat" id="changed-since"' in campaign_report_html(again.page)

    grown = await _run(store, {"v1": steady, "v2": after.answer}, after.right)
    assert grown.changed_since is not None
    assert f"{said} changed after 4 of these 6 cases ran" in grown.changed_since
    assert "as it was and as it is now, together" in grown.changed_since
    # Nothing changed since the last launch, and the four cases it ran before are still the old code's.
    assert (await _run(store, {"v1": steady, "v2": after.answer}, after.right)).changed_since == grown.changed_since


async def test_nothing_is_said_where_nothing_changed(tmp_path: Path) -> None:
    """Comments, layout and where the code stands move nothing, and nor does a counter a runner keeps between runs."""
    store = InMemoryDocumentStore()
    laid_out = SOURCE.replace("def fill(case):", "# How a case is written.\n\n\ndef fill(\n    case,\n):").replace(
        'PROMPT = "Answer: "', "PROMPT = 'Answer: '  # the prompt"
    )
    before, after = _written(tmp_path, "before", SOURCE), _written(tmp_path, "after", laid_out)
    calls: list[int] = []
    count = 0

    async def counting(case: Mapping[str, Any]) -> str:
        nonlocal count
        count += 1
        calls.append(case["n"])
        return "yes"

    await _run(store, {"v1": counting, "v2": before.answer}, before.right)
    again = await _run(store, {"v1": counting, "v2": after.answer}, after.right)
    assert count == 6 and _how_it_ran(again).startswith("Continues") and again.changed_since is None
    assert str(again).startswith("edits: Advice: ")


def test_a_functions_code_is_read_as_far_as_it_was_built() -> None:
    """A factory's argument, a partial's, and a model it asks are pieces; what it imports, and what it may change as it
    runs, are not; and one with no source at all is not known, never unchanged."""

    def factory(prompt: str, seen: list[str]) -> Callable[[Mapping[str, Any]], str]:
        def run(case: Mapping[str, Any]) -> str:
            seen.append(prompt)
            return json.dumps(prompt)

        return run

    one, other = record_of(factory("a", []))["code"], record_of(factory("b", ["grown"]))["code"]
    assert set(one) == {ITSELF, "prompt", "seen"} == set(other) and one[ITSELF] == other[ITSELF]
    assert pieces_moved(one, other) == ["prompt", "seen"], "a list by what is written in the call, not what it comes to"

    def ask(case: Mapping[str, Any], prompt: str) -> str:
        return prompt

    assert set(record_of(functools.partial(ask, prompt="a"))["code"]) == {ITSELF, "prompt"}
    model = Provider().model()

    async def asks(case: Mapping[str, Any]) -> str:
        return await model.text("x")

    assert set(record_of(asks)["code"]) == {ITSELF, "model"}
    assert record_of(len) == {"code": None}
    typed: dict[str, Any] = {}
    exec("def run(case, prompt='a'):\n    return prompt", typed)  # as at a prompt: no file holds its source
    assert record_of(functools.partial(typed["run"], prompt="a")) == {"code": None}


# --- stored before runs recorded it -----------------------------------------------------------------------------------


def test_what_a_model_was_asked_never_records_a_credential_its_address_carries() -> None:
    # prawduct:allow prawduct/credential-shape -- made-up credentials on a reserved example host; the test asserts none is recorded
    def recorded(path: str) -> str:
        address = f"https://user:hunter2@llm.example:8443{path}?api_key=hunter3"
        return json.dumps(record_of(Model("a-model", base_url=address, api_key="hunter4")))

    one, other = recorded("/v1/sk-hunter5/chat"), recorded("/v1/sk-hunter6/chat")
    assert "https://llm.example:8443" in one
    assert "hunter" not in one and "user" not in one and "/v1" not in one
    assert one != other, "another path is another address"
    assert one == recorded("/v1/sk-hunter5/chat/")


async def test_an_earlier_comparison_that_recorded_nothing_never_joins_a_prompt() -> None:
    store, provider = InMemoryDocumentStore(), Provider()
    arms = {"v1": provider.model().prompt("Reply: {n}"), "v2": provider.model().prompt("Answer: {n}")}
    _forget_what_ran(store, await _run(store, arms))
    again = await _run(store, arms)
    assert len(provider.sent) == 24
    assert _how_it_ran(again) == (
        "A new comparison: the one run before under this name did not record the content of v1 and v2, so nothing shows "
        "it is unchanged; every case ran and the earlier readings are not continued."
    )
    assert _how_it_ran(await _run(store, arms)).startswith("Continues"), "once, and never again"


async def test_an_earlier_comparison_that_recorded_nothing_says_a_functions_code_is_not_known() -> None:
    store = InMemoryDocumentStore()

    async def v2(case: Mapping[str, Any]) -> str:
        return "yes"

    _forget_what_ran(store, await _run(store, {"v1": steady, "v2": v2}))
    again = await _run(store, {"v1": steady, "v2": v2})
    assert _how_it_ran(again).startswith("Continues")
    assert str(again).startswith(
        "edits: Whether the code of v1, v2 and the grader right changed since these cases ran is not known: "
    )


def _as_read_before(store: InMemoryDocumentStore, result: Result) -> None:
    """Store every run as one whose code an earlier version read, by its own rules and with no word of them."""

    def rewrite() -> None:
        for listed in list_runs(result.host, "s"):
            run = result.host.storage.load_eval_run(listed.id, "s")
            assert run is not None
            ran = {key: held for key, held in run.host_payload["ran"].items() if key != "read_as"}
            for record in (ran["runner"], *ran["graded_by"].values()):
                for part in ("code", "shown"):
                    if part in record:
                        record[part] = {ITSELF: "0" * 16, "prompt": f"built with {'1' * 16}"}
            result.host.storage.save_eval_run(run.model_copy(update={"host_payload": {**run.host_payload, "ran": ran}}))

    off_loop(rewrite)


async def test_code_an_earlier_version_read_by_other_rules_is_not_known_and_never_an_edit() -> None:
    store, provider = InMemoryDocumentStore(), Provider()
    judge = Judge(provider.model("j/j"), {"kind": "Is it kind?"}, case_material=_policy)
    arms = {"v1": provider.model().prompt("Reply: {n}"), "v2": steady}
    _as_read_before(store, await _run(store, arms, judge))
    asked = len(provider.sent)
    again = await _run(store, arms, judge)
    assert _how_it_ran(again).startswith("Continues") and len(provider.sent) == asked, "a prompt is known all the same"
    assert again.code_since is not None and again.code_since.state == "not_known"
    assert again.code_since.said.startswith("Whether the code of v2 and the judge's case_material changed since these")


# --- the gate ---------------------------------------------------------------------------------------------------------

#: An eval file whose v2 is right on every case where v1 is right on none.
GATED = """
from threetears.evals import Eval

CASES = [{"id": f"c{n}", "n": n} for n in range(30)]


async def v1(case):
    return "no"


async def v2(case):
    return "yes"


def right(case, out) -> bool:
    return out == "yes"


gated = Eval(CASES, {"v1": v1, "v2": v2}, right, k=1, name="gated", question="Is v2 better?")
"""

MANY = [{"id": f"c{n}", "n": n} for n in range(30)]


def _gate_from_the_store(result: Result, *extra: str) -> int:
    """``python -m threetears.evals gate`` over the campaign ``result`` was filed as."""
    return run_cli(["gate", result.campaign_id, "--scope", "s", *extra], host_factory=lambda: result.host)


@pytest.mark.parametrize("graded_again", [False, True], ids=["nothing-ran", "cases-added"])
async def test_no_gate_passes_on_results_about_code_that_changed_since(
    tmp_path: Path, capsys: pytest.CaptureFixture[str], graded_again: bool
) -> None:
    """The review's fault: v2, proven better, was edited to be wrong everywhere, and its build stayed green."""
    store = InMemoryDocumentStore()
    before = _written(tmp_path, "before", GATED)
    after = _written(tmp_path, "after", GATED.replace('return "yes"', 'return "no"'))
    first = MANY[:28] if graded_again else MANY
    ran = await _run(store, {"v1": before.v1, "v2": before.v2}, before.right, first)
    assert ran.gate().passed and ran.exit_code() == 0 and off_loop(_gate_from_the_store, ran) == EXIT_OK
    capsys.readouterr()

    again = await _run(store, {"v1": after.v1, "v2": after.v2}, after.right, MANY)
    assert again.code_since is not None and again.code_since.state == "changed"
    gate = again.gate()
    assert (gate.outcome, gate.failed, gate.passed) == ("failed", True, False)
    assert not gate.failures, "no verdict fails it: they are the old code's"
    opening = gate.render().splitlines()[0]
    assert opening == f"gate FAILED: {again.changed_since}"
    assert "code as it was" in opening and "give the eval a new name (name=)" in opening
    # Whatever it is asked to fail on, and whichever reading it reads.
    assert again.gate(["breached"]).failed and again.gate(readings=["right"]).failed
    assert again.exit_code() == EXIT_GATE_FAILED
    assert again.why_failed() == f"The gate failed: {again.changed_since}"
    # The stored campaign holds it, so the gate over it fails too, and so does the same comparison read against another arm.
    assert off_loop(_gate_from_the_store, again, "--fail-on", "breached") == EXIT_GATE_FAILED
    assert capsys.readouterr().out.startswith(f"gate FAILED: {again.changed_since}")
    turned = await again.against("v2")
    assert turned.gate().failed and off_loop(_gate_from_the_store, turned) == EXIT_GATE_FAILED

    anew = await Eval(
        MANY, {"v1": after.v1, "v2": after.v2}, after.right, k=1, name="anew", question="Is v2 better?"
    ).run(store=store, scope="s")
    assert anew.code_since is None and not anew.gate().code_changed, "under a new name the code as it is runs"


def test_an_eval_file_whose_code_changed_since_exits_4_and_says_what_to_do(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    file = tmp_path / "gated.py"
    file.write_text(GATED, encoding="utf-8")
    assert main([str(file)]) == EXIT_OK
    file.write_text(GATED.replace('return "yes"', 'return "no"'), encoding="utf-8")
    capsys.readouterr()
    assert main([str(file)]) == EXIT_GATE_FAILED
    (line,) = [line for line in capsys.readouterr().out.splitlines() if line.startswith("exit 4: ")]
    assert line.startswith("exit 4: The gate failed: v2's code changed after these 30 cases ran")
    assert line.endswith("To test it as it is now, give the eval a new name (name=).")


BUILT = GATED.replace(
    """async def v2(case):
    return "yes"
""",
    """TONE = "polite"


def build(prompt):
    async def run(case):
        return "yes" if "carefully" in prompt else "no"

    return run


v2 = build(f"Answer carefully. Be {TONE}.")
""",
)


@pytest.mark.parametrize(
    "written",
    ['f"Answer carefully. Be {TONE}."', '"Answer carefully. Be {}.".format(TONE)'],
    ids=["f-string", "format"],
)
def test_an_edited_prompt_a_factory_was_given_never_passes_the_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str], written: str
) -> None:
    """The build stayed green, and said to switch to v2, on the answers of the prompt before the edit."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    source = BUILT.replace('f"Answer carefully. Be {TONE}."', written)
    file = tmp_path / "gated.py"
    file.write_text(source, encoding="utf-8")
    assert main([str(file)]) == EXIT_OK
    assert main([str(file)]) == EXIT_OK, "nothing was edited"
    assert "changed since these cases ran" not in (said := capsys.readouterr().out) and "code changed" not in said
    file.write_text(source.replace("carefully. ", "carelessly. "), encoding="utf-8")
    assert main([str(file)]) == EXIT_GATE_FAILED
    assert "exit 4: The gate failed: v2's code (prompt) changed after these 30 cases ran" in capsys.readouterr().out


async def test_a_gate_that_cannot_know_whether_the_code_changed_reads_the_verdicts_and_says_so(
    tmp_path: Path, capsys: pytest.CaptureFixture[str]
) -> None:
    store, module = InMemoryDocumentStore(), _written(tmp_path, "gated", GATED)
    arms = {"v1": module.v1, "v2": module.v2}
    _forget_what_ran(store, await _run(store, arms, module.right, MANY))
    again = await _run(store, arms, module.right, MANY)
    assert again.code_since is not None and again.code_since.state == "not_known"
    gate = again.gate()
    assert gate.passed and again.exit_code() == 0 and again.why_failed() is None
    first, second = gate.render().splitlines()
    assert first.startswith("gate passed: ") and second == f"  not known: {again.changed_since}"
    assert off_loop(_gate_from_the_store, again) == EXIT_OK
    assert f"  not known: {again.changed_since}" in capsys.readouterr().out


# --- what grades it, come or gone -------------------------------------------------------------------------------------


def _policy(case: Mapping[str, Any]) -> str:
    return "POLICY-A"


def _stricter(case: Mapping[str, Any]) -> str:
    return "POLICY-B"


@pytest.mark.parametrize(
    ("then", "now", "said"),
    [
        (_policy, None, "the judge's case_material was removed"),
        (None, _policy, "the judge's case_material was added"),
        (_policy, _stricter, "the judge's case_material's code changed"),
    ],
    ids=["removed", "added", "edited"],
)
async def test_what_a_judge_is_shown_is_the_judge_so_a_change_to_it_grades_every_case_again(
    then: Any, now: Any, said: str
) -> None:
    """As an edited rubric does: the verdicts of two judges were pooled into one rate, unsaid."""
    store, provider = InMemoryDocumentStore(), Provider()
    arms = {"v1": provider.model().prompt("Reply: {n}"), "v2": provider.model().prompt("Answer: {n}")}

    def judge(material: Any) -> Judge:
        return Judge(provider.model("j/j"), {"kind": "Is it kind?"}, case_material=material)

    await _run(store, arms, judge(then), CASES[:4])
    assert _how_it_ran(await _run(store, arms, judge(then), CASES[:4])).startswith("Continues")
    provider.sent.clear()
    again = await _run(store, arms, judge(now))
    assert _how_it_ran(again).startswith(f"A new comparison: {said} since the comparison run before")
    judged = [sent for sent in provider.sent if "# Output under review" in sent]
    assert len(provider.sent) - len(judged) == 12 and judged, "every case answered again on both arms, and judged"
    assert again.code_since is None
    shown = "POLICY-A" if now is _policy else "POLICY-B"
    assert all((shown in sent) is (now is not None) for sent in judged)


async def look_up(word: str) -> str:
    """Look a word up."""
    return word


async def spell(word: str) -> str:
    """Spell a word."""
    return word


def answered(case: Mapping[str, Any], out: Any) -> bool:
    """Whether the agent said yes."""
    return bool(out.answer == "yes")


async def test_a_tool_the_answers_come_through_that_is_added_or_removed_is_a_change() -> None:
    async def agent(case: Mapping[str, Any], tools: Any) -> str:
        return "yes"

    def arms(*tools: Any) -> dict[str, Any]:
        world = World(tools=list(tools))
        return {"v1": world(agent), "v2": world(agent)}

    store = InMemoryDocumentStore()
    await _run(store, arms(look_up), answered, CASES[:4])
    assert (await _run(store, arms(look_up), answered, CASES[:4])).code_since is None
    added = await _run(store, arms(look_up, spell), answered, CASES[:4])
    assert added.changed_since is not None and added.gate().failed
    assert added.changed_since.startswith("the tool spell was added after these 4 cases ran")
    swapped = await _run(store, arms(spell), answered, CASES[:4])
    assert swapped.changed_since is not None
    assert swapped.changed_since.startswith("the tool spell was added and the tool look_up was removed after these 4")


# --- what is no edit --------------------------------------------------------------------------------------------------


def _built_in_a_function() -> Any:
    class Agent:
        PROMPT = """
Answer the message.
Be brief.
"""

        async def __call__(self, case: Mapping[str, Any]) -> str:
            return "yes"

    return Agent()


async def test_reading_what_a_runner_is_never_stops_a_run_that_worked(tmp_path: Path) -> None:
    """A class in a function with a prompt at the margin raised IndentationError before any case ran."""
    store, runner = InMemoryDocumentStore(), _built_in_a_function()
    result = await _run(store, {"v1": steady, "v2": runner})
    assert result.arms["v2"].n_results == 6
    known = record_of(runner)["code"]
    assert known is not None and record_of(_built_in_a_function())["code"] == known

    # A file that does not parse by the time it is read: neither changed nor the same.
    source = "class Bot:\n    async def __call__(self, case):\n        return 'yes'\n\n\nasync def ask(case):\n    return 'yes'\n"
    module = _written(tmp_path, "broken", source)
    bot = module.Bot()
    assert record_of(bot)["code"] is not None and record_of(module.ask)["code"] is not None
    (tmp_path / "broken.py").write_text("class Bot:\n  def (\n", encoding="utf-8")
    assert record_of(bot) == record_of(module.ask) == {"code": None}


HELD = """
import os
from datetime import datetime

API_KEY = os.environ["HELD_KEY"]
STARTED = datetime.now().isoformat()
if os.environ.get("HELD_KEY"):
    REGION = os.environ["HELD_KEY"] + "-region"


async def v2(case):
    return "yes" if API_KEY and STARTED and REGION else "no"


def built(key):
    async def run(case):
        return "yes" if key else "no"

    return run


v3 = built(API_KEY)


class Bot:
    def __init__(self, prompt, run_id):
        self.prompt = prompt
        self.run_id = run_id
        self.last = ""

    async def answer(self, case):
        self.last = f"case {case['n']}"
        return "yes"


bot = Bot("Answer: ", STARTED)
"""


async def test_what_a_process_holds_is_never_called_changed_code(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """A key, the hour a file was imported and an object's last answer opened every rerun with a change nobody made."""
    monkeypatch.setenv("HELD_KEY", "one")
    first = _written(tmp_path, "held", HELD)
    monkeypatch.setenv("HELD_KEY", "two")
    second = _written(tmp_path, "held", HELD)
    assert first.STARTED != second.STARTED and first.API_KEY != second.API_KEY

    store = InMemoryDocumentStore()

    def arms(module: ModuleType) -> dict[str, Any]:
        return {"v1": steady, "v2": module.v2, "v3": module.v3, "bot": module.bot.answer}

    ran = await _run(store, arms(first))
    for module in (first, second):
        again = await _run(store, arms(module))
        assert _how_it_ran(again).startswith("Continues") and again.changed_since is None
        assert again.exit_code() == ran.exit_code()
    said = json.dumps([record_of(arm) for arm in arms(second).values()])
    for value in (second.API_KEY, second.STARTED, second.REGION, second.bot.last):
        assert canonical_digest(value)[:16] not in said and canonical_digest(repr(value))[:16] not in said


@pytest.mark.parametrize(
    ("was", "now", "piece"),
    [
        ('Bot("Answer: ", STARTED)', 'Bot("Reply: ", STARTED)', "prompt"),
        ('os.environ["HELD_KEY"] + "-region"', 'os.environ["HELD_KEY"] + "-zone"', "REGION"),
        ("datetime.now().isoformat()", "datetime.now().ctime()", "STARTED"),
    ],
    ids=["a-constructors-text", "a-binding-in-a-block", "a-binding"],
)
def test_an_edit_to_what_is_written_is_still_a_change(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, was: str, now: str, piece: str
) -> None:
    monkeypatch.setenv("HELD_KEY", "one")
    before = _written(tmp_path, "before", HELD)
    after = _written(tmp_path, "after", HELD.replace(was, now))
    moved = [
        pieces_moved(record_of(then)["code"], record_of(is_now)["code"])
        for then, is_now in ((before.v2, after.v2), (before.bot.answer, after.bot.answer))
    ]
    assert any(moved) and all(each in ([], [piece]) for each in moved)


def test_no_digest_of_a_secret_written_in_a_file_is_recorded(tmp_path: Path) -> None:
    """A weak password's digest is its password to whoever can read the store: one guess settles it."""
    source = """
PASSWORD = "hunter2"
HEADERS = {"authorization": "hunter2", "style": "brief"}


def built(api_key="hunter2"):
    async def run(case):
        return api_key

    return run


class Bot:
    def __init__(self, password):
        self.password = password

    async def __call__(self, case):
        return self.password


async def ask(case, client=None):
    secret = "hunter2"
    return PASSWORD, HEADERS, secret


run, bot = built(api_key="hunter2"), Bot(password="hunter2")
"""
    # prawduct:allow prawduct/credential-shape -- made-up passwords; the test asserts that neither moves a record
    one = _written(tmp_path, "one", source)
    other = _written(tmp_path, "other", source.replace("hunter2", "hunter3"))
    brief = _written(tmp_path, "brief", source.replace("brief", "long"))
    for name in ("ask", "run", "bot"):
        kept = record_of(getattr(one, name))
        assert kept["code"] and kept == record_of(getattr(other, name)), f"{name}: nothing kept moves with the password"
    assert pieces_moved(record_of(one.ask)["code"], record_of(brief.ask)["code"]) == ["HEADERS"]


# --- what it was built with -------------------------------------------------------------------------------------------

#: What each form below stands on.
BUILDERS = """
import functools
import io
import textwrap


def build(prompt):
    async def run(case):
        return prompt

    return run


def pick(first, second):
    async def run(case):
        return second

    return run


class Bot:
    def __init__(self, prompt="EDIT", n=1):
        self.prompt = prompt
        self.n = n

    async def __call__(self, case):
        return self.prompt


class Shop:
    def __init__(self, prompt):
        self.prompt = prompt

    def bot(self):
        async def run(case):
            return self.prompt

        return run

    async def say(self, prompt, case):
        return prompt


async def base(prompt, case):
    return prompt


def deco(prompt):
    def wrap(function):
        async def run(case):
            return prompt

        return run

    return wrap


def wraps(function):
    @functools.wraps(function)
    async def run(case):
        return "A"

    return run


def longer(prompt):
    full = prompt + "EDIT"

    async def run(case):
        return full

    return run


def outer(first):
    def inner(second):
        async def run(case):
            return first + second

        return run

    return inner


SAID = "EDIT"


class Reads:
    async def __call__(self, case):
        return SAID


class Says:
    PROMPT = "EDIT"


class Extends(Says):
    async def __call__(self, case):
        return self.PROMPT


N = "z"
"""

#: Every way a runner is given what it answers by. ``EDIT`` is what is edited, and ``v2`` the runner.
FORMS = {
    "f-string": 'v2 = build(f"EDIT {N}")',
    "f-string-by-name": 'P = f"EDIT {N}"\nv2 = build(P)',
    "f-strings-name": 'M = "EDIT"\nv2 = build(f"x {M}")',
    "format": 'v2 = build("EDIT {}".format(N))',
    "percent": 'v2 = build("EDIT %s" % N)',
    "join": 'v2 = build(" ".join(["EDIT", N]))',
    "replace": 'v2 = build("EDIT z".replace("z", "y"))',
    "dedent": 'v2 = build(textwrap.dedent("    EDIT\\n    z"))',
    "conditional": 'v2 = build("EDIT" if N else "q")',
    "arithmetic": 'v2 = build(len("EDIT") * 2 + EDIT)',
    "number": "v2 = build(EDIT)",
    "condition-of-a-block": 'if N == "EDIT":\n    P = "x"\nelse:\n    P = "y"\nv2 = build(P)',
    "list": 'v2 = build(["EDIT"])',
    "spread": 'K = ["EDIT"]\nv2 = build(*K)',
    "spread-by-name": 'K = {"prompt": "EDIT"}\nv2 = build(**K)',
    "literal": 'v2 = build("EDIT")',
    "keyword": 'v2 = build(prompt="EDIT")',
    "helpers-return": 'def made():\n    return "EDIT"\n\n\nv2 = build(made())',
    "name-bound-twice": 'P = "q"\nv1 = build(P)\nP = "EDIT"\nv2 = build(P)',
    "with": 'with io.StringIO("EDIT") as f:\n    P = f.read()\nv2 = build(P)',
    "for": 'P = ""\nfor w in ["EDIT", "c"]:\n    P += w\nv2 = build(P)',
    "walrus": '(P := "EDIT")\nv2 = build(P)',
    "loop-over-a-table": 'ALL = {n: build(p) for n, p in {"v1": "q", "v2": "EDIT"}.items()}\nv2 = ALL["v2"]',
    "table-filled-later": 'T = {}\nT.update(x="EDIT")\nv2 = build(T["x"])',
    "table-a-function-fills": 'T = {}\n\n\ndef fill(p):\n    T["x"] = p\n\n\nfill("EDIT")\nv2 = build(T["x"])',
    "one-of-two-arguments": 'v2 = pick(N, f"EDIT {N}")',
    "name-of-a-function": 'def arms(x):\n    said = f"{x} EDIT"\n    return [build(said)]\n\n\nv2 = arms("x")[0]',
    "argument-of-a-function": 'def arms(tone):\n    return [build(f"x {tone}")]\n\n\nv2 = arms("EDIT")[0]',
    "alias": 'make = build\nv2 = make(f"EDIT {N}")',
    "registry": 'MAKES = {"b": build}\nv2 = MAKES["b"](f"EDIT {N}")',
    "map": 'v2 = list(map(build, ["EDIT", "q"]))[0]',
    "only-ever-counted-in": "def counting():\n    n = EDIT\n\n    async def run(case):\n        nonlocal n\n        n += 1\n\n    return run\n\n\nv2 = counting()",
    "lambda-factory": 'make = lambda p: lambda case: p\nv2 = make(f"EDIT {N}")',
    "worked-out-by-the-factory": 'v2 = longer("x")',
    "two-calls-deep": 'v2 = outer(f"EDIT {N}")("x")',
    "partial": 'v2 = functools.partial(base, f"EDIT {N}")',
    "partial-by-keyword": 'v2 = functools.partial(base, prompt=f"EDIT {N}")',
    "partial-of-a-method": 'v2 = functools.partial(Shop("q").say, f"EDIT {N}")',
    "object": 'v2 = Bot(f"EDIT {N}")',
    "object-number": 'v2 = Bot("q", n=EDIT)',
    "object-default": "v2 = Bot()",
    "object-changed-after": 'v2 = Bot("q")\nv2.prompt = f"EDIT {N}"',
    "object-of-a-method": 'v2 = Shop(f"EDIT {N}").bot()',
    "class-uses-a-constant": "v2 = Reads()",
    "class-extends-another": "v2 = Extends()",
    "decorator": '@deco("EDIT")\nasync def v2(case):\n    return 1',
    "decorators": '@deco(f"EDIT {N}")\n@wraps\nasync def v2(case):\n    return 1',
    "default": 'async def v2(case, p=f"EDIT {N}"):\n    return p',
}

#: Forms the module's own name for the runner is part of.
NAMED_ONLY = {"object-changed-after", "decorator", "decorators", "default"}


def _pieces(folder: Path, name: str, source: str, said: str) -> dict[str, str]:
    pieces = record_of(_written(folder, name, source.replace("EDIT", said)).v2)["code"]
    assert pieces is not None
    return dict(pieces)


@pytest.mark.parametrize(
    ("form", "named"),
    [(form, named) for form in FORMS for named in (True, False) if named or form not in NAMED_ONLY],
    ids=lambda each: each if isinstance(each, str) else "named" if each else "in-a-table",
)
def test_an_edit_to_what_a_runner_was_built_with_is_noticed_however_it_is_written(
    tmp_path: Path, form: str, named: bool
) -> None:
    """Each form that was not a literal the reader could trace was left out, unsaid."""
    # What stands above is edited only for the forms it is all of: another's edit would hide one not noticed.
    above = BUILDERS.replace("EDIT", "8") if "EDIT" in FORMS[form] else BUILDERS
    source = f"{above}\n\n{FORMS[form]}\n"
    if not named:
        # No name of the module holds the runner itself, as where the eval's own call builds it.
        source = (
            source.replace("\nv2 = ", "\nARMS = {}\nARMS['v2'] = ")
            + "\n\ndef __getattr__(name):\n    return ARMS[name]\n"
        )
    one = _pieces(tmp_path, "one", source, "8")
    assert _pieces(tmp_path, "same", source, "8") == one and not pieces_unread(one, one), "nothing was edited"
    assert pieces_moved(one, _pieces(tmp_path, "edited", source, "9"))


HOME = """
import functools


def wrapped(call):
    @functools.wraps(call)
    def inner(*args):
        return call(*args)

    return inner


def build(prompt):
    async def ask(case):
        return prompt

    return ask


OTHER = build(str(1))
"""


@pytest.mark.parametrize(
    ("taken", "build"),
    [
        ("from shop.home import build", "build"),
        ("from shop.home import *", "build"),
        ("from shop import home", "home.build"),
        ("import shop.home", "shop.home.build"),
        ("import shop.home as there", "there.build"),
        ("from shop.home import made", "made"),
    ],
)
def test_a_runner_built_by_another_modules_function_is_read_however_that_was_imported(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, taken: str, build: str
) -> None:
    """Else the other call the function's own file makes was taken for the one that built it, and no edit was said."""
    (tmp_path / "shop").mkdir()
    (tmp_path / "shop" / "__init__.py").write_text("", encoding="utf-8")
    home = f"{HOME}\n\n@wrapped\ndef made(prompt):\n    async def ask(case):\n        return prompt\n\n    return ask\n"
    (tmp_path / "shop" / "home.py").write_text(home, encoding="utf-8")
    monkeypatch.syspath_prepend(str(tmp_path))
    read: list[dict[str, str]] = []
    for said in ("a", "a", "b"):
        name = f"arms_{len(read)}"
        (tmp_path / f"{name}.py").write_text(f'{taken}\n\nARMS = [{build}("{said}")]\n', encoding="utf-8")
        read.append(record_of(importlib.import_module(name).ARMS[0])["code"])
        # Taken out for good: monkeypatch would put it back, and the next form would be given this one's module.
        del sys.modules[name]
    del sys.modules["shop.home"], sys.modules["shop"]
    assert [(pieces_moved(read[0], each), pieces_unread(read[0], each)) for each in read] == [
        ([], []),
        ([], []),
        (["prompt"], []),
    ]


def _steps(work: Callable[[], object]) -> int:
    """How many lines, loops and calls the reader of code runs through in ``work``: its cost, whatever the clock says."""
    monitoring, taken = sys.monitoring, 0
    tool = next(each for each in range(6) if monitoring.get_tool(each) is None)

    def step(code: CodeType, _at: int, *_more: object) -> object:
        nonlocal taken
        if not code.co_filename.endswith("/quick/source.py"):
            return monitoring.DISABLE
        taken += 1
        return None

    events = (monitoring.events.LINE, monitoring.events.JUMP, monitoring.events.PY_START)
    monitoring.use_tool_id(tool, "the reader's steps")
    try:
        for event in events:
            monitoring.register_callback(tool, event, step)
        monitoring.set_events(tool, functools.reduce(operator.or_, events))
        work()
    finally:
        monitoring.set_events(tool, 0)
        monitoring.free_tool_id(tool)
    return taken


VALUES_HELD = 400


def _loaded(monkeypatch: pytest.MonkeyPatch, folder: Path, name: str, source: str) -> ModuleType:
    module = _written(folder, name, source)
    monkeypatch.setitem(sys.modules, name, module)
    return module


def test_reading_a_runs_code_costs_a_look_at_the_callers_own_modules_and_none_at_a_librarys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Every value of every module loaded was looked at for each parameter followed, which cost a run seconds."""
    arms = "\n".join(f'    "v{n}": build(f"{n} {{N}}"),' for n in range(12))
    module = _loaded(monkeypatch, tmp_path, "an_eval", f"{BUILDERS}\n\nARMS = {{\n{arms}\n}}\n")
    values = "\n".join(f"def of_{n}(): ..." for n in range(VALUES_HELD))

    async def judged(arms: Mapping[str, Any]) -> None:
        await _run(InMemoryDocumentStore(), dict(arms))

    def run(count: int) -> int:
        """The steps of one whole run of ``count`` arms."""
        return _steps(lambda: asyncio.run(judged(dict([*module.ARMS.items()][:count]))))

    run(12)
    two, twelve = run(2), run(12)

    installed = tmp_path / "site-packages"
    installed.mkdir()
    for n in range(20):
        _loaded(monkeypatch, installed, f"a_library_{n}", values)
    assert run(2) - two < 20 * 40, "what a library's modules hold was looked at"

    _loaded(monkeypatch, tmp_path, "of_the_callers", values)
    # One look, at four lines or so a value, whatever number of functions a run reads.
    looked = run(2) - two
    assert VALUES_HELD < looked < 12 * VALUES_HELD
    assert run(12) - twelve < looked + VALUES_HELD, "the caller's modules were looked through again for another arm"


def test_a_file_is_parsed_again_only_where_its_text_changed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """An edit is read whatever the file's size and date say, as an editor or a checkout can leave both as they were."""
    module = _loaded(monkeypatch, tmp_path, "kept", f'{BUILDERS}\n\nv2 = build(f"8 {{N}}")\n')
    path = tmp_path / "kept.py"
    parsed: list[object] = []
    parse = ast.parse

    def counted(source: Any, *args: Any, **kwargs: Any) -> Any:
        parsed.append(source)
        return parse(source, *args, **kwargs)

    monkeypatch.setattr(ast, "parse", counted)
    then = record_of(module.v2)["code"]
    assert len(parsed) == 1
    assert record_of(module.v2)["code"] == then and len(parsed) == 1

    was = path.stat()
    path.write_text(path.read_text(encoding="utf-8").replace('f"8 ', 'f"9 '), encoding="utf-8")
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert path.stat().st_size == was.st_size and path.stat().st_mtime_ns == was.st_mtime_ns
    assert pieces_moved(then, record_of(module.v2)["code"]) == ["prompt"] and len(parsed) == 2


def test_reading_a_runners_code_wakes_nothing_lazy(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """A library's stand-in loads what it stands for when asked for any attribute, ``isinstance`` asking for its class."""
    woken: list[str] = []

    class Lazy:
        def __getattribute__(self, name: str) -> Any:
            woken.append(name)
            raise ImportError(name)

    class LazyModule(ModuleType):
        def __getattribute__(self, name: str) -> Any:
            woken.append(name)
            raise ImportError(name)

    source = f"""{BUILDERS}


def over(client, prompt):
    async def ask(case):
        return client, prompt, LIBRARY, CLIENT

    return ask


LIBRARY, CLIENT = None, None
ARMS = []


def fill():
    ARMS.extend([over(CLIENT, f"q {{N}}"), Bot(CLIENT), functools.partial(base, CLIENT), CLIENT])
"""
    module = _loaded(monkeypatch, tmp_path, "holds_lazy", source)
    vars(module).update(LIBRARY=LazyModule("a_lazy_library"), CLIENT=Lazy())
    monkeypatch.setitem(sys.modules, "a_lazy_library", vars(module)["LIBRARY"])
    module.fill()
    assert all(record_of(arm)["code"] for arm in module.ARMS)
    assert woken == []


async def test_an_edited_text_of_another_module_is_noticed(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.syspath_prepend(str(tmp_path))
    source = (
        f"{BUILDERS}\n\nimport words_VERSION as words\nfrom words_VERSION import SAID\n\nv2 = pick(SAID, words.TOLD)\n"
    )
    read = []
    for version, (said, told) in enumerate([("a", "b"), ("a", "b"), ("c", "b"), ("a", "c")]):
        (tmp_path / f"words_{version}.py").write_text(f'SAID = "{said}"\nTOLD = "{told}"\n', encoding="utf-8")
        named = source.replace("words_VERSION", f"words_{version}")
        read.append(record_of(_written(tmp_path, f"uses_{version}", named).v2)["code"])
        monkeypatch.delitem(sys.modules, f"words_{version}")
    # ``first`` is given to ``pick`` and used by nothing the runner says, so only what it does say is a piece of it.
    assert [pieces_moved(read[0], each) for each in read[1:]] == [[], [], ["TOLD"]]


RUN_TIME = """
API_KEY = os.environ["HELD_KEY"]
HERE = str(Path(__file__).parent)
STARTED = datetime.now().isoformat()
SOMETHING = object()

ARMS = {
    "closure": build(f"Answer {API_KEY} {STARTED} {id(SOMETHING)} {SOMETHING} {HERE}"),
    "partial": functools.partial(base, "Answer {} {}".format(API_KEY, id(SOMETHING))),
    "object": Bot(STARTED + HERE, n=id(SOMETHING)),
    "literal": build(prompt="sk-a-key-written-here"),
}
"""


@pytest.mark.parametrize("arm", ["closure", "partial", "object", "literal"])
def test_what_a_runner_was_built_with_as_the_program_ran_is_no_edit_and_is_not_recorded(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, arm: str
) -> None:
    source = f"import os\nfrom datetime import datetime\nfrom pathlib import Path\n{BUILDERS}\n{RUN_TIME}"
    read = []
    for key in ("one", "two"):
        monkeypatch.setenv("HELD_KEY", key)
        (tmp_path / key).mkdir()
        module = _written(tmp_path / key, f"held_{key}", source)
        read.append(record_of(module.ARMS[arm]))
        said = json.dumps(read[-1])
        for value in (module.API_KEY, module.STARTED, module.HERE, str(id(module.SOMETHING)), "sk-a-key-written-here"):
            assert value not in said and canonical_digest(value)[:16] not in said
            assert canonical_digest(repr(value))[:16] not in said
    assert read[0] == read[1] and not pieces_unread(read[0]["code"], read[1]["code"])


#: What builds a runner where nothing written shows what it was built with.
OUT_OF_SIGHT = {
    "no-call-to-be-found": ("LISTED = []\nexec('LISTED.append(build(\"q\"))')\nv2 = LISTED[0]", "prompt"),
    "an-argument-nothing-here-gives": ("def arms(tone):\n    return build(tone)\n\n\nBUILD = arms", "tone"),
    "an-attribute-set-from-outside": ('v2 = Bot("q")\nvars(v2)["sent"] = "x"', "sent"),
}


def test_a_runner_is_told_from_another_one_factory_built(tmp_path: Path) -> None:
    """An edit to another arm's prompt, or to another eval's, is none to this one's."""
    source = f"""{BUILDERS}
import os

ARMS = {{
    "v1": build(f"one {{os.environ.get('NOT_SET')}}"),
    "v2": build(f"two {{os.environ.get('NOT_SET')}}"),
    "v3": build("three"),
    "v4": build("four"),
}}
"""
    then = _written(tmp_path, "then", source).ARMS
    now = _written(tmp_path, "now", source.replace('f"two', 'f"2').replace("four", "4")).ARMS
    moved = {arm: pieces_moved(record_of(then[arm])["code"], record_of(now[arm])["code"]) for arm in then}
    assert moved == {"v1": [], "v2": ["prompt"], "v3": [], "v4": ["prompt"]}


@pytest.mark.parametrize("form", OUT_OF_SIGHT)
async def test_what_a_runner_was_built_with_out_of_sight_is_said_not_to_be_known(tmp_path: Path, form: str) -> None:
    written, piece = OUT_OF_SIGHT[form]
    module = _written(tmp_path, "away", f"{BUILDERS}\n\n{written}\n")
    runner = module.v2 if hasattr(module, "v2") else module.BUILD(*["q"])
    store = InMemoryDocumentStore()
    await _run(store, {"v1": steady, "v2": runner})
    again = await _run(store, {"v1": steady, "v2": runner})
    assert again.code_since is not None and again.code_since.state == "not_known"
    assert again.code_since.said.startswith(
        f"Whether the code of v2 ({piece}) changed since these cases ran is not known"
    )
    assert f"  not known: {again.code_since.said}" in again.gate().render()


async def test_an_edit_to_an_agent_on_a_world_or_to_the_worlds_state_is_noticed(tmp_path: Path) -> None:
    source = """
from pydantic import BaseModel, Field

from threetears.evals import World


class Room(BaseModel):
    lit: bool = Field(default=False, description="Whether the light is on.")


async def switch(room: Room, on: bool) -> None:
    \"\"\"Switch the light.\"\"\"
    room.lit = on


async def agent(case, tools):
    return "yes"


v2 = World(Room, tools=[switch])(agent)
"""

    seeded = [{**case, "world": {"lit": False}} for case in CASES[:4]]

    def seen(case: Mapping[str, Any], out: Any) -> bool:
        return bool(out.answer == "yes")

    async def said(now: str) -> str | None:
        store = InMemoryDocumentStore()
        for name, text in (("before", source), ("after", now)):
            module = _written(tmp_path, name, text)
            result = await _run(store, {"v1": module.v2, "v2": module.v2}, seen, seeded)
        return result.changed_since

    assert await said(source) is None
    assert (await said(source.replace('"yes"', '"no"')) or "").startswith(
        "v1's code and v2's code changed after these 4"
    )
    assert "the world's state Room's code" in (await said(source.replace("light is on", "lamp is lit")) or "")


async def test_a_second_control_keeps_the_table_of_what_each_version_was_sent() -> None:
    store, provider = InMemoryDocumentStore(), Provider()
    arms = {"v1": provider.model().prompt("Reply: {n}"), "v2": provider.model().prompt("Answer: {n}")}
    result = await _run(store, arms)
    turned = await result.against("v2")
    (kept,) = [block for block in turned.page.blocks if getattr(block, "name", None) == "prompts"]
    assert kept in result.page.blocks and "What each version was sent" in campaign_report_html(turned.page)
