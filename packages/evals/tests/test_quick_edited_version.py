"""A comparison run again after an edit never gives the old version's result as the new one's.

Someone iterating on a prompt edits it and runs the same command again. Known by its name alone, the edited arm looked
like the arm that ran: no call was made and the old prompt's "switch to v2" printed again, or, with cases added, the two
prompts' answers were pooled. Held here:

- where the package holds what an arm is (``Model.prompt``, a ``Log``, a judge's model), an edit starts a new comparison,
  which runs every case on every arm and says what changed;
- where it cannot (a plain function), an edit certain to be one to it opens the print and both pages and fails every
  gate; one that may be is said not to be known, with the name of the file edited, and fails none;
- nothing is said where nothing changed, or where the edit cannot reach the function: a comment, a reformatting, a
  counter a runner keeps, a case added, another arm, another file;
- a comparison stored before runs recorded their arms, or by a version that read code otherwise, is read as neither
  changed nor the same;
- nothing a process holds (a key, the hour, what an object came to hold) is ever called an edit, nor is it digested, and
  what else a process has imported or run is no matter;
- reading code costs in proportion to its length, and an unchanged file is read through once a process.
"""

from __future__ import annotations

import functools
import importlib
import importlib.util
import json
import operator
import os
import shutil
import subprocess
import sys
from collections.abc import Callable, Iterator, Mapping
from pathlib import Path
from types import CodeType, ModuleType
from typing import Any, NamedTuple

import httpx
import pytest
from pydantic import BaseModel

from packages.evals.tests.off_loop import off_loop
from threetears.evals import Eval, Judge, Log, Result, World
from threetears.evals.analysis import campaign_report_html
from threetears.evals.analysis.report.blocks import DisclosureBlock
from threetears.evals.kernel.campaign import CodeSince
from threetears.evals.providers import Model
from threetears.evals.quick import EXIT_GATE_FAILED, EXIT_OK, run_cli
from threetears.evals.quick.files import main
from threetears.evals.quick.ran import moved, record_of
from threetears.evals.quick.source import ITSELF, Reading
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


#: How the name begins that a file a test writes is imported under.
WRITTEN = "written_by_a_test_"


def _written(folder: Path, name: str, source: str) -> ModuleType:
    """A file as its author would run it: written, over what it held before, then imported."""
    path = folder / f"{name}.py"
    path.write_text(source, encoding="utf-8")
    spec = importlib.util.spec_from_file_location(f"{WRITTEN}{name}", path)
    assert spec is not None and spec.loader is not None
    module = sys.modules[spec.name] = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


@pytest.fixture(autouse=True)
def _nothing_written_stays_imported() -> Iterator[None]:
    yield
    for name in [name for name in sys.modules if name.startswith(WRITTEN)]:
        del sys.modules[name]


def _code(function: object, *written_in: str) -> Any:
    """What a run records of ``function``'s code, for an eval written in those files, or in this one."""
    return record_of(function, Reading(written_in or (__file__,)))["code"]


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
    before = _written(tmp_path, "mine", SOURCE)
    await _run(store, {"v1": steady, "v2": before.answer}, before.right, CASES[:4])

    after = _written(tmp_path, "mine", SOURCE.replace(was, now))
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
    before = _written(tmp_path, "mine", SOURCE)
    calls: list[int] = []
    count = 0

    async def counting(case: Mapping[str, Any]) -> str:
        nonlocal count
        count += 1
        calls.append(case["n"])
        return "yes"

    await _run(store, {"v1": counting, "v2": before.answer}, before.right)
    after = _written(tmp_path, "mine", laid_out)
    again = await _run(store, {"v1": counting, "v2": after.answer}, after.right)
    assert count == 6 and _how_it_ran(again).startswith("Continues") and again.changed_since is None
    assert str(again).startswith("edits: Advice: ")


def test_a_function_whose_source_no_file_holds_is_not_known(tmp_path: Path) -> None:
    typed: dict[str, Any] = {}
    exec("def run(case, prompt='a'):\n    return prompt", typed)  # as at a prompt
    assert _code(typed["run"]) is None and _code(functools.partial(typed["run"], prompt="a")) is None
    assert _code(len) is None

    # What another call built may depend on where its eval is written, and one typed at a prompt is written in no file.
    built = _written(tmp_path, "mine", MAKE).make("a")
    assert record_of(built, Reading())["code"] is None and _code(built) is not None


# --- stored before runs recorded it -----------------------------------------------------------------------------------


def test_what_a_model_was_asked_never_records_a_credential_its_address_carries() -> None:
    # prawduct:allow prawduct/credential-shape -- made-up credentials on a reserved example host; the test asserts none is recorded
    def recorded(path: str) -> str:
        address = f"https://user:hunter2@llm.example:8443{path}?api_key=hunter3"
        return json.dumps(record_of(Model("a-model", base_url=address, api_key="hunter4"), Reading()))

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
        "edits: Not known whether v1, v2 and the grader right changed since these cases ran: the code was not recorded"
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
    assert again.code_since.said.startswith("Not known whether v2 and the judge's case_material changed since these")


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
    before = _written(tmp_path, "gated", GATED)
    first = MANY[:28] if graded_again else MANY
    ran = await _run(store, {"v1": before.v1, "v2": before.v2}, before.right, first)
    assert ran.gate().passed and ran.exit_code() == 0 and off_loop(_gate_from_the_store, ran) == EXIT_OK
    capsys.readouterr()

    after = _written(tmp_path, "gated", GATED.replace('return "yes"', 'return "no"'))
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


def test_an_edited_prompt_a_factory_was_given_is_said_not_to_be_known_and_fails_no_gate(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, capsys: pytest.CaptureFixture[str]
) -> None:
    """The build said to switch to v2, on the answers of the prompt before the edit, and nothing of the edit."""
    monkeypatch.chdir(tmp_path)
    monkeypatch.syspath_prepend(str(tmp_path))
    file = tmp_path / "gated.py"
    file.write_text(BUILT, encoding="utf-8")
    assert main([str(file)]) == EXIT_OK
    assert main([str(file)]) == EXIT_OK, "nothing was edited"
    assert "Not known" not in (said := capsys.readouterr().out) and "code changed" not in said
    file.write_text(BUILT.replace("carefully. ", "carelessly. "), encoding="utf-8")
    assert main([str(file)]) == EXIT_OK
    said = capsys.readouterr().out
    line = "Not known whether v2 changed: gated.py (v2) was edited after these 30 cases ran. If it did, the advice"
    assert line in said and said.index(line) < said.index("Advice: "), "before the advice"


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
    assert first.startswith("gate passed: ") and second == f"  {again.changed_since}"
    assert off_loop(_gate_from_the_store, again) == EXIT_OK
    assert second.startswith("  Not known whether v1, v2 and the grader right changed since these cases ran")
    assert second in capsys.readouterr().out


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
    known = _code(runner)
    assert known is not None and _code(_built_in_a_function()) == known

    # A file that does not parse by the time it is read: neither changed nor the same.
    source = "class Bot:\n    async def __call__(self, case):\n        return 'yes'\n\n\nasync def ask(case):\n    return 'yes'\n"
    module = _written(tmp_path, "broken", source)
    bot = module.Bot()
    assert _code(bot) is not None and _code(module.ask) is not None
    (tmp_path / "broken.py").write_text("class Bot:\n  def (\n", encoding="utf-8")
    assert _code(bot) is None and _code(module.ask) is None


HELD = """
import os
from datetime import datetime

API_KEY = os.environ["HELD_KEY"]
STARTED = datetime.now().isoformat()
if os.environ.get("HELD_KEY"):
    REGION = os.environ["HELD_KEY"] + "-region"


async def v2(case):
    return "yes" if API_KEY and STARTED and REGION else "no"


class Lazy:
    # A library's stand-in, which loads what it stands for when asked for anything, its class included.
    def __getattribute__(self, name):
        raise ImportError(name)


def built(key, client):
    async def run(case):
        return "yes" if key else "no"

    return run


v3 = built(API_KEY, Lazy())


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
    said = json.dumps([_code(arm) for arm in arms(second).values()])
    for value in (second.API_KEY, second.STARTED, second.REGION, second.bot.last):
        assert canonical_digest(value)[:16] not in said and canonical_digest(repr(value))[:16] not in said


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
    def kept(text: str) -> dict[str, Any]:
        module = _written(tmp_path, "mine", text)
        return {name: _code(getattr(module, name), str(tmp_path / "mine.py")) for name in ("ask", "run", "bot")}

    one = kept(source)
    assert all(one.values()) and kept(source.replace("hunter2", "hunter3")) == one, "nothing kept moves with it"
    brief = kept(source.replace("brief", "long"))
    assert moved(one["ask"]["pieces"], brief["ask"]["pieces"]) == ["HEADERS"]
    assert moved(one["run"]["files"]["mine.py"], brief["run"]["files"]["mine.py"]) == ["HEADERS"]


# --- the caller's files -----------------------------------------------------------------------------------------------

EVAL = """
import functools

from threetears.evals import Eval

{above}


async def v1(case):
    return "no"


CASES = [{{"id": "a"}}, {{"id": "b"}}]


def right(case, out) -> bool:
    return out != "no"


ev = Eval(CASES, {{"v1": v1, "v2": v2}}, right, k=1, name="edits", question="Is v2 better?")
"""

MAKE = "def make(prompt):\n    async def run(case):\n        return prompt\n\n    return run\n"
BOT = "class Bot:\n    prompt = None\n\n    async def __call__(self, case):\n        return self.prompt\n"
ASK = "async def v2(case):\n    return PROMPT\n"
LAUNCHER = f"{EVAL.split('CASES =')[0].format(above='')}\n\ndef compare(v2):\n    " + (
    'CASES = [{"id": "a"}, {"id": "b"}]\n    return Eval(\n        CASES, {"v1": v1, "v2": v2}, right, k=1, name="edits", '
    'question="Is v2 better?"\n    )\n\n\ndef right(case, out) -> bool:\n    return out != "no"\n'
)


#: An eval written, and started, inside a function, which sets what the runner reads first.
STARTED = {
    "agent.py": 'TONE = "x"\n\n\ndef be(tone):\n    global TONE\n    TONE = tone\n\n\ndef say():\n    return TONE\n',
    "ev.py": EVAL.split("CASES =")[0].format(above="import agent\n\n\nasync def v2(case):\n    return agent.say()\n")
    + 'def right(case, out) -> bool:\n    return out != "no"\n\n\ndef start():\n    tone = "kind"\n    agent.be(tone)\n'
    '    cases = [{"id": "a"}, {"id": "b"}]\n    return Eval(\n        cases, {"v1": v1, "v2": v2}, right, k=1, name="edits", '
    'question="Is v2 better?"\n    )\n\n\nev = start()\n',
}

#: A runner in its own file, that reads what the eval's file sets up.
CONFIGURED = {
    "lib.py": "SET = {}\n\n\ndef configure(**given):\n    SET.update(given)\n",
    "agent.py": 'from lib import SET\n\nTONE = "x"\n\n\nasync def v2(case):\n    return SET.get("prompt", TONE)\n',
}

#: Two functions that one line holds.
TWO_LAMBDAS = 'SAID = {"x": lambda case: "x", "v2": lambda case: "kind"}\nv2 = SAID["v2"]\n'


class Edit(NamedTuple):
    """A program and one edit to it: what stands above its eval in ``ev.py``, the files beside it, the text edited."""

    above: str
    #: How the sentence about it starts; ``None`` where nothing is said.
    says: str | None
    beside: Mapping[str, str] = {}
    file: str = "ev.py"
    was: str = "kind"
    now: str = "curt"

    def files(self) -> dict[str, str]:
        return {"ev.py": EVAL.format(above=self.above), **self.beside}


def _changed(piece: str = "") -> str:
    return f"v2's code{piece and f' ({piece})'} changed after these 2 cases ran"


def _not_known(files: str, cases: str = "these 2", whose: str = "v2") -> str:
    return f"Not known whether {whose} changed: {files} was edited after {cases} cases ran. If it did, "


EDITS = {
    # Certain: the definition, and what it reaches by name in its own file.
    "itself": Edit('async def v2(case):\n    return "kind"\n', _changed()),
    "a-constant": Edit(f'PROMPT = "kind"\n\n\n{ASK}', _changed("PROMPT")),
    "a-helper": Edit('def fill():\n    return "kind"\n\n\nasync def v2(case):\n    return fill()\n', _changed("fill")),
    "an-objects-class": Edit(f"{BOT}\n\nv2 = Bot()\n", _changed(), was="self.prompt", now='"curt"'),
    "the-function-a-factory-makes": Edit(
        f'{MAKE}\n\nv2 = make("x")\n', _changed(), was="return prompt", now='return "curt"'
    ),
    "a-partials-function": Edit(
        'async def ask(prompt, case):\n    return prompt + "kind"\n\n\nv2 = functools.partial(ask, "x")\n', _changed()
    ),
    "which-file-a-name-is-from": Edit(
        "from warm import say\n\n\nasync def v2(case):\n    return say()\n",
        _changed("say"),
        dict.fromkeys(("warm.py", "cool.py"), 'def say():\n    return "x"\n'),
        was="warm",
        now="cool",
    ),
    "one-of-two-lambdas-on-a-line": Edit(TWO_LAMBDAS, _changed()),
    "given-to-its-decorator": Edit(
        "def told(prompt):\n    def wrap(function):\n        @functools.wraps(function)\n        async def run(case):\n"
        '            return prompt\n\n        return run\n\n    return wrap\n\n\nTOLD = told("kind")\n\n\n@TOLD\n'
        "async def v2(case):\n    return None\n",
        _changed("TOLD"),
    ),
    # Not known: built by a call, so by anything in its file, its eval's file, and what those import.
    "given-to-a-factory": Edit(f'{MAKE}\n\nv2 = make("kind")\n', _not_known("ev.py (v2)")),
    "given-to-another-files-factory": Edit(
        'from agent import make\n\nv2 = make("kind")\n', _not_known("ev.py (v2)"), {"agent.py": MAKE}
    ),
    "given-in-an-eval-a-helper-writes": Edit(
        "",
        _not_known("ev.py (ev)"),
        {
            "agent.py": MAKE,
            "launcher.py": LAUNCHER,
            "ev.py": 'from agent import make\nfrom launcher import compare\n\nev = compare(make("kind"))\n',
        },
    ),
    "given-to-a-partial": Edit(
        'async def ask(prompt, case):\n    return prompt\n\n\nv2 = functools.partial(ask, "kind")\n',
        _not_known("ev.py (v2)"),
    ),
    "set-on-an-object-in-a-factory": Edit(
        f'{BOT}\n\ndef build():\n    bot = Bot()\n    bot.prompt = "kind"\n    return bot\n\n\nv2 = build()\n',
        _not_known("ev.py (build)"),
    ),
    "beside-an-annotation-only-a-checker-reads": Edit(
        "from dataclasses import dataclass\nfrom typing import TYPE_CHECKING\n\nif TYPE_CHECKING:\n    from agent import Client\n"
        "\n\n@dataclass\nclass Agent:\n    prompt: str\n    client: Client | None = None\n\n    async def __call__(self, case):"
        '\n        return self.prompt\n\n\nv2 = Agent("kind")\n',
        _not_known("ev.py (v2)"),
        {"agent.py": "class Client: ...\n"},
    ),
    "a-case-added-beside-a-built-arm": Edit(
        f'{MAKE}\n\nv2 = make("x")\n',
        _not_known("ev.py (CASES)", "2 of these 3"),
        was='{"id": "b"}',
        now='{"id": "b"}, {"id": "c"}',
    ),
    # Not known: a file that what it reaches imports.
    "imported": Edit(
        f"from prompts import PROMPT\n\n\n{ASK}",
        _not_known("prompts.py"),
        {"prompts.py": 'PROMPT = "kind"\n'},
        "prompts.py",
    ),
    "imported-inside-the-function": Edit(
        "async def v2(case):\n    from prompts import PROMPT\n\n    return PROMPT\n",
        _not_known("prompts.py"),
        {"prompts.py": 'PROMPT = "kind"\n'},
        "prompts.py",
    ),
    "imported-with-all-of-its-file": Edit(
        f"from prompts import *\n\n\n{ASK}",
        _not_known("prompts.py", whose="v1, v2 and the grader right"),  # any name of the file may be one it takes
        {"prompts.py": 'PROMPT = "kind"\n'},
        "prompts.py",
    ),
    "imported-by-what-it-imports": Edit(
        "from app import agent\n\n\nasync def v2(case):\n    return agent.say()\n",
        _not_known("app/words.py"),
        {
            "app/__init__.py": "",
            "app/agent.py": "from .words import (\n    PROMPT,  # (told)\n)\n\n\ndef say():\n    return PROMPT\n",
            "app/words.py": 'PROMPT = "kind"\n',
        },
        "app/words.py",
    ),
    # Not known: what may change what it reads as its file is imported, or as its eval is started.
    "a-setting-made-at-the-top": Edit(
        'import os\n\nos.environ["TONE"] = "kind"\n\n\nasync def v2(case):\n    return os.environ["TONE"]\n',
        _not_known("ev.py (os)"),
    ),
    "a-setting-made-by-what-starts-the-eval": Edit("", _not_known("ev.py (tone)"), STARTED),
    "a-setting-the-evals-file-makes-for-another-files-function": Edit(
        'import lib\nfrom agent import v2\n\nlib.configure(prompt="kind")\n', _not_known("ev.py"), CONFIGURED
    ),
    "a-value-the-evals-file-sets-on-another-files-module": Edit(
        'import agent\nfrom agent import v2\n\nagent.TONE = "kind"\n', _not_known("ev.py (agent)"), CONFIGURED
    ),
    # As ``asyncio.run(start())`` would, which no test's own loop lets run.
    "a-setting-a-function-of-the-evals-file-makes": Edit(
        'import json\n\nimport lib\nfrom agent import v2\n\n\ndef start():\n    lib.configure(prompt="kind")\n\n\n'
        "json.dumps(start())\n",
        _not_known("ev.py (start)"),
        CONFIGURED,
    ),
    "put-in-a-table-by-a-call": Edit(
        'SAID = {}\nSAID.update(v2="kind")\n\n\nasync def v2(case):\n    return SAID["v2"]\n', _not_known("ev.py")
    ),
    "put-in-a-table-by-a-decorator": Edit(
        "SAID = {}\n\n\ndef said(function):\n    SAID[function.__name__] = function()\n    return function\n\n\n@said\n"
        'def warm():\n    return "kind"\n\n\nasync def v2(case):\n    return SAID["warm"]\n',
        _not_known("ev.py (warm)"),
    ),
    "set-by-a-function-that-is-called": Edit(
        f'PROMPT = ""\n\n\ndef start():\n    global PROMPT\n    PROMPT = "kind"\n\n\nstart()\n\n\n{ASK}',
        _not_known("ev.py (start and PROMPT)"),
    ),
    # Silent: no edit to it, or none that can reach it.
    "a-case-added-to-what-starts-the-eval": Edit("", None, STARTED, was='{"id": "b"}', now='{"id": "b"}, {"id": "c"}'),
    "a-case-added-beside-a-setting-for-another-files-function": Edit(
        'import lib\nfrom agent import v2\n\nlib.configure(prompt="x")\n',
        None,
        CONFIGURED,
        was='{"id": "b"}',
        now='{"id": "b"}, {"id": "c"}',
    ),
    "what-the-evals-file-shuffles-and-checks-beside-another-files-function": Edit(
        'import random\n\nfrom agent import v2\n\n\ndef check(cases):\n    assert cases\n\n\nMORE = ["kind"]\nrandom.shuffle(MORE)\n'
        "check(MORE)\n",
        None,
        CONFIGURED,
    ),
    "two-lambdas-of-one-line-put-on-two": Edit(
        TWO_LAMBDAS, None, was='"x": lambda case: "x", ', now='\n    "x": lambda case: "x",\n    '
    ),
    "the-other-lambda-of-its-line": Edit(TWO_LAMBDAS, None, was='lambda case: "x"', now='lambda case: "y"'),
    "a-setting-it-does-not-read": Edit(f'import os\n\nPROMPT = "x"\nos.environ["TONE"] = "kind"\n\n\n{ASK}', None),
    "a-comment": Edit(f'PROMPT = "x"  # kind\n\n\n{ASK}', None),
    "a-layout": Edit(f'PROMPT = "x"\n\n\n{ASK}', None, was='PROMPT = "x"', now="PROMPT = (\n    'x'\n)"),
    "the-order-of-two-functions": Edit(
        f'PROMPT = "x"\n\n\ndef one(): ...\n\n\n{ASK}',
        None,
        was=f"def one(): ...\n\n\n{ASK}",
        now=f"{ASK}\n\ndef one(): ...\n",
    ),
    "a-comment-in-a-file-it-imports": Edit(
        f"from prompts import PROMPT\n\n\n{ASK}", None, {"prompts.py": '# kind\nPROMPT = "x"\n'}, "prompts.py"
    ),
    "a-case-added": Edit(f'PROMPT = "x"\n\n\n{ASK}', None, was='{"id": "b"}', now='{"id": "b"}, {"id": "c"}'),
    "another-functions-text": Edit(f'PROMPT = "x"\n\n\n{ASK}\n\ndef other():\n    return "kind"\n', None),
    "a-file-another-function-imports": Edit(
        f"import prompts\n\nPROMPT = 'x'\n\n\n{ASK}\n\ndef other():\n    return prompts.PROMPT\n",
        None,
        {"prompts.py": 'PROMPT = "kind"\n'},
        "prompts.py",
    ),
    "an-installed-file": Edit(
        f"from library import PROMPT\n\n\n{ASK}",
        None,
        {"site-packages/library.py": 'PROMPT = "kind"\n'},
        "site-packages/library.py",
    ),
}


def _put(folder: Path, files: Mapping[str, str]) -> None:
    for name, text in files.items():
        (folder / name).parent.mkdir(parents=True, exist_ok=True)
        (folder / name).write_text(text, encoding="utf-8")


@pytest.fixture
def imported(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Iterator[Callable[[str], ModuleType]]:
    """Imports a module of ``tmp_path``, and all it imports from there, as a process that has imported none would."""
    monkeypatch.setattr(sys, "dont_write_bytecode", True)  # an edit in the same second keeps a file's compiled form
    for folder in (tmp_path / "site-packages", tmp_path):
        monkeypatch.syspath_prepend(str(folder))

    def forget() -> None:
        for name, module in [*sys.modules.items()]:
            if (getattr(module, "__file__", None) or "").startswith(str(tmp_path)):
                del sys.modules[name]

    def fresh(name: str) -> ModuleType:
        forget()
        importlib.invalidate_caches()
        return importlib.import_module(name)

    yield fresh
    forget()


@pytest.mark.parametrize("edit", EDITS.values(), ids=EDITS)
async def test_an_edit_is_certain_not_known_or_none_to_a_runner_by_where_it_is(
    tmp_path: Path, imported: Callable[[str], ModuleType], edit: Edit
) -> None:
    store = InMemoryDocumentStore()

    async def said(files: Mapping[str, str]) -> CodeSince | None:
        _put(tmp_path, files)
        result = await imported("ev").ev.run(store=store, scope="s")
        assert isinstance(result, Result)
        return result.code_since

    files = edit.files()
    assert await said(files) is None and await said(files) is None, "nothing was edited"
    assert edit.was in files[edit.file]
    found = await said({**files, edit.file: files[edit.file].replace(edit.was, edit.now)})
    if edit.says is None:
        assert found is None
    else:
        assert found is not None and found.said.startswith(edit.says)
        assert found.state == ("not_known" if edit.says.startswith("Not known") else "changed")


async def test_an_eval_started_by_another_file_is_no_edit(
    tmp_path: Path, imported: Callable[[str], ModuleType]
) -> None:
    """A script and a test each start one eval, whose runner is in a third file, and set up what they run in."""
    start = 'import os\n\nimport suite\n\nos.environ["EDITS_AT"] = "{at}"\nev = suite.build()\n'
    build = EVAL.format(above="from agent import v2").replace("ev = Eval(", "def build():\n    return Eval(")
    _put(
        tmp_path,
        {**CONFIGURED, "suite.py": build, "script.py": start.format(at="hand"), "check.py": start.format(at="ci")},
    )
    store = InMemoryDocumentStore()
    for launcher in ("script", "check", "script"):
        result = await imported(launcher).ev.run(store=store, scope="s")
        assert isinstance(result, Result) and result.code_since is None


def test_a_program_nobody_edited_reads_as_it_did_whatever_its_process_did_before(tmp_path: Path) -> None:
    """A model made when first asked for, and another eval that calls the same factory, each read as an edit."""
    arms = (
        'from agent import make\nfrom threetears.evals import Eval\n\n\ndef right(case, out) -> bool:\n    return out == "yes"\n'
        '\n\nev = Eval([{{"id": "a"}}, {{"id": "b"}}], {arms}, right, k=1, name="{name}", question="Is v2 better?")\n'
    )
    _put(
        tmp_path,
        {
            "agent.py": "_MODEL = None\n\n\ndef model():\n    global _MODEL\n    _MODEL = _MODEL or object()\n    return _MODEL"
            "\n\n\ndef make(prompt):\n    async def run(case):\n        return model() and prompt\n\n    return run\n",
            "ev.py": arms.format(name="edits", arms='{"v1": make("no"), "v2": make("yes")}'),
            "other.py": arms.format(name="other", arms='{"v1": make("yes"), "v2": make("no")}'),
            "drive.py": "import asyncio\nimport sys\n\nfrom importlib import import_module\n\nfor name in sys.argv[1:]:\n"
            '    result = asyncio.run(import_module(name).ev.run(store="kept.db", scope="s"))\n'
            '    print(name, any(each.startswith("Continues") for each in result.disclosures), result.code_since)\n',
        },
    )

    def process(*evals: str) -> list[str]:
        ran = subprocess.run(
            [sys.executable, "drive.py", *evals], cwd=tmp_path, capture_output=True, text=True, check=True, timeout=300
        )
        return ran.stdout.splitlines()

    assert process("ev", "ev") == ["ev False None", "ev True None"]
    ran_again = ["ev True None", "other True None", "ev True None"]
    assert process("other", "ev", "other", "ev") == ["other False None", *ran_again]


def test_a_checkout_in_another_folder_is_no_edit(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch, imported: Callable[[str], ModuleType]
) -> None:
    files = EDITS["imported-by-what-it-imports"].files()
    _put(tmp_path, {**files, "built.py": f"from app import agent\n\n\n{MAKE}\n\nv2 = make(agent.say())\n"})

    def read(folder: Path) -> dict[str, Any]:
        return {name: _code(imported(name).v2, str(folder / f"{name}.py")) for name in ("ev", "built")}

    here = read(tmp_path)
    (tmp_path / "elsewhere").mkdir()
    for each in ("app", "ev.py", "built.py"):
        shutil.move(tmp_path / each, tmp_path / "elsewhere" / each)
    monkeypatch.syspath_prepend(str(tmp_path / "elsewhere"))
    assert read(tmp_path / "elsewhere") == here
    assert "app/words.py" in here["ev"]["files"] and str(tmp_path) not in json.dumps(here)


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


def test_reading_a_prompt_costs_in_proportion_to_its_length(tmp_path: Path) -> None:
    """A prompt of two hundred lines, an f-string each, was read for minutes, and the run never began."""

    def cost(lines: int) -> int:
        prompt = "\n".join(f'    f"Rule {n}: be {{TONE}} and {{TONE}}.\\n"' for n in range(lines))
        source = f'TONE = "kind"\n\n\n{MAKE}\n\nv2 = make(\n{prompt}\n)\n'
        built = _written(tmp_path, "long", source).v2
        return _steps(lambda: _code(built, str(tmp_path / "long.py")))

    assert cost(400) < 5 * cost(100)


def test_an_unchanged_file_is_read_through_once_a_process_and_an_edit_always_is(
    tmp_path: Path, imported: Callable[[str], ModuleType]
) -> None:
    """An edit is read whatever the file's size and date say, as an editor or a checkout can leave both as they were."""
    table = "\n".join(f'    "{n}": ["a", "b", "c"],' for n in range(400))
    files = {f"words_{n}.py": f'SAID = "kind"\nTABLE = {{\n{table}\n}}\n' for n in range(10)}
    above = "\n".join(f"import words_{n}" for n in range(10))
    _put(tmp_path, {**files, "arms.py": f'{above}\n\n\n{MAKE}\n\nv2, v3 = make("x"), make("y")\n'})
    module, written_in = imported("arms"), str(tmp_path / "arms.py")
    first = _steps(lambda: _code(module.v2, written_in))
    assert _steps(lambda: _code(module.v3, written_in)) < first / 5

    then, path = _code(module.v2, written_in), tmp_path / "words_3.py"
    was = path.stat()
    path.write_text(files["words_3.py"].replace("kind", "curt"), encoding="utf-8")
    os.utime(path, ns=(was.st_atime_ns, was.st_mtime_ns))
    assert path.stat().st_size == was.st_size and path.stat().st_mtime_ns == was.st_mtime_ns
    assert moved(then["files"], _code(module.v2, written_in)["files"]) == ["words_3.py"]


def test_a_process_that_read_many_files_reads_an_unedited_one_as_it_did(tmp_path: Path) -> None:
    """What was kept of a file was let go of in parts, and a function read again no longer knew its own definition."""
    source = 'SAID = {}\nSAID.update(a="x")\n\n\ndef v2(case):\n    return v2 and SAID\n'
    v2, written_in = _written(tmp_path, "mine", source).v2, str(tmp_path / "mine.py")
    then = _code(v2, written_in)
    for n in range(40):
        (tmp_path / f"arms_{n}.py").write_text(f"N = {n}\n", encoding="utf-8")
        _code(_written(tmp_path, f"agent_{n}", f"N = {n}\n{MAKE}").make("x"), str(tmp_path / f"arms_{n}.py"))
    assert _code(v2, written_in) == then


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
        for text in (source, now):
            module = _written(tmp_path, "mine", text)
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
