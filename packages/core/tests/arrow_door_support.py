"""a hub on a recording bus for a collection's writes through the hub's Arrow write door, shared by the tests of
``save_arrow`` and of the stamps a delta file's writer saves: the bus keeps each request, answers ``tx.begin`` with the
door's announcement and each Arrow copy with the rows its stream carries.
"""

from __future__ import annotations

import json
from datetime import timedelta
from typing import Any
from unittest.mock import MagicMock

import pyarrow as pa
import pyarrow.ipc as pa_ipc
from threetears.nats import Subject

from threetears.core.backends.arrow_copy import ROWS_DIGEST_FIELD, rows_digest, split_copy_request
from threetears.core.backends.nats_proxy import NatsProxyL3Backend
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.collections.schema_backed import TableSchema, collection_for_schema
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity

__all__ = ["TX_ID", "RecordingHub", "ResultRow", "arrow_request", "collection_of"]

#: the transaction id the recording hub's ``tx.begin`` answers
TX_ID = "019d9a00-0000-7000-8000-0000000000aa"


class ResultRow(BaseEntity):
    """a result row: its own id is the geography, within the race its key leads with."""

    primary_key_field = "geo_id"


class RecordingHub:
    """the bus a proxy sends on: keeps each request's subject and bytes, answers ``tx.begin`` with ``begin`` and each
    Arrow copy with the rows its stream carries."""

    def __init__(self, **begin: Any) -> None:
        self.raw: list[tuple[str, bytes]] = []
        self.begin = {"success": True, "tx_id": TX_ID, "copy_arrow": True, **begin}
        self.threads: list[str] = []

    async def request_raw(self, *, subject: Subject, payload: bytes, timeout: timedelta | None = None) -> bytes:
        del timeout
        self.raw.append((subject.path, payload))
        reply: dict[str, Any] = {"success": True, "row_count": 1}
        if subject.path.endswith("tx.begin"):
            reply = self.begin
        elif split_copy_request(payload) is not None:
            reply = {"success": True, "row_count": arrow_request(payload)[1].num_rows}
        return json.dumps(reply).encode("utf-8")

    def proxy(self) -> NatsProxyL3Backend:
        nats = MagicMock()
        nats.request_raw = self.request_raw
        nats.max_payload = 64 * 1024 * 1024
        return NatsProxyL3Backend(
            nats_client=nats, namespace_prefix="test", agent_id="agent-1", identity_token=lambda: "token"
        )

    def arrow_requests(self) -> list[tuple[dict[str, Any], pa.Table, int]]:
        """each Arrow copy request sent: its envelope, its rows and its size in bytes."""
        return [(*arrow_request(data), len(data)) for subject, data in self.raw if split_copy_request(data)]

    def statements(self) -> list[dict[str, Any]]:
        """each JSON request carrying a statement."""
        return [
            body
            for _subject, data in self.raw
            if split_copy_request(data) is None and "query" in (body := json.loads(data))
        ]


def arrow_request(data: bytes) -> tuple[dict[str, Any], pa.Table]:
    """an Arrow copy request's envelope and rows, its digest checked."""
    split = split_copy_request(data)
    assert split is not None
    envelope, offset = split
    ipc = data[offset:]
    body = json.loads(bytes(envelope))
    assert body[ROWS_DIGEST_FIELD] == rows_digest(ipc)
    return body, pa_ipc.open_stream(ipc).read_all()


def collection_of(schema: TableSchema, **attributes: Any) -> Any:
    """a collection of ``schema`` on a fresh registry, each of ``attributes`` set on its class first."""
    registry = CollectionRegistry()
    entity = ResultRow if len(schema.pk_columns) > 1 else None
    cls = collection_for_schema(schema, entity_class=entity)
    for name, value in attributes.items():
        setattr(cls, name, value)
    return cls(registry, DefaultCoreConfig(), None)
