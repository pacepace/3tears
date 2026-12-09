"""How far a pool job's one result file may grow its piece (:func:`result_grow_to`), and that bound through a real pool.

The contract (reports' County Types diagnosis, 2026-12-08, option B): a job handing back one Arrow file larger than
its starting piece is not refused at the piece's fixed size -- California's 16,778,303-byte file was thrown away
against a 16,777,216-byte piece with no leave to grow -- when it runs with the helper's bound; a file past that bound
is still refused loudly (``SharedArrowFullError``), the refusal naming the bound.
"""

from __future__ import annotations

from collections.abc import AsyncIterator
from pathlib import Path

import pytest

from packages.core.tests.unit.shared_arrow import jobs
from threetears.core.shared_arrow import SharedArrowFullError, SharedArrowPool, SharedArrowStore, result_grow_to

TABLE = "t0"

#: the store the pool test runs over, and the piece its job starts in
STORE_BYTES = 64 << 20
PIECE_BYTES = 1 << 20


class TestTheBound:
    def test_a_quarter_of_the_store(self) -> None:
        # reports' store (values.yaml maxBytes 8 GiB) and its 16 MiB panel piece
        assert result_grow_to(8 << 30, 16 << 20) == 2 << 30
        assert result_grow_to(STORE_BYTES, PIECE_BYTES) == 16 << 20
        assert result_grow_to(1 << 30, 16 << 20) == 256 << 20

    def test_never_under_the_piece(self) -> None:
        # a store whose quarter is under the piece: no growth, and reserve_pieces takes it (grow_to >= piece_bytes)
        assert result_grow_to(32 << 20, 16 << 20) == 16 << 20

    @pytest.mark.parametrize(("max_bytes", "piece_bytes"), [(0, 1), (1, 0), (-1, 1), (1, -1)])
    def test_bytes_must_be_positive(self, max_bytes: int, piece_bytes: int) -> None:
        with pytest.raises(ValueError, match="positive"):
            result_grow_to(max_bytes, piece_bytes)


@pytest.fixture
async def pool(tmp_path: Path) -> AsyncIterator[tuple[SharedArrowStore, SharedArrowPool]]:
    """a 64 MiB store and one worker over it.

    :return: the store and the pool
    :rtype: tuple[SharedArrowStore, SharedArrowPool]
    """
    store = SharedArrowStore(tmp_path / "shm", max_bytes=STORE_BYTES)
    made = SharedArrowPool(store, workers=1, private_bytes=1 << 40, name="grow-to")
    yield store, made
    await made.close()


class TestThroughAPool:
    async def test_one_file_past_its_piece_comes_back_whole(
        self, pool: tuple[SharedArrowStore, SharedArrowPool]
    ) -> None:
        store, workers = pool
        rows = 1_000_000  # 8 MB of int64: eight times its 1 MiB piece, inside the 16 MiB bound
        result = await workers.run(
            jobs.write_one_file,
            TABLE,
            rows,
            read=False,
            result_pieces=PIECE_BYTES,
            result_grow_to=result_grow_to(store.max_bytes, PIECE_BYTES),
        )
        assert result.value == rows
        assert result.segment is not None
        try:
            table = result.segment.tables[TABLE]
            assert table.num_rows == rows
            assert table.column("a")[rows - 1].as_py() == rows - 1
        finally:
            result.segment.close()
        assert store.status()["pieces_grown"] >= 1
        assert store.refused == 0
        assert store.status()["slots_open"] == 0

    async def test_one_file_past_the_bound_is_refused_naming_it(
        self, pool: tuple[SharedArrowStore, SharedArrowPool]
    ) -> None:
        store, workers = pool
        bound = result_grow_to(store.max_bytes, PIECE_BYTES)
        rows = 2_500_000  # 20 MB of int64: past the 16 MiB bound, with the store's room for it
        assert rows * 8 > bound
        assert rows * 8 < store.max_bytes
        with pytest.raises(SharedArrowFullError, match=f"more than one piece of {bound} bytes"):
            await workers.run(
                jobs.write_one_file,
                TABLE,
                rows,
                read=False,
                result_pieces=PIECE_BYTES,
                result_grow_to=bound,
            )
        assert store.segments() == ()
        assert store.status()["slots_open"] == 0
