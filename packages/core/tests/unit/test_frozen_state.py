"""Read-only snapshots: each change makes a new one and leaves the old one as it was; the module imports stdlib only."""

from __future__ import annotations

import math
import random
import subprocess
import sys
from collections.abc import Iterator, Mapping
from typing import Any

import pytest

from threetears.core.frozen_state import (
    EMPTY,
    HashedMap,
    SortedMap,
    frozen,
    hashed_map,
    logged,
    sorted_map,
    with_chunk,
    with_entries,
    with_entry,
    with_newest,
    with_newest_entries,
    without_entries,
    without_entry,
)

#: refuses pyarrow, asyncpg and the collections package at import, as shared_arrow's cycle and an install
#: without the arrow extra would
BLOCK_HEAVY = """
import importlib.abc, sys
class _Refuse(importlib.abc.MetaPathFinder):
    def find_spec(self, name, path=None, target=None):
        if name.split(".")[0] in ("pyarrow", "asyncpg") or name.startswith("threetears.core.collections"):
            raise ModuleNotFoundError(f"No module named {name!r}", name=name)
        return None
sys.meta_path.insert(0, _Refuse())
"""


def test_a_change_makes_a_new_snapshot_and_leaves_the_one_a_reader_holds() -> None:
    held = with_entry(EMPTY, "a", 1)
    changed = with_entry(held, "b", 2)

    assert dict(held) == {"a": 1}
    assert dict(changed) == {"a": 1, "b": 2}
    assert dict(without_entries(changed, ["a"])) == {"b": 2}
    assert dict(without_entry(changed, "b")) == {"a": 1}
    assert dict(with_entries(held, {"c": 3})) == {"a": 1, "c": 3}
    assert dict(frozen([("x", 9)])) == {"x": 9}
    with pytest.raises(TypeError):
        changed["c"] = 3  # type: ignore[index]


def test_removing_nothing_hands_back_the_same_snapshot() -> None:
    held = with_entry(EMPTY, "a", 1)

    assert without_entry(held, "z") is held
    assert without_entries(held, ["z"]) is held


def test_the_newest_goes_last_and_the_oldest_go_past_the_limit() -> None:
    held = with_newest(with_newest(with_newest(EMPTY, "a", 1), "b", 2), "c", 3)

    assert list(with_newest(held, "a", 1)) == ["b", "c", "a"]
    assert list(with_newest(held, "d", 4, limit=2)) == ["c", "d"]
    assert list(held) == ["a", "b", "c"]


def test_a_batch_goes_newest_in_its_order_as_one_at_a_time_would() -> None:
    held = with_newest(with_newest(with_newest(EMPTY, "a", 1), "b", 2), "c", 3)
    batch = {"a": 10, "d": 4}

    one_at_a_time = with_newest(with_newest(held, "a", 10, limit=3), "d", 4, limit=3)
    assert (
        list(with_newest_entries(held, batch, limit=3).items())
        == list(one_at_a_time.items())
        == [
            ("c", 3),
            ("a", 10),
            ("d", 4),
        ]
    )
    assert list(with_newest_entries(held, batch)) == ["b", "c", "a", "d"]
    assert with_newest_entries(held, {}) is held
    assert list(held) == ["a", "b", "c"]


def test_a_chunked_log_keeps_every_entry_in_order_in_few_chunks() -> None:
    log: tuple[tuple[int, ...], ...] = ()
    seen = []
    for each in range(1_000):
        before = log
        log = with_chunk(log, (each,))
        seen.append(before)

    assert [entry for chunk in log for entry in chunk] == list(range(1_000))
    assert len(log) <= 11
    assert [entry for chunk in seen[500] for entry in chunk] == list(range(500))
    assert with_chunk(log, ()) is log
    assert [entry for chunk in with_chunk(log, (7, 8)) for entry in chunk][-2:] == [7, 8]


def test_it_imports_without_pyarrow_asyncpg_or_the_collections() -> None:
    code = BLOCK_HEAVY + "import threetears.core.frozen_state\n"
    done = subprocess.run([sys.executable, "-c", code], capture_output=True, text=True, check=False)

    assert done.returncode == 0, done.stderr


def test_a_logged_map_reads_as_a_dict_changed_the_same_way_order_included() -> None:
    """Flips if a logged map (:func:`logged`) set and unset a key at a time reads otherwise than a dict changed alike: its
    keys, their order (a key set again keeps its place, one re-added after its removal takes the last), values, size."""
    for seed in range(100):
        draw = random.Random(seed)
        expected: dict[int, float] = {}
        held: Mapping[int, float] = logged()
        for _ in range(draw.randint(1, 300)):
            key = draw.randint(0, 30)
            if draw.random() < 0.3:
                expected.pop(key, None)
                held = without_entry(held, key)
            else:
                value = draw.random()
                expected[key] = value
                held = with_entry(held, key, value)
            assert isinstance(held, type(logged()))
            assert list(held) == list(expected) and len(held) == len(expected) and held == expected
            assert all((key in held) == (key in expected) for key in range(32))


def test_a_logged_map_copies_a_key_about_log2_n_times_and_leaves_its_snapshots_as_they_were() -> None:
    """Flips if setting a key at a time copies the whole map a change (n copies a key, quadratic), or changes a snapshot
    already handed out."""
    held: Mapping[int, int] = logged()
    snapshots: list[Mapping[int, int]] = []
    for key in range(4096):
        held = with_entry(held, key, key)
        assert isinstance(held, type(logged()))
        # a chunk a set bit of the size, each at most half the one before: a key is merged once each time its chunk
        # doubles, about log2(n) times
        assert len(held.chunks) <= (key + 1).bit_length()
        if key % 1024 == 0:
            snapshots.append(held)
    assert len(held) == 4096
    assert [len(snapshot) for snapshot in snapshots] == [1, 1025, 2049, 3073]
    assert dict(snapshots[1]) == {key: key for key in range(1025)}


def _nodes(node: Any) -> Iterator[Any]:  # noqa: ANN401 -- a SortedMap's node, whose class is the module's own
    """every node of a sorted map's tree under ``node``, the node first."""
    yield node
    if not node.leaf:
        for child in node.values:
            yield from _nodes(child)


def _made(before: SortedMap[Any, Any], after: SortedMap[Any, Any]) -> int:
    """the keys and children held by the nodes ``after`` made anew (not shared with ``before``): what a change copied."""
    shared = {id(node) for node in _nodes(before.root)}
    return sum(len(node.values) for node in _nodes(after.root) if id(node) not in shared)


def _stored(held: SortedMap[Any, Any]) -> int:
    """every key and child a sorted map's tree holds: what it keeps in memory, besides the values themselves."""
    return sum(len(node.values) for node in _nodes(held.root))


def test_a_sorted_map_reads_as_a_dict_changed_the_same_way_in_key_order_and_its_snapshots_stay() -> None:
    """Flips if a sorted map (:func:`sorted_map`), built in one pass and then set and unset a key at a time over a few
    thousand generated changes, reads otherwise than a dict changed alike (keys in key order, values, size, membership,
    a range from a key on), or a snapshot taken before a change sees the change."""
    for seed in range(12):
        draw = random.Random(seed)
        start = {(draw.randrange(400), draw.randrange(3)): draw.random() for _ in range(draw.choice([0, 1, 300]))}
        expected = dict(start)
        held: Mapping[tuple[int, int], float] = sorted_map(start)
        kept: list[tuple[Mapping[tuple[int, int], float], dict[tuple[int, int], float]]] = []
        for step in range(3000):
            key = (draw.randrange(400), draw.randrange(3))
            if draw.random() < 0.45:
                expected.pop(key, None)
                held = without_entry(held, key)
            else:
                value = draw.random()
                expected[key] = value
                held = with_entry(held, key, value)
            assert isinstance(held, SortedMap)
            assert len(held) == len(expected) and (key in held) == (key in expected)
            assert held.get(key) == expected.get(key)
            if step % 250 == 0:
                kept.append((held, dict(expected)))
                assert list(held) == sorted(expected) and held == expected
                assert list(held.values()) == [expected[each] for each in sorted(expected)]
                low = (draw.randrange(400),)
                assert list(held.items_from(low)) == [
                    (each, expected[each]) for each in sorted(expected) if each >= low
                ]
        for snapshot, then in kept:
            assert dict(snapshot.items()) == then and list(snapshot) == sorted(then), (
                "a later change reached a snapshot"
            )


def test_a_sorted_map_change_copies_its_path_not_the_map() -> None:
    """Flips if one set (a new key, a replaced one) or unset of a sorted map of 100,000 keys makes anew more than a
    small multiple of log2(n) keys and children (a map replaced whole copies all 100,000), or changes the map before."""
    size = 100_000
    bound = 16 * math.log2(size)
    held = sorted_map((key * 2, key) for key in range(size))
    draw = random.Random(7)
    worst = 0
    for step in range(400):
        key = draw.randrange(4 * size)
        changed = held.unset(key) if step % 2 else held.set(key, -step)
        worst = max(worst, _made(held, changed))
        held = changed
    added = held.set(-1, 0)
    assert -1 not in held and -1 in added
    assert worst <= bound, f"one change made {worst} keys and children anew at {size} keys; bound {bound:.0f}"
    assert held.unset(-5) is held, "unsetting a key not held is no change"


def test_a_sorted_map_keeps_only_its_live_keys_however_long_it_changes() -> None:
    """Flips if 200,000 random sets and unsets over a map of 100,000 keys leave it storing more than a small multiple of
    its live keys (the log-structured map kept every 4,096 changes as one more chunk for ever: 271,990 stored slots for
    125,224 live keys and growing), or a lookup's depth grows with the changes."""
    size = 100_000
    held = sorted_map((key, key) for key in range(size))
    depth = sum(1 for _ in _path(held))
    draw = random.Random(11)
    for step in range(200_000):
        key = draw.randrange(2 * size)
        held = held.unset(key) if draw.random() < 0.3 else held.set(key, step)
    assert _stored(held) <= 2 * len(held), f"{_stored(held)} stored for {len(held)} live keys"
    assert sum(1 for _ in _path(held)) <= depth + 1


def _path(held: SortedMap[Any, Any]) -> Iterator[Any]:
    """the nodes from the root down the first child to a leaf: the tree's depth."""
    node = held.root
    yield node
    while not node.leaf:
        node = node.values[0]
        yield node


def test_a_sorted_map_built_whole_matches_one_built_a_key_at_a_time() -> None:
    """Flips if the one-pass build (:func:`sorted_map` of many entries) holds otherwise than the same entries set one at
    a time, keeps a key given twice other than at its last value, or leaves the empty map anything but empty."""
    draw = random.Random(5)
    pairs = [(draw.randrange(5000), draw.random()) for _ in range(4000)]
    whole = sorted_map(pairs)
    one_at_a_time: SortedMap[int, float] = sorted_map()
    for key, value in pairs:
        one_at_a_time = one_at_a_time.set(key, value)
    assert list(whole.items()) == list(one_at_a_time.items()) == sorted(dict(pairs).items())
    assert len(whole) == len(dict(pairs))
    empty: SortedMap[int, float] = sorted_map()
    assert dict(empty) == {} and len(empty) == 0 and list(empty.items_from(3)) == []
    assert sorted_map({1: "a"}).unset(1) == {}


#: keys whose hashes are all equal (an int's hash is taken modulo 2**61 - 1): a hashed map holds them in one leaf once
#: no bits are left to tell them apart, as a dict holds keys of equal hashes
_COLLIDING = [each * (2**61 - 1) for each in range(1, 90)]


def _hashed_nodes(node: Any) -> Iterator[Any]:  # noqa: ANN401 -- a hashed map's node: a tuple, or a leaf mapping
    """every node of a hashed map's trie under ``node``, the node first."""
    yield node
    if type(node) is tuple:
        for child in node[:32]:
            yield from _hashed_nodes(child)


def _hashed_made(before: HashedMap[Any, Any], after: HashedMap[Any, Any]) -> int:
    """the keys and slots held by the nodes ``after`` made anew (not shared with ``before``): what a change copied."""
    shared = {id(node) for node in _hashed_nodes(before.root)}
    return sum(len(node) for node in _hashed_nodes(after.root) if id(node) not in shared)


def _hashed_stored(held: HashedMap[Any, Any]) -> int:
    """every key and slot a hashed map's trie holds: what it keeps in memory, besides the keys and values themselves."""
    return sum(len(node) for node in _hashed_nodes(held.root))


def _hashed_depth(node: Any) -> int:  # noqa: ANN401 -- a hashed map's node
    """the most inner nodes on any path from ``node`` to a leaf."""
    return 1 + max(_hashed_depth(child) for child in node[:32]) if type(node) is tuple else 0


def test_a_hashed_map_reads_as_a_dict_changed_the_same_way_and_its_snapshots_stay() -> None:
    """Flips if a hashed map (:func:`hashed_map`), built in one pass and then set and unset a key at a time over a few
    thousand generated changes (enough keys to split leaves and gather them again, and keys whose hashes are equal),
    reads otherwise than a dict changed alike (keys, values, size, membership, a missing key), or a snapshot taken
    before a change sees the change."""
    for seed in range(12):
        draw = random.Random(seed)
        pool: list[Any] = [*range(400), *(("t", each) for each in range(200)), *_COLLIDING]
        start = {draw.choice(pool): draw.random() for _ in range(draw.choice([0, 1, 300]))}
        expected = dict(start)
        held: Mapping[Any, float] = hashed_map(start)
        kept: list[tuple[Mapping[Any, float], dict[Any, float]]] = []
        for step in range(3000):
            key = draw.choice(pool)
            if draw.random() < 0.45:
                expected.pop(key, None)
                held = without_entry(held, key)
            else:
                value = draw.random()
                expected[key] = value
                held = with_entry(held, key, value)
            assert isinstance(held, HashedMap)
            assert len(held) == len(expected) and (key in held) == (key in expected)
            assert held.get(key) == expected.get(key)
            if step % 250 == 0:
                kept.append((held, dict(expected)))
                assert held == expected and sorted(map(repr, held)) == sorted(map(repr, expected))
                assert sorted(held.values()) == sorted(expected.values())
                assert "absent" not in held and held.get("absent", 7) == 7
        for snapshot, then in kept:
            assert dict(snapshot.items()) == then and len(list(snapshot)) == len(then), (
                "a later change reached a snapshot"
            )
    with pytest.raises(KeyError):
        hashed_map({1: "a"})[2]
    with pytest.raises(TypeError):
        [] in hashed_map({1: "a"})  # noqa: B015 -- an unhashable key is refused, as a dict refuses it


def test_a_hashed_map_change_copies_its_path_not_the_map() -> None:
    """Flips if one set (a new key, a replaced one) or unset of a hashed map of 100,000 keys makes anew more than its
    leaf (at most 64 keys, 65 split 32 ways) and one 33-slot tuple a level above it (a map replaced whole copies all
    100,000), or changes the map before."""
    size = 100_000
    bound = 2 * 64 + 33 * (math.ceil(math.log(size, 32)) + 1)
    held = hashed_map((key * 2, key) for key in range(size))
    draw = random.Random(7)
    worst = 0
    for step in range(400):
        key = draw.randrange(4 * size)
        changed = held.unset(key) if step % 2 else held.set(key, -step)
        worst = max(worst, _hashed_made(held, changed))
        held = changed
    added = held.set(-1, 0)
    assert -1 not in held and -1 in added
    assert worst <= bound, f"one change made {worst} keys and slots anew at {size} keys; bound {bound}"
    assert held.unset(-5) is held, "unsetting a key not held is no change"


def test_a_hashed_map_keeps_only_its_live_keys_however_long_it_changes() -> None:
    """Flips if 200,000 random sets and unsets over a map of 100,000 keys leave it storing more than twice its live
    keys, or a lookup's depth grows with the changes. The log-structured map before it (``logged``) failed this at the
    0.96.6 base: the same changes left it 50 chunks and 272,420 stored slots for 125,581 live keys (2.17x), growing for
    as long as it changed; this map stores 160,462 (1.28x, 2026-12-03)."""
    size = 100_000
    held = hashed_map(((key,), key) for key in range(size))
    depth = _hashed_depth(held.root)
    draw = random.Random(11)
    for step in range(200_000):
        key = (draw.randrange(2 * size),)
        held = held.unset(key) if draw.random() < 0.3 else held.set(key, step)
    assert _hashed_stored(held) <= 2 * len(held), f"{_hashed_stored(held)} stored for {len(held)} live keys"
    assert _hashed_depth(held.root) <= depth + 1


def test_a_hashed_map_built_whole_matches_one_built_a_key_at_a_time() -> None:
    """Flips if the one-pass build (:func:`hashed_map` of many entries) holds otherwise than the same entries set one at
    a time (the same trie, node for node, since only sets made it), keeps a key given twice other than at its last
    value, or leaves the empty map anything but empty."""
    draw = random.Random(5)
    pairs: list[tuple[Any, float]] = [(draw.randrange(5000), draw.random()) for _ in range(4000)]
    pairs += [(key, draw.random()) for key in _COLLIDING]
    whole = hashed_map(pairs)
    one_at_a_time: HashedMap[Any, float] = hashed_map()
    for key, value in pairs:
        one_at_a_time = one_at_a_time.set(key, value)
    assert dict(whole) == dict(one_at_a_time) == dict(pairs)
    assert whole.root == one_at_a_time.root
    assert len(whole) == len(one_at_a_time) == len(dict(pairs))
    empty: HashedMap[int, float] = hashed_map()
    assert dict(empty) == {} and len(empty) == 0 and 3 not in empty
    assert hashed_map({1: "a"}).unset(1) == {}
