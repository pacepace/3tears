"""an owed delta file: a record names a file its table's owning writer still owes (study of resets the hub makes itself,
2026-12-02, option (c); study of unknown keys, causes 2, 5 and 6). Every reader waits on it, keeping what it holds; the
owner writes it by key, marked confirmed; every reader then applies it. No reader reloads or rebuilds the table.
"""

from __future__ import annotations

import json

import pytest

from threetears.core.collections.delta_list import _decoded_entry, _encoded_entry, _fact, _records, delta_list_entry
from threetears.core.collections.epoch_change import (
    ChangedRow,
    DeltaFileRange,
    EpochChange,
    advance_recording,
    delta_range_keys,
    epoch_change_body,
    read_epoch_change_body,
)
from threetears.core.collections.generation import advance_for_write
from threetears.core.testing.kv import FakeNatsClient
from threetears.epoch import EPOCH_CHANGES_BUCKET, EpochGenerationReader, EpochGenerationSource

_TABLE = "owed_results"
_OWED = f"{_TABLE}/0123456789abcdef0123456789abcdef.arrow"


def test_a_reset_names_an_owed_clear_under_its_own_fields_so_an_older_reader_reads_the_reset_as_before() -> None:
    """Flips if an owed file is stored where an older reader would apply it or refuse the record (``delta_file`` or
    ``unconfirmed_delta_file``), or a newer reader does not read it as the file every reader waits on."""
    body = epoch_change_body(_TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared")
    stored = json.loads(body)
    assert stored["owed_delta_file"] == _OWED and stored["owed_kind"] == "cleared"
    assert "delta_file" not in stored and "unconfirmed_delta_file" not in stored and "keys_delta_file" not in stored

    record = read_epoch_change_body(body, _TABLE, "inc:4")
    assert record.delta_file == _OWED and record.delta_file_unconfirmed and record.delta_file_owed == "cleared"
    assert not record.delta_file_keys_only and record.whole_table and record.reason == "reset"

    # an older reader's model knows none of the new fields: the reset as it read it before, naming no file
    older = {key: value for key, value in stored.items() if key not in ("owed_delta_file", "owed_kind")}
    as_before = read_epoch_change_body(json.dumps(older).encode(), _TABLE, "inc:4")
    assert as_before.delta_file is None and not as_before.delta_file_unconfirmed and as_before.reason == "reset"


def test_an_owed_keys_file_may_name_listed_keys_a_bracket_or_prefixes_and_reads_keys_only() -> None:
    """Flips if an owed ``keys`` file cannot be named on a record of listed keys, of a bracket or of prefixes, or is
    not read as keys-only (a copy would then merge it as rows)."""
    listed = read_epoch_change_body(
        epoch_change_body(_TABLE, [ChangedRow(ids=["a", "1"])], owed_delta_file=_OWED, owed_kind="keys"),
        _TABLE,
        "inc:5",
    )
    assert listed.delta_file_owed == "keys" and listed.delta_file_keys_only and listed.delta_file_unconfirmed
    bracket = read_epoch_change_body(
        epoch_change_body(_TABLE, None, keys_unknown=True, s_min=10, s_max=20, owed_delta_file=_OWED, owed_kind="keys"),
        _TABLE,
        "inc:6",
    )
    assert bracket.keys_unknown and bracket.delta_file_owed == "keys"
    cleared = read_epoch_change_body(
        epoch_change_body(_TABLE, None, prefixes=[{"race": "r1"}], owed_delta_file=_OWED, owed_kind="keys"),
        _TABLE,
        "inc:7",
    )
    assert cleared.prefixes == [{"race": "r1"}] and cleared.delta_file_owed == "keys"


@pytest.mark.parametrize(
    ("rows", "reason", "kind", "extra"),
    [
        (None, "reset", "rows", {}),  # no such kind
        ([ChangedRow(ids=["a"])], None, "cleared", {}),  # a clear owed on rows written
        (None, None, "keys", {"keys_unknown": True}),  # keys unknown, and no bracket to name them by
        (None, "reset", "cleared", {"delta_file": f"{_TABLE}/ffffffffffffffffffffffffffffffff.arrow"}),  # beside a file
    ],
)
def test_an_owed_file_the_record_cannot_describe_is_refused(
    rows: list[ChangedRow] | None, reason: str | None, kind: str, extra: dict[str, object]
) -> None:
    """Flips if a record names an owed file its owner could not write from the record alone, or one beside another
    file."""
    with pytest.raises(ValueError):
        epoch_change_body(_TABLE, rows, reason=reason, owed_delta_file=_OWED, owed_kind=kind, **extra)  # type: ignore[arg-type]


async def test_advance_for_write_names_the_owed_file_on_every_record_of_its_keys() -> None:
    """Flips if ``advance_for_write`` drops the owed file and its kind, or a large change's later records name none
    (a reader reaching one of them would read past a file not yet written)."""
    bus = FakeNatsClient()
    source = EpochGenerationSource(bus, database="platform")
    await source.start_log()
    start = f"{(await source.log_state()).incarnation}:0"  # type: ignore[union-attr]
    rows = [ChangedRow(ids=[f"{i:06d}" + "k" * 200]) for i in range(3_000)]
    head = await advance_for_write(
        source, _TABLE, rows, schema=None, owed_delta_file=_OWED, owed_kind="keys", s_min=10, s_max=20
    )
    assert head is not None
    walk = await EpochGenerationReader(bus).changes_after(_TABLE, start, head)
    assert walk.complete and len(walk.changes) > 1
    assert {(change.delta_file, change.delta_file_owed) for change in walk.changes} == {(_OWED, "keys")}
    reset = await advance_recording(source, _TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared")
    raw = (await bus.change_log(EPOCH_CHANGES_BUCKET).at(int(str(reset).rpartition(":")[2]))).value  # type: ignore[union-attr]
    assert json.loads(raw)["owed_kind"] == "cleared"


async def test_a_source_built_before_owed_files_records_the_change_naming_none() -> None:
    """Flips if an owed file is handed to a source that does not take it (an older broker): the change must be recorded
    as it was before, never refused and never named as a confirmed file."""

    class _Older:
        def __init__(self) -> None:
            self.calls: list[dict[str, object]] = []

        async def advance(self, table_name: str) -> str:
            return "inc:1"

        async def advance_with_change(
            self, table_name: str, rows: object, *, keys_unknown: bool = False, reason: str | None = None
        ) -> str:
            self.calls.append({"reason": reason})
            return "inc:1"

    older = _Older()
    await advance_recording(older, _TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared")  # type: ignore[arg-type]
    assert older.calls == [{"reason": "reset"}]


def test_a_range_waits_on_an_owed_file_and_is_known_once_the_owner_confirms_it() -> None:
    """Flips if a reader following by key passes an owed record before its file is written (it would miss the change)
    or answers it unknown (it would start again from a full) instead of waiting on it."""
    record = read_epoch_change_body(
        epoch_change_body(_TABLE, None, reason="reset", owed_delta_file=_OWED, owed_kind="cleared"), _TABLE, "inc:2"
    )
    entry = delta_list_entry(1, record)
    (listed,) = _records([_fact(_decoded_entry(json.loads(json.dumps(_encoded_entry(entry)))))])
    assert listed.owed == "cleared" and not listed.confirmed and listed.reset
    span = DeltaFileRange(table=_TABLE, after="inc:1", upto="inc:2", outcome="complete", records=(listed,))
    waiting = delta_range_keys(span, {})
    assert (waiting.outcome, waiting.why, waiting.token) == ("wait", "owed", "inc:2")


def test_an_older_list_entry_reads_without_the_owed_kind_and_an_older_reader_of_the_list_waits() -> None:
    """Flips if a durable list entry of a record naming no owed file gains a field (every list written before stays
    format 1), or an owed entry drops ``unconfirmed`` (an older reader of the list would pass it unwritten)."""
    plain = EpochChange(table=_TABLE, token="inc:3", rows=[ChangedRow(ids=["a"])], delta_file=_OWED)
    assert "owed" not in _encoded_entry(delta_list_entry(3, plain))
    owed = read_epoch_change_body(
        epoch_change_body(_TABLE, [ChangedRow(ids=["a"])], owed_delta_file=_OWED, owed_kind="keys"), _TABLE, "inc:4"
    )
    encoded = _encoded_entry(delta_list_entry(4, owed))
    assert encoded["unconfirmed"] is True and encoded["owed"] == "keys" and encoded["keys_only"] is True
