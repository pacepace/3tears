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
- nothing a process holds (a key, the hour, what an object came to hold) is ever called an edit, nor is it digested.
"""

from __future__ import annotations

import functools
import importlib.util
import json
from collections.abc import Callable, Mapping
from pathlib import Path
from types import ModuleType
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
from threetears.evals.quick.ran import ITSELF, pieces_moved, record_of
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
    assert set(one) == {ITSELF, "prompt"} == set(other) and one[ITSELF] == other[ITSELF]
    assert one["prompt"] != other["prompt"]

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
    assert [each for each in moved if each] == [[piece]]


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


async def test_a_second_control_keeps_the_table_of_what_each_version_was_sent() -> None:
    store, provider = InMemoryDocumentStore(), Provider()
    arms = {"v1": provider.model().prompt("Reply: {n}"), "v2": provider.model().prompt("Answer: {n}")}
    result = await _run(store, arms)
    turned = await result.against("v2")
    (kept,) = [block for block in turned.page.blocks if getattr(block, "name", None) == "prompts"]
    assert kept in result.page.blocks and "What each version was sent" in campaign_report_html(turned.page)
