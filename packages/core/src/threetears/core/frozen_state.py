"""immutable bookkeeping for an owner's state: a value is never changed in place, it is replaced whole.

An owner (a copy follower, a fold, a registry) keeps small per-table or per-state bookkeeping beside its Arrow data:
which tables wait, why, at what mark. Each such value is a read-only snapshot (a :class:`~types.MappingProxyType`, a
``frozenset``, a tuple), and a change builds the next snapshot and assigns it in one statement. A reader holding the old
snapshot (a status, a coroutine across an await, a thread handed it) never sees it change under it. Each is per table
or per state, never per key (per-key state is Arrow), so rebuilding one is cheap. A map that does grow with keys or
rows (a standing set of rows held by key) is a :class:`SortedMap`: a persistent B-tree, so a change makes anew only its
key's path, log n, and a snapshot handed out still never changes.

The same shape over weak references (in place of ``weakref.WeakSet`` / ``WeakKeyDictionary`` /
``WeakValueDictionary``) is :mod:`threetears.observe.frozen_weak`, where every 3tears package can reach it.

Stdlib only: shared_arrow, security and the collections import it, so it imports no pyarrow, asyncpg or
threetears.core.collections (shared_arrow importing that package is a cycle; security runs without the arrow extra).
"""

from __future__ import annotations

from bisect import bisect_left, bisect_right
from collections.abc import ItemsView, Iterable, Iterator, Mapping, Sequence, ValuesView
from dataclasses import dataclass
from itertools import chain, repeat
from operator import and_, eq, itemgetter, lshift, or_, xor
from types import MappingProxyType
from typing import Any, Final

__all__ = [
    "EMPTY",
    "HashedMap",
    "SortedMap",
    "frozen",
    "hashed_map",
    "SORTED_MAP_STEP",
    "sorted_map",
    "sorted_map_steps",
    "with_chunk",
    "with_entries",
    "with_entry",
    "with_newest",
    "with_newest_entries",
    "without_entries",
    "without_entry",
]

#: the empty snapshot, shared: it never changes, so every owner may start from it
EMPTY: Final[Mapping[Any, Any]] = MappingProxyType({})


def frozen[K, V](entries: Mapping[K, V] | Iterable[tuple[K, V]] = ()) -> Mapping[K, V]:
    """a read-only snapshot of ``entries``.

    :param entries: a mapping, or its (key, value) pairs
    :ptype entries: Mapping | Iterable[tuple]
    :return: the snapshot
    :rtype: Mapping
    """
    return MappingProxyType(dict(entries))


def with_entry[K, V](mapping: Mapping[K, V], key: K, value: V) -> Mapping[K, V]:
    """``mapping`` with ``key`` set to ``value``, as a new read-only snapshot (a :class:`SortedMap` or
    :class:`HashedMap` stays one).

    :param mapping: the snapshot
    :ptype mapping: Mapping
    :param key: the key
    :ptype key: Any
    :param value: its value
    :ptype value: Any
    :return: the new snapshot
    :rtype: Mapping
    """
    if isinstance(mapping, (SortedMap, HashedMap)):
        return mapping.set(key, value)
    return MappingProxyType({**mapping, key: value})


def with_newest[K, V](mapping: Mapping[K, V], key: K, value: V, *, limit: int | None = None) -> Mapping[K, V]:
    """``mapping`` with ``key`` set to ``value`` as its newest entry, the oldest dropped past ``limit`` (a least
    recently used order: the first entry is the oldest).

    :param mapping: the snapshot
    :ptype mapping: Mapping
    :param key: the key
    :ptype key: Any
    :param value: its value
    :ptype value: Any
    :param limit: the most entries kept; None keeps every one
    :ptype limit: int | None
    :return: the new snapshot
    :rtype: Mapping
    """
    kept = [(held, was) for held, was in mapping.items() if held != key]
    if limit is not None:
        kept = kept[max(0, len(kept) + 1 - limit) :]
    return MappingProxyType({**dict(kept), key: value})


def with_newest_entries[K, V](
    mapping: Mapping[K, V], entries: Mapping[K, V], *, limit: int | None = None
) -> Mapping[K, V]:
    """``mapping`` with every entry of ``entries`` set as its newest, in ``entries``' order, the oldest dropped past
    ``limit``: :func:`with_newest` for a batch, the snapshot built once. WHY: a caller storing n entries one
    :func:`with_newest` at a time copies the whole snapshot n times (quadratic: an ACL evaluation over 300 namespaces
    held its loop 0.8-2.5 s storing its pairs); this copies it once.

    :param mapping: the snapshot
    :ptype mapping: Mapping
    :param entries: the entries to set, oldest first
    :ptype entries: Mapping
    :param limit: the most entries kept; None keeps every one
    :ptype limit: int | None
    :return: the new snapshot
    :rtype: Mapping
    """
    if not entries:
        return mapping
    kept = [(held, was) for held, was in mapping.items() if held not in entries]
    kept.extend(entries.items())
    if limit is not None:
        kept = kept[max(0, len(kept) - limit) :]
    return MappingProxyType(dict(kept))


def with_entries[K, V](mapping: Mapping[K, V], entries: Mapping[K, V]) -> Mapping[K, V]:
    """``mapping`` with every entry of ``entries`` set, as a new read-only snapshot.

    :param mapping: the snapshot
    :ptype mapping: Mapping
    :param entries: the entries to set
    :ptype entries: Mapping
    :return: the new snapshot
    :rtype: Mapping
    """
    return MappingProxyType({**mapping, **entries})


def without_entry[K, V](mapping: Mapping[K, V], key: K) -> Mapping[K, V]:
    """``mapping`` without ``key``, as a new read-only snapshot (the same one when it holds no ``key``; a
    :class:`SortedMap` or :class:`HashedMap` stays one).

    :param mapping: the snapshot
    :ptype mapping: Mapping
    :param key: the key
    :ptype key: Any
    :return: the new snapshot
    :rtype: Mapping
    """
    if key not in mapping:
        return mapping
    if isinstance(mapping, (SortedMap, HashedMap)):
        return mapping.unset(key)
    return MappingProxyType({held: value for held, value in mapping.items() if held != key})


def without_entries[K, V](mapping: Mapping[K, V], keys: Iterable[K]) -> Mapping[K, V]:
    """``mapping`` without any of ``keys``, as a new read-only snapshot.

    :param mapping: the snapshot
    :ptype mapping: Mapping
    :param keys: the keys
    :ptype keys: Iterable
    :return: the new snapshot
    :rtype: Mapping
    """
    gone = frozenset(keys)
    if not gone & mapping.keys():
        return mapping
    return MappingProxyType({held: value for held, value in mapping.items() if held not in gone})


def with_chunk[T](chunks: tuple[tuple[T, ...], ...], chunk: tuple[T, ...]) -> tuple[tuple[T, ...], ...]:
    """``chunks`` with ``chunk`` after them, as a new tuple of tuples: an append-only log that grows with rows or
    messages, replaced whole and never changed in place. The newest chunks are merged while the one before is no larger
    (log-structured), so an entry appended one at a time is copied about log2(n) times over its life, never n, and the
    log holds about log2(n) chunks. Read it in order with ``itertools.chain.from_iterable``.

    :param chunks: the log so far, oldest chunk first
    :ptype chunks: tuple[tuple[T, ...], ...]
    :param chunk: the newest entries, in order
    :ptype chunk: tuple[T, ...]
    :return: the log with them (the same one when ``chunk`` is empty)
    :rtype: tuple[tuple[T, ...], ...]
    """
    if not chunk:
        return chunks
    while chunks and len(chunks[-1]) <= len(chunk):
        chunk = (*chunks[-1], *chunk)
        chunks = chunks[:-1]
    return (*chunks, chunk)


#: the most keys one node of a :class:`SortedMap` holds. A change copies one node a level, so at 100,000 keys (three
#: levels) it copies at most about 3 x 64 keys and children, made by tuple slicing in C
_NODE_MAX: Final = 64

#: the fewest keys a node but the root keeps after a removal: one left with fewer is joined with its neighbour (and the
#: two split again when together they are too many), so the tree stays about log64(n) levels deep
_NODE_MIN: Final = _NODE_MAX // 4


@dataclass(frozen=True, slots=True, eq=False)
class _Node:
    """one node of a :class:`SortedMap`, never changed once made: a change makes new nodes on its path and shares the
    rest with the snapshot before.

    :ivar keys: a leaf's keys, in order; an inner node's children's lowest keys, in order
    :ivar values: a leaf's values, one a key; an inner node's children, one a key
    :ivar leaf: whether this is a leaf
    """

    keys: tuple[Any, ...]
    values: tuple[Any, ...]
    leaf: bool


#: the empty tree's root
_EMPTY_LEAF: Final = _Node((), (), True)


def _child_at(node: _Node, key: object) -> int:
    """which child of an inner node ``key`` belongs under: the last whose lowest key is at or below it (the first when
    it is below all)."""
    return max(bisect_right(node.keys, key) - 1, 0)


def _halves(node: _Node) -> tuple[_Node, ...]:
    """``node`` as it is, or as two halves once it holds more than :data:`_NODE_MAX`."""
    parts: tuple[_Node, ...] = (node,)
    if len(node.keys) > _NODE_MAX:
        half = len(node.keys) // 2
        parts = (
            _Node(node.keys[:half], node.values[:half], node.leaf),
            _Node(node.keys[half:], node.values[half:], node.leaf),
        )
    return parts


def _spliced(node: _Node, start: int, stop: int, parts: tuple[_Node, ...]) -> _Node:
    """an inner node with its children ``start:stop`` replaced by ``parts`` (none of them empty)."""
    return _Node(
        (*node.keys[:start], *(part.keys[0] for part in parts), *node.keys[stop:]),
        (*node.values[:start], *parts, *node.values[stop:]),
        False,
    )


def _set_in(node: _Node, key: object, value: object) -> tuple[tuple[_Node, ...], bool]:
    """``node`` with ``key`` set: itself made anew, or two halves when it grew past :data:`_NODE_MAX`, and whether the
    key is new under it."""
    if node.leaf:
        at = bisect_left(node.keys, key)
        found = at < len(node.keys) and node.keys[at] == key
        rest = at + 1 if found else at
        made = _Node((*node.keys[:at], key, *node.keys[rest:]), (*node.values[:at], value, *node.values[rest:]), True)
        added = not found
    else:
        at = _child_at(node, key)
        parts, added = _set_in(node.values[at], key, value)
        made = _spliced(node, at, at + 1, parts)
    return _halves(made), added


def _unset_in(node: _Node, key: object) -> _Node:
    """``node`` without ``key``, which it holds: it may come back with fewer than :data:`_NODE_MIN` keys, or none (its
    parent then joins it to a neighbour, or drops it)."""
    if node.leaf:
        at = bisect_left(node.keys, key)
        made = _Node((*node.keys[:at], *node.keys[at + 1 :]), (*node.values[:at], *node.values[at + 1 :]), True)
    else:
        at = _child_at(node, key)
        child = _unset_in(node.values[at], key)
        made = _spliced(node, at, at + 1, (child,) if child.keys else ())
        if child.keys and len(child.keys) < _NODE_MIN and len(made.values) > 1:
            # too few: joined with a neighbour, and the two split again when together they are too many
            left = at - 1 if at > 0 else at
            first, second = made.values[left], made.values[left + 1]
            joined = _Node((*first.keys, *second.keys), (*first.values, *second.values), first.leaf)
            made = _spliced(made, left, left + 2, _halves(joined))
    return made


def _leaves(node: _Node) -> Iterator[_Node]:
    """the leaves under ``node``, in key order."""
    if node.leaf:
        yield node
    else:
        for child in node.values:
            yield from _leaves(child)


def _items_from(node: _Node, low: object) -> Iterator[tuple[Any, Any]]:
    """the entries under ``node`` whose key is at or past ``low``, in key order, reading only the path to ``low`` and
    what follows it."""
    if node.leaf:
        at = bisect_left(node.keys, low)
        yield from zip(node.keys[at:], node.values[at:], strict=True)
    else:
        for child in node.values[_child_at(node, low) :]:
            yield from _items_from(child, low)


def _packed(keys: Sequence[Any], values: Sequence[Any], *, leaf: bool) -> list[_Node]:
    """``keys`` and ``values`` (in key order) as the fewest nodes of at most :data:`_NODE_MAX` each, sized evenly so
    each holds at least half that when there are two or more (none when there are no keys)."""
    count = max(-(-len(keys) // _NODE_MAX), 1)
    bounds = [len(keys) * part // count for part in range(count + 1)]
    return [
        _Node(tuple(keys[start:stop]), tuple(values[start:stop]), leaf)
        for start, stop in zip(bounds, bounds[1:], strict=False)
    ]


class _SortedItems[K, V](ItemsView[K, V]):
    """a :class:`SortedMap`'s entries, walked leaf by leaf (not a lookup a key)."""

    def __init__(self, tree: SortedMap[K, V]) -> None:
        super().__init__(tree)
        self.tree = tree

    def __iter__(self) -> Iterator[tuple[K, V]]:
        return chain.from_iterable(zip(leaf.keys, leaf.values, strict=True) for leaf in _leaves(self.tree.root))


class _SortedValues[K, V](ValuesView[V]):
    """a :class:`SortedMap`'s values, walked leaf by leaf."""

    def __init__(self, tree: SortedMap[K, V]) -> None:
        super().__init__(tree)
        self.tree = tree

    def __iter__(self) -> Iterator[V]:
        return chain.from_iterable(leaf.values for leaf in _leaves(self.tree.root))


@dataclass(frozen=True, slots=True, eq=False)
class SortedMap[K, V](Mapping[K, V]):
    """a read-only snapshot of a map that grows with rows or keys, in key order: a persistent B-tree. A change makes
    anew only the nodes on its key's path (about log64(n), each of at most :data:`_NODE_MAX` keys) and shares every
    other node with the snapshot before, so a reader holding that snapshot never sees it change, and a change costs
    log n whatever the map's size or how long it has been changing. What it stores is its live keys and the nodes
    above them: nothing it let go is kept.

    Its keys must be ordered against each other (one type, or tuples of such); a lookup of a key of another type
    raises ``TypeError`` where a dict would answer it is absent. Iteration is in key order.
    :func:`with_entry` and :func:`without_entry` keep one a ``SortedMap``; :meth:`items_from` reads a range.

    Why: a map replaced whole on every change copies every key a change (the hub measured about 8 ms a key added to a
    standing set of 100,000 rows, design-connection-fence-off-the-loop O8a). The log-structured map beside it
    (:class:`_LoggedMap`, a stack of dict chunks merged while no larger, each at most 4,096 keys) copied a bounded number a
    change, but its chunks of 4,096 never merged again: over 100,000 keys, 200,000 random sets and unsets left it 50
    chunks and 271,990 stored slots for 125,224 live keys, both growing for as long as it changed (2026-12-03).
    """

    root: _Node = _EMPTY_LEAF
    _size: int = 0

    def _leaf_at(self, key: object) -> tuple[_Node, int]:
        """the leaf ``key`` belongs in, and its place there (-1 when it is not held)."""
        node = self.root
        while not node.leaf:
            node = node.values[_child_at(node, key)]
        at = bisect_left(node.keys, key)
        held = at < len(node.keys) and node.keys[at] == key
        return node, at if held else -1

    def __getitem__(self, key: K) -> V:
        leaf, at = self._leaf_at(key)
        if at < 0:
            raise KeyError(key)
        value: V = leaf.values[at]
        return value

    def __contains__(self, key: object) -> bool:
        return self._leaf_at(key)[1] >= 0

    def get(self, key: K, default: Any = None) -> Any:
        """``key``'s value, or ``default`` when it is not held: one walk, no exception.

        :param key: the key
        :ptype key: Any
        :param default: what to answer when it is not held
        :ptype default: Any
        :return: the value, or ``default``
        :rtype: Any
        """
        leaf, at = self._leaf_at(key)
        return leaf.values[at] if at >= 0 else default

    def __iter__(self) -> Iterator[K]:
        return chain.from_iterable(leaf.keys for leaf in _leaves(self.root))

    def __len__(self) -> int:
        return self._size

    def items(self) -> ItemsView[K, V]:
        """the entries, in key order.

        :return: a view of them
        :rtype: ItemsView
        """
        return _SortedItems(self)

    def values(self) -> ValuesView[V]:
        """the values, in their keys' order.

        :return: a view of them
        :rtype: ValuesView
        """
        return _SortedValues(self)

    def items_from(self, low: K) -> Iterator[tuple[K, V]]:
        """the entries whose key is at or past ``low``, in key order: a range read, log n to its start. A tuple key's
        leading part as ``low`` starts at the first key under it.

        :param low: where to start
        :ptype low: Any
        :return: the entries from there on
        :rtype: Iterator[tuple]
        """
        return _items_from(self.root, low)

    def set(self, key: K, value: V) -> SortedMap[K, V]:
        """this map with ``key`` set to ``value``.

        :param key: the key
        :ptype key: Any
        :param value: its value
        :ptype value: Any
        :return: the new snapshot
        :rtype: SortedMap
        """
        parts, added = _set_in(self.root, key, value)
        root = parts[0] if len(parts) == 1 else _Node(tuple(part.keys[0] for part in parts), parts, False)
        return SortedMap(root, self._size + 1 if added else self._size)

    def unset(self, key: K) -> SortedMap[K, V]:
        """this map without ``key`` (the same one when it holds no ``key``).

        :param key: the key
        :ptype key: Any
        :return: the new snapshot
        :rtype: SortedMap
        """
        made = self
        if key in self:
            root = _unset_in(self.root, key)
            while not root.leaf and len(root.values) == 1:
                root = root.values[0]
            made = SortedMap(root if root.keys else _EMPTY_LEAF, self._size - 1)
        return made


def sorted_map[K, V](entries: Mapping[K, V] | Iterable[tuple[K, V]] = ()) -> SortedMap[K, V]:
    """a :class:`SortedMap` of ``entries`` (a key given twice keeps its last value, as a dict does), built in one pass
    over them once sorted: every node made once, not one change a key (100,000 entries one change at a time took
    663 ms CPU against 204 ms built so, 2026-12-03). In one call: a build that must let an event loop run between
    bounded steps is :func:`sorted_map_steps`.

    :param entries: a mapping, or its (key, value) pairs
    :ptype entries: Mapping | Iterable[tuple]
    :return: the snapshot
    :rtype: SortedMap
    """
    whole = dict(entries)
    keys: list[Any] = list(whole)
    keys.sort()
    level = _packed(keys, list(map(whole.__getitem__, keys)), leaf=True)
    while len(level) > 1:
        level = _packed([node.keys[0] for node in level], level, leaf=False)
    return SortedMap(level[0] if keys else _EMPTY_LEAF, len(whole))


#: the entries one step of :func:`sorted_map_steps` sorts, places or frees at most (a merge step twice that): the
#: busiest step of a standing set's cold read of 100,000 two-UUID keys took 2-9 ms CPU on a host at load 19-25
#: (2026-12-03), under a serving loop's 50 ms watchdog
SORTED_MAP_STEP: Final = 4096


def _merged_steps(first: list[Any], second: list[Any], step: int) -> Iterator[list[Any] | None]:
    """two sorted runs as one, at most ``2 x step`` entries a step: the next ``step`` of one run and the other's
    entries up to the last of them (found by bisection, never more than ``step``), sorted together in C (two runs: one
    merge). None after each step; the merged run last."""
    made: list[Any] = []
    at_first = at_second = 0
    while at_first < len(first) and at_second < len(second):
        to_first = min(at_first + step, len(first))
        to_second = bisect_right(second, first[to_first - 1], at_second)
        if to_second - at_second > step:
            to_second = at_second + step
            to_first = bisect_right(first, second[to_second - 1], at_first)
        part = first[at_first:to_first] + second[at_second:to_second]
        part.sort()
        made += part
        at_first, at_second = to_first, to_second
        yield None
    made += first[at_first:]
    made += second[at_second:]
    yield made


#: the low bits of an ``int`` sort key, shifted up, that carry its entry's place (:func:`_placed`): room for 2**40
_PLACE_BITS: Final = 40

#: an ``int`` sort key's place, masked out of it
_PLACE_MASK: Final = (1 << _PLACE_BITS) - 1


def _placed(order: Sequence[Any], start: int, stop: int, *, packed: bool) -> list[Any]:
    """``order[start:stop]``, each sort key with its place in ``order``: ``packed`` (int sort keys) as one ``int``
    (the place in its low :data:`_PLACE_BITS` bits, compared in C), else as a (sort key, place) pair. Either sorts by
    the sort key, then the place."""
    run = order[start:stop]
    made: list[Any]
    if packed:
        made = list(map(or_, map(lshift, run, repeat(_PLACE_BITS)), range(start, stop)))
    else:
        made = list(zip(run, range(start, stop), strict=True))
    return made


def _order_of(placed: Any) -> Any:  # noqa: ANN401 -- an int or a (sort key, place) pair
    """the sort key a placed entry carries (:func:`_placed`)."""
    return placed >> _PLACE_BITS if isinstance(placed, int) else placed[0]


def _merged_runs_steps(runs: list[list[Any]], step: int) -> Iterator[list[Any] | None]:
    """sorted runs as one, merged two at a time (:func:`_merged_steps`). None after each step; the sorted list last."""
    while len(runs) > 1:
        merged: list[list[Any]] = []
        for at in range(0, len(runs) - 1, 2):
            for made in _merged_steps(runs[at], runs[at + 1], step):
                if made is not None:
                    merged.append(made)
                else:
                    yield None
        runs = [*merged, *runs[len(merged) * 2 :]]
    yield runs[0] if runs else []


def _repeats_steps(placed: list[Any], step: int, *, packed: bool) -> Iterator[bool | None]:
    """whether sorted placed entries repeat a sort key (a key given twice), each step comparing ``step`` neighbours in
    C: two placed ints share their sort key when they differ only in the place's bits. None after each step; the
    answer last."""
    repeats = False
    first_of = itemgetter(0)
    for start in range(0, len(placed) - 1, step):
        stop = min(start + step, len(placed) - 1)
        if packed:
            repeats = repeats or min(map(xor, placed[start:stop], placed[start + 1 : stop + 1])) <= _PLACE_MASK
        else:
            pairs = (map(first_of, placed[start:stop]), map(first_of, placed[start + 1 : stop + 1]))
            repeats = repeats or any(map(eq, *pairs))
        yield None
    yield repeats


def _last_of_each_steps(placed: list[Any], step: int) -> Iterator[list[Any] | None]:
    """sorted placed entries with only the last (the highest place) of each sort key kept, as a dict keeps a key's
    last value. None after each step; the kept entries last."""
    kept: list[Any] = []
    for start in range(0, len(placed), step):
        stop = min(start + step, len(placed))
        kept += [
            entry
            for at, entry in enumerate(placed[start:stop], start)
            if at + 1 == len(placed) or _order_of(entry) != _order_of(placed[at + 1])
        ]
        yield None
    yield kept


def _picked(items: Sequence[Any], places: Sequence[int]) -> tuple[Any, ...]:
    """``items`` at ``places``, gathered in C."""
    picked = itemgetter(*places)(items)
    return picked if len(places) > 1 else (picked,)


def _level_steps(children: list[_Node], step: int) -> Iterator[list[_Node] | None]:
    """the inner nodes over ``children`` (each over at most :data:`_NODE_MAX` of them, sized evenly as :func:`_packed`
    sizes them), ``step`` children a step. None after each step; the nodes last."""
    count = max(-(-len(children) // _NODE_MAX), 1)
    level: list[_Node] = []
    for part in range(count):
        under = children[len(children) * part // count : len(children) * (part + 1) // count]
        level.append(_Node(tuple(node.keys[0] for node in under), tuple(under), False))
        if (part + 1) % max(step // _NODE_MAX, 1) == 0:
            yield None
    yield level


def sorted_map_steps[K, V](
    keys: list[K], values: list[V], order: list[Any], *, step: int = SORTED_MAP_STEP
) -> Iterator[SortedMap[K, V] | None]:
    """a :class:`SortedMap` of each of ``keys`` onto the value at its place in ``values``, built a bounded step at a
    time so a caller on an event loop lets the loop run between steps (``await asyncio.sleep(0)`` at each None): no
    step sorts, merges, places or frees more than about ``2 x step`` entries, however many there are. A key given
    twice keeps its last value, as a dict does. :func:`sorted_map` builds the same map in one call.

    ``order`` holds each key's sort key, at its place: one that orders exactly as the keys do and is cheap to compare,
    all ints or all tuples (two UUIDs as one ``int``, compared in C where a UUID's own comparison is a Python call).
    The sort keys are sorted carrying their places (:func:`_placed`): sorted runs of ``step``, merged two at a time,
    each merge step the next ``step`` of one run and the other's up to its last (:func:`_merged_steps`); each leaf
    then gathers its keys and values by place, in C. The three lists are the build's: emptied at its end, a step at a
    time, so nothing they alone hold is freed in one stretch.

    Why: one call (:func:`sorted_map`, its entries read into a dict, sorted and packed) held a serving loop for the
    whole build: a standing set's cold read of 100,000 two-UUID keys, 336 ms CPU in one turn (2026-12-03; the numbers
    against the dict it replaced are at :class:`~threetears.epoch.StandingRows`'s cold read).

    :param keys: the keys
    :ptype keys: list[K]
    :param values: each key's value, at the key's place
    :ptype values: list[V]
    :param order: each key's sort key, at the key's place
    :ptype order: list[Any]
    :param step: the entries a step
    :ptype step: int
    :return: None after each step; the map last
    :rtype: Iterator[SortedMap | None]
    """
    packed = bool(order) and isinstance(order[0], int)
    runs: list[list[Any]] = []
    for start in range(0, len(order), step):
        run = _placed(order, start, min(start + step, len(order)), packed=packed)
        run.sort()
        runs.append(run)
        yield None
    placed: list[Any] = []
    for made in _merged_runs_steps(runs, step):
        if made is not None:
            placed = made
        else:
            yield None
    repeated = False
    for found in _repeats_steps(placed, step, packed=packed):
        if found is not None:
            repeated = found
        else:
            yield None
    if repeated:
        for kept in _last_of_each_steps(placed, step):
            if kept is not None:
                placed = kept
            else:
                yield None
    size = len(placed)
    count = -(-size // _NODE_MAX)
    leaves: list[_Node] = []
    # the leaves from the last on, each one's placed entries let go as it is made (a list's tail deleted costs the tail)
    for part in reversed(range(count)):
        start = size * part // count
        tail = placed[start:]
        places = list(map(and_, tail, repeat(_PLACE_MASK)) if packed else map(itemgetter(1), tail))
        del placed[start:]
        leaves.append(_Node(_picked(keys, places), _picked(values, places), True))
        if len(leaves) % max(step // _NODE_MAX, 1) == 0:
            yield None
    leaves.reverse()
    for whole in (order, keys, values):
        while whole:
            del whole[-step:]
            yield None
    level = leaves
    while len(level) > 1:
        for made_level in _level_steps(level, step):
            if made_level is not None:
                level = made_level
            else:
                yield None
    yield SortedMap(level[0] if size else _EMPTY_LEAF, size)


#: the bits of a key's hash one level of a :class:`HashedMap` reads: each inner node has 32 children
_HASH_BITS: Final = 5

#: one level's bits of a key's hash (``_HASH_BITS`` of them), as a mask
_HASH_MASK: Final = (1 << _HASH_BITS) - 1

#: where an inner node of a :class:`HashedMap` keeps how many keys are under it: after its 32 children
_HASH_COUNT: Final = 1 << _HASH_BITS

#: the most keys one leaf of a :class:`HashedMap` holds: one that would hold more is split 32 ways by the next bits
#: of its keys' hashes. A change copies its leaf (a dict, at most this many keys, copied in C) and one 33-slot tuple a
#: level
_LEAF_MAX: Final = 64

#: the fewest keys an inner node of a :class:`HashedMap` keeps after a removal: one left with this many or fewer is
#: gathered back into one leaf, so every inner node stands over more than this many keys and the trie holds its live
#: keys and a bounded share of tuples over them, however long it changes. A quarter of :data:`_LEAF_MAX`, not just
#: under it: a node that split at 65 keys is not gathered again by the next removal, and split by the next set
_LEAF_MIN: Final = _LEAF_MAX // 4

#: the deepest level a :class:`HashedMap` splits a leaf at: past it a 64-bit hash has no bits left to tell keys apart,
#: and the leaf (a dict) holds them all, as a dict holds keys whose hashes are equal
_HASH_DEPTH_MAX: Final = -(-64 // _HASH_BITS)


def _hashed_built(entries: list[tuple[int, Any, Any]], depth: int) -> Any:  # noqa: ANN401 -- a leaf or inner node
    """the node holding ``entries`` (each ``(hash, key, value)``, keys distinct) at ``depth``: one leaf when they are
    at most :data:`_LEAF_MAX` (or no bits are left to split them), else an inner node over 32 parts of them."""
    made: Any = EMPTY
    if len(entries) > _LEAF_MAX and depth < _HASH_DEPTH_MAX:
        shift = _HASH_BITS * depth
        parts: list[list[tuple[int, Any, Any]]] = [[] for _ in range(_HASH_COUNT)]
        for entry in entries:
            parts[(entry[0] >> shift) & _HASH_MASK].append(entry)
        made = (*(_hashed_built(part, depth + 1) for part in parts), len(entries))
    elif entries:
        made = {key: value for _, key, value in entries}
    return made


def _hashed_gathered(node: Any, into: dict[Any, Any]) -> None:  # noqa: ANN401 -- a leaf or inner node
    """every entry under ``node`` added to ``into`` (the caller's own dict)."""
    if type(node) is tuple:
        for child in node[:_HASH_COUNT]:
            _hashed_gathered(child, into)
    else:
        into.update(node)


def _hashed_set(node: Any, key: object, value: object, code: int, depth: int) -> tuple[Any, bool]:  # noqa: ANN401
    """``node`` (at ``depth``; ``code`` the key's hash shifted to this level) with ``key`` set: made anew along the
    key's path, and whether the key is new under it. A leaf grown past :data:`_LEAF_MAX` comes back split."""
    if type(node) is tuple:
        at = code & _HASH_MASK
        child, added = _hashed_set(node[at], key, value, code >> _HASH_BITS, depth + 1)
        made: Any = (*node[:at], child, *node[at + 1 : _HASH_COUNT], node[_HASH_COUNT] + added)
    else:
        added = key not in node
        made = {**node, key: value}
        if added and len(made) > _LEAF_MAX and depth < _HASH_DEPTH_MAX:
            made = _hashed_built([(hash(held), held, was) for held, was in made.items()], depth)
    return made, added


def _hashed_unset(node: Any, key: object, code: int) -> Any:  # noqa: ANN401 -- a leaf or inner node
    """``node`` without ``key``, which it holds (``code`` the key's hash shifted to this level): made anew along the
    key's path, an inner node left with :data:`_LEAF_MIN` keys or fewer gathered into one leaf."""
    if type(node) is tuple:
        at = code & _HASH_MASK
        made: Any = (
            *node[:at],
            _hashed_unset(node[at], key, code >> _HASH_BITS),
            *node[at + 1 : _HASH_COUNT],
            node[_HASH_COUNT] - 1,
        )
        if made[_HASH_COUNT] <= _LEAF_MIN:
            gathered: dict[Any, Any] = {}
            _hashed_gathered(made, gathered)
            made = gathered or EMPTY
    else:
        left = dict(node)
        del left[key]
        made = left or EMPTY
    return made


def _hashed_leaves(node: Any) -> Iterator[Mapping[Any, Any]]:  # noqa: ANN401 -- a leaf or inner node
    """the leaves under ``node``."""
    if type(node) is tuple:
        for child in node[:_HASH_COUNT]:
            yield from _hashed_leaves(child)
    else:
        yield node


class _HashedItems[K, V](ItemsView[K, V]):
    """a :class:`HashedMap`'s entries, walked leaf by leaf (not a lookup a key)."""

    def __init__(self, held: HashedMap[K, V]) -> None:
        super().__init__(held)
        self.held = held

    def __iter__(self) -> Iterator[tuple[K, V]]:
        return chain.from_iterable(leaf.items() for leaf in _hashed_leaves(self.held.root))


class _HashedValues[K, V](ValuesView[V]):
    """a :class:`HashedMap`'s values, walked leaf by leaf."""

    def __init__(self, held: HashedMap[K, V]) -> None:
        super().__init__(held)
        self.held = held

    def __iter__(self) -> Iterator[V]:
        return chain.from_iterable(leaf.values() for leaf in _hashed_leaves(self.held.root))


@dataclass(frozen=True, slots=True, eq=False)
class HashedMap[K, V](Mapping[K, V]):
    """a read-only snapshot of a map that grows with rows or keys, read a key at a time: a persistent hash trie. Each
    inner node is a tuple of 32 children (and how many keys are under it), chosen by five bits of a key's hash a level;
    each leaf is a dict of at most :data:`_LEAF_MAX` keys, never changed once made. A change makes anew only its key's
    leaf and the tuples above it (log32(n) of them) and shares every other node with the snapshot before, so a reader
    holding that snapshot never sees it change, and a change costs log n whatever the map's size or how long it has been
    changing. What it stores is its live keys and the tuples over them: nothing it let go is kept.

    Its keys are any hashable keys, as a dict's (a key of another type is simply absent). Its order is the trie's,
    which is no order to rely on (a string's hash differs from process to process): a reader wanting one sorts.
    :func:`with_entry` and :func:`without_entry` keep one a ``HashedMap``; :func:`hashed_map` builds one in one pass.
    A map read by range is a :class:`SortedMap`.

    Why, and why this shape (2026-12-03; CPU time, median of 7, on a host shared with other builders, load ~13 on 10
    cores; 20,000 grants of the MCP grant cache, keys a UUID and a (UUID, str)): the log-structured map before it
    (``_LoggedMap``, a stack of dict chunks merged while no larger, each at most 4,096 keys) never merged its chunks of
    4,096 again: over 100,000 keys, 200,000 random sets and unsets left it 50 chunks and 272,420 stored slots for
    125,581 live keys, growing for as long as it changed (this trie: 160,462, depth 3). Its ``in`` was a dict lookup a
    chunk, 0.21 us in one chunk. A :class:`SortedMap` holds memory bounded but bisects a node a level in Python: an
    ``in`` 2.75 us, 13x, too slow for the check the grant cache runs on every request. A classic bitmap trie (one key a
    leaf, a popcount a level) read one in 0.95 us and built 20,000 in 181 ms. This trie, its leaves dicts: an ``in``
    0.28 us (a hash, a tuple index a level, a dict lookup in C), a change the same as the logged map's (a grant moved
    across two maps 11.4 us), 20,000 built in 34 ms for the two maps (the logged map: 21 ms), and the fake KV bucket's
    33,786-write refill in 235 ms (logged 407, sorted 410). Leaves of 16 to 1,024 keys measured alike but at the ends
    (16: an ``in`` 0.39 us; 1,024: a change 4x), so 64.
    """

    root: Any = EMPTY
    _size: int = 0

    def _leaf_of(self, key: object) -> Mapping[Any, Any]:
        """the leaf ``key`` belongs in."""
        node = self.root
        code = hash(key)
        while type(node) is tuple:
            node = node[code & _HASH_MASK]
            code >>= _HASH_BITS
        leaf: Mapping[Any, Any] = node
        return leaf

    def __getitem__(self, key: K) -> V:
        value: V = self._leaf_of(key)[key]
        return value

    def __contains__(self, key: object) -> bool:
        # the walk written out, not a call of _leaf_of: this is the check an MCP grant runs on every request
        node = self.root
        code = hash(key)
        while type(node) is tuple:
            node = node[code & _HASH_MASK]
            code >>= _HASH_BITS
        held: bool = key in node
        return held

    def get(self, key: K, default: Any = None) -> Any:
        """``key``'s value, or ``default`` when it is not held: one walk, no exception.

        :param key: the key
        :ptype key: Any
        :param default: what to answer when it is not held
        :ptype default: Any
        :return: the value, or ``default``
        :rtype: Any
        """
        return self._leaf_of(key).get(key, default)

    def __iter__(self) -> Iterator[K]:
        return chain.from_iterable(_hashed_leaves(self.root))

    def __len__(self) -> int:
        return self._size

    def items(self) -> ItemsView[K, V]:
        """the entries, in the trie's order.

        :return: a view of them
        :rtype: ItemsView
        """
        return _HashedItems(self)

    def values(self) -> ValuesView[V]:
        """the values, in their keys' order.

        :return: a view of them
        :rtype: ValuesView
        """
        return _HashedValues(self)

    def set(self, key: K, value: V) -> HashedMap[K, V]:
        """this map with ``key`` set to ``value``.

        :param key: the key
        :ptype key: Any
        :param value: its value
        :ptype value: Any
        :return: the new snapshot
        :rtype: HashedMap
        """
        root, added = _hashed_set(self.root, key, value, hash(key), 0)
        return HashedMap(root, self._size + 1 if added else self._size)

    def unset(self, key: K) -> HashedMap[K, V]:
        """this map without ``key`` (the same one when it holds no ``key``).

        :param key: the key
        :ptype key: Any
        :return: the new snapshot
        :rtype: HashedMap
        """
        made = self
        if key in self:
            made = HashedMap(_hashed_unset(self.root, key, hash(key)), self._size - 1)
        return made


def hashed_map[K, V](entries: Mapping[K, V] | Iterable[tuple[K, V]] = ()) -> HashedMap[K, V]:
    """a :class:`HashedMap` of ``entries`` (a key given twice keeps its last value, as a dict does), built in one pass:
    each key hashed once and every node made once, not one change a key.

    :param entries: a mapping, or its (key, value) pairs
    :ptype entries: Mapping | Iterable[tuple]
    :return: the snapshot
    :rtype: HashedMap
    """
    whole = dict(entries)
    return HashedMap(_hashed_built([(hash(key), key, value) for key, value in whole.items()], 0), len(whole))
