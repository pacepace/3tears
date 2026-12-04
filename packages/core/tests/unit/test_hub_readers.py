"""the hub reads a newer pod's owed-file and index-moved reports: a field it does not know is ignored, the rest read."""

from __future__ import annotations

import json
from uuid import UUID, uuid7

import pytest
from pydantic import ValidationError
from threetears.nats.cache_index_requests import CacheIndexMovedRequest
from threetears.nats.owed_file_requests import OwedFileWrittenRequest

from threetears.core.hub_readers import TolerantCacheIndexMovedRequest, TolerantOwedFileWrittenRequest
from threetears.core.wire import TolerantWireModel

_CUSTOMER = UUID("06a41d51-a6d5-7824-8000-29ab66754fc1")
_FILE = "results/owed-0123456789abcdef0123456789abcdef.arrow"


def _owed_body(**extra: object) -> str:
    return json.dumps(
        {
            "identity_token": "token",
            "correlation_id": str(uuid7()),
            "table": "results",
            "file": _FILE,
            "s_min": 42,
            **extra,
        }
    )


def _moved_body(**extra: object) -> str:
    return json.dumps(
        {
            "identity_token": "token",
            "correlation_id": str(uuid7()),
            "customer_id": str(_CUSTOMER),
            "conversion": "enr",
            "version": "v7",
            **extra,
        }
    )


def test_the_owed_file_reader_ignores_a_field_it_does_not_know() -> None:
    """a newer pod's added field does not refuse the hold's confirm; the known fields are read."""
    request = TolerantOwedFileWrittenRequest.model_validate_json(_owed_body(added_by_a_newer_pod="x"))
    assert isinstance(request, OwedFileWrittenRequest)
    assert isinstance(request, TolerantWireModel)
    assert (request.table, request.file, request.s_min) == ("results", _FILE, 42)
    assert request.identity_token.get_secret_value() == "token"


def test_the_owed_file_reader_keeps_the_contracts_bounds() -> None:
    """tolerating a new field loosens nothing the contract checks: a file of another table is still refused."""
    with pytest.raises(ValidationError):
        TolerantOwedFileWrittenRequest.model_validate_json(
            _owed_body(file="other/owed-0123456789abcdef0123456789abcdef.arrow")
        )


def test_the_index_moved_reader_ignores_a_field_it_does_not_know() -> None:
    """a newer pod's added field does not refuse the purge; the known fields, the set and report among them, are read."""
    request = TolerantCacheIndexMovedRequest.model_validate_json(
        _moved_body(report_set="primaries", report="county", added_by_a_newer_pod=1)
    )
    assert isinstance(request, CacheIndexMovedRequest)
    assert isinstance(request, TolerantWireModel)
    assert (request.customer_id, request.conversion, request.version) == (_CUSTOMER, "enr", "v7")
    assert (request.scope, request.report_set, request.report) == ("", "primaries", "county")


def test_the_index_moved_reader_reads_a_pod_that_sends_no_set_or_report() -> None:
    """a pod on the release before the set and report reads as the global index."""
    request = TolerantCacheIndexMovedRequest.model_validate_json(_moved_body())
    assert (request.report_set, request.report) == ("", "")


def test_the_index_moved_reader_keeps_the_contracts_bounds() -> None:
    """tolerating a new field loosens nothing the contract checks: an empty version is still refused."""
    with pytest.raises(ValidationError):
        TolerantCacheIndexMovedRequest.model_validate_json(_moved_body(version=""))
