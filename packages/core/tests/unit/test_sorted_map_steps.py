"""sorted_map_steps: the same SortedMap as the one-call build, made a bounded step at a time."""

from __future__ import annotations

import random
from typing import Any

import pytest

from threetears.core.frozen_state import SortedMap, sorted_map, sorted_map_steps


def _built(keys: list[Any], values: list[Any], order: list[Any], step: int) -> tuple[SortedMap[Any, Any], int]:
    """the map the steps build, and how many steps they took."""
    made: SortedMap[Any, Any] = sorted_map()
    steps = 0
    for each in sorted_map_steps(keys, values, order, step=step):
        if each is None:
            steps += 1
        else:
            made = each
    return made, steps


@pytest.mark.parametrize("size", [0, 1, 2, 63, 64, 65, 129, 1_000, 5_000])
@pytest.mark.parametrize("packed", [True, False])
def test_the_steps_build_what_one_call_builds_a_repeated_key_at_its_last_value(size: int, packed: bool) -> None:
    """Flips if the stepped build holds other entries, another order or another shape of answer than :func:`sorted_map`
    of the same entries (a key given twice kept at its last value, as a dict keeps it), for int sort keys (sorted with
    their places packed into one int) and tuple ones (sorted as (sort key, place) pairs), across step boundaries and
    many merge levels; or does not empty the lists it was given; or changes later as a map built in one call does."""
    draw = random.Random(size)
    keys: list[Any] = [(draw.randrange(size * 2 + 1), f"k{draw.randrange(3)}") for _ in range(size)]
    keys += keys[: size // 7]
    values = [draw.random() for _ in keys]
    order: list[Any] = [k[0] * 3 + int(k[1][1:]) if packed else (k[0], k[1]) for k in keys]
    expected = sorted_map(zip(keys, values, strict=True))

    made, _steps = _built(keys, values, order, step=64)

    assert list(made.items()) == list(expected.items())
    assert len(made) == len(expected)
    assert keys == values == order == []
    assert made.set((-1, "k0"), 0.5).unset((-1, "k0")) == expected


class _Compares:
    """how many comparisons the build made."""

    def __init__(self) -> None:
        self.count = 0


class _Counted(str):
    """a sort key's part that counts each comparison and hash made of it."""

    compares: _Compares

    def __hash__(self) -> int:
        self.compares.count += 1
        return str.__hash__(self)

    def __eq__(self, other: object) -> bool:
        self.compares.count += 1
        return str.__eq__(self, other)

    def __lt__(self, other: str) -> bool:
        self.compares.count += 1
        return str.__lt__(self, other)


def test_no_step_compares_more_than_its_share_of_the_entries() -> None:
    """Flips if one step of the build sorts, merges or scans more than about ``2 x step`` entries: at a step of 64 over
    5,000 entries, a step's comparisons stay under 64 x 2 x log2(128) x 4 (a two-part tuple compares each part, equal
    then less), where sorting all 5,000 at once makes about 5,000 x log2(5,000) x 2, over 120,000."""
    compares = _Compares()
    draw = random.Random(7)
    size = 5_000

    def counted(text: str) -> _Counted:
        made = _Counted(text)
        made.compares = compares
        return made

    keys: list[Any] = [(counted(f"{draw.randrange(10**9):09d}"), counted(f"{n:05d}")) for n in range(size)]
    values = list(range(size))
    order: list[Any] = list(keys)
    per_step: list[int] = []
    seen = 0
    for _each in sorted_map_steps(keys, values, order, step=64):
        per_step.append(compares.count - seen)
        seen = compares.count
    assert max(per_step) <= 64 * 2 * 7 * 4, f"compares in the busiest step: {max(per_step)} of {compares.count}"
