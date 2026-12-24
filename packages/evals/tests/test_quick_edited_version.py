"""A comparison run again after an edit never gives the old version's result as the new one's.

Someone iterating on a prompt edits it and runs the same command again. Known by its name alone, the edited arm looked
like the arm that ran: no call was made and the old prompt's "switch to v2" printed again, or, with cases added, the two
prompts' answers were pooled. Held here:

- where the package holds what an arm is (``Model.prompt``, a ``Log``, a judge's model), an edit starts a new comparison,
  which runs every case on every arm and says what changed;
- where it cannot know (a plain function), a change it can see opens the print and both pages, and one it cannot is not
  claimed either way;
- nothing is said where nothing changed: a comment, a reformatting, a counter a runner keeps;
- a comparison stored before runs recorded their arms is read as neither changed nor the same.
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
from threetears.evals import Eval, Judge, Log, Result
from threetears.evals.analysis import campaign_report_html
from threetears.evals.analysis.report.blocks import DisclosureBlock
from threetears.evals.providers import Model
from threetears.evals.quick.ran import ITSELF, record_of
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
        "below are about the code as it was. To test it as it is now, give the eval a new name (name=)."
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
    held = Model("a-model", base_url="https://user:hunter2@llm.example:8443/v1?api_key=hunter3", api_key="hunter4")
    recorded = json.dumps(record_of(held))
    assert "https://llm.example:8443/v1" in recorded
    assert "hunter" not in recorded and "user" not in recorded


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
