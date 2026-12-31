"""A quick-path comparison run under ``asyncio.run``, as a person runs one, for a test to interrupt with real signals.

``python interrupted_comparison.py <mode> <store>`` runs a comparison of two arms, ``a`` and ``b``, over twelve cases,
into the store file at ``<store>``, scope ``s``, under the name ``interrupted``. It says on stdout, a line each, what
its cells do, so the test can send each signal after the event it waits for and never after a wait of its own:

- ``answered <n> <arm>``: the cell answered at once (the first four cells to start do);
- ``waiting <n> <arm>``: the cell is awaiting I/O that does not come, the loop idle;
- ``spinning <n> <arm>``: the cell is running on the loop thread (mode ``busy`` only, once ``go`` is read on stdin).

``<mode>`` is ``idle``: every later cell waits until it is cut; ``busy``: the same, and the first cell to read ``go``
spins on the loop thread, yielding never, until a signal lands in it; ``continue``: every cell answers at once, the
comparison run again, and the cells it ran are said as ``answered`` lines; or one of the filing modes, in which each
waiting cell answers once ``go`` is read, so an interrupted comparison drains by itself and its filing is what the next
signal lands in:

- ``reading``: the filing's first read of the store says ``filing`` and waits for the next ``go``;
- ``writing``: the write of the campaign itself does;
- ``failing``: the write of the campaign raises.

or one of the judging modes, in which every cell answers at once and a judge with one example grades beside the check,
so the signals land while its example is graded, the comparison's runs already finished:

- ``judging``: the example's judge call says ``judging`` and waits until it is cut;
- ``judging-busy``: it says ``judging`` and spins on the loop thread, says ``cancel asked`` once the first signal has
  asked the comparison to stop, and spins on until the next lands in it;
- ``judging-failing``: as ``judging``, and the write of the campaign raises;
- ``judged``: the example is graded, the comparison run again.

In a filing mode ``torn down`` says that ``asyncio.run`` is cancelling every task, as it does once an interrupt has left
the loop, and ``campaign written`` that a campaign was, each time one is.
"""

from __future__ import annotations

import asyncio
import json
import re
import sys
import threading
import time
from collections.abc import Callable, Mapping
from dataclasses import dataclass
from typing import Any, cast

from threetears.evals import Eval, Example, Judge
from threetears.evals.schema import CompletionClient
from threetears.evals.storage import SqliteDocumentStore

#: The cells that answer at once before the rest wait.
ANSWERED_AT_ONCE = 4
#: A spinning cell's own bound, so a signal that never comes fails the test rather than hanging it.
SPIN_BOUND_S = 120.0
#: The modes whose second signal lands while the interrupted comparison is being filed.
FILING = ("reading", "writing", "failing")
#: The modes whose signals land while the judge's example is graded.
JUDGING = ("judging", "judging-busy", "judging-failing", "judged")
#: The answer the judge's example gives, which no cell does.
EXAMPLE_ANSWER = "the example's own answer"

MODE, STORE = sys.argv[1], sys.argv[2]
#: The task that says the loop is closing, kept so it is not collected.
_TEARDOWN: list[asyncio.Task[None]] = []


def _say(line: str) -> None:
    sys.stdout.write(f"{line}\n")
    sys.stdout.flush()


def correct(case: Mapping[str, Any], answer: str) -> bool:
    """Whether the answer is right."""
    return answer == "right"


class _HeldStore(SqliteDocumentStore):
    """The store, holding the filing of the interrupted comparison at one step until the test says ``go``.

    The comparison is being filed from the moment both its runs are stored cancelled: every later call is filing's.
    """

    def __init__(self, path: str) -> None:
        super().__init__(path)
        self._cancelled: set[str] = set()
        self._held = False
        #: Set by each ``go`` the child reads, the ones after the cells' own.
        self.go = threading.Event()

    def _hold(self) -> None:
        if not self._held:
            self._held = True
            _say("filing")
            self.go.wait(SPIN_BOUND_S)

    def get(self, doc_id: str, scope_id: str) -> dict[str, Any] | None:
        if MODE == "reading" and len(self._cancelled) == 2:
            self._hold()
        return super().get(doc_id, scope_id)

    def upsert(self, document: dict[str, Any], *, if_match: str | None = None, create_only: bool = False) -> None:
        campaign = document["doc_type"] == "eval_campaign"
        if campaign and MODE in ("failing", "judging-failing"):
            raise OSError("the disk is full")
        if campaign and MODE == "writing":
            self._hold()
        super().upsert(document, if_match=if_match, create_only=create_only)
        if document["doc_type"] == "eval_run" and document["status"] == "cancelled":
            self._cancelled.add(document["id"])
        if campaign:
            _say("campaign written")


@dataclass(frozen=True)
class _Reply:
    """One completion, in the attribute names the engine reads."""

    content: str
    stop_reason: str = "end_turn"
    model: str = "scripted/judge"
    served_model: str | None = "scripted/judge"
    input_tokens: int | None = 100
    output_tokens: int | None = 20
    reasoning_tokens: int | None = None
    cost_usd: float | None = 0.001
    price_source: str | None = "scripted"
    temperature: float | None = None


# parity-with: threetears.evals.schema.CompletionClient
class _FakeJudge:
    """Passes every answer, and is held on its example's as the mode says."""

    model_name = "scripted/judge"

    def __init__(self, comparison: asyncio.Task[Any]) -> None:
        self._comparison = comparison

    async def generate(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> _Reply:
        if EXAMPLE_ANSWER in user and MODE != "judged":
            _say("judging")
            if MODE == "judging-busy":
                self._spin()
            await asyncio.Event().wait()
        (key,) = re.findall(r'single key "([^"]+)"', system)
        return _Reply(json.dumps({"reasoning": "reads well", "criteria_scores": {key: "pass"}}))

    def _spin(self) -> None:
        bound = time.monotonic() + SPIN_BOUND_S
        while time.monotonic() < bound and not self._comparison.cancelling():
            pass
        _say("cancel asked")
        while time.monotonic() < bound:
            pass

    async def aclose(self) -> None:
        """Nothing to release."""


async def _say_when_torn_down() -> None:
    """Wait for good, and say when ``asyncio.run`` cancels what is left as the loop closes."""
    try:
        await asyncio.Event().wait()
    except asyncio.CancelledError:
        _say("torn down")
        raise


def _arm(name: str, go: asyncio.Event, started: list[str], spun: list[str]) -> Callable[[Mapping[str, Any]], Any]:
    async def run(case: Mapping[str, Any]) -> str:
        cell = f"{case['n']} {name}"
        started.append(cell)
        if MODE == "continue" or MODE in JUDGING or len(started) <= ANSWERED_AT_ONCE:
            _say(f"answered {cell}")
            return "right"
        _say(f"waiting {cell}")
        await go.wait()
        if MODE in FILING:
            return "right"
        if not spun:
            spun.append(cell)
            _say(f"spinning {cell}")
            bound = time.monotonic() + SPIN_BOUND_S
            while time.monotonic() < bound:
                pass
        await asyncio.Event().wait()
        return "right"

    run.__name__ = name
    return run


async def main() -> None:
    go = asyncio.Event()
    store: SqliteDocumentStore | str = STORE
    if MODE == "busy":

        def read_go() -> None:
            if sys.stdin.readline().strip() == "go":
                go.set()

        asyncio.get_running_loop().add_reader(sys.stdin.fileno(), read_go)
    elif MODE in FILING:
        store = held = _HeldStore(STORE)
        loop = asyncio.get_running_loop()

        def read_each_go() -> None:
            # On a thread, since the go that lets filing on comes once the loop is closing.
            sys.stdin.readline()
            loop.call_soon_threadsafe(go.set)
            sys.stdin.readline()
            held.go.set()

        threading.Thread(target=read_each_go, daemon=True).start()
        _TEARDOWN.append(asyncio.create_task(_say_when_torn_down()))
    graders: list[Any] = [correct]
    if MODE in JUDGING:
        store = _HeldStore(STORE)
        comparison = asyncio.current_task()
        assert comparison is not None
        judge = cast(CompletionClient, _FakeJudge(comparison))
        examples = [Example("plain", EXAMPLE_ANSWER, "pass", "it is plain")]
        graders.append(Judge(judge, {"plain": "It is plain."}, examples=examples))
    started: list[str] = []
    spun: list[str] = []
    arms = {name: _arm(name, go, started, spun) for name in "ab"}
    cases = [{"n": n} for n in range(12)]
    await Eval(cases, arms, graders, k=1, name="interrupted").run(store=store, scope="s")


if __name__ == "__main__":
    asyncio.run(main())
