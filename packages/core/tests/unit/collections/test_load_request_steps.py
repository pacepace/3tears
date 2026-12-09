"""Each request of a load from files logs its own steps as it ends (``LOAD_REQUEST_STEPS``): the wait for one of the
load's connections, the delta file saved before it is sent, the store's request, the file applied here after it.

Why: on the export path a load's write was the largest loss against a plain COPY, and the pod's own work around each
request was timed nowhere while its connection slot was held (reports ``diagnosis-lsf-write-steps-2026-12-09.md``,
section 5c). Pinned: one line a request, every step on it once and never below 0, their sum within the request's whole
time, the store's own time inside ``request_s``; and a failed request's line too, naming its failure.
"""

from __future__ import annotations

import asyncio
import logging
from datetime import timedelta
from pathlib import Path
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.nats import Subject  # noqa: E402

from threetears.core.backends.protocol import LoadFile  # noqa: E402
from threetears.core.collections.delta_files import LoadDelta  # noqa: E402
from threetears.core.collections.schema_backed import (  # noqa: E402
    INT_TYPE,
    LOAD_REQUEST_STEP_NAMES,
    LOAD_REQUEST_STEPS,
    STRING_TYPE,
    Column,
    TableSchema,
)
from threetears.core.ddl.row_epoch import row_versions  # noqa: E402
from threetears.core.testing.l1_tables import TEST_L1_TABLE  # noqa: E402

from packages.core.tests.arrow_door_support import RecordingHub, collection_of  # noqa: E402

#: a versioned table that opts in to delta files, as every reports LSF table loaded from files is
_LOADED = TableSchema(
    name="loaded_results",
    primary_key=("office_key", "geo_id"),
    columns=[
        Column("office_key", STRING_TYPE),
        Column("geo_id", STRING_TYPE),
        Column("votes", INT_TYPE, nullable=True),
    ],
    row_epoch=row_versions("office_key"),
    l1_eviction=TEST_L1_TABLE,
    delta_files=True,
)

#: how long the stand-in broker takes to answer the load request
_BROKER_S = 0.05

#: every field the line's steps give, in order
_STEP_FIELDS = [*(f"{step}_s" for step in LOAD_REQUEST_STEP_NAMES), "other_s", "total_s"]


class _SlowLoadHub(RecordingHub):
    """the recording hub, its load request answered after :data:`_BROKER_S`, or refused."""

    def __init__(self, *, refuse: bool = False) -> None:
        super().__init__(write_arrow=True)
        self.refuse = refuse

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        if "load_files" in subject.path:
            await asyncio.sleep(_BROKER_S)
            if self.refuse:
                self.raw.append((subject.path, payload))
                return b'{"success":false,"error_code":"INVALID_REQUEST","error_message":"refused"}'
        return await super().request_raw(subject=subject, payload=payload, timeout=timeout)


@pytest.fixture
def root(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> Path:
    monkeypatch.setenv("THREETEARS_DELTA_FILES_DIR", str(tmp_path))
    return tmp_path


async def _load(hub: RecordingHub) -> int:
    collection = collection_of(_LOADED)
    collection.l3_pool = hub.proxy()
    # one row: the test bus answers every load request one row loaded
    given = pa.table({"office_key": ["sn_NC1"], "geo_id": ["00001"], "votes": [1]})
    rows: int = await collection.load_files(
        [LoadFile(url="https://bucket/nc.parquet", rows=1)],
        columns=["office_key", "geo_id", "votes"],
        prefixes=[{"office_key": "sn_NC1"}],
        delta=LoadDelta(rows=[given]),
        write_version=17,
    )
    return rows


def _lines(caplog: pytest.LogCaptureFixture) -> list[dict[str, Any]]:
    return [
        record.extra_data  # type: ignore[attr-defined]
        for record in caplog.records
        if record.getMessage() == LOAD_REQUEST_STEPS
    ]


async def test_one_request_logs_each_step_once_within_its_whole_time(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a load request logs no line of its steps, logs it twice, leaves a step off it, gives one below 0, or
    its steps sum past the request's whole time; or if the broker's time is not inside ``request_s``."""
    with caplog.at_level(logging.INFO, logger="threetears.core.collections.schema_backed"):
        assert await _load(_SlowLoadHub()) == 1

    (line,) = _lines(caplog)
    assert [name for name in line if name.endswith("_s")] == _STEP_FIELDS
    assert all(line[name] >= 0.0 for name in _STEP_FIELDS)
    steps = sum(line[f"{step}_s"] for step in LOAD_REQUEST_STEP_NAMES)
    assert steps <= line["total_s"] + 1e-3, "the steps run one after another, inside the request"
    assert line["request_s"] >= _BROKER_S - 1e-3, "the broker's answer is the request step"
    assert line["save_delta_s"] > 0.0, "the delta file was saved before the request"
    assert line["apply_s"] > 0.0, "the file was applied here after it"
    assert line["table"] == _LOADED.name and line["files"] == 1 and line["rows"] == 1
    assert line["loaded"] == 1 and line["failure"] is None


async def test_a_failed_request_still_logs_its_steps_naming_its_failure(
    root: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a request the broker refused leaves no line: a failed request's time is the one most worth reading."""
    with (
        caplog.at_level(logging.INFO, logger="threetears.core.collections.schema_backed"),
        pytest.raises(Exception),  # noqa: B017 -- whatever the refusal is raised as, the line is what is pinned
    ):
        await _load(_SlowLoadHub(refuse=True))

    (line,) = _lines(caplog)
    assert [name for name in line if name.endswith("_s")] == _STEP_FIELDS
    assert line["failure"] is not None and line["loaded"] is None
    assert line["request_s"] >= _BROKER_S - 1e-3
    assert line["apply_s"] == 0.0, "a refused request applies nothing here"
