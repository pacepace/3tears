"""tests for :mod:`threetears.datasources.export_read` and the client's ``export``.

An export's rows are handed back only once proven: the part held still while it was exported, the
warehouse wrote as many rows as the part holds, and the files the manifest lists (and only those,
under the export's own prefix) hold exactly that many. Every way that can fail is a refusal here.
"""

from __future__ import annotations

import asyncio
import io
import json
import signal
import subprocess
import sys
from collections.abc import AsyncIterator, Iterator
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import uuid7

import pyarrow as pa
import pyarrow.parquet as pq
import pytest
from pydantic import BaseModel

from threetears.core.keyed import ROW_HASH_COLUMN, Dialect, HashColumn, row_hash_selected
from threetears.datasources.export import ExportRefusedError
from threetears.datasources.export_read import (
    ExportNotDeletedError,
    IncompleteExportError,
    export_part,
    export_part_arrow,
    export_select,
    read_export,
)
from threetears.datasources.query_client import (
    DatasourceExportResult,
    DatasourceQueryClient,
    DatasourceQueryError,
    DatasourceQueryResponse,
    RelationFingerprintResult,
)
from threetears.nats.subjects import Subject, set_default_namespace

_BUCKET = "bl-eng-aibots-reports-export-dev"
_PREFIX = "exports/enr/r1/VA/"


@pytest.fixture(autouse=True)
def _bind_namespace() -> None:
    set_default_namespace("3tears")


def _parquet(rows: list[dict[str, Any]]) -> bytes:
    sink = io.BytesIO()
    pq.write_table(pa.Table.from_pylist(rows), sink)
    return sink.getvalue()


class _Store:
    """an export bucket in memory."""

    def __init__(self, objects: dict[str, bytes]) -> None:
        self.objects = objects
        self.read: list[str] = []

    async def open_read(self, key: str) -> AsyncIterator[bytes]:
        self.read.append(key)
        data = self.objects[key]
        for start in range(0, len(data), 7):
            yield data[start : start + 7]


def _export(rows: list[list[dict[str, Any]]], *, counts: bool = True) -> dict[str, bytes]:
    """an export of ``rows`` split into files, with its verbose manifest."""
    objects: dict[str, bytes] = {}
    entries = []
    for index, part in enumerate(rows):
        key = f"{_PREFIX}000{index}_part_00.parquet"
        objects[key] = _parquet(part)
        meta: dict[str, Any] = {"content_length": len(objects[key])}
        if counts:
            meta["record_count"] = len(part)
        entries.append({"url": f"s3://{_BUCKET}/{key}", "meta": meta})
    objects[f"{_PREFIX}manifest"] = json.dumps({"entries": entries}).encode()
    return objects


def _result(row_count: int) -> DatasourceExportResult:
    return DatasourceExportResult(
        row_count=row_count, bucket=_BUCKET, object_prefix=_PREFIX, manifest_path=f"{_PREFIX}manifest"
    )


_ROWS: list[dict[str, Any]] = [
    {"race": "s1", "votes": Decimal("10.500000000000"), "at": datetime(2026, 11, 3, 12, tzinfo=UTC)},
    {"race": "s2", "votes": None, "at": datetime(2026, 11, 3, 13, tzinfo=UTC)},
    {"race": "s3", "votes": Decimal("0E-12"), "at": None},
]


_FIRST_READ = """
import asyncio, faulthandler, io, json, sys

# a read that never returns says where every thread stood, and ends, rather than holding its runner silent
# (one did, 600 s, brooks-5950x, 2026-12-04, with nothing to read afterwards)
faulthandler.dump_traceback_later(120, exit=True)
from decimal import Decimal
import pyarrow as pa, pyarrow.parquet as pq
from threetears.datasources.export_read import read_export
from threetears.datasources.query_client import DatasourceExportResult
from threetears.nats.subjects import set_default_namespace

set_default_namespace("3tears")
dataset_before = "pyarrow.dataset" in sys.modules
loaded_before = set(sys.modules)
dataset_calls = []
if dataset_before:
    # imported at startup (core.shared_arrow, on the main thread, as the no-lazy-imports rule has it): the read
    # must still never go through it. pq.read_table opens its files through pyarrow.dataset.dataset
    import pyarrow.dataset as ds

    def _refused(*args, **kwargs):
        dataset_calls.append(1)
        raise RuntimeError("the read went through the dataset machinery")

    ds.dataset = _refused
sink = io.BytesIO()
pq.write_table(pa.Table.from_pylist([{"race": "s1", "votes": Decimal("1.5")}]), sink)
key, prefix, bucket = "p/0000_part_00.parquet", "p/", "b"
objects = {key: sink.getvalue()}
objects["p/manifest"] = json.dumps(
    {"entries": [{"url": f"s3://{bucket}/{key}", "meta": {"content_length": len(objects[key]), "record_count": 1}}]}
).encode()


class Store:
    async def open_read(self, name):
        yield objects[name]


rows = asyncio.run(
    read_export(Store(), DatasourceExportResult(row_count=1, bucket=bucket, object_prefix=prefix, manifest_path="p/manifest"), bucket=bucket)
)
assert rows == [{"race": "s1", "votes": Decimal("1.5")}], rows
print(json.dumps({
    "before": dataset_before,
    "after": "pyarrow.dataset" in sys.modules,
    "imported_by_the_read": sorted(n for n in set(sys.modules) - loaded_before if n.startswith("pyarrow")),
    "dataset_calls": len(dataset_calls),
}))
"""


#: seconds past which the child is hung: past the 120 s it ends itself at, short of the 300 s a pool runner cuts a
#: silent test at with nothing said of the child
_CHILD_HUNG_SECONDS = 180.0


def _first_read() -> str:
    """what the child running :data:`_FIRST_READ` printed; a child that hangs fails the test saying where it stood.

    The child ends itself at 120 s, yet one was still being waited for at 300 s (brooks-5950x, 2026-12-22): it hung
    before it armed that, or it had ended and something else held its output open. Told to abort, a living child writes
    every thread's stack (``-X faulthandler`` arms that as the interpreter starts); one that had ended has a return
    code already."""
    with subprocess.Popen(  # noqa: S603
        [sys.executable, "-X", "faulthandler", "-c", _FIRST_READ],
        stdout=subprocess.PIPE,
        stderr=subprocess.PIPE,
        text=True,
    ) as child:
        try:
            out, err = child.communicate(timeout=_CHILD_HUNG_SECONDS)
        except subprocess.TimeoutExpired:
            ended = child.poll()
            child.send_signal(signal.SIGABRT)
            try:
                _, said = child.communicate(timeout=10)
            except subprocess.TimeoutExpired as still:
                child.kill()
                said = f"nothing more, its output held open: {still.stderr!r}"
            pytest.fail(f"the child hung {_CHILD_HUNG_SECONDS:.0f} s (return code before the abort: {ended}): {said}")
    assert child.returncode == 0, err
    return out


def test_a_parquet_file_is_read_natively_never_through_the_dataset_machinery() -> None:
    """an export's files are read with the native parquet reader over their bytes: the dataset machinery a
    ``pq.read_table`` goes through is never imported (its first import, on a reader thread, holds the interpreter
    lock), and no read calls back into a Python file object. Six threads reading an export's files at once that way
    held the event loop 0.1 s (cobalt prod, 2026-10-31). Where startup already imported pyarrow.dataset (core's
    shared_arrow does, on the main thread, when duckdb is installed: no lazy imports), the read still imports nothing
    of pyarrow's and never calls the dataset machinery, which is refused for the read."""
    seen = json.loads(_first_read().strip().splitlines()[-1])
    assert seen["after"] == seen["before"], seen
    assert seen["imported_by_the_read"] == [], seen
    assert seen["dataset_calls"] == 0, seen


class TestReadExport:
    @pytest.mark.asyncio
    async def test_every_file_the_manifest_lists_is_read_and_values_arrive_typed(self) -> None:
        store = _Store(_export([_ROWS[:2], _ROWS[2:]]))
        rows = await read_export(store, _result(3), bucket=_BUCKET)
        assert rows == _ROWS
        assert store.read[0] == f"{_PREFIX}manifest"
        assert sorted(store.read[1:]) == [f"{_PREFIX}0000_part_00.parquet", f"{_PREFIX}0001_part_00.parquet"]

    @pytest.mark.asyncio
    async def test_files_holding_fewer_rows_than_the_warehouse_wrote_are_refused(self) -> None:
        store = _Store(_export([_ROWS[:2]], counts=False))
        with pytest.raises(IncompleteExportError, match="hold 2 rows"):
            await read_export(store, _result(3), bucket=_BUCKET)

    @pytest.mark.asyncio
    async def test_a_manifest_counting_other_than_the_warehouse_is_refused(self) -> None:
        store = _Store(_export([_ROWS]))
        with pytest.raises(IncompleteExportError, match="manifest counts 3"):
            await read_export(store, _result(4), bucket=_BUCKET)

    @pytest.mark.asyncio
    @pytest.mark.parametrize(
        "url",
        [
            f"s3://other-bucket/{_PREFIX}0000_part_00.parquet",
            f"s3://{_BUCKET}/exports/enr/r1/TX/0000_part_00.parquet",
            f"s3://{_BUCKET}/{_PREFIX}sub/0000_part_00.parquet",
            f"s3://{_BUCKET}/{_PREFIX}",
        ],
    )
    async def test_a_manifest_naming_a_file_outside_the_export_is_refused_not_followed(self, url: str) -> None:
        objects = _export([_ROWS])
        objects[f"{_PREFIX}manifest"] = json.dumps({"entries": [{"url": url, "meta": {}}]}).encode()
        store = _Store(objects)
        with pytest.raises(IncompleteExportError, match="not a file of"):
            await read_export(store, _result(3), bucket=_BUCKET)
        assert store.read == [f"{_PREFIX}manifest"]

    @pytest.mark.asyncio
    async def test_an_export_in_another_bucket_is_refused_before_anything_is_read(self) -> None:
        store = _Store({})
        result = DatasourceExportResult(row_count=1, bucket="other", object_prefix=_PREFIX, manifest_path="m")
        with pytest.raises(IncompleteExportError, match="bucket"):
            await read_export(store, result, bucket=_BUCKET)
        assert store.read == []

    @pytest.mark.asyncio
    async def test_an_export_of_no_rows_reads_nothing(self) -> None:
        store = _Store({})
        assert await read_export(store, _result(0), bucket=_BUCKET) == []
        assert store.read == []


class _Client:
    """a datasource client whose fingerprints and export are scripted."""

    def __init__(
        self,
        prints: list[RelationFingerprintResult],
        exported: int,
        *,
        answer: DatasourceExportResult | None = None,
        delete_fails: bool = False,
    ) -> None:
        self._prints: Iterator[RelationFingerprintResult] = iter(prints)
        self._exported = exported
        self._answer = answer
        self._delete_fails = delete_fails
        self.calls: list[tuple[str, Any]] = []

    async def relation_fingerprint(self, datasource: str, **kwargs: Any) -> RelationFingerprintResult:
        self.calls.append(("fingerprint", kwargs))
        return next(self._prints)

    async def export(self, datasource: str, select: str, *, destination: str) -> DatasourceExportResult:
        self.calls.append(("export", (select, destination)))
        return self._answer if self._answer is not None else _result(self._exported)

    async def delete_export(self, datasource: str, *, destination: str) -> int:
        self.calls.append(("delete", destination))
        if self._delete_fails:
            raise DatasourceQueryError("EXPORT_UNSUPPORTED", "no cleanup grant")
        return 2


def _print(rows: int, digest: str = "d") -> RelationFingerprintResult:
    return RelationFingerprintResult(row_count=rows, digest=digest)


async def _part(client: _Client, store: _Store) -> list[dict[str, Any]]:
    return await export_part(
        client,  # type: ignore[arg-type]
        store,
        "warehouse",
        relation="reporting_prod.results",
        columns=["race", "votes", "at"],
        where={"state": "VA"},
        destination="enr/r1/VA",
        bucket=_BUCKET,
    )


class TestExportPart:
    @pytest.mark.asyncio
    async def test_a_part_that_held_still_and_counts_true_is_returned(self) -> None:
        client = _Client([_print(3), _print(3)], exported=3)
        rows = await _part(client, _Store(_export([_ROWS])))
        assert rows == _ROWS
        kinds = [kind for kind, _ in client.calls]
        assert kinds == ["fingerprint", "export", "fingerprint", "delete"]
        assert client.calls[3][1] == "enr/r1/VA", "the proven export was not the one deleted"
        fingerprint = client.calls[0][1]
        assert fingerprint == {
            "relation": "reporting_prod.results",
            "key": ["race", "votes", "at"],
            "where": {"state": "VA"},
        }
        assert client.calls[1][1] == (
            "SELECT race, votes, at FROM reporting_prod.results WHERE state = 'VA'",
            "enr/r1/VA",
        )

    @pytest.mark.asyncio
    async def test_a_part_read_with_its_row_hash_is_fingerprinted_over_its_plain_columns(self) -> None:
        """Flips if export_part refuses a Selected column, or hands it to the fingerprint (the hub checks its key
        columns as identifiers), or exports the plain columns without it."""
        hashed = row_hash_selected([HashColumn("race")], Dialect.REDSHIFT, alias=None)
        client = _Client([_print(3), _print(3)], exported=3)
        await export_part(
            client,  # type: ignore[arg-type]
            _Store(_export([_ROWS])),
            "warehouse",
            relation="reporting_prod.results",
            columns=["race", "votes", hashed],
            where={"state": "VA"},
            destination="enr/r1/VA",
            bucket=_BUCKET,
        )
        prints = [kwargs for kind, kwargs in client.calls if kind == "fingerprint"]
        assert [found["key"] for found in prints] == [["race", "votes"], ["race", "votes"]]
        ((select, _),) = [answer for kind, answer in client.calls if kind == "export"]
        assert select.startswith(f'SELECT race, votes, {hashed.expression} AS "{ROW_HASH_COLUMN}" FROM ')

    @pytest.mark.asyncio
    async def test_a_part_read_as_arrow_is_proven_and_deleted_as_its_dict_read_is(self) -> None:
        """Flips if export_part_arrow skips a fingerprint or the delete, or answers other rows than export_part."""
        client = _Client([_print(3), _print(3)], exported=3)
        table = await export_part_arrow(
            client,  # type: ignore[arg-type]
            _Store(_export([_ROWS])),
            "warehouse",
            relation="reporting_prod.results",
            columns=["race", "votes", "at"],
            where={"state": "VA"},
            destination="enr/r1/VA",
            bucket=_BUCKET,
        )
        assert table.to_pylist() == _ROWS
        assert [kind for kind, _ in client.calls] == ["fingerprint", "export", "fingerprint", "delete"]

    @pytest.mark.asyncio
    async def test_a_part_read_as_arrow_from_several_files_is_one_table_of_the_rows_export_part_answers(self) -> None:
        """Flips if a file is missed, the files are joined out of the manifest's order, files whose decimals differ in
        precision are refused, or a value is typed otherwise than export_part answers it."""
        objects = _export([_ROWS[:2], _ROWS[2:]])
        table = await export_part_arrow(
            _Client([_print(3), _print(3)], exported=3),  # type: ignore[arg-type]
            _Store(objects),
            "warehouse",
            relation="reporting_prod.results",
            columns=["race", "votes", "at"],
            where={"state": "VA"},
            destination="enr/r1/VA",
            bucket=_BUCKET,
        )
        assert isinstance(table, pa.Table)
        assert table.to_pylist() == await _part(_Client([_print(3), _print(3)], exported=3), _Store(objects)) == _ROWS

    @pytest.mark.asyncio
    async def test_a_part_read_as_arrow_short_of_the_warehouses_count_is_refused(self) -> None:
        with pytest.raises(IncompleteExportError, match="hold 2 rows"):
            await export_part_arrow(
                _Client([_print(3), _print(3)], exported=3),  # type: ignore[arg-type]
                _Store(_export([_ROWS[:2]], counts=False)),
                "warehouse",
                relation="reporting_prod.results",
                columns=["race", "votes", "at"],
                where={"state": "VA"},
                destination="enr/r1/VA",
                bucket=_BUCKET,
            )

    @pytest.mark.asyncio
    async def test_a_part_read_as_arrow_that_moved_during_the_export_is_refused_and_deleted(self) -> None:
        client = _Client([_print(3, "a"), _print(3, "b")], exported=3)
        with pytest.raises(IncompleteExportError, match="changed while it was exported"):
            await export_part_arrow(
                client,  # type: ignore[arg-type]
                _Store(_export([_ROWS])),
                "warehouse",
                relation="reporting_prod.results",
                columns=["race", "votes", "at"],
                where={"state": "VA"},
                destination="enr/r1/VA",
                bucket=_BUCKET,
            )
        assert client.calls[-1] == ("delete", "enr/r1/VA")

    @pytest.mark.asyncio
    async def test_a_part_that_moved_during_the_export_is_refused(self) -> None:
        client = _Client([_print(3, "a"), _print(3, "b")], exported=3)
        with pytest.raises(IncompleteExportError, match="changed while it was exported"):
            await _part(client, _Store(_export([_ROWS])))

    @pytest.mark.asyncio
    async def test_an_export_counting_other_than_the_fingerprint_is_refused(self) -> None:
        client = _Client([_print(4), _print(4)], exported=3)
        store = _Store(_export([_ROWS]))
        with pytest.raises(IncompleteExportError, match="exported 3 rows, the relation holds 4"):
            await _part(client, store)
        assert store.read == [], "rows were read from an export already known to be short"


class TestExportSelect:
    def test_values_are_literals_and_names_must_be_identifiers(self) -> None:
        assert export_select("s.t", ["a"], {"state": "O'X"}) == "SELECT a FROM s.t WHERE state = 'O''X'"
        assert export_select("t", ["a", "b"]) == "SELECT a, b FROM t"
        with pytest.raises(ValueError):
            export_select("s.t; DROP TABLE x", ["a"])
        with pytest.raises(ValueError):
            export_select("s.t", ["a, (SELECT 1)"])
        with pytest.raises(ExportRefusedError):
            export_select("s.t", ["a"], {"state": "VA\\"})

    def test_a_selected_expression_is_exported_under_its_name(self) -> None:
        """Flips if a Selected column (a row's hash) is refused, quoted as one identifier, or loses its name, or if
        an export of expressions alone (nothing a fingerprint could cover) is taken."""
        hashed = row_hash_selected([HashColumn("votes")], Dialect.REDSHIFT, alias=None)
        assert export_select("s.t", ["a", hashed], {"state": "VA"}) == (
            f"SELECT a, {hashed.expression} AS \"{ROW_HASH_COLUMN}\" FROM s.t WHERE state = 'VA'"
        )
        with pytest.raises(ValueError, match="as written"):
            export_select("s.t", [hashed])


# parity-exempt: NatsClient subset for the export client unit test; the client reaches NATS through the typed request form alone
class _FakeNats:
    def __init__(self, reply: DatasourceQueryResponse) -> None:
        self._reply = reply
        self.messages: list[BaseModel] = []

    async def request(
        self, *, subject: Subject, message: BaseModel, response_type: type[BaseModel], timeout: timedelta
    ) -> BaseModel:
        self.messages.append(message)
        return self._reply


class TestClientExport:
    @pytest.mark.asyncio
    async def test_an_export_is_asked_on_the_datasource_subject_and_answered(self) -> None:
        answer = _result(3)
        fake = _FakeNats(DatasourceQueryResponse(success=True, export=answer, correlation_id=uuid7()))
        client = DatasourceQueryClient(fake, identity_token=lambda: "tok")  # type: ignore[arg-type]
        assert await client.export("warehouse", "SELECT 1", destination="enr/x") == answer
        sent = json.loads(fake.messages[0].model_dump_json())
        assert sent["export"] == {"select": "SELECT 1", "destination": "enr/x"}
        assert "query" not in sent or sent["query"] is None

    @pytest.mark.asyncio
    async def test_a_refusal_carries_the_hubs_code(self) -> None:
        fake = _FakeNats(DatasourceQueryResponse(success=False, error_code="EXPORT_NOT_GRANTED", error_message="no"))
        client = DatasourceQueryClient(fake, identity_token=lambda: "tok")  # type: ignore[arg-type]
        with pytest.raises(DatasourceQueryError) as raised:
            await client.export("warehouse", "SELECT 1", destination="enr/x")
        assert raised.value.error_code == "EXPORT_NOT_GRANTED"

    @pytest.mark.asyncio
    async def test_a_success_with_no_export_is_not_taken_as_an_empty_one(self) -> None:
        fake = _FakeNats(DatasourceQueryResponse(success=True, correlation_id=uuid7()))
        client = DatasourceQueryClient(fake, identity_token=lambda: "tok")  # type: ignore[arg-type]
        with pytest.raises(DatasourceQueryError) as raised:
            await client.export("warehouse", "SELECT 1", destination="enr/x")
        assert raised.value.error_code == "MALFORMED_RESPONSE"


class TestTheExportIsTheOneAskedFor:
    @pytest.mark.asyncio
    async def test_an_answer_at_another_destination_is_refused_and_nothing_is_read(self) -> None:
        other = DatasourceExportResult(
            row_count=3,
            bucket=_BUCKET,
            object_prefix="exports/enr/r0/VA/",
            manifest_path="exports/enr/r0/VA/manifest",
        )
        client = _Client([_print(3), _print(3)], exported=3, answer=other)
        store = _Store(_export([_ROWS]))
        with pytest.raises(IncompleteExportError, match="not the destination"):
            await _part(client, store)
        assert store.read == []

    @pytest.mark.asyncio
    async def test_a_manifest_outside_the_exports_prefix_is_refused(self) -> None:
        result = DatasourceExportResult(
            row_count=3, bucket=_BUCKET, object_prefix=_PREFIX, manifest_path="exports/enr/r0/VA/manifest"
        )
        store = _Store(_export([_ROWS]))
        with pytest.raises(IncompleteExportError, match="manifest"):
            await read_export(store, result, bucket=_BUCKET)
        assert store.read == []


class TestDeleteAfterLoad:
    @pytest.mark.asyncio
    async def test_a_part_cancelled_while_the_export_is_asked_is_deleted_at_once_without_waiting_for_the_hub(
        self,
    ) -> None:
        """Flips if a cancel landing while the hub still writes leaves the export, or waits for the hub's UNLOAD.

        As on the bus, the cancel stops only the caller's wait: the hub goes on and answers. The delete is asked at
        once and the hub runs it when its UNLOAD ends, so the cancel is raised while the hub is still held.
        """
        asking, answer = asyncio.Event(), asyncio.Event()

        class _HeldHub(_Client):
            async def export(self, datasource: str, select: str, *, destination: str) -> DatasourceExportResult:
                async def hub() -> DatasourceExportResult:
                    asking.set()
                    await answer.wait()
                    return await _Client.export(self, datasource, select, destination=destination)

                self.running = asyncio.ensure_future(hub())
                return await asyncio.shield(self.running)

        client = _HeldHub([_print(3), _print(3)], exported=3)
        task = asyncio.create_task(_part(client, _Store(_export([_ROWS]))))
        await asking.wait()
        task.cancel()
        for _ in range(100):  # passes of the loop with the hub held, never a timer
            if task.done():
                break
            await asyncio.sleep(0)
        settled = task.done()
        answer.set()
        with pytest.raises(asyncio.CancelledError):
            await task
        await asyncio.wait({client.running})

        assert settled, "the cancel waited for the hub's answer"
        # the held hub records its export as it answers: the delete was asked before that
        assert [kind for kind, _ in client.calls] == ["fingerprint", "delete", "export"], (
            "the export was left, or its delete waited for the hub's answer"
        )

    @pytest.mark.asyncio
    async def test_a_refused_export_is_deleted_and_its_refusal_logged(self, caplog: pytest.LogCaptureFixture) -> None:
        """delete after load, no timer (Pace's ruling): a refusal keeps no copy of the rows either."""
        client = _Client([_print(3, "a"), _print(3, "b")], exported=3)
        with caplog.at_level("WARNING"), pytest.raises(IncompleteExportError, match="changed while"):
            await _part(client, _Store(_export([_ROWS])))
        assert client.calls[-1] == ("delete", "enr/r1/VA"), "a refused export was left in the bucket"
        proofs = [getattr(r, "extra_data", {}).get("proof", "") for r in caplog.records if r.levelname == "WARNING"]
        assert any("changed while" in proof for proof in proofs), "the refusal was not logged with its proof"

    @pytest.mark.asyncio
    async def test_an_answer_at_another_destination_still_deletes_the_one_asked_for(self) -> None:
        other = DatasourceExportResult(
            row_count=3, bucket=_BUCKET, object_prefix="exports/enr/r0/VA/", manifest_path="exports/enr/r0/VA/manifest"
        )
        client = _Client([_print(3), _print(3)], exported=3, answer=other)
        with pytest.raises(IncompleteExportError, match="not the destination"):
            await _part(client, _Store(_export([_ROWS])))
        assert client.calls[-1] == ("delete", "enr/r1/VA")

    @pytest.mark.asyncio
    async def test_files_that_fail_their_count_are_deleted(self) -> None:
        client = _Client([_print(3), _print(3)], exported=3)
        with pytest.raises(IncompleteExportError, match="files hold 2 rows"):
            await _part(client, _Store(_export([_ROWS[:2]], counts=False)))
        assert client.calls[-1] == ("delete", "enr/r1/VA")

    @pytest.mark.asyncio
    async def test_a_refusal_wins_over_a_delete_that_also_fails(self, caplog: pytest.LogCaptureFixture) -> None:
        client = _Client([_print(3, "a"), _print(3, "b")], exported=3, delete_fails=True)
        with caplog.at_level("ERROR"), pytest.raises(IncompleteExportError):
            await _part(client, _Store(_export([_ROWS])))
        assert "could not be deleted" in caplog.text

    @pytest.mark.asyncio
    async def test_a_proven_export_that_cannot_be_deleted_is_raised_not_left_silently(self) -> None:
        client = _Client([_print(3), _print(3)], exported=3, delete_fails=True)
        with pytest.raises(ExportNotDeletedError, match="still at s3://"):
            await _part(client, _Store(_export([_ROWS])))

    @pytest.mark.asyncio
    async def test_the_client_asks_the_hub_to_delete_and_reads_the_count(self) -> None:
        fake = _FakeNats(DatasourceQueryResponse(success=True, export_deleted=4, correlation_id=uuid7()))
        client = DatasourceQueryClient(fake, identity_token=lambda: "tok")  # type: ignore[arg-type]
        assert await client.delete_export("warehouse", destination="enr/x") == 4
        assert json.loads(fake.messages[0].model_dump_json())["export_delete"] == {"destination": "enr/x"}

    @pytest.mark.asyncio
    async def test_a_delete_answered_with_no_count_is_not_taken_as_done(self) -> None:
        fake = _FakeNats(DatasourceQueryResponse(success=True, correlation_id=uuid7()))
        client = DatasourceQueryClient(fake, identity_token=lambda: "tok")  # type: ignore[arg-type]
        with pytest.raises(DatasourceQueryError) as raised:
            await client.delete_export("warehouse", destination="enr/x")
        assert raised.value.error_code == "MALFORMED_RESPONSE"
