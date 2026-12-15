"""A start that loads what the pod already holds (a checkpoint's parts, a full's part files) reads no instant: its rows
keep the text they were stored in, byte for byte, and no column is passed over for its spelling. Only rows newly
written take an instant's one spelling (``test_one_spelling_every_instant_column``).

Why (owner's ruling, 2026-12-14): respelling every instant column of every table a start loads is table-sized work in
the apply worker (lsf_projections: 12.57M rows, two instant columns; 1.1-3.7 s a million values to respell), paid by
every start while stored files hold two spellings. The rows are the pod's own; a later write that changes an instant
spells it then.

Flips if a checkpoint stages its parts as rows newly written, or if a page of stored rows (a checkpoint's part, a full's
part file read into rows) has an instant column outside its key read, respelled or rewritten.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")
pytest.importorskip("duckdb")

from threetears.core import arrow_keys  # noqa: E402
from threetears.core.cache.duckdb import DuckDBBackend  # noqa: E402
from threetears.core.collections import shared_copy  # noqa: E402
from threetears.core.collections.copy_checkpoint import CopyCheckpoints  # noqa: E402
from threetears.core.collections.copy_parts import PartRule  # noqa: E402
from threetears.core.collections.shared_copy import (  # noqa: E402
    STORED,
    ApplyPlan,
    ChangePage,
    apply_job,
    part_files_page,
)
from threetears.core.collections.volume_fulls import write_full_part  # noqa: E402
from threetears.core.shared_arrow import JobContext, SharedArrowStore  # noqa: E402
from packages.core.tests.unit.collections.test_copy_checkpoint import (  # noqa: E402
    _VOTES,
    _Copy,
    _Store,
    _Pointers,
    _tables,
    _written_world,
)

_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("geo", pa.int64()),
        pa.field("data_time", pa.string()),
        pa.field("votes", pa.int64()),
    ]
)
_KEY = ("state", "geo")
_INSTANTS = {"feed": frozenset({"data_time"})}
#: one instant as each path stored it: a warehouse export (no zone), the rail (``Z``), the one spelling; and a null
_STORED_TEXTS = (
    "2026-11-03T23:59:00",
    "2026-11-03T23:59:00Z",
    "2026-11-03T23:59:00.000000+00:00",
    None,
    "2026-11-04T01:00:00.5Z",
)


def _stored() -> Any:
    return pa.table(
        {
            "state": ["VA"] * len(_STORED_TEXTS),
            "geo": pa.array(range(1, len(_STORED_TEXTS) + 1), pa.int64()),
            "data_time": pa.array(list(_STORED_TEXTS), pa.string()),
            "votes": pa.array(range(len(_STORED_TEXTS)), pa.int64()),
        },
        schema=_SCHEMA,
    )


def _counted(monkeypatch: pytest.MonkeyPatch) -> list[str]:
    """every reading or respelling of an instant the apply could make, counted by name as it is called."""
    calls: list[str] = []
    for module, name in (
        (arrow_keys, "utc_micros"),
        (arrow_keys, "stored_instants"),
        (arrow_keys, "instants_respelled"),
        (arrow_keys, "held_spellings"),
        (shared_copy, "instants_respelled"),
        (shared_copy, "stored_instants"),
        (shared_copy, "held_spellings"),
    ):
        real = getattr(module, name, None)
        if real is None:
            continue  # a name this module does not bind: never called through it

        def counted(*args: Any, _real: Callable[..., Any] = real, _name: str = name, **kwargs: Any) -> Any:
            calls.append(_name)
            return _real(*args, **kwargs)

        monkeypatch.setattr(module, name, counted)
    return calls


def _applied(store: SharedArrowStore, rule: PartRule, pages: Sequence[ChangePage]) -> Any:
    """a start's whole change of ``feed`` applied in this process (the worker's job, no version held yet): the one
    part it writes, as written."""
    plan = ApplyPlan(
        root=str(store.root),
        schemas=(("feed", _SCHEMA),),
        rules=(("feed", rule),),
        pages=tuple((page.kind, page.table) for page in pages),
        whole=frozenset({"feed"}),
        hooks=None,
        instants=tuple(_INSTANTS.items()),
    )
    slot = store.reserve(64 << 20)
    with store.handing({f"p{at}": page.rows for at, page in enumerate(pages)}) as handed, handed.mapped() as tables:
        outcome = apply_job(JobContext(version=None, result=slot, tables=tables), plan)
    segment = store.claim(slot)
    assert segment is not None
    try:
        [(table, _part, name)] = [written for written in outcome.parts if written[0] == "feed"]
        assert table == "feed" and name is not None
        return segment.tables[name].select(_SCHEMA.names).combine_chunks()
    finally:
        segment.close()


def test_a_start_loading_a_checkpoints_stored_rows_reads_no_instant_and_keeps_their_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)
    stored = _stored()
    calls = _counted(monkeypatch)
    loaded = _applied(store, PartRule("feed", _KEY, scope_column="state"), [ChangePage(STORED, "feed", stored)])
    assert calls == [], f"a start read or respelled an instant it holds already: {calls}"
    assert loaded.column("data_time").equals(stored.column("data_time")), "the stored text, byte for byte"
    assert loaded.column("data_time").to_pylist() == list(_STORED_TEXTS)


def test_a_start_loading_a_fulls_part_file_into_rows_reads_no_instant_and_keeps_their_text(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    """a table held as one part (never loaded as its file is): the full's file is read into rows in the worker, and
    those rows are the pod's own."""
    store = SharedArrowStore(tmp_path / "shm", max_bytes=1 << 28)
    stored = _stored()
    part = write_full_part(tmp_path / "volume", "feed", None, stored, "v1", key=_KEY)
    assert part.file is not None
    path = tmp_path / "volume" / part.file
    page = part_files_page("feed", str(path), part.rows, path.stat().st_size)
    calls = _counted(monkeypatch)
    loaded = _applied(store, PartRule("feed", _KEY), [page])
    assert calls == [], f"a start read or respelled an instant it holds already: {calls}"
    assert loaded.column("data_time").to_pylist() == list(_STORED_TEXTS)


class _StagesStored:
    """the copy a checkpoint loads into, that tells stored rows from rows newly written (as ``SharedCopyStages``
    does): each part it is handed, by how."""

    def __init__(self, copy: _Copy) -> None:
        self._backend: DuckDBBackend = copy.backend
        self.stored: list[int] = []
        self.written: list[int] = []

    def stage_stored_rows(self, stage: str, table: str, rows: Any, key: Sequence[str]) -> int:
        self.stored.append(rows.num_rows)
        return int(self._backend.stage_rows(stage, table, rows, key))

    def stage_rows(self, stage: str, table: str, rows: Any, key: Sequence[str], *, unique_keys: bool = False) -> int:
        self.written.append(rows.num_rows)
        return int(self._backend.stage_rows(stage, table, rows, key, unique_keys=unique_keys))

    def __getattr__(self, name: str) -> Any:
        return getattr(self._backend, name)


def _loading(stages: _StagesStored, store: _Store, pointers: _Pointers) -> CopyCheckpoints:
    """the checkpoints a fresh replica loads, into ``stages``."""
    return CopyCheckpoints(
        name="copy",
        tables=_tables(),
        backend=stages,
        store=store,
        pointers=pointers,
        retire=store.retire,
        owner="b",
        part_rows=40,
    )


async def test_a_checkpoint_stages_its_parts_as_rows_the_pod_holds() -> None:
    _, _, store, pointers = await _written_world()
    fresh = _Copy()
    stages = _StagesStored(fresh)
    checkpoints = _loading(stages, store, pointers)
    staged = await checkpoints.stage()
    fresh.load(staged)
    assert staged.missing == {}
    assert sum(stages.stored) == staged.rows > 0, "every part's rows staged as stored rows"
    assert sum(stages.written) == 0, f"a checkpoint's rows staged as rows newly written: {stages.written}"
    assert fresh.held(_VOTES)
