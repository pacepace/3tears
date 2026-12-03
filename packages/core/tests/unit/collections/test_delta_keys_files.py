"""a keys-only delta file: a change's keys without their rows, and the record naming it (study of unknown keys,
2026-12-02, causes 5 and 6). Every reader of keys takes them as from any file; every reader of rows is refused it.
"""

from __future__ import annotations

import json
from pathlib import Path

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.collections.delta_files import (  # noqa: E402
    _KeysOnlyRefusedError,
    _build_keys_file_table,
    read_delta_file_keys,
    read_delta_key_rows,
    read_delta_table,
    _write_keys_file,
)
from threetears.core.collections.delta_list import (  # noqa: E402
    _decoded_entry,
    _encoded_entry,
    _fact,
    _records,
    delta_list_entry,
)
from threetears.core.collections.epoch_change import (  # noqa: E402
    DeltaFileRange,
    DeltaFileRecord,
    EpochChange,
    delta_range_keys,
    epoch_change_body,
    read_epoch_change_body,
)

_TYPES = {"race": pa.string(), "geo_id": pa.int64()}


def _keys() -> object:
    # unordered, one key twice: a lost write's window names a key once a stamped row of it
    return pa.table({"race": ["b", "a", "b", "a"], "geo_id": pa.array([2, 9, 2, 1], pa.int64())})


def _file(root: Path, prefixes: list[dict[str, str]] | None = None) -> str:
    return _write_keys_file(root, "results", _TYPES, _keys(), prefixes or [], "v7-lost")


def test_a_keys_only_file_names_each_key_once_in_key_order_typed_as_the_table(tmp_path: Path) -> None:
    """Flips if a keys-only file's keys reach a keys reader other than each once, typed as the table's (a reader reads
    its copy by them as by an ordinary file's), or without the mark that tells a reader no row is in it."""
    name = _file(tmp_path, [{"race": "c"}])

    keys = read_delta_file_keys(tmp_path / name, table="results")
    assert keys.keys_only and keys.prefixes == ({"race": "c"},)
    assert keys.keys.to_pylist() == [
        {"race": "a", "geo_id": "1"},
        {"race": "a", "geo_id": "9"},
        {"race": "b", "geo_id": "2"},
    ]

    rows = read_delta_key_rows(tmp_path / name, state_column="race", table="results")
    assert rows.keys_only and rows.rows.schema.field("geo_id").type == pa.int64()
    assert rows.rows.column("_3tears_deleted").to_pylist() == [False, False, False], "no delete is a verdict"
    assert rows.state_unknown.to_pylist() == [False, False, False], "a key column names every key's state"


def test_a_keys_only_file_of_a_table_keyed_without_its_state_reads_every_key_of_unknown_state(tmp_path: Path) -> None:
    """Flips if a keys-only file, which holds no state column, makes a keys reader fail or name a state for a key: each
    key is of unknown state (the reader files it under every state), never of none."""
    name = _file(tmp_path)
    rows = read_delta_key_rows(tmp_path / name, state_column="join_state", table="results")
    assert rows.rows.column("join_state").null_count == 3
    assert rows.state_unknown.to_pylist() == [True, True, True]


def test_a_reader_of_rows_is_refused_a_keys_only_file(tmp_path: Path) -> None:
    """Flips if a keys-only file's null columns can be read as rows to apply: a copy or a fold would write a row of
    nulls a key. Refused loudly, as its own error, never waited on as an unreadable file."""
    name = _file(tmp_path)
    with pytest.raises(_KeysOnlyRefusedError):
        read_delta_table(tmp_path / name, table="results")


def test_a_keys_only_file_refuses_a_prefix_that_does_not_lead_the_key() -> None:
    with pytest.raises(ValueError, match="not a key prefix"):
        _build_keys_file_table("results", _TYPES, _keys(), [{"geo_id": "1"}], "v1-x")


def test_a_record_names_a_keys_only_file_under_its_own_field_so_an_older_reader_reads_none() -> None:
    """Flips if a keys-only file is stored as ``delta_file`` (an older reader would apply its null columns as rows), or
    a newer reader does not read it back as the record's file marked keys-only."""
    body = epoch_change_body("results", None, keys_unknown=True, keys_delta_file="results/v7-lost.arrow")
    stored = json.loads(body)
    assert "delta_file" not in stored and stored["keys_delta_file"] == "results/v7-lost.arrow"
    record = read_epoch_change_body(body, "results", "inc:4")
    assert record.delta_file == "results/v7-lost.arrow" and record.delta_file_keys_only
    with pytest.raises(ValueError, match="keys-only file alone"):
        epoch_change_body(
            "results",
            None,
            keys_unknown=True,
            delta_file="results/v1-a.arrow",
            keys_delta_file="results/v7-lost.arrow",
        )


def test_a_range_through_a_keys_only_file_is_known_from_its_keys(tmp_path: Path) -> None:
    """Flips if a reader following changes by key meets "keys unknown" at a record naming a keys-only file: its keys
    are the change (perhaps more than moved, harmless: the reader decides from each key's current row)."""
    name = _file(tmp_path)
    read = read_delta_key_rows(tmp_path / name, state_column="race", table="results")
    record = DeltaFileRecord(
        token="inc:4",
        file=name,
        confirmed=True,
        superseded=False,
        whole_table=False,
        reset=False,
        keys_unknown=True,
        keys_only=True,
    )
    span = DeltaFileRange(table="results", after="inc:3", upto="inc:4", outcome="complete", records=(record,))
    assert delta_range_keys(span, {name: read}).outcome == "known"


def test_a_durable_list_entry_keeps_the_keys_only_mark_and_an_older_entry_reads_without_it() -> None:
    """Flips if the durable list loses a keys-only file's mark (a reader of its range would take it for a file of
    rows), or an entry written before the mark stops reading."""
    change = EpochChange(
        table="results", token="inc:4", keys_unknown=True, delta_file="results/v7-lost.arrow", delta_file_keys_only=True
    )
    entry = delta_list_entry(3, change)
    again = _decoded_entry(_encoded_entry(entry))
    assert again == entry and _records([_fact(again)])[0].keys_only
    older = {key: value for key, value in _encoded_entry(entry).items() if key != "keys_only"}
    assert not _records([_fact(_decoded_entry(older))])[0].keys_only
