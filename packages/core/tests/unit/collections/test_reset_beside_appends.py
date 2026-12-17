"""A versioned table's reset marker and its appends in ONE transaction: a live table replaced atomically.

The contract this pins (reports replaces a race-keyed live table whole: its reset marker, then the table's new rows, in
one commit, so no reader ever sees it empty and no ``TRUNCATE`` runs):

- a versioned table takes appends after its reset marker in the transaction that wrote it, when the rows carry an epoch
  newer than the marker: a marker hides only rows older than itself;
- rows whose stamp was drawn before the marker's are refused, and so is a reset after the transaction's own rows;
- the commit is settled ONCE for the table, as a reset (the whole table), never a key at a time beside it; another
  table of the transaction is settled by key as before; another instance that appended, not held by the registry,
  drops its own table;
- a table reset in the transaction that opts in to delta files owes its file like any commit: the clear (the one
  empty prefix), then the rows appended after the marker, the file its settle names; one whose clear was not recorded
  is refused. A table that does not opt in owes none.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from typing import Any

from pathlib import Path

import pytest

from threetears.core.backends.broker_generation import named_delta_files
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.arrow_keys import PREFIX_WIDTH
from threetears.core.collections.delta_files import DeltaFileRefusedError, TableDelta, read_delta_key_rows
from threetears.core.collections.schema_backed import INT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.ddl.row_epoch import next_epoch

_TABLE = "live_results"


class _Versioned:
    """a versioned collection of a race-keyed table, recording how it is settled."""

    invalidation_columns: tuple[str, ...] = ()
    advances_write_generation = True
    writes_delta_files = False
    registry: Any = None

    def __init__(self) -> None:
        self.table_name = _TABLE
        self.resets = 0
        self.settled: list[list[dict[str, str]]] = []
        self.invalidated: list[list[Any]] = []
        self.dropped_whole = 0

    def key_prefix_of(self, constants: Mapping[str, Any]) -> dict[str, str]:
        prefix: dict[str, str] = {}
        for column in ("race", "id"):
            if constants.get(column) is None:
                break
            prefix[column] = str(constants[column])
        return prefix

    async def settle_prefixes(self, prefixes: Sequence[Mapping[str, str]]) -> None:
        self.settled.append([dict(prefix) for prefix in prefixes])

    async def settle_reset(self) -> None:
        self.resets += 1

    async def invalidate_cache_many(self, keys: Sequence[Any], **_: Any) -> None:
        self.invalidated.append(list(keys))

    def drop_cached_table(self) -> int:
        self.dropped_whole += 1
        return 0

    def changed_row(self, key: Any, row: Any) -> Any:
        return (key, row)


class _Other(_Versioned):
    """another table, written by key beside it."""

    def __init__(self) -> None:
        super().__init__()
        self.table_name = "live_races"


class _NoTransaction:
    async def __aenter__(self) -> None:
        return None

    async def __aexit__(self, *exc: Any) -> bool:
        return False


class _Conn:
    def transaction(self, **options: Any) -> Any:
        return _NoTransaction()


def _enrollments(collection: _Versioned, keys: Sequence[Any]) -> list[Any]:
    held: Any = collection
    return CallerTransaction.enrollments(held, keys, [None] * len(keys))


def _rows(race: str, count: int) -> list[tuple[str, int]]:
    return [(race, n) for n in range(count)]


@pytest.mark.parametrize("count", [3, 200])
async def test_appends_after_a_reset_marker_settle_the_table_once_as_a_reset(count: int) -> None:
    """Flips if appends beside a reset marker are refused, or settled a key at a time beside the reset (two epochs of
    one table for one commit), or the table is settled by prefixes rather than whole."""
    collection, other = _Versioned(), _Other()
    held: Any = collection
    async with CallerTransaction(_Conn()) as transaction:
        transaction.enroll_reset(held, marker_epoch=next_epoch())
        transaction.enroll_all(_enrollments(collection, _rows("r1", count) + _rows("r2", 2)), epoch=next_epoch())
        transaction.enroll_all(_enrollments(other, [("r1",)]))
    assert collection.resets == 1
    assert collection.settled == [] and collection.invalidated == []
    assert other.invalidated == [[("r1",)]] and other.resets == 0


async def test_another_instance_that_appended_drops_its_own_table_when_no_registry_holds_it() -> None:
    """Flips if an instance other than the one that reset the table keeps its cached rows of the old table, or
    advances the table a second time."""
    resetting, appending = _Versioned(), _Versioned()
    held: Any = resetting
    async with CallerTransaction(_Conn()) as transaction:
        transaction.enroll_reset(held, marker_epoch=next_epoch())
        transaction.enroll_all(_enrollments(appending, _rows("r1", 2)), epoch=next_epoch())
    assert resetting.resets == 1 and appending.resets == 0
    assert appending.dropped_whole == 1 and appending.invalidated == []


async def test_rows_stamped_before_the_reset_marker_are_refused() -> None:
    """Flips if rows whose stamp was drawn before the reset marker's are taken after it: the marker would hide them."""
    collection = _Versioned()
    held: Any = collection
    async with CallerTransaction(_Conn()) as transaction:
        early = next_epoch()
        transaction.enroll_reset(held, marker_epoch=next_epoch())
        with pytest.raises(ValueError, match="would hide them"):
            transaction.enroll_all(_enrollments(collection, _rows("r1", 1)), epoch=early)
        with pytest.raises(ValueError, match="one epoch"):
            transaction.enroll(held, ("r1", 0))


async def test_a_reset_after_the_transaction_s_own_rows_is_refused_as_hiding_them() -> None:
    """Flips if a reset marker written after the transaction's own appends of the table is taken: it would hide them."""
    collection = _Versioned()
    held: Any = collection
    async with CallerTransaction(_Conn()) as transaction:
        transaction.enroll_all(_enrollments(collection, _rows("r1", 1)), epoch=next_epoch())
        with pytest.raises(ValueError, match="would hide\\s+them"):
            transaction.enroll_reset(held, marker_epoch=next_epoch())


class _OptedIn(_Versioned):
    """a versioned table that opts in to delta files, recording the files its reset's settle names."""

    writes_delta_files = True

    def __init__(self) -> None:
        super().__init__()
        self.named: list[dict[str, str]] = []

    def table_delta(self) -> TableDelta:
        columns = (Column("race", STRING_TYPE), Column("id", INT_TYPE), Column("votes", INT_TYPE, nullable=True))
        return TableDelta(name=_TABLE, types=rail_arrow_types(columns), key=("race", "id"))

    async def settle_reset(self) -> None:
        self.named.append(dict(named_delta_files()))
        await super().settle_reset()


async def test_a_reset_then_three_rows_owes_a_file_naming_the_clear_and_the_three_keys(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a reset of a table that opts in owes no file, or its file does not say the clear then exactly the three
    keys appended after the marker, or the reset's settle (the record it writes) does not name that file: every reader
    following by key meets "keys unknown" at the reset and starts the table again from a full."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    collection = _OptedIn()
    held: Any = collection
    rows = [("r1", 1), ("r1", 2), ("r2", 1)]
    async with CallerTransaction(_Conn()) as transaction:
        transaction.enroll_reset(held, marker_epoch=next_epoch())
        transaction.record_reset(held)
        transaction.enroll_all(_enrollments(collection, rows), epoch=next_epoch())
        transaction.record_rows(held, [{"race": r, "id": i, "votes": 1} for r, i in rows], ["race", "id", "votes"])
    name = transaction.delta_files[_TABLE]
    assert collection.resets == 1 and collection.named == [{_TABLE: name}]
    read = read_delta_key_rows(tmp_path / name, state_column="race", table=_TABLE)
    assert read.prefixes.column(PREFIX_WIDTH).to_pylist() == [0]
    assert sorted((row["race"], row["id"]) for row in read.rows.to_pylist()) == rows


async def test_a_reset_with_no_rows_owes_a_clear_only_file(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a reset that appends nothing owes no file: a reader could not tell the table emptied from keys
    unknown."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    collection = _OptedIn()
    held: Any = collection
    async with CallerTransaction(_Conn()) as transaction:
        transaction.enroll_reset(held, marker_epoch=next_epoch())
        transaction.record_reset(held)
    read = read_delta_key_rows(tmp_path / transaction.delta_files[_TABLE], state_column="race", table=_TABLE)
    assert read.prefixes.column(PREFIX_WIDTH).to_pylist() == [0] and read.rows.num_rows == 0
    assert collection.named == [dict(transaction.delta_files)]


async def test_a_reset_whose_clear_was_not_recorded_is_refused(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    """Flips if a reset of a table that opts in commits with a file naming only its rows: a reader would apply them
    over the old table and keep every row the reset removed."""
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    collection = _OptedIn()
    held: Any = collection
    with pytest.raises(DeltaFileRefusedError, match="did not record the clear"):
        async with CallerTransaction(_Conn()) as transaction:
            transaction.enroll_reset(held, marker_epoch=next_epoch())
            transaction.enroll_all(_enrollments(collection, [("r1", 1)]), epoch=next_epoch())
            transaction.record_rows(held, [{"race": "r1", "id": 1, "votes": 1}], ["race", "id", "votes"])
