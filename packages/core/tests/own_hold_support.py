"""the longest a path itself holds the event loop, told apart from the host's own time charged to it (:func:`own_hold`).

Why: ``cpu_gaps_while`` counts the CPU the process spent over each gap of a ticker, which leaves out a host's load (a
preempted thread spends none) but not every moment of the host's: the kernel charges some of its own to whichever
threads are running. On the pool runner brooks-nas, quiet by every probe (Linux, 12 CPUs, 2026-12-24):

- 54 refills of 33,786 rows, all the same work: the longest gap was 1.8-2.8 ms of CPU in 50 of them, 3.0-4.1 ms in
  three and 8.6 ms in one. That one window had five gaps of 4.6-8.6 ms, the loop's thread and the worker's spending at
  once (8.6 ms of CPU in 5.1 ms of wall), with no page fault and no collection: 3.45 ms of it in the worker's hand-over
  of a turn, a call that does a few microseconds' work;
- 100 rounds of 48,000 list entries: 1.2-1.8 ms in every one.

So three CI runs of 102 read the refill at 6.5, 7.5 and 9.9 ms against its 5 ms, and one of 103 the entries at 5.1 ms (in
4.1 ms of wall), of work whose own longest hold is under 3 ms. ``test_arrow_copy`` met the same host
time on the same runner and judges each step of its build at its least over three builds; this is that rule for a
ticker's gaps, which do not line up from run to run, so the whole window's longest is what is compared.
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable
from typing import Final

from threetears.core.testing.loop_lateness import Gap, longest_hold

__all__ = ["own_hold"]

#: the windows a hold must be in, each of them, to be the code's: as many as ``test_arrow_copy``'s builds
_WINDOWS: Final = 3


async def own_hold(window: Callable[[], Awaitable[list[Gap]]], *, bound: float) -> Gap:
    """the longest hold of the window whose longest is the least, over up to :data:`_WINDOWS` windows of the same work.

    The work is the same in every window, so a stretch the code runs too long is too long in each, and the least of
    them still holds it; an interruption of the host's lands in one. A window under ``bound`` ends it: the least can
    only be lower. What it cannot see is a hold the code makes in some windows and not in others: a caller keeps the
    garbage collector off in its windows (the one such hold these paths have, sized by the test process's heap), and
    starts each window from the same state, nothing cached by the one before.

    :param window: runs the work once from its start, and answers its gaps (``cpu_gaps_while``)
    :ptype window: Callable[[], Awaitable[list[Gap]]]
    :param bound: the most CPU seconds a hold may be, the caller's own bound
    :ptype bound: float
    :return: that hold: ``(wall seconds, CPU seconds)``
    :rtype: Gap
    """
    least = longest_hold(await window())
    for _ in range(_WINDOWS - 1):
        if least[1] < bound:
            break
        least = min(least, longest_hold(await window()), key=lambda gap: gap[1])
    return least
