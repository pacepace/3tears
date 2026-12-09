"""A keys-unknown epoch record carries its commit's notes bracket, so a follower can resolve the keys from the notes.

The contracts. The bracket is stored and read back exactly; it is named only on a keys-unknown record and never ends
before it starts; a source that takes it is handed it and one built before it is not; and a reader built before the
field reads the same stored record as keys unknown (behind, never misled).
"""

from __future__ import annotations

from collections.abc import Sequence
from datetime import UTC, datetime, timedelta
from typing import Any

import pytest
from pydantic import BaseModel

from threetears.core.collections.epoch_change import (
    OWED_KEYS,
    ChangedRow,
    EpochChange,
    advance_recording,
    epoch_change_body,
    owed_delta_file_name,
    read_epoch_change_body,
)
from threetears.core.collections.epoch_reads import epoch_range

_SINCE = datetime(2026, 11, 3, 20, 0, tzinfo=UTC)
_BRACKET = (_SINCE, _SINCE + timedelta(seconds=3))


class TestTheBracketIsStored:
    def test_a_keys_unknown_body_reads_back_its_bracket(self) -> None:
        body = epoch_change_body("lsf_runs", None, keys_unknown=True, noted_between=_BRACKET)
        record = read_epoch_change_body(body, "lsf_runs", "inc:7")
        assert record.keys_unknown and record.noted_between == _BRACKET

    def test_a_reader_built_before_the_field_reads_keys_unknown(self) -> None:
        class _OldBody(BaseModel):
            table: str
            whole_table: bool = False
            keys_unknown: bool = False
            rows: list[ChangedRow] = []

        old = _OldBody.model_validate_json(
            epoch_change_body("lsf_runs", None, keys_unknown=True, noted_between=_BRACKET)
        )
        assert old.keys_unknown and not old.whole_table and not old.rows

    def test_a_bracket_on_a_record_that_names_its_reach_is_refused(self) -> None:
        with pytest.raises(ValueError, match="keys-unknown"):
            epoch_change_body("lsf_runs", None, noted_between=_BRACKET)
        with pytest.raises(ValueError, match="keys-unknown"):
            EpochChange(table="t", token="i:1", rows=[ChangedRow(ids=["1"])], noted_between=_BRACKET)

    def test_a_bracket_that_ends_before_it_starts_is_refused(self) -> None:
        with pytest.raises(ValueError, match="ends before"):
            epoch_change_body("t", None, keys_unknown=True, noted_between=(_BRACKET[1], _BRACKET[0]))


class _Recording:
    def __init__(self) -> None:
        self.calls: list[dict[str, Any]] = []

    async def advance(self, table_name: str) -> str:
        return "i:1"


class _Takes(_Recording):
    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
        noted_between: tuple[datetime, datetime] | None = None,
    ) -> str:
        self.calls.append({"keys_unknown": keys_unknown, "noted_between": noted_between})
        return "i:1"


class _Older(_Recording):
    async def advance_with_change(
        self,
        table_name: str,
        rows: Sequence[ChangedRow] | None,
        *,
        keys_unknown: bool = False,
        tenant: str | None = None,
    ) -> str:
        self.calls.append({"keys_unknown": keys_unknown})
        return "i:1"


class TestTheBracketReachesTheSource:
    async def test_a_source_that_takes_it_is_handed_it(self) -> None:
        source = _Takes()
        await advance_recording(source, "t", None, keys_unknown=True, noted_between=_BRACKET)  # type: ignore[arg-type]
        assert source.calls == [{"keys_unknown": True, "noted_between": _BRACKET}]

    async def test_a_source_built_before_it_records_keys_unknown(self) -> None:
        source = _Older()
        await advance_recording(source, "t", None, keys_unknown=True, noted_between=_BRACKET)  # type: ignore[arg-type]
        assert source.calls == [{"keys_unknown": True}]


class TestARestoredRecordSaysSo:
    """``restored`` (EpochChange.restored): a restored change log's record, keys unknown with its bracket, no file and
    no scopes; stored only when set, ignored by a reader built before it, read as not restored on any other form."""

    def test_a_restored_body_reads_back_restored(self) -> None:
        body = epoch_change_body("lsf_runs", None, keys_unknown=True, noted_between=_BRACKET, restored=True)
        record = read_epoch_change_body(body, "lsf_runs", "inc:7")
        assert record.restored and record.keys_unknown and record.noted_between == _BRACKET

    def test_an_unmarked_body_is_unchanged_and_reads_back_not_restored(self) -> None:
        body = epoch_change_body("lsf_runs", None, keys_unknown=True, noted_between=_BRACKET)
        assert b"restored" not in body
        assert not read_epoch_change_body(body, "lsf_runs", "inc:7").restored

    def test_a_reader_built_before_the_field_reads_a_restored_record_as_keys_unknown_with_its_bracket(self) -> None:
        class _OldBody(BaseModel):
            table: str
            whole_table: bool = False
            keys_unknown: bool = False
            rows: list[ChangedRow] = []
            noted_between: tuple[datetime, datetime] | None = None

        old = _OldBody.model_validate_json(
            epoch_change_body("lsf_runs", None, keys_unknown=True, noted_between=_BRACKET, restored=True)
        )
        assert old.keys_unknown and old.noted_between == _BRACKET and not old.rows

    @pytest.mark.parametrize(
        "form",
        [
            {"keys_unknown": True},
            {"keys_unknown": True, "noted_between": _BRACKET, "delta_file": "lsf_runs/w1.arrow"},
            {"keys_unknown": True, "noted_between": _BRACKET, "scopes": ["state:VA"]},
            {"rows": [ChangedRow(ids=["1"])]},
            {"whole_table": True},
        ],
        ids=["no_bracket", "a_file", "scopes", "rows", "whole"],
    )
    def test_restored_on_any_other_form_is_refused(self, form: dict[str, Any]) -> None:
        with pytest.raises(ValueError, match="restored record"):
            EpochChange(table="lsf_runs", token="inc:7", restored=True, **form)

    def test_restored_on_any_other_body_form_is_refused(self) -> None:
        with pytest.raises(ValueError, match="restored record"):
            epoch_change_body("lsf_runs", None, keys_unknown=True, restored=True)
        with pytest.raises(ValueError, match="restored record"):
            epoch_change_body(
                "lsf_runs",
                None,
                keys_unknown=True,
                noted_between=_BRACKET,
                delta_file="lsf_runs/w1.arrow",
                restored=True,
            )

    def test_restored_stored_on_another_form_is_read_as_not_restored(self) -> None:
        body = epoch_change_body(
            "lsf_runs", None, keys_unknown=True, noted_between=_BRACKET, delta_file="lsf_runs/w1.arrow"
        )
        stored = body[:-1] + b',"restored":true}'
        record = read_epoch_change_body(stored, "lsf_runs", "inc:7")
        assert not record.restored and record.delta_file == "lsf_runs/w1.arrow"

    @pytest.mark.parametrize("kind", ["keys-only", "owed"])
    def test_restored_stored_beside_a_keys_only_or_owed_file_is_read_as_not_restored(self, kind: str) -> None:
        """Flips if ``restored`` stored beside a keys-only or an owed file (a restored record names no file, and is
        never offered to an owner) makes the record malformed (every reader then stops on it) or reads as restored:
        it reads as not restored, its file kept, as beside a load's own file."""
        named: dict[str, Any] = (
            {"keys_delta_file": "lsf_runs/w1.arrow"}
            if kind == "keys-only"
            else {"owed_delta_file": owed_delta_file_name("lsf_runs"), "owed_kind": OWED_KEYS}
        )
        s_min, s_max = epoch_range(_BRACKET)
        body = epoch_change_body(
            "lsf_runs", None, keys_unknown=True, noted_between=_BRACKET, s_min=s_min, s_max=s_max, **named
        )
        stored = body[:-1] + b',"restored":true}'
        record = read_epoch_change_body(stored, "lsf_runs", "inc:7")
        assert not record.restored and record.keys_unknown
        assert record.delta_file == named.get("keys_delta_file", named.get("owed_delta_file"))

    def test_restored_beside_an_owed_or_keys_only_file_is_refused_at_the_write(self) -> None:
        """Flips if a restored record is written naming an owed or a keys-only file: a restored record is never
        offered to an owner (owner's ruling 2026-12-08), so the write refuses it as the record refuses it."""
        s_min, s_max = epoch_range(_BRACKET)
        forms: list[dict[str, Any]] = [
            {"owed_delta_file": owed_delta_file_name("lsf_runs"), "owed_kind": OWED_KEYS},
            {"keys_delta_file": "lsf_runs/w1.arrow"},
        ]
        for named in forms:
            with pytest.raises(ValueError, match="restored record"):
                epoch_change_body(
                    "lsf_runs",
                    None,
                    keys_unknown=True,
                    noted_between=_BRACKET,
                    s_min=s_min,
                    s_max=s_max,
                    restored=True,
                    **named,
                )
