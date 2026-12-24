"""A version's part names per table, answered from the manifests the store holds in memory
(:meth:`~threetears.core.shared_arrow.SharedArrowStore.part_names`).

The contracts. For each asked table the answer is the parts the version's manifest names (its columns-only file not
one of them), or that the table was written whole. It opens no file, lists no directory and reads no manifest from
disk: it is the store's in-memory manifest alone. Its work is the asked tables' files, never the version's: counted at
two sizes of the tables not asked, the same. A version the store holds no manifest of, or a table the version does not
hold, is refused with :class:`~threetears.core.shared_arrow.PartNamesUnknownError`, never answered empty: an empty
answer would say "no part holds a row" of a version or table the store cannot see.

Why: a consumer asks which scopes of a copy hold rows at the version it pinned, once a move, with no row read and no
file read (``findings-3tears-held-parts.md`` in the reports repo, owner's ruling 2026-12-13).
"""

from __future__ import annotations

import collections
import contextlib
import os
import sys
import threading
from collections.abc import Iterator
from types import FrameType
from pathlib import Path
from typing import Any, Final

import pyarrow as pa  # type: ignore[import-untyped]
import pytest

from threetears.core.shared_arrow import Parts, PartNamesUnknownError, SharedArrowStore, TablePartNames

_SCHEMA = pa.schema([pa.field("state", pa.string()), pa.field("votes", pa.int64())])

#: night size (reports' change-cost night, 2026-11-28: 49-51 states, ~9,600 files a version): the asked table's
#: scopes and tiers a scope, and the files of the tables not asked at the large size and at a tenth of it
_SCOPES: Final = 51
_TIERS: Final = 4
_OTHER_FILES_LARGE: Final = 9_400
_OTHER_FILES_SMALL: Final = 940
#: the tables not asked, each holding a share of the other files
_OTHER_TABLES: Final = 20

#: the audit events of file-system work a read of a version could do
_FS_EVENTS: Final = frozenset({"open", "os.listdir", "os.scandir"})
#: the open count and the thread whose calls it counts (the one asking): the store's own sweep thread is not asked
_COUNTING: list[tuple[collections.Counter[str], int]] = []
_HOOKED: list[bool] = []


def _audited(event: str, _args: tuple[Any, ...]) -> None:
    if _COUNTING and event in _FS_EVENTS and _COUNTING[-1][1] == threading.get_ident():
        _COUNTING[-1][0][event] += 1


@contextlib.contextmanager
def _file_work(monkeypatch: pytest.MonkeyPatch) -> Iterator[collections.Counter[str]]:
    """count the file-system work done in the block: every open, listing, ``os.stat``, Arrow memory map and read of a
    version's manifest file.

    :return: a context manager yielding the counter, filled as the block runs
    :rtype: Iterator[collections.Counter[str]]
    """
    if not _HOOKED:
        # an audit hook stays for the process; it counts only while a count is open
        sys.addaudithook(_audited)
        _HOOKED.append(True)
    counter: collections.Counter[str] = collections.Counter()
    asking = threading.get_ident()

    def counting(real: Any, name: str) -> Any:
        def call(*args: Any, **kwargs: Any) -> Any:
            if threading.get_ident() == asking:
                counter[name] += 1
            return real(*args, **kwargs)

        return call

    with monkeypatch.context() as patched:
        patched.setattr(os, "stat", counting(os.stat, "os.stat"))
        patched.setattr(pa, "memory_map", counting(pa.memory_map, "pa.memory_map"))
        _COUNTING.append((counter, asking))
        try:
            yield counter
        finally:
            _COUNTING.pop()


def _rows(state: str, votes: int = 1) -> pa.Table:
    return pa.table({"state": [state], "votes": [votes]}, schema=_SCHEMA)


@pytest.fixture
def store(tmp_path: Path) -> SharedArrowStore:
    return SharedArrowStore(tmp_path / "shm", max_bytes=1 << 30)


def test_a_version_names_each_tables_parts_and_says_a_table_written_whole(store: SharedArrowStore) -> None:
    """Flips if the columns-only file is answered as a part, a whole table as parts, or a part is missed."""
    store.publish(
        "v1",
        {
            "results": Parts(schema=_SCHEMA, parts={"VA": _rows("VA"), "NC": _rows("NC"), "e.2E": _rows(".")}),
            "empty": Parts(schema=_SCHEMA, parts={}),
            "marks": _rows("VA", 0),
        },
    )
    found = store.part_names("v1", ["results", "empty", "marks"])
    assert found == {
        "results": TablePartNames(whole=False, parts=frozenset({"VA", "NC", "e.2E"})),
        "empty": TablePartNames(whole=False, parts=frozenset()),
        "marks": TablePartNames(whole=True, parts=frozenset()),
    }
    # only what is asked
    assert sorted(store.part_names("v1", ["marks"])) == ["marks"]
    assert store.part_names("v1", []) == {}


def test_a_version_made_from_another_names_its_own_parts(store: SharedArrowStore) -> None:
    """Flips if a part a later version drops is still answered, or one it adds or keeps from its base is not."""
    store.publish("v1", {"results": Parts(schema=_SCHEMA, parts={"VA": _rows("VA"), "NC": _rows("NC")})})
    # v1 is asked after v2 supersedes it, so it is held, as a caller holds the version it asks (a lease, a pin): the
    # sweep v2's publish leaves on the store's thread retires a superseded version no one holds
    with store.lease("v1"):
        store.publish("v2", {"results": Parts(schema=_SCHEMA, parts={"NC": None, "GA": _rows("GA")})}, base="v1")
        store.settle()  # that sweep run to its end before the asks: it has had every chance to retire v1
        assert store.part_names("v2", ["results"])["results"].parts == frozenset({"VA", "GA"})
        assert store.part_names("v1", ["results"])["results"].parts == frozenset({"VA", "NC"})


def test_a_version_the_store_holds_no_manifest_of_is_refused_never_answered_empty(store: SharedArrowStore) -> None:
    """Flips if an unknown or retired version answers (empty or otherwise) instead of raising the named error."""
    with pytest.raises(PartNamesUnknownError) as never:
        store.part_names("v9", ["results"])
    assert never.value.version == "v9"
    store.publish("v1", {"results": Parts(schema=_SCHEMA, parts={"VA": _rows("VA")})})
    store.publish("v2", {"results": Parts(schema=_SCHEMA, parts={"NC": _rows("NC")})}, base="v1")
    store.settle()
    store.sweep()
    # v1 superseded and held by no one: retired, its manifest gone from the store
    with pytest.raises(PartNamesUnknownError) as retired:
        store.part_names("v1", ["results"])
    assert retired.value.version == "v1"
    assert isinstance(retired.value, LookupError)


def test_a_table_the_version_does_not_hold_is_refused_never_answered_empty(store: SharedArrowStore) -> None:
    """Flips if a table missing from the version answers as one with no parts."""
    store.publish("v1", {"results": Parts(schema=_SCHEMA, parts={"VA": _rows("VA")})})
    with pytest.raises(PartNamesUnknownError) as refused:
        store.part_names("v1", ["results", "nope", "also_not"])
    assert refused.value.version == "v1"
    assert refused.value.tables == ("also_not", "nope")


def _night(root: Path, other_files: int) -> SharedArrowStore:
    """a store holding one version at night shape: the asked table a part a scope and ``_TIERS`` tiers each (named as a
    copy names them), beside ``other_files`` files of tables not asked."""
    made = SharedArrowStore(root, max_bytes=4 << 30)
    asked = {f"S{scope:02d}_{tier}": _rows(f"S{scope:02d}") for scope in range(_SCOPES) for tier in range(_TIERS)}
    tables: dict[str, Any] = {"asked": Parts(schema=_SCHEMA, parts=asked)}
    each = other_files // _OTHER_TABLES
    for table in range(_OTHER_TABLES):
        tables[f"other{table:02d}"] = Parts(schema=_SCHEMA, parts={f"p{part:04d}": _rows("X") for part in range(each)})
    made.publish("v1", tables)
    # the sweep a publish leaves on the store's own thread run to its end, so nothing of it runs beside what is counted
    made.settle()
    return made


def test_its_work_is_the_asked_tables_files_and_it_reads_no_file(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the answer opens, maps, stats or lists any file or reads a manifest from disk, or if its work grows
    with the tables not asked: at night size (51 scopes in tiers, ~9,600 files) and at a tenth of the other files, it
    looks at exactly the asked table's files (its parts and its columns-only file)."""
    counted: list[str] = []

    def profiled(frame: FrameType, event: str, _arg: Any) -> None:
        # the per-file step, counted by its code's name on this thread: the store's own function, never reached into
        if event == "call" and frame.f_code.co_name == "_part_of_file":
            counted.append(frame.f_code.co_name)

    for size, other in (("small", _OTHER_FILES_SMALL), ("large", _OTHER_FILES_LARGE)):
        night = _night(tmp_path / size, other)
        counted.clear()
        with _file_work(monkeypatch) as work:
            sys.setprofile(profiled)
            try:
                found = night.part_names("v1", ["asked"])
            finally:
                sys.setprofile(None)
        assert sum(work.values()) == 0, f"{size}: {dict(work)}"
        assert len(found["asked"].parts) == _SCOPES * _TIERS
        # the asked table's parts and its one columns-only file, whatever the version holds beside it
        assert len(counted) == _SCOPES * _TIERS + 1, size
