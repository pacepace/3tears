"""A per-run part's run list and its name (``design-copy-writes-only-what-changed.md`` 2.1, 2.2; order C3).

The contracts. Every per-run part carries its runs (run, rows, newest time) in its own file's footer, so a state's run
index is the union of its parts' lists and never disagrees with them: the list a part carries is exactly its rows'
runs (test T7, format half: checked here against a test-only scan), a union of lists is the list of the rows
together, and a list is read from the footer alone, never a page of rows. Expand-only: a part written without a list
reads as no list (None), never an error, and today's readers read a part that carries one as they read any other.

A part's name may carry a mark (``-c<publish>.<ordinal>``, ``-w<fold>.<ordinal>``), so two parts of one range have
two names; today's names read as before; and no name :func:`tier_part` makes passes the store's 128 characters.
"""

from __future__ import annotations

import io
from collections.abc import Buffer
from pathlib import Path

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc
import pytest

from threetears.core.collections.copy_parts import (
    RUN_LIST_KEY,
    RUN_LIST_SCHEMA,
    part_name,
    run_list,
    run_list_of,
    tier_of,
    tier_part,
    tier_scope,
    united_run_lists,
    with_run_list,
)
from threetears.core.shared_arrow import (
    COLUMN_TOKENS_KEY,
    Parts,
    SharedArrowStore,
    file_tokens,
    plain_name,
    read_version,
    stamped,
    version_files,
)

#: a real LSF run id has 14 digits
_RUN_BASE = 17_937_446_339_260


def _rows(rng: np.random.Generator, count: int) -> pa.Table:
    """rows of a per-run table: a state, a run of a few, a key, a time (a timestamp, some null), unordered."""
    runs = _RUN_BASE + rng.integers(0, max(count // 7, 1), count)
    seconds = rng.integers(1_700_000_000, 1_700_100_000, count) * 1_000_000
    stamps = pa.array(seconds, pa.timestamp("us", tz="UTC"))
    nulls = pa.array(rng.random(count) < 0.1)
    return pa.table(
        {
            "state": pa.array(np.where(rng.random(count) < 0.5, "VA", "NC")),
            "run": pa.array(runs, pa.int64()),
            "k": pa.array(np.arange(count, dtype=np.int64)),
            "updated_at": pc.if_else(nulls, pa.nulls(count, stamps.type), stamps),
        }
    )


def _scanned(rows: pa.Table) -> dict[str, list[object]]:
    """the run list by a test-only scan, a Python object a row: what each list must equal."""
    found: dict[int, tuple[int, float]] = {}
    for run, when in zip(rows.column("run").to_pylist(), rows.column("updated_at").to_pylist(), strict=True):
        at = -np.inf if when is None else when.timestamp()
        held, newest = found.get(run, (0, -np.inf))
        found[run] = (held + 1, max(newest, at))
    ordered = sorted(found)
    runs: list[object] = list(ordered)
    return {"run": runs, "rows": [found[r][0] for r in ordered], "at": [found[r][1] for r in ordered]}


def _write(path: Path, rows: pa.Table) -> Path:
    """one Arrow IPC file of ``rows``, its schema (and metadata) as given, as a worker writes a part."""
    with pa.OSFile(str(path), "wb") as sink, ipc.new_file(sink, rows.schema) as writer:
        writer.write_table(rows)
    return path


def _footer_list(path: Path) -> pa.Table | None:
    with pa.memory_map(str(path), "r") as mapped:
        return run_list_of(ipc.open_file(mapped).schema.metadata)


class TestAPartsRunListIsItsRows:
    """T7, the format half: after any rows, a part's list equals its rows' runs."""

    @pytest.mark.parametrize("seed", range(40))
    def test_the_list_a_part_carries_is_its_rows_runs(self, seed: int, tmp_path: Path) -> None:
        rng = np.random.default_rng(seed)
        rows = _rows(rng, int(rng.integers(1, 3_000)))
        listed = run_list(rows, "run", "updated_at")
        assert listed.schema.equals(RUN_LIST_SCHEMA)
        assert listed.to_pydict() == _scanned(rows)
        read = _footer_list(_write(tmp_path / "part.arrow", with_run_list(rows, listed)))
        assert read is not None
        assert read.equals(listed)

    @pytest.mark.parametrize("seed", range(40))
    def test_a_union_of_parts_lists_is_the_list_of_their_rows_together(self, seed: int) -> None:
        rng = np.random.default_rng(1_000 + seed)
        rows = _rows(rng, int(rng.integers(2, 3_000)))
        cuts = np.sort(rng.choice(np.arange(1, rows.num_rows), size=min(4, rows.num_rows - 1), replace=False))
        pieces = [rows.slice(int(start), int(end - start)) for start, end in zip([0, *cuts], [*cuts, rows.num_rows])]
        # a run may sit in two parts (the design's 2.3): its rows add, its time is the newest of the two
        united = united_run_lists([run_list(piece, "run", "updated_at") for piece in pieces])
        assert united.equals(run_list(rows, "run", "updated_at"))
        assert united.to_pydict() == _scanned(rows)

    def test_an_empty_part_and_no_lists_are_empty_lists(self) -> None:
        empty = _rows(np.random.default_rng(0), 5).slice(0, 0)
        assert run_list(empty, "run", "updated_at").equals(RUN_LIST_SCHEMA.empty_table())
        assert united_run_lists([]).equals(RUN_LIST_SCHEMA.empty_table())

    def test_a_table_with_no_time_column_lists_its_runs_with_no_time(self) -> None:
        rows = pa.table({"run": pa.array([7, 5, 7], pa.int64())})
        assert run_list(rows, "run", None).to_pydict() == {"run": [5, 7], "rows": [1, 2], "at": [-np.inf, -np.inf]}

    def test_a_row_with_no_run_is_refused(self) -> None:
        with pytest.raises(ValueError, match="hold no run"):
            run_list(pa.table({"run": pa.array([1, None], pa.int64())}), "run", None)


class TestTheListIsReadFromTheFooterAlone:
    def test_reading_a_parts_list_reads_no_page_of_its_rows(self, tmp_path: Path) -> None:
        rng = np.random.default_rng(7)
        rows = _rows(rng, 200_000)
        # a full part's shape: 1,000 runs of 200 rows (the design's 2.1: a list of about 24 KB)
        rows = rows.set_column(1, "run", pa.array(_RUN_BASE + np.arange(200_000) % 1_000, pa.int64()))
        path = _write(tmp_path / "part.arrow", with_run_list(rows, run_list(rows, "run", "updated_at")))
        size = path.stat().st_size

        class Counted(io.FileIO):
            """a file that counts the bytes read from it: the front door of every read."""

            read_bytes = 0

            def read(self, size: int | None = -1) -> bytes:
                found = super().read(-1 if size is None else size)
                Counted.read_bytes += len(found)
                return found

            def readinto(self, buffer: Buffer) -> int:
                found = super().readinto(buffer)
                Counted.read_bytes += found or 0
                return found or 0

        with Counted(str(path), "r") as source:
            listed = run_list_of(ipc.open_file(pa.PythonFile(source, mode="r")).schema.metadata)
        assert listed is not None and listed.num_rows == 1_000
        # the footer: the schema and its list (~24 bytes a run), the batches' places; never the rows (MBs)
        footer = len(rows.schema.serialize()) + listed.num_rows * 24 + 4_096
        assert Counted.read_bytes < footer, (Counted.read_bytes, footer, size)
        assert size > 20 * footer


class TestExpandOnly:
    """a part without a list is no list, and today's readers read a part carrying one."""

    def test_a_part_written_without_a_list_reads_as_none(self, tmp_path: Path) -> None:
        rows = _rows(np.random.default_rng(3), 50)
        assert _footer_list(_write(tmp_path / "bare.arrow", rows)) is None
        tokened = stamped(rows, None)
        assert COLUMN_TOKENS_KEY in tokened.schema.metadata
        assert _footer_list(_write(tmp_path / "tokened.arrow", tokened)) is None
        assert run_list_of(None) is None

    def test_a_list_not_as_written_is_refused_by_name(self) -> None:
        with pytest.raises(ValueError, match="not Arrow"):
            run_list_of({RUN_LIST_KEY: b"not a list"})
        other = with_run_list(pa.table({"x": [1]}), pa.table({"run": [1], "rows": [1], "at": [0.0]}))
        twice = pa.table({"run": [2, 2], "rows": [1, 1], "at": [0.0, 0.0]})
        assert run_list_of(other.schema.metadata) is not None
        with pytest.raises(ValueError, match="out of order or twice"):
            run_list_of(with_run_list(pa.table({"x": [1]}), twice).schema.metadata)
        sink = pa.BufferOutputStream()
        with ipc.new_stream(sink, pa.schema([pa.field("run", pa.string())])) as writer:
            writer.write_table(pa.table({"run": ["a"]}))
        with pytest.raises(ValueError, match="holds"):
            run_list_of({RUN_LIST_KEY: sink.getvalue().to_pybytes()})

    def test_todays_readers_read_a_part_carrying_a_list(self, tmp_path: Path) -> None:
        rng = np.random.default_rng(11)
        listed_rows, bare_rows = _rows(rng, 400), _rows(rng, 300)
        listed = run_list(listed_rows, "run", "updated_at")
        store = SharedArrowStore(tmp_path / "shm", max_bytes=64 << 20)
        # a worker's result file in the store's directory, carrying its list, linked as a part as the copy links one
        made = _write(store.root / "made.arrow", with_run_list(listed_rows, listed))
        schema = bare_rows.schema
        part = tier_part("VA", 0, _RUN_BASE, _RUN_BASE + 9, origin="c", seq=812, ordinal=0)
        store.publish("v1", {"lsf": Parts(schema=schema, parts={part: made, "NC": bare_rows})})
        with read_version(store.root, "v1") as mapped:
            held = mapped.tables["lsf"]
            assert held.num_rows == 700
            assert held.select(schema.names).to_pydict() == pa.concat_tables([bare_rows, listed_rows]).to_pydict()
        linked = next(held.path for name, held in version_files(store.root, "v1").items() if part in name)
        read = _footer_list(linked)
        assert read is not None and read.equals(listed)
        # the column tokens are read beside the list, and a stamp keeps the list
        assert file_tokens(linked) is None
        assert run_list_of(stamped(with_run_list(listed_rows, listed), None).schema.metadata) is not None


class TestPartNames:
    def test_todays_names_are_made_and_read_as_before(self) -> None:
        name = tier_part("VA", 1, 5_001, 5_010)
        assert name == "VA-r000000005001-000000005010-1"
        assert tier_of(name) == ("VA", 1, 5_001, 5_010)
        assert tier_of(f"VA-r{_RUN_BASE}-{_RUN_BASE + 3}-0") == ("VA", 0, _RUN_BASE, _RUN_BASE + 3)
        assert tier_scope(name) == "VA"
        assert tier_of("VA") is None and tier_scope("VA") is None
        assert tier_of("e.VA.2D1") is None

    def test_a_marked_name_keeps_two_parts_of_one_range_apart_and_reads_back(self) -> None:
        copy = tier_part("VA", 0, _RUN_BASE, _RUN_BASE + 2, origin="c", seq=812, ordinal=3)
        writer = tier_part("VA", 0, _RUN_BASE, _RUN_BASE + 2, origin="w", seq=41, ordinal=0)
        assert copy == f"VA-r{_RUN_BASE}-{_RUN_BASE + 2}-0-c812.3"
        assert writer.endswith("-w41.0")
        assert len({copy, writer, tier_part("VA", 0, _RUN_BASE, _RUN_BASE + 2)}) == 3
        assert tier_of(copy) == tier_of(writer) == ("VA", 0, _RUN_BASE, _RUN_BASE + 2)
        assert tier_scope(copy) == tier_scope(writer) == "VA"
        # a scope's parts sort together, marked or not
        names = sorted([copy, writer, "VAX", "VA", tier_part("VA", 1, 1, 9)])
        assert names[0] == "VA" and names[-1] == "VAX"
        assert all(tier_scope(name) == "VA" for name in names[1:-1])

    def test_a_scope_value_that_reads_as_a_marked_tier_is_escaped(self) -> None:
        for value in (f"VA-r{_RUN_BASE}-{_RUN_BASE}-0-c1.0", "VA-r-0-w7.2"):
            named = part_name(value)
            assert named.startswith("e.")
            assert tier_scope(named) is None

    def test_a_bad_mark_is_refused(self) -> None:
        for origin, seq, ordinal in (("x", 1, 0), ("c", -1, 0), ("w", 0, -1)):
            with pytest.raises(ValueError, match="mark"):
                tier_part("VA", 0, 1, 2, origin=origin, seq=seq, ordinal=ordinal)


class TestNameLength:
    """no name :func:`tier_part` makes passes the store's 128 characters (the design's 2.2: the check is a test)."""

    @pytest.mark.parametrize("origin", ["c", "w"])
    def test_every_marked_name_at_the_widest_shapes_is_a_name_the_store_takes(self, origin: str) -> None:
        widest_run = (1 << 63) - 1
        # a 13-character mark: ``-c`` and a publish of 7 digits and an ordinal of 3
        for length in range(1, 97):
            scope = part_name("s" * length)
            assert scope == "s" * length
            name = tier_part(scope, 99, widest_run, widest_run, origin=origin, seq=9_999_999, ordinal=999)
            assert len(name) <= 128, (length, len(name))
            assert plain_name(name), name
            assert tier_scope(name) == scope
            ranged = tier_of(name)
            if length <= 60:
                assert ranged == (scope, 99, widest_run, widest_run)
            else:
                # past 60 the range is dropped: its runs are its run list
                assert ranged is None
                assert name == f"{scope}-r-99-{origin}9999999.999"

    def test_an_escaped_or_hashed_scope_at_its_longest_takes_a_marked_name(self) -> None:
        for value in ("é" * 40, "x y" * 200):
            scope = part_name(value)
            name = tier_part(scope, 0, _RUN_BASE, _RUN_BASE, origin="c", seq=1, ordinal=0)
            assert len(name) <= 128 and plain_name(name)
            assert tier_scope(name) == scope

    def test_a_marked_name_past_the_store_is_refused_when_made(self) -> None:
        with pytest.raises(ValueError, match="passes the store's 128"):
            tier_part("s" * 96, 0, 1, 2, origin="c", seq=10**40, ordinal=0)
