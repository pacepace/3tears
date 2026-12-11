"""the hub's tolerant readers of tool pod -> hub reports whose contracts live in :mod:`threetears.nats`.

A pod and the hub deploy separately, so a request the hub decodes must ignore a field a newer pod adds rather than
refuse the whole report (expand / migrate / contract, owner ruling 2026-10-07; :mod:`threetears.core.wire`). The
nats package holds the contracts and the pod's senders, but cannot depend on core, where
:class:`~threetears.core.wire.TolerantWireModel` lives. So the hub's reader of each is here: the contract's own
model, with every field, bound and check it has, made tolerant of fields it does not know. The pod's sender stays
the strict model, so a pod's own typo is still its bug.

Nothing a pod could add steers either door's reach: each hub takes the pod's schema or the purged index's owner from
the VERIFIED token, never from the body.

- :class:`TolerantOwedFileWrittenRequest` reads :class:`threetears.nats.owed_file_requests.OwedFileWrittenRequest`.
- :class:`TolerantCacheIndexMovedRequest` reads :class:`threetears.nats.cache_index_requests.CacheIndexMovedRequest`.
- :class:`TolerantListedRecordsRemoveRequest` reads
  :class:`threetears.nats.listed_record_requests.ListedRecordsRemoveRequest`.

Each IS the contract's model (a subclass), so a hub annotating the request with the contract's type keeps it.
"""

from __future__ import annotations

from pydantic import ConfigDict
from threetears.nats.cache_index_requests import CacheIndexMovedRequest
from threetears.nats.listed_record_requests import ListedRecordsRemoveRequest
from threetears.nats.owed_file_requests import OwedFileWrittenRequest

from threetears.core.wire import TolerantWireModel

__all__ = ["TolerantCacheIndexMovedRequest", "TolerantListedRecordsRemoveRequest", "TolerantOwedFileWrittenRequest"]


class TolerantOwedFileWrittenRequest(OwedFileWrittenRequest, TolerantWireModel):
    """the hub's reader of a tool pod's owed-file-written report: a newer pod's added field is ignored.

    The fields, bounds and the file-under-its-table check are :class:`OwedFileWrittenRequest`'s.
    """

    model_config = ConfigDict(extra="ignore")


class TolerantCacheIndexMovedRequest(CacheIndexMovedRequest, TolerantWireModel):
    """the hub's reader of a tool pod's index-moved report: a newer pod's added field is ignored.

    The fields and bounds are :class:`CacheIndexMovedRequest`'s; a pod on a release before ``report_set`` and
    ``report`` reads as the global index.
    """

    model_config = ConfigDict(extra="ignore")


class TolerantListedRecordsRemoveRequest(ListedRecordsRemoveRequest, TolerantWireModel):
    """the hub's reader of a tool pod's ask to remove the change log's records its durable list holds: a newer pod's
    added field is ignored.

    The fields and bounds are :class:`ListedRecordsRemoveRequest`'s.
    """

    model_config = ConfigDict(extra="ignore")
