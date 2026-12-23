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

In a filing mode ``torn down`` says that ``asyncio.run`` is cancelling every task, as it does once an interrupt has left
the loop, and ``campaign written`` that a campaign was, each time one is.
"""

from __future__ import annotations

import asyncio
import sys
import threading
import time
from collections.abc import Callable, Mapping
from typing import Any

from threetears.evals import Eval
from threetears.evals.storage import SqliteDocumentStore

#: The cells that answer at once before the rest wait.
ANSWERED_AT_ONCE = 4
#: A spinning cell's own bound, so a signal that never comes fails the test rather than hanging it.
SPIN_BOUND_S = 120.0
#: The modes whose second signal lands while the interrupted comparison is being filed.
FILING = ("reading", "writing", "failing")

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
        if campaign and MODE == "failing":
            raise OSError("the disk is full")
        if campaign and MODE == "writing":
            self._hold()
        super().upsert(document, if_match=if_match, create_only=create_only)
        if document["doc_type"] == "eval_run" and document["status"] == "cancelled":
            self._cancelled.add(document["id"])
        if campaign:
            _say("campaign written")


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
        if MODE == "continue" or len(started) <= ANSWERED_AT_ONCE:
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
    started: list[str] = []
    spun: list[str] = []
    arms = {name: _arm(name, go, started, spun) for name in "ab"}
    cases = [{"n": n} for n in range(12)]
    await Eval(cases, arms, [correct], k=1, name="interrupted").run(store=store, scope="s")


if __name__ == "__main__":
    asyncio.run(main())
