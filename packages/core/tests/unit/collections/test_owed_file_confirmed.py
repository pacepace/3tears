"""The owner's check of one held owed file (``owed_file_confirmed``) reads the file's schema metadata alone, off the
event loop. Why: the reports pod's serving process asks it on each cleanup pass, once a held table, and the fold's full
keys read it reused hashed the whole file and decoded and validated every key column first: CPU sized to the file
(337,000 keys in one commit of the 2026-11-23 audit), where a serving process may spend none.
"""

from __future__ import annotations

import hashlib
import inspect
import shutil
import threading
from collections import Counter
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pa_ipc = pytest.importorskip("pyarrow.ipc")


from threetears.core.collections import delta_files, delta_recreate  # noqa: E402
from threetears.core.collections.delta_files import (  # noqa: E402
    DeltaFileUnreadableError,
    TableDelta,
    delta_file_reads_confirmed,
    write_delta_file,
)
from threetears.core.collections.delta_recreate import owed_file_confirmed  # noqa: E402
from threetears.core.collections.schema_backed import BIGINT_TYPE, Column, rail_arrow_types  # noqa: E402

_TABLE = "owed_checked"
#: a commit's size in keys, past the 2026-11-23 audit's 337,000 so the old read's cost shows at the size that mattered
_LARGE_KEYS = 400_000
#: the small file the large one is compared with: the check's cost must be the same for both
_SMALL_KEYS = 1_000


def _write_id(n: int) -> str:
    return f"{n:032x}"


def _written(root: Path, keys: int, n: int, *, confirmed: bool, table: str = _TABLE) -> str:
    columns = (Column(name="geo_id", column_type=BIGINT_TYPE), Column(name="amount", column_type=BIGINT_TYPE))
    delta = TableDelta(name=table, types=rail_arrow_types(columns), key=("geo_id",))
    ids = pa.array(range(keys), pa.int64())
    delta.arrow(pa.table({"geo_id": ids, "amount": ids}), ["geo_id", "amount"])
    return write_delta_file(root, delta, _write_id(n), confirmed=confirmed)


async def test_a_confirmed_file_answers_true_and_the_requests_own_file_false(tmp_path: Path) -> None:
    """Flips if the check misreads the mark: an owner would report a file nobody confirmed (the hub would drop a hold
    still needed), or never report the one it wrote (the hold would stop its table's cleanup)."""
    confirmed = _written(tmp_path, 10, 1, confirmed=True)
    unconfirmed = _written(tmp_path, 10, 2, confirmed=False)
    assert await owed_file_confirmed(tmp_path, _TABLE, confirmed)
    assert not await owed_file_confirmed(tmp_path, _TABLE, unconfirmed)


async def test_a_missing_or_foreign_file_answers_false_and_the_blocking_read_refuses_it(tmp_path: Path) -> None:
    """Flips if a file missing, of another table, of another write than its name, or not a delta file at all reads
    confirmed. The blocking read raises as the full reads do (FileNotFoundError, DeltaFileUnreadableError) so a caller
    can tell them apart; ``owed_file_confirmed`` answers each False, as the fold's test did: the owner does not report
    it, and cleanup offers the hold again next pass."""
    missing = f"{_TABLE}/{_write_id(1)}.arrow"
    assert not await owed_file_confirmed(tmp_path, _TABLE, missing)
    with pytest.raises(FileNotFoundError):
        delta_file_reads_confirmed(tmp_path / missing, table=_TABLE)

    # a confirmed file of another table, asked as this table's
    other = _written(tmp_path, 10, 2, confirmed=True, table="owed_other")
    assert not await owed_file_confirmed(tmp_path, _TABLE, other)
    with pytest.raises(DeltaFileUnreadableError, match="of table"):
        delta_file_reads_confirmed(tmp_path / other, table=_TABLE)

    # a confirmed file under another write's name: another commit's rows
    renamed = f"{_TABLE}/{_write_id(3)}.arrow"
    shutil.copyfile(tmp_path / _written(tmp_path, 10, 4, confirmed=True), tmp_path / renamed)
    assert not await owed_file_confirmed(tmp_path, _TABLE, renamed)
    with pytest.raises(DeltaFileUnreadableError, match="of write"):
        delta_file_reads_confirmed(tmp_path / renamed, table=_TABLE)

    # not a delta file: no checksum trailer
    garbage = f"{_TABLE}/{_write_id(5)}.arrow"
    (tmp_path / garbage).write_bytes(b"not a delta file")
    assert not await owed_file_confirmed(tmp_path, _TABLE, garbage)
    with pytest.raises(DeltaFileUnreadableError):
        delta_file_reads_confirmed(tmp_path / garbage, table=_TABLE)


class _ReaderSpy:
    """an IPC file reader that records each attribute asked of it, then answers as the reader does."""

    def __init__(self, reader: Any, asked: Counter[str]) -> None:
        self._reader = reader
        self._asked = asked

    def __getattr__(self, name: str) -> Any:
        self._asked[name] += 1
        return getattr(self._reader, name)


class _HashlibSpy:
    """``hashlib`` as ``delta_files`` sees it, counting the bytes each one-shot ``sha256`` is handed: the volume
    checksum's one pass over a file's body."""

    def __init__(self, real: Any, hashed: list[int]) -> None:
        self._real = real
        self._hashed = hashed

    def sha256(self, *data: Any) -> Any:
        self._hashed[0] += sum(len(memoryview(each)) for each in data)
        return self._real.sha256(*data)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


class _IpcSpy:
    """``pyarrow.ipc`` as ``delta_files`` sees it, its readers spied on (:class:`_ReaderSpy`)."""

    def __init__(self, real: Any, asked: Counter[str]) -> None:
        self._real = real
        self._asked = asked

    def open_file(self, *args: Any, **kwargs: Any) -> _ReaderSpy:
        return _ReaderSpy(self._real.open_file(*args, **kwargs), self._asked)

    def __getattr__(self, name: str) -> Any:
        return getattr(self._real, name)


async def _cost_of_check(monkeypatch: pytest.MonkeyPatch, root: Path, file: str) -> tuple[bool, dict[str, int]]:
    """the check's answer and what it did: bytes hashed, keys turned to text, and each attribute asked of an IPC file
    reader (``read_all``, ``get_batch`` and the like read rows; ``schema`` reads the footer)."""
    hashed = [0]
    texts = [0]
    asked: Counter[str] = Counter()
    key_texts = delta_files.key_text_table

    def texting(keys: Any, key: Any) -> Any:
        texts[0] += int(keys.num_rows)
        return key_texts(keys, key)

    with monkeypatch.context() as patch:
        patch.setattr(delta_files, "hashlib", _HashlibSpy(hashlib, hashed))
        patch.setattr(delta_files, "key_text_table", texting)
        patch.setattr(delta_files, "pa_ipc", _IpcSpy(pa_ipc, asked))
        answer = await owed_file_confirmed(root, _TABLE, file)
    return answer, {"bytes_hashed": hashed[0], "keys_as_text": texts[0], **{f"reader.{k}": v for k, v in asked.items()}}


async def test_the_check_reads_the_footer_alone_whatever_the_files_key_count(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if the check hashes the file, turns a key to text, or asks a reader for anything but its schema, or if
    what it does grows with the file's keys. Shown failing on the old check (the fold's ``_not_confirmed``, the full
    keys read) on 2026-12-03: at 400,000 keys it hashed the whole body, turned every key to text and read the key
    column (``read_all``), and each of those grew with the key count. Deterministic: counted, never timed."""
    small = _written(tmp_path, _SMALL_KEYS, 1, confirmed=True)
    large = _written(tmp_path, _LARGE_KEYS, 2, confirmed=True)
    small_answer, small_cost = await _cost_of_check(monkeypatch, tmp_path, small)
    large_answer, large_cost = await _cost_of_check(monkeypatch, tmp_path, large)
    assert small_answer and large_answer
    assert large_cost == {"bytes_hashed": 0, "keys_as_text": 0, "reader.schema": 1}, large_cost
    assert small_cost == large_cost, (small_cost, large_cost)


async def test_the_read_runs_on_a_thread_never_on_the_event_loop(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if ``owed_file_confirmed`` stops being awaitable or reads the file on the event loop's thread: the reports
    pod awaits it from its serving process with no thread hop of its own, so the hop must be here."""
    assert inspect.iscoroutinefunction(owed_file_confirmed)
    file = _written(tmp_path, 10, 1, confirmed=True)
    read_on: list[int] = []
    reads = delta_file_reads_confirmed

    def recording(path: Path, *, table: str) -> bool:
        read_on.append(threading.get_ident())
        return reads(path, table=table)

    monkeypatch.setattr(delta_recreate, "delta_file_reads_confirmed", recording)
    assert await owed_file_confirmed(tmp_path, _TABLE, file)
    assert read_on and threading.get_ident() not in read_on, read_on
