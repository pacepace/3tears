"""a table's standing rows, held by key and kept by the rows that change: never a whole read after the first.

Many passes want "every row of a table that stands": every active agent, every active customer, every pod serving
an object store. Each read the table whole for itself. Here such a set is read once, cold (its first question, or the
first after the table's reset), and then kept by the rows each write names (:class:`~threetears.epoch.RowFollower`):
a changed row names its whole key, that one row is read by it (:func:`~threetears.core.keyed.read_keyed`), and held
or let go as :attr:`Standing.member` now judges it. The set is never read whole again.

The cold read is the caller's (``cold=``): written where the table is named, so the repository that owns the table
declares it a cold start (``threetears.core.declared.whole_read``) beside its proof and speed test. Nothing here
writes SQL over the table but the keyed read of a changed row.

A caller asks for the keys it holds (:meth:`StandingRows.keys`), whether it holds one key
(:meth:`StandingRows.holds`, one lookup, never a walk), one held row by its key (:meth:`StandingRows.held_row`), the
keys whose row has a value in a column the set declared it is found by (:meth:`StandingRows.found_by`, a range read of
a second map, never a walk), a count (:meth:`StandingRows.count`), the held columns (:meth:`StandingRows.held`), or the
rows themselves, read by those keys (:meth:`StandingRows.read`), each read row judged again so a row that stopped
standing since is never answered.

A cold read taken before :meth:`StandingRows.follow` (a process's start sweeps long before it follows) is followed
from the generation read just before it (:func:`~threetears.epoch.cold_read_generations`), so no row written between
the two is missed.

A caller that acts on each row that starts or stops standing (re-enrolling a principal whose membership was deleted,
removing one whose principal went) passes ``on_change=``: told each followed change to what is held, once the set
holds it, with the row held before and after. The cold read is no change: such a caller converges its own state
against :meth:`StandingRows.keys` after it, as it would after a reset. It knows one happened by
:attr:`StandingRows.cold_reads`, which moves at each cold read (the first question, and the first after each reset):
a caller holding state derived from the set checks it at each question, after the question settled the set, and
rebuilds from :meth:`StandingRows.held` when it moved.
"""

from __future__ import annotations

import asyncio
from itertools import islice, repeat, takewhile
from collections.abc import Awaitable, Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from operator import attrgetter, itemgetter
from typing import Any, Final
from uuid import UUID

from threetears.core.collections.registry import CollectionRegistry
from threetears.core.frozen_state import SORTED_MAP_STEP, SortedMap, sorted_map, sorted_map_steps
from threetears.core.keyed import KeyBatch, read_keyed
from threetears.observe import contain, get_logger

from threetears.epoch.generation import EpochGenerationReader
from threetears.epoch.row_follower import RowFollower, cold_read_generations

__all__ = ["Standing", "StandingRows"]

log = get_logger(__name__)

#: the keys :meth:`StandingRows.read` names in one statement
_READ_PAGE: Final[int] = 500

#: what :class:`StandingRows` tells a caller of one followed change: the row's key, the row held before (None when it
#: did not stand) and the row held now (None when it stopped standing)
OnChange = Callable[[tuple[Any, ...], Mapping[str, Any] | None, Mapping[str, Any] | None], Awaitable[None]]

#: how a change note's key value (always text) is made the key column's value, by the column's SQL type
_PARSE: Final[Mapping[str, Callable[[str], Any]]] = {"uuid": UUID, "text": str, "bigint": int, "integer": int}

#: the Python type a held key's part has, by the key column's SQL type (what :meth:`StandingRows.holds` checks a
#: caller's key against: a part of another type is a usage error, never a quiet "not held")
_PART_TYPE: Final[Mapping[str, type]] = {"uuid": UUID, "text": str, "bigint": int, "integer": int}


#: each integer-like key type as a part of a key packed into one ``int``: its width in bits, and what is added to make
#: its values non-negative
_PACKED: Final[Mapping[str, tuple[int, int]]] = {"uuid": (128, 0), "bigint": (64, 2**63), "integer": (64, 2**63)}

#: a UUID's 128-bit int, read in C
_UUID_INT: Final = attrgetter("int")


def _sort_key(kinds: tuple[str, ...]) -> Callable[[tuple[Any, ...]], Any]:
    """what a cold-read row's key is sorted by when the held map is built: one ``int`` when every key column is a UUID
    or an integer (each part in its own fixed width, so the ints order as the keys do), else a tuple with each UUID as
    its ``int``. A UUID compares by a Python call, its ``int`` (and one int against another) in C: 100,000 keys of two
    UUIDs sorted in 394 ms by the UUIDs, 122 ms by tuples of their ints, 24 ms as one int each (2026-12-03).

    A key of UUIDs only, of any width, is one expression a row (the ints shifted and or-ed, or for four parts and more
    their 16 big-endian bytes each joined in C): the same int the packed loop below makes, without its Python loop over
    the parts. A found-by lookup on a UUID column of a two-UUID key sorts three UUIDs: 17,143 of them took 9-15 ms by
    that loop where two UUIDs' one expression took 1.3 ms (Apple M4, best of 7, 2026-12-04).

    :param kinds: each part's SQL type, in order (a held key's :attr:`Standing.key_types`; a found-by entry's column
        type, then the key's)
    :ptype kinds: tuple[str, ...]
    :return: a key's sort key
    :rtype: Callable[[tuple[Any, ...]], Any]
    """
    made: Callable[[tuple[Any, ...]], Any]
    if kinds == ("uuid",):
        made = lambda key: key[0].int  # noqa: E731 -- the common shapes, one expression a row
    elif kinds == ("uuid", "uuid"):
        made = lambda key: key[0].int << 128 | key[1].int  # noqa: E731
    elif kinds == ("uuid", "uuid", "uuid"):
        made = lambda key: (key[0].int << 128 | key[1].int) << 128 | key[2].int  # noqa: E731
    elif kinds and all(kind == "uuid" for kind in kinds):
        # 0.6 us a three-UUID key where the shifts above take 0.18 us and the packed loop 0.4 us, so only past three
        made = lambda key: int.from_bytes(b"".join(map(int.to_bytes, map(_UUID_INT, key), repeat(16))))  # noqa: E731
    elif "text" in kinds:
        uuids = tuple(kind == "uuid" for kind in kinds)
        made = lambda key: tuple(part.int if uuid else part for part, uuid in zip(key, uuids, strict=True))  # noqa: E731
    else:
        packed = tuple((kind == "uuid", *_PACKED[kind]) for kind in kinds)

        def made(key: tuple[Any, ...]) -> int:
            value = 0
            for part, (uuid, width, offset) in zip(key, packed, strict=True):
                value = value << width | ((part.int if uuid else part) + offset)
            return value

    return made


def _found_sort_key(kind: str, key_types: tuple[str, ...]) -> Callable[[Any, Any, tuple[Any, ...]], Any]:
    """what a found-by entry ``(value, *key)`` is sorted by, made from what the cold read's pass has at hand: the value,
    the key's own sort key (:func:`_sort_key` of :attr:`Standing.key_types`) and the entry. Always the very sort key
    :func:`_sort_key` of ``(kind, *key_types)`` makes of the entry; when the key packs into one int (no text part) and
    the value does too, it is the value's packed int shifted past the key's and or-ed with the key's int already made,
    so no part of the key is read again.

    :param kind: the found-by column's SQL type
    :ptype kind: str
    :param key_types: the key's SQL types, in order
    :ptype key_types: tuple[str, ...]
    :return: an entry's sort key, from (value, key's sort key, entry)
    :rtype: Callable[[Any, Any, tuple[Any, ...]], Any]
    """
    made: Callable[[Any, Any, tuple[Any, ...]], Any]
    if "text" not in key_types and kind in _PACKED:
        width = sum(_PACKED[part][0] for part in key_types)
        offset = _PACKED[kind][1]
        if kind == "uuid":
            made = lambda value, at, _entry: value.int << width | at  # noqa: E731 -- one expression a row
        else:
            made = lambda value, at, _entry: (value + offset) << width | at  # noqa: E731
    else:
        of_entry = _sort_key((kind, *key_types))
        made = lambda _value, _at, entry: of_entry(entry)  # noqa: E731
    return made


def _key_getter(columns: Sequence[str]) -> Callable[[Mapping[str, Any]], tuple[Any, ...]]:
    """a row's key, made in C (one ``itemgetter``; a one-column key wrapped in its tuple).

    :param columns: the key's columns, in declared order
    :ptype columns: Sequence[str]
    :return: a row's key
    :rtype: Callable[[Mapping[str, Any]], tuple[Any, ...]]
    """
    made: Callable[[Mapping[str, Any]], tuple[Any, ...]] = itemgetter(*columns)
    if len(columns) == 1:
        column = columns[0]
        made = lambda row: (row[column],)  # noqa: E731
    return made


@dataclass(frozen=True)
class Standing:
    """which rows of a table stand, and what of each is held.

    :ivar table: the table, a TRUSTED identifier
    :ivar key: its whole primary key, in declared order (the order a change note names a key's values in)
    :ivar key_types: each key column's SQL type (``uuid``, ``text``, ``bigint``, ``integer``)
    :ivar held: the columns held for each standing row besides its key: every column :attr:`member` reads, and any a
        caller narrows the held rows by
    :ivar member: whether a row (its key and :attr:`held` columns) stands; the one judge, of the cold read's rows and
        of every changed row
    :ivar found_by: the columns the set can be asked to find its rows by (:meth:`StandingRows.found_by`), each a key
        column or a :attr:`held` one; each costs a second map kept beside the held rows (that method's why). None
        declared, none is kept
    :ivar found_by_types: each :attr:`found_by` column's SQL type (``uuid``, ``text``, ``bigint``, ``integer``), in the
        same order; a key column's is its :attr:`key_types` one
    """

    table: str
    key: tuple[str, ...]
    key_types: tuple[str, ...]
    held: tuple[str, ...]
    member: Callable[[Mapping[str, Any]], bool]
    found_by: tuple[str, ...] = ()
    found_by_types: tuple[str, ...] = ()

    def __post_init__(self) -> None:
        if not self.key or len(self.key) != len(self.key_types):
            raise ValueError(f"{self.table}: one SQL type per key column, {self.key} against {self.key_types}")
        unknown = sorted(set(self.key_types) - set(_PARSE))
        if unknown:
            raise ValueError(f"{self.table}: key types {unknown} are not among {sorted(_PARSE)}")
        overlap = sorted(set(self.key) & set(self.held))
        if overlap:
            raise ValueError(f"{self.table}: {overlap} are key columns, held already")
        self._check_found_by()

    def _check_found_by(self) -> None:
        """refuse a found-by declaration the set could not keep: a column it does not hold, one named twice, or one
        without its own SQL type (a key column's must be its key type).

        :return: nothing
        :rtype: None
        :raises ValueError: when the declaration is not one the set can keep
        """
        found, kinds = self.found_by, self.found_by_types
        if len(found) != len(kinds):
            raise ValueError(f"{self.table}: one SQL type per found-by column, {found} against {kinds}")
        if len(set(found)) != len(found):
            raise ValueError(f"{self.table}: a found-by column is named twice in {found}")
        unknown = sorted(set(kinds) - set(_PART_TYPE))
        if unknown:
            raise ValueError(f"{self.table}: found-by types {unknown} are not among {sorted(_PART_TYPE)}")
        unheld = [column for column in found if column not in self.columns]
        if unheld:
            raise ValueError(f"{self.table}: found-by columns {unheld} are neither key nor held columns {self.columns}")
        typed = dict(zip(self.key, self.key_types, strict=True))
        mistyped = [
            column for column, kind in zip(found, kinds, strict=True) if column in typed and typed[column] != kind
        ]
        if mistyped:
            raise ValueError(f"{self.table}: found-by key columns {mistyped} are declared other than as keyed {typed}")

    @property
    def columns(self) -> tuple[str, ...]:
        """every column held of a row: its key, then :attr:`held`.

        :return: the columns
        :rtype: tuple[str, ...]
        """
        return (*self.key, *self.held)

    def key_of(self, row: Mapping[str, Any]) -> tuple[Any, ...]:
        """a row's key.

        :param row: the row
        :ptype row: Mapping[str, Any]
        :return: its key's values, in declared order
        :rtype: tuple[Any, ...]
        """
        return tuple(row[column] for column in self.key)

    def parse(self, named: Sequence[str]) -> tuple[Any, ...]:
        """a change note's key (each value as text) as the key's values.

        :param named: the note's key values, in declared order
        :ptype named: Sequence[str]
        :return: the key's values
        :rtype: tuple[Any, ...]
        :raises ValueError: when the note names a key of another length
        """
        if len(named) != len(self.key):
            raise ValueError(f"{self.table}: a change note named {len(named)} key values; the key is {self.key}")
        return tuple(_PARSE[kind](value) for kind, value in zip(self.key_types, named, strict=True))


def _found_value(table: str, column: str, part: type, value: Any) -> Any:  # noqa: ANN401 -- a found-by value
    """a held row's found-by value, refused when it is not of its column's declared type (a lookup holding values of
    two types could not order them).

    :param table: the table, for the error
    :ptype table: str
    :param column: the column
    :ptype column: str
    :param part: its declared Python type
    :ptype part: type
    :param value: the row's value, not None
    :ptype value: Any
    :return: the value
    :rtype: Any
    :raises ValueError: when it is of another type
    """
    if not isinstance(value, part):
        raise ValueError(f"{table}: found-by column {column!r} holds {value!r}, not a {part.__name__}")
    return value


def _refound(
    lookup: SortedMap[tuple[Any, ...], None],
    key: tuple[Any, ...],
    before: Mapping[str, Any] | None,
    after: Mapping[str, Any] | None,
    column: str,
    part: type,
    table: str,
) -> SortedMap[tuple[Any, ...], None]:
    """one found-by lookup as one held row's change leaves it: the entry of its value before let go, the one of its
    value after held (a NULL value has none).

    :param lookup: the lookup
    :ptype lookup: SortedMap[tuple[Any, ...], None]
    :param key: the row's key
    :ptype key: tuple[Any, ...]
    :param before: the row held before, or None
    :ptype before: Mapping[str, Any] | None
    :param after: the row held now, or None
    :ptype after: Mapping[str, Any] | None
    :param column: the found-by column
    :ptype column: str
    :param part: its declared Python type
    :ptype part: type
    :param table: the table, for the error
    :ptype table: str
    :return: the lookup after the change
    :rtype: SortedMap[tuple[Any, ...], None]
    :raises ValueError: when the value after is not of ``part``
    """
    old = before[column] if before is not None else None
    new = after[column] if after is not None else None
    made = lookup
    if old != new:
        if old is not None:
            made = made.unset((old, *key))
        if new is not None:
            made = made.set((_found_value(table, column, part, new), *key), None)
    return made


async def _lookup_steps(entries: list[tuple[Any, ...]], order: list[Any]) -> SortedMap[tuple[Any, ...], None]:
    """one found-by lookup of ``entries``, each ``(value, *key)`` with its sort key at its place in ``order``, built a
    bounded step at a time (:func:`~threetears.core.frozen_state.sorted_map_steps`), the loop let run between steps.
    The lists are the build's, emptied by it.

    :param entries: the entries
    :ptype entries: list[tuple[Any, ...]]
    :param order: each entry's sort key, at its place
    :ptype order: list[Any]
    :return: the lookup, each entry's value None
    :rtype: SortedMap[tuple[Any, ...], None]
    """
    made: SortedMap[tuple[Any, ...], None] = sorted_map()
    for step in sorted_map_steps(entries, [None] * len(entries), order):
        if step is not None:
            made = step
        else:
            await asyncio.sleep(0)
    return made


class StandingRows:
    """a table's standing rows, by key: read cold once, then kept by each row that changes.

    A changed row's read that fails is kept and read again before the next question is answered, which fails if it
    fails again: nothing is answered from a set known to have missed a row.

    :param pool: what the changed rows are read through (anything :func:`~threetears.core.keyed.read_keyed` reads)
    :ptype pool: Any
    :param standing: which rows stand, and what is held of each
    :ptype standing: Standing
    :param cold: the cold read: every standing row's key and :attr:`Standing.held` columns (a row it answers that
        does not stand is let go), declared by the caller
    :ptype cold: Callable[[], Awaitable[Iterable[Mapping[str, Any]]]]
    :param generations: reads the table's write generation just before a cold read taken before :meth:`follow`
    :ptype generations: EpochGenerationReader
    :param name: the set's name, for its follower's tasks and logs
    :ptype name: str
    :param on_change: told each followed change to what stands (a row held, let go, or held with other columns), as a
        task once the set holds it, so it may ask the set; a row re-read unchanged and the cold read tell nothing. A
        failure is logged and contained: the set keeps following
    :ptype on_change: OnChange | None
    """

    def __init__(
        self,
        pool: Any,
        standing: Standing,
        *,
        cold: Callable[[], Awaitable[Iterable[Mapping[str, Any]]]],
        generations: EpochGenerationReader,
        name: str,
        on_change: OnChange | None = None,
    ) -> None:
        """bind the reads; no I/O.

        :return: nothing
        :rtype: None
        """
        self._pool = pool
        self._standing = standing
        self._cold = cold
        self._generations = generations
        self._name = name
        self._on_change = on_change
        self._lock = asyncio.Lock()
        self._loaded = False
        self._following = False
        self._since: dict[str, str | None] | None = None
        # a read-only snapshot a change replaces (decision 41), as a persistent B-tree in key order: a change makes
        # anew only its key's path, so it costs log n however large the set. Replaced whole, a change copied every key:
        # CPU time a change, median of 7 (2026-12-03, frozen_state.SortedMap's why): at 10,000 rows 333 us an add,
        # 712 us a removal; at 100,000 rows 9.3 ms an add, 8.9 ms a replace, 8.9 ms a removal. Now 5-8 us each at
        # both sizes. The cold read builds it in bounded steps (_load's why); keys() then reads it in order (1.8 ms)
        # where it sorted every key on every question (146 ms). What failed a read is a handful at most
        self._held: SortedMap[tuple[Any, ...], dict[str, Any]] = sorted_map()
        #: one lookup a found-by column, in declared order, replaced with _held and never apart from it: each entry is
        #: (the column's value, *the row's key), its value None; a set that declares none keeps none (found_by's why)
        self._found: tuple[SortedMap[tuple[Any, ...], None], ...] = tuple(sorted_map() for _ in standing.found_by)
        self._missed: frozenset[tuple[Any, ...]] = frozenset()
        #: slices whose read failed, each as its prefix's items: read again before the next question, as a missed row is
        self._missed_slices: tuple[tuple[tuple[str, str], ...], ...] = ()
        self._cold_reads = 0
        #: resets heard (on_table_dropped): one heard while a cold read runs leaves the set to be read cold again
        self._resets = 0
        self._rows = RowFollower(
            {},
            self.on_table_dropped,
            name=name,
            key_reads={standing.table: self._on_key},
            partition_reads={standing.table: self._on_slice},
        )

    @property
    def standing(self) -> Standing:
        """which rows stand.

        :return: the declaration
        :rtype: Standing
        """
        return self._standing

    @property
    def cold_reads(self) -> int:
        """how many times the set has been read cold: its first question, and the first after each reset. A caller
        holding state derived from the set rebuilds it from :meth:`held` when this moves; a followed change never
        moves it.

        :return: the cold reads taken so far
        :rtype: int
        """
        return self._cold_reads

    @property
    def rows(self) -> RowFollower:
        """the follower of the table's rows (each changed row reaches its keyed read through it).

        :return: the row follower
        :rtype: RowFollower
        """
        return self._rows

    def follow(self, registry: CollectionRegistry, reader: Any) -> None:
        """follow the table's rows by key, from the generation read before the cold read when one was taken already.

        Call once ``registry``'s listener runs; :meth:`stop` before it stops.

        :param registry: the registry whose listener hears the rows
        :ptype registry: CollectionRegistry
        :param reader: reads and watches the epoch bucket
        :ptype reader: GenerationWatcher
        :return: nothing
        :rtype: None
        """
        self._rows.follow(registry, reader, since=self._since)
        self._following = True

    async def stop(self) -> None:
        """stop following. Idempotent.

        :return: nothing
        :rtype: None
        """
        await self._rows.stop()
        self._following = False

    async def settled(self) -> None:
        """wait for every changed row's read started so far.

        :return: nothing
        :rtype: None
        """
        await self._rows.settled()

    async def held(self) -> dict[tuple[Any, ...], dict[str, Any]]:
        """every standing row's key and held columns: read cold when nothing is held, a missed row read again first.

        :return: key -> the row's key and held columns (a copy)
        :rtype: dict[tuple[Any, ...], dict[str, Any]]
        :raises Exception: what the cold read, or a missed row's second read, raises
        """
        async with self._lock:
            await self._settle()
            return {key: dict(row) for key, row in self._held.items()}

    async def keys(self, where: Callable[[Mapping[str, Any]], bool] | None = None) -> list[tuple[Any, ...]]:
        """the standing rows' keys, in key order; ``where`` narrows them by their held columns.

        :param where: which held rows to answer; every one when None
        :ptype where: Callable[[Mapping[str, Any]], bool] | None
        :return: the keys
        :rtype: list[tuple[Any, ...]]
        """
        async with self._lock:
            await self._settle()
            if where is None:
                return list(self._held)
            return [key for key, row in self._held.items() if where(row)]

    async def count(self, where: Callable[[Mapping[str, Any]], bool] | None = None) -> int:
        """how many rows stand; ``where`` narrows them by their held columns.

        :param where: which held rows to count; every one when None
        :ptype where: Callable[[Mapping[str, Any]], bool] | None
        :return: the count
        :rtype: int
        """
        async with self._lock:
            await self._settle()
            if where is None:
                return len(self._held)
            return sum(1 for row in self._held.values() if where(row))

    async def holds(self, key: tuple[Any, ...]) -> bool:
        """whether the row of ``key`` stands: one lookup in the held map, log n whatever the set's size; no held row
        is walked, read or copied. Ask it rather than ``count(where=...)`` naming one key, which walks every held row.

        Asked as :meth:`keys` and :meth:`count` are, under the set's lock and once the set is settled (read cold when
        nothing is held, each missed row read again first): a followed change is applied under the same lock, so the
        answer is the set before a change or after it, never between.

        :param key: the row's whole key, a tuple in declared order (``(id,)`` for a one-column key), each part of its
            column's type (a ``UUID`` for ``uuid``, ``str`` for ``text``, ``int`` for ``bigint`` and ``integer``)
        :ptype key: tuple[Any, ...]
        :return: whether it is held
        :rtype: bool
        :raises ValueError: when ``key`` is not a tuple of the key's length, or a part is not of its column's type
        :raises Exception: what the cold read, or a missed row's second read, raises
        """
        self._check_key(key, "holds")
        async with self._lock:
            await self._settle()
            held = key in self._held
        return held

    async def held_row(self, key: tuple[Any, ...]) -> dict[str, Any] | None:
        """the held row of ``key`` (its key and held columns, a copy), or None when it does not stand: one lookup in
        the held map, as :meth:`holds` is, asked and settled as it is. Ask it rather than :meth:`held` for one row,
        which copies every held row.

        :param key: the row's whole key, shaped as :meth:`holds` takes it
        :ptype key: tuple[Any, ...]
        :return: the row, or None
        :rtype: dict[str, Any] | None
        :raises ValueError: when ``key`` is not shaped as :meth:`holds` takes it
        :raises Exception: what the cold read, or a missed row's second read, raises
        """
        self._check_key(key, "held_row")
        async with self._lock:
            await self._settle()
            row = self._held.get(key)
            found = dict(row) if row is not None else None
        return found

    async def found_by(self, column: str, value: Any) -> list[tuple[Any, ...]]:  # noqa: ANN401 -- a found-by value
        """the keys of every held row whose ``column`` is ``value``, in key order; none is an empty list. One value may
        be several rows' (the set never assumes one row a value, and two are never an error). Ask it rather than
        ``keys(where=...)`` or ``count(where=...)`` naming one value, which walk every held row.

        ``column`` must be one the set's :class:`Standing` declares in :attr:`Standing.found_by`: one it does not
        raises, and is never answered by a walk. A row whose ``column`` is NULL is not found by it (by no value).

        How: each declared column has a second sorted map beside the held rows, keyed by (the value, *the row's key),
        so a value's rows are one range of it: log n to the first, then one step a match. It is made anew with the
        held rows at every place they are (the cold read, each followed change, each slice, a reset's next cold read),
        from the row held before and the row held after, so it never answers other than a walk of :meth:`held` would.
        Its cost a held row with a non-NULL value: one entry (a tuple of the value and the key's parts, which it shares
        with the held row) and its slots in a leaf and the nodes over it, about 90 bytes for a two-part key: 100,000
        rows of two UUIDs held 26.7 MB, and 35.7 MB with ``id`` declared (tracemalloc, 2026-12-03). A set that declares
        no column keeps no second map and pays nothing.

        Asked as :meth:`holds` is: under the set's lock, once the set is settled, so the answer is the set before a
        followed change or after it, never between.

        :param column: a declared found-by column
        :ptype column: str
        :param value: its value, of the column's declared type (a ``UUID`` for ``uuid``, ``str`` for ``text``, ``int``
            for ``bigint`` and ``integer``); never None
        :ptype value: Any
        :return: the matching rows' whole keys, in key order
        :rtype: list[tuple[Any, ...]]
        :raises ValueError: when ``column`` is not declared found-by, or ``value`` is not of its declared type
        :raises Exception: what the cold read, or a missed row's second read, raises
        """
        standing = self._standing
        if column not in standing.found_by:
            raise ValueError(
                f"{standing.table}: found_by() asks only the columns its Standing declares found_by "
                f"{standing.found_by}, never a walk; {column!r} is not one"
            )
        at = standing.found_by.index(column)
        kind = standing.found_by_types[at]
        if not isinstance(value, _PART_TYPE[kind]):
            raise ValueError(f"{standing.table}: found_by({column!r}) takes a value of its type {kind}, got {value!r}")
        async with self._lock:
            await self._settle()
            entries = self._found[at].items_from((value,))
            found = [entry[1:] for entry, _none in takewhile(lambda item: item[0][0] == value, entries)]
        return found

    def _check_key(self, key: tuple[Any, ...], asked: str) -> None:
        """refuse a key not shaped as the set is keyed: a usage error, never a quiet "not held".

        :param key: the caller's key
        :ptype key: tuple[Any, ...]
        :param asked: the question it was asked with, for the error
        :ptype asked: str
        :return: nothing
        :rtype: None
        :raises ValueError: when ``key`` is not a tuple of the key's length, or a part is not of its column's type
        """
        standing = self._standing
        shaped = isinstance(key, tuple) and len(key) == len(standing.key)
        if not shaped or not all(
            isinstance(part, _PART_TYPE[kind]) for part, kind in zip(key, standing.key_types, strict=True)
        ):
            raise ValueError(
                f"{standing.table}: {asked}() takes the whole key {standing.key} as a tuple of {standing.key_types}, "
                f"got {key!r}"
            )

    async def _settle(self) -> None:
        """make what is held answerable: read cold when nothing is held, then each missed row again. Under the lock.

        :return: nothing
        :rtype: None
        """
        if not self._loaded:
            await self._load()
        for named in self._missed_slices:
            await self._apply_slice(named)
            self._missed_slices = self._missed_slices[1:]
        for key in sorted(self._missed):
            await self._apply(key)
            self._missed = self._missed - {key}

    async def read(
        self,
        columns: Sequence[str],
        *,
        where: Callable[[Mapping[str, Any]], bool] | None = None,
        page: int = _READ_PAGE,
    ) -> list[dict[str, Any]]:
        """the standing rows themselves, read by key ``page`` keys a statement, each judged again as read.

        :param columns: the columns to read (the key's and :attr:`Standing.held`'s are added)
        :ptype columns: Sequence[str]
        :param where: which held rows to read, by their held columns; every one when None
        :ptype where: Callable[[Mapping[str, Any]], bool] | None
        :param page: keys per statement
        :ptype page: int
        :return: the rows that stand as read, in key order
        :rtype: list[dict[str, Any]]
        """
        standing = self._standing
        wanted = tuple(dict.fromkeys((*standing.columns, *columns)))
        keys = await self.keys(where)
        if not keys:
            return []
        rows = await read_keyed(
            self._pool,
            standing.table,
            keys=KeyBatch(standing.key, [list(column) for column in zip(*keys, strict=True)], standing.key_types),
            columns=wanted,
            batch=page,
        )
        found = [row for row in rows if standing.member(row)]
        found.sort(key=standing.key_of)
        return found

    async def _load(self) -> None:
        """the cold start: the caller's cold read, with the table's generation read first when not yet following.

        :return: nothing
        :rtype: None
        """
        standing = self._standing
        resets = self._resets
        if not self._following:
            self._since = await cold_read_generations(self._generations, (standing.table,))
        rows = await self._cold()
        # built a bounded step at a time, the loop let run between steps (the lock held throughout: a question asked
        # meanwhile waits for the whole set, as before). Each row is judged, keyed (in C), copied and given one int to
        # sort by (_sort_key), SORTED_MAP_STEP rows a step; then sorted, merged and placed (sorted_map_steps).
        # CPU, median of 7, 2026-12-03, the three builds interleaved on a shared host at load 19-25 (the 147 ms and
        # 336 ms are the earlier builder's, measured alone): at 100,000 two-UUID keys the dict replaced whole took
        # 147 ms (64-122 ms here) and the B-tree sorted and built in one pass 336 ms (175-445 ms here), each ONE turn
        # of the loop; built in steps 116-240 ms in all over about 250 turns, the busiest 2-9 ms (worst 10.5 ms). At
        # 10,000 keys: 5-11 ms dict, 14-25 ms one pass, 11-16 ms in steps, the busiest turn about 2 ms. The steps cost
        # 1.4-2.2x the dict in all: the dict never sorted (keys() sorted at every question instead, 146 ms); the sort
        # and placing each row in key order (memory read out of order) are the rest. The collector's share varies with
        # the heap (with it off: 64 ms dict, 116 ms steps)
        member, key_of, sort_key = standing.member, _key_getter(standing.key), _sort_key(standing.key_types)
        keys: list[tuple[Any, ...]] = []
        values: list[dict[str, Any]] = []
        order: list[Any] = []
        # each found-by lookup's entries, (value, *key), and their sort keys, gathered in this same pass from the row,
        # its key and the key's sort key already at hand: a second walk of the finished map for them (each row read
        # again, its entry's key sorted from its parts) cost 21-34 ms of an 80-130 ms cold build at 17,143 two-UUID
        # rows found by id (Apple M4, best of 7, 2026-12-04; the numbers this pass gives are at the speed test,
        # test_the_cold_build_with_a_found_by_lookup_costs_little_more_than_without). A value of another type than
        # declared stops the gathering, and the lookups are then made by that walk (below), which refuses it
        gathered: tuple[
            tuple[str, Any, Callable[[Any, Any, tuple[Any, ...]], Any], list[tuple[Any, ...]], list[Any]], ...
        ]
        gathered = tuple(
            (column, _PART_TYPE[kind], _found_sort_key(kind, standing.key_types), [], [])
            for column, kind in zip(standing.found_by, standing.found_by_types, strict=True)
        )
        gathering = bool(gathered)
        pending = iter(rows)
        while chunk := list(islice(pending, SORTED_MAP_STEP)):
            for row in chunk:
                if member(row):
                    key = key_of(row)
                    keys.append(key)
                    values.append(dict(row))
                    at = sort_key(key)
                    order.append(at)
                    if gathering:
                        for column, part, entry_sort, entries, entry_order in gathered:
                            value = row[column]
                            if value is not None:
                                if isinstance(value, part):
                                    entry = (value, *key)
                                    entries.append(entry)
                                    entry_order.append(entry_sort(value, at, entry))
                                else:
                                    gathering = False
            await asyncio.sleep(0)
        read = len(keys)
        # the cold read replaces the whole set: what is held is never read here, so a change heard while the build
        # yields is not written back over (the last step is the finished map; an empty read is the empty map)
        built: SortedMap[tuple[Any, ...], dict[str, Any]] = sorted_map()
        for made in sorted_map_steps(keys, values, order):
            if made is not None:
                built = made
            else:
                await asyncio.sleep(0)
        # each found-by lookup built in steps too, before either is held. From the pass's entries when every key was
        # read once and every value is of its type; else (a key read twice, whose last row alone is held, or a value of
        # another type) by a walk of the finished map: it holds only the rows kept, and raises for the first value of
        # another type in key order, and nothing is replaced
        found = []
        if gathering and len(built) == read:
            for _column, _part, _entry_sort, entries, entry_order in gathered:
                found.append(await _lookup_steps(entries, entry_order))
        else:
            for _column, _part, _entry_sort, entries, entry_order in gathered:
                entries.clear()
                entry_order.clear()
            for column, kind in zip(standing.found_by, standing.found_by_types, strict=True):
                found.append(await self._lookup_built(built, column, kind))
        self._held = built
        self._found = tuple(found)
        self._missed = frozenset()
        self._missed_slices = ()
        # a reset heard while the cold read ran: what it read may predate the reset, so the next question reads again
        self._loaded = self._resets == resets
        self._cold_reads += 1
        log.info("standing rows read cold: set=%s table=%s rows=%d", self._name, standing.table, len(self._held))

    async def _lookup_built(
        self, built: SortedMap[tuple[Any, ...], dict[str, Any]], column: str, kind: str
    ) -> SortedMap[tuple[Any, ...], None]:
        """one found-by column's lookup of the held rows ``built``, a bounded step at a time (as the held map is): by
        a walk of every held row, made only when the cold read's own pass could not gather it (``_load``'s why).

        :param built: the held rows, by key
        :ptype built: SortedMap[tuple[Any, ...], dict[str, Any]]
        :param column: the found-by column
        :ptype column: str
        :param kind: its SQL type
        :ptype kind: str
        :return: (value, *key) for each held row whose value is not NULL
        :rtype: SortedMap[tuple[Any, ...], None]
        :raises ValueError: when a held row's value is not of ``kind``
        """
        part, sort_key = _PART_TYPE[kind], _sort_key((kind, *self._standing.key_types))
        entries: list[tuple[Any, ...]] = []
        order: list[Any] = []
        pending = iter(built.items())
        while chunk := list(islice(pending, SORTED_MAP_STEP)):
            for key, row in chunk:
                value = row[column]
                if value is not None:
                    entry = (_found_value(self._standing.table, column, part, value), *key)
                    entries.append(entry)
                    order.append(sort_key(entry))
            await asyncio.sleep(0)
        return await _lookup_steps(entries, order)

    async def _apply(self, key: tuple[Any, ...]) -> None:
        """read one row by its whole key and hold it, or let it go, as it now stands.

        :param key: the row's key
        :ptype key: tuple[Any, ...]
        :return: nothing
        :rtype: None
        """
        standing = self._standing
        found = await read_keyed(
            self._pool,
            standing.table,
            keys=KeyBatch(standing.key, [[part] for part in key], standing.key_types),
            columns=standing.columns,
        )
        self._hold(key, found[0] if found else None)

    def _hold(self, key: tuple[Any, ...], row: Mapping[str, Any] | None) -> None:
        """hold one row as read, or let it go when it is gone or no longer stands, and tell the caller a change.
        Under the lock.

        :param key: the row's key
        :ptype key: tuple[Any, ...]
        :param row: the row as read; None when the read found none
        :ptype row: Mapping[str, Any] | None
        :return: nothing
        :rtype: None
        """
        standing = self._standing
        before = self._held.get(key)
        # what is held is the key and held columns, as the cold read holds them, so a row re-read unchanged is no change
        stands = row is not None and standing.member(row)
        after = {column: row[column] for column in standing.columns} if row is not None and stands else None
        # the lookups made first, from the row before and after: one that raises (a value of another type) leaves
        # both as they were, so they never part
        found = self._found
        if found and before != after:
            found = tuple(
                _refound(lookup, key, before, after, column, _PART_TYPE[kind], standing.table)
                for lookup, column, kind in zip(found, standing.found_by, standing.found_by_types, strict=True)
            )
        self._held = self._held.set(key, after) if after is not None else self._held.unset(key)
        self._found = found
        if self._on_change is not None and before != after:
            # a task: it runs once the lock this read holds is let go, so it may ask the set; settled() waits for it
            self._rows.spawn(self._tell(key, before, after), f"{self._name}-on-change")

    async def _tell(
        self, key: tuple[Any, ...], before: Mapping[str, Any] | None, after: Mapping[str, Any] | None
    ) -> None:
        """tell the caller one change to what stands, containing what it raises.

        :param key: the row's key
        :ptype key: tuple[Any, ...]
        :param before: the row held before, or None
        :ptype before: Mapping[str, Any] | None
        :param after: the row held now, or None
        :ptype after: Mapping[str, Any] | None
        :return: nothing
        :rtype: None
        """
        on_change = self._on_change
        if on_change is not None:
            try:
                await on_change(key, before, after)
            except Exception as exc:
                # the set holds the change either way; the caller's own convergence (at its start) repairs what failed
                contain(
                    exc,
                    log=log,
                    what="a standing change's on_change failed; the set keeps following",
                    extra={"set": self._name, "table": self._standing.table, "key": [str(part) for part in key]},
                )

    async def _on_key(self, named: tuple[str, ...]) -> None:
        """a row changed: read it by its whole key. Before the cold start nothing is held, and nothing is read (the
        cold read will see it); a failed read is kept for the next question, which reads it again first.

        :param named: the row's whole key, as its change names it
        :ptype named: tuple[str, ...]
        :return: nothing
        :rtype: None
        """
        key = self._standing.parse(named)
        async with self._lock:
            if self._loaded:
                try:
                    await self._apply(key)
                except Exception as exc:
                    # the next question reads the row again first and raises to its caller if it fails again
                    self._missed = self._missed | {key}
                    contain(
                        exc,
                        log=log,
                        what="standing row not read; the next question reads it first",
                        extra={"set": self._name, "table": self._standing.table, "key": list(named)},
                    )

    async def _on_slice(self, prefix: Mapping[str, str]) -> None:
        """a load or a clear reached a slice of the table (a key prefix): its rows read by that prefix (a keyed read:
        the prefix leads the key) and each held or let go as it now stands, and a row held under it the read no longer
        finds let go. Nothing else held is touched (decision 33). Before the cold start nothing is held, and nothing is
        read; a failed read is kept for the next question, which reads the slice again first.

        :param prefix: the key prefix, column onto its value as text
        :ptype prefix: Mapping[str, str]
        :return: nothing
        :rtype: None
        :raises ValueError: when the prefix does not lead the key (decision 34: only an older writer sent such)
        """
        lead = self._standing.key[: len(prefix)]
        if not prefix or set(prefix) != set(lead):
            raise ValueError(
                f"{self._standing.table}: a slice names a prefix leading the key {self._standing.key}, got {dict(prefix)}"
            )
        named = tuple((column, prefix[column]) for column in lead)
        async with self._lock:
            if self._loaded:
                try:
                    await self._apply_slice(named)
                except Exception as exc:
                    self._missed_slices = (*self._missed_slices, named)
                    contain(
                        exc,
                        log=log,
                        what="standing rows of a slice not read; the next question reads it first",
                        extra={"set": self._name, "table": self._standing.table, "prefix": dict(named)},
                    )

    async def _apply_slice(self, named: tuple[tuple[str, str], ...]) -> None:
        """read one slice's rows by its prefix and hold each as it now stands; a row held under it and not read is let
        go. Under the lock.

        :param named: the prefix's columns, leading the key in key order, each with its value as text
        :ptype named: tuple[tuple[str, str], ...]
        :return: nothing
        :rtype: None
        """
        standing = self._standing
        width = len(named)
        values = tuple(
            _PARSE[kind](value) for kind, (_column, value) in zip(standing.key_types[:width], named, strict=True)
        )
        if width == len(standing.key):
            # the whole key: one row, read by it
            await self._apply(values)
            return
        # the slice's rows by the key's leading part (read_keyed takes a leading part of the key): a keyed read
        lead = standing.key[:width]
        rows = await read_keyed(
            self._pool,
            standing.table,
            keys=KeyBatch(lead, [values], standing.key_types[:width]),
            columns=standing.columns,
        )
        found = {standing.key_of(row): row for row in rows}
        # the rows held under the slice, read as a range of the held keys from the prefix on (log n to its start, then
        # the slice's own rows), never a walk of every held key
        under = [key for key, _row in takewhile(lambda item: item[0][:width] == values, self._held.items_from(values))]
        for key in sorted({*under, *found}):
            self._hold(key, found.get(key))

    def on_table_dropped(self) -> None:
        """the table was dropped whole (an operator's reset): nothing held stands, and the next question reads cold,
        as at a process's start. Nothing is read here.

        :return: nothing
        :rtype: None
        """
        self._loaded = False
        self._resets += 1
        log.info("the %s table was reset; %s reads its standing rows cold next", self._standing.table, self._name)
