"""own_hold: a hold in every window of the same work is the code's; one in a single window is the host's."""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from threetears.core.testing.loop_lateness import Gap

from packages.core.tests.own_hold_support import own_hold

#: the bound the holds below are judged against
_BOUND = 0.005


def _scripted(*longest: float) -> tuple[Callable[[], Awaitable[list[Gap]]], list[float]]:
    """windows whose longest holds are ``longest`` in turn, each beside a short gap, and the holds handed out so far."""
    left = list(longest)
    taken: list[float] = []

    async def window() -> list[Gap]:
        taken.append(left.pop(0))
        return [(0.002, 0.001), (taken[-1], taken[-1])]

    return window, taken


async def test_a_hold_in_every_window_is_the_codes() -> None:
    """Flips if a hold past the bound in each window is excused: the least of them is answered, still past it."""
    window, taken = _scripted(0.0750, 0.0062, 0.0700)
    assert await own_hold(window, bound=_BOUND) == (0.0062, 0.0062)
    assert taken == [0.0750, 0.0062, 0.0700]


@pytest.mark.parametrize("longest", [(0.0099, 0.0020), (0.0099, 0.0065, 0.0020)], ids=["one", "two"])
async def test_an_interruption_some_window_is_free_of_is_not_the_codes(longest: tuple[float, ...]) -> None:
    """Flips if the host's time in one window (the pool's 9.9 ms reading of a 2 ms hold) is judged as the code's."""
    window, taken = _scripted(*longest)
    assert await own_hold(window, bound=_BOUND) == (0.0020, 0.0020)
    assert taken == list(longest)


async def test_a_window_under_the_bound_ends_it() -> None:
    """Flips if a passing window is measured again: each is seconds on a runner the suite holds alone."""
    window, taken = _scripted(0.0020, 0.0010, 0.0010)
    assert await own_hold(window, bound=_BOUND) == (0.0020, 0.0020)
    assert taken == [0.0020]
