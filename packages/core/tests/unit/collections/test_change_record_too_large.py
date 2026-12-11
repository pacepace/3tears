"""A change-log record past the 256 KiB record bound is refused with a typed error and counted, never silently (H-9).

The writer splits a commit's rows (``changed_row_runs``) and a whole-table change's prefixes (``changed_prefix_runs``)
into records that fit; what is left past the bound after that (one row or one prefix alone too large, or a built
record past it) cannot be recorded at all. It is refused with :class:`ChangeRecordTooLargeError`, naming the table,
the size and the limit, and counted in ``threetears_change_log_records_refused_total`` by table: nothing is appended,
nothing is cut short, and nothing falls back to a whole-table change. These pin the refusal, the count, that a record
at the bound is still taken, and that the error crosses a process as itself.
"""

from __future__ import annotations

import pickle
from typing import Final

import pytest
from prometheus_client import REGISTRY

from threetears.core.collections.epoch_change import ChangedRow, epoch_change_body
from threetears.core.exceptions import ChangeRecordTooLargeError, GenerationUnavailableError, L2LostError
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationSource
from threetears.nats import set_default_namespace

#: the record bound (``epoch_change._EPOCH_CHANGE_MAX_RECORD_BYTES``), spelled here so a bound that moves fails on
#: behaviour, not on an import
_RECORD_BOUND: Final = 256 * 1024
#: what the split helpers keep free under the bound for a record's own fields (``epoch_change._RECORD_OVERHEAD_BYTES``)
_OVERHEAD: Final = 1024
_TABLE: Final = "oversize_records"
_METRIC: Final = "threetears_change_log_records_refused_total"


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("changerecordtoolarge")


def _refused() -> float:
    return REGISTRY.get_sample_value(_METRIC, {"table": _TABLE}) or 0.0


def _row_of(size: int) -> ChangedRow:
    """a keys-only row whose stored form, with its separator, is ``size`` bytes (as ``changed_row_runs`` measures)."""
    bare = len(ChangedRow(ids=[""]).model_dump_json()) + 1
    return ChangedRow(ids=["x" * (size - bare)])


def _body_of(size: int) -> bytes:
    """the stored body of one keys-only row, padded to exactly ``size`` bytes, built past the split helpers."""
    bare = len(epoch_change_body(_TABLE, [ChangedRow(ids=[""])]))
    pad = size - bare
    return epoch_change_body(_TABLE, [ChangedRow(ids=["x" * pad])])


async def _source() -> EpochGenerationSource:
    source = EpochGenerationSource(FakeNatsClient(), database="platform")
    await source.start_log()
    return source


async def test_an_oversize_single_row_is_refused_typed_counted_and_nothing_appended() -> None:
    """Flips if a row too large for any record, written through the writer, is appended, cut, turned into a
    whole-table change, refused untyped, refused without naming its table, size and limit, or not counted once."""
    source = await _source()
    head = await source.read(_TABLE)
    before = _refused()

    with pytest.raises(ChangeRecordTooLargeError) as refused:
        await source.advance_with_change(_TABLE, [_row_of(300 * 1024)])

    assert refused.value.table == _TABLE
    assert refused.value.limit is not None, "the bound's refusal always names its limit"
    assert refused.value.size > refused.value.limit
    assert refused.value.limit <= _RECORD_BOUND
    assert str(refused.value.size) in str(refused.value) and str(refused.value.limit) in str(refused.value)
    assert isinstance(refused.value, GenerationUnavailableError), "every caller catching the old refusal still does"
    assert _refused() - before == 1
    assert await source.read(_TABLE) == head, "nothing was appended"


def test_a_built_record_past_the_bound_is_refused_typed_and_counted() -> None:
    """Flips if a record one byte past the bound is returned for appending, or refused without its size and the
    limit, or not counted once."""
    before = _refused()

    with pytest.raises(ChangeRecordTooLargeError) as refused:
        _body_of(_RECORD_BOUND + 1)

    assert (refused.value.table, refused.value.size, refused.value.limit) == (_TABLE, _RECORD_BOUND + 1, _RECORD_BOUND)
    assert _refused() - before == 1


async def test_a_record_at_the_bound_is_taken() -> None:
    """Flips if a record of exactly the bound is refused or counted, or the writer's largest one-row record (a row
    filling the split budget) is not appended."""
    before = _refused()

    assert len(_body_of(_RECORD_BOUND)) == _RECORD_BOUND
    source = await _source()
    head = await source.read(_TABLE)
    token = await source.advance_with_change(_TABLE, [_row_of(_RECORD_BOUND - _OVERHEAD)])

    assert token != head and await source.read(_TABLE) == token, "the record was appended"
    assert _refused() == before


def test_the_refusal_crosses_a_process_as_itself() -> None:
    """Flips if the error does not survive a pickle round trip (a pool's worker sends it back pickled) as its own
    type with its table, size, limit and text."""
    error = ChangeRecordTooLargeError("a record past the bound", table=_TABLE, size=300_000, limit=_RECORD_BOUND)

    rebuilt = pickle.loads(pickle.dumps(error))

    assert type(rebuilt) is ChangeRecordTooLargeError
    assert (rebuilt.table, rebuilt.size, rebuilt.limit) == (_TABLE, 300_000, _RECORD_BOUND)
    assert str(rebuilt) == str(error) and rebuilt.args == error.args


#: a broker's advertised ``max_payload`` small enough for a test's L2-first record to pass it
_MAX_PAYLOAD: Final = 4096


async def _payload_bound_source() -> tuple[FakeNatsClient, EpochGenerationSource]:
    """a started log whose broker refuses a record over :data:`_MAX_PAYLOAD`, as the client refuses a publish."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    bus.change_log(EPOCH_CHANGES_BUCKET).max_payload = _MAX_PAYLOAD
    return bus, source


async def test_an_l2_first_record_the_log_refuses_for_its_size_is_refused_typed_counted_and_not_appended() -> None:
    """Flips if an L2-first record (rows with their values: stored whole, not held to the record bound) that the log
    refuses for its size is raised untyped, without its size and the log's limit, is not counted once, or anything
    of it was appended."""
    bus, source = await _payload_bound_source()
    head = await source.read(_TABLE)
    last = (await source.log_state()).last_seq  # type: ignore[union-attr]
    before = _refused()

    with pytest.raises(ChangeRecordTooLargeError) as refused:
        await source.advance_continuing(_TABLE, [ChangedRow(ids=["k"], value=b"x" * _MAX_PAYLOAD)])

    assert refused.value.table == _TABLE and refused.value.limit == _MAX_PAYLOAD
    assert refused.value.size is not None and refused.value.size > _MAX_PAYLOAD
    assert str(refused.value.size) in str(refused.value) and str(_MAX_PAYLOAD) in str(refused.value)
    assert not isinstance(refused.value, L2LostError), "the log is there: it refused the record"
    assert _refused() - before == 1
    assert await source.read(_TABLE) == head and (await source.log_state()).last_seq == last, "nothing appended"  # type: ignore[union-attr]


async def test_an_l2_first_record_the_log_takes_is_appended_and_not_counted() -> None:
    """Flips if an L2-first record under the log's limit is refused or counted."""
    _, source = await _payload_bound_source()
    before = _refused()

    token = await source.advance_continuing(_TABLE, [ChangedRow(ids=["k"], value=b"x" * 1024)])

    assert await source.read(_TABLE) == token
    assert _refused() == before
