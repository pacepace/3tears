"""the tier-parity gate names the collection, column and tier of every value a tier hands back changed.

What it must catch, each pinned with a collection that has the fault: a column an L1 cannot hold
exactly (refused, never kept approximately), and an L2 codec that changes a value's type. And what
it must pass: a collection whose every tier hands back what was written.
"""

from __future__ import annotations

import json
from typing import Any, ClassVar

from threetears.core.collections.schema_backed import (
    BOOL_TYPE,
    BYTES_TYPE,
    DATE_TYPE,
    DATETIMETZ_TYPE,
    FLOAT_TYPE,
    JSONB_TYPE,
    NUMERIC_TYPE,
    STRING_LIST_TYPE,
    STRING_TYPE,
    UUID_TYPE,
    Column,
    SchemaBackedCollection,
    TableSchema,
)
from threetears.core.entities.base import BaseEntity
from threetears.core.testing.tier_parity import tier_parity_findings
from threetears.core.testing.l1_tables import TEST_L1_TABLE


class _Row(BaseEntity):
    primary_key_field = "id"


def _schema(name: str, precision: int) -> TableSchema:
    return TableSchema(
        name=name,
        primary_key="id",
        columns=[
            Column("id", UUID_TYPE),
            Column("label", STRING_TYPE),
            Column("amount", NUMERIC_TYPE, precision=precision, scale=2),
            Column("seen", DATETIMETZ_TYPE),
            Column("doc", JSONB_TYPE, nullable=True),
            Column("flag", BOOL_TYPE),
            Column("blob", BYTES_TYPE, nullable=True),
        ],
        l1_eviction=TEST_L1_TABLE,
    )


class _Exact(SchemaBackedCollection[_Row]):
    """every tier hands back what was written."""

    schema = _schema("tier_exact", 12)
    entity_class = _Row

    @property
    def table_name(self) -> str:
        return self.schema.name


class _TooWide(_Exact):
    """a NUMERIC wider than a 64-bit integer holds at scale."""

    schema = _schema("tier_too_wide", 20)


class _Widest(_Exact):
    """a NUMERIC as wide as the DuckDB L1 holds, wider than decimal's default 28-digit context."""

    schema = TableSchema(
        name="tier_widest",
        primary_key="id",
        columns=[Column("id", UUID_TYPE), Column("amount", NUMERIC_TYPE, precision=38, scale=12)],
        l1_eviction=TEST_L1_TABLE,
    )


class _WidestUncached(_Widest):
    """the same NUMERIC on a collection that keeps no L1 copy: no L1 has to hold it."""

    caches_in_l1: ClassVar[bool] = False


class _UntypedCodec(_Exact):
    """an L2 codec that hands back JSON's own types: a UUID as text, a Decimal as text."""

    schema = _schema("tier_untyped", 12)

    def deserialize(self, data: bytes) -> dict[str, Any]:
        decoded: dict[str, Any] = json.loads(data)
        return decoded


class _FloatBlindCodec(_Exact):
    """an L2 codec that makes a Decimal only of a JSON string, as 0.78.0's did: a JSON number stays a float."""

    schema = _schema("tier_float_blind", 12)

    def deserialize(self, data: bytes) -> dict[str, Any]:
        decoded: dict[str, Any] = super().deserialize(data)
        raw = json.loads(data)
        if isinstance(raw.get("amount"), float):
            decoded["amount"] = raw["amount"]
        return decoded


class _Dated(_Exact):
    """a calendar date and a float, which every tier hands back as a date and a float."""

    schema = TableSchema(
        name="tier_dated",
        primary_key="id",
        columns=[Column("id", UUID_TYPE), Column("date_due", DATE_TYPE), Column("ratio", FLOAT_TYPE)],
        l1_eviction=TEST_L1_TABLE,
    )


class _DatedUntypedCodec(_Dated):
    """an L2 codec that hands back JSON's own types: a date as its text."""

    schema = TableSchema(
        name="tier_dated_untyped",
        primary_key="id",
        columns=[Column("id", UUID_TYPE), Column("date_due", DATE_TYPE), Column("ratio", FLOAT_TYPE)],
        l1_eviction=TEST_L1_TABLE,
    )

    def deserialize(self, data: bytes) -> dict[str, Any]:
        decoded: dict[str, Any] = json.loads(data)
        return decoded


class _Tagged(_Exact):
    """a list of strings, which every tier hands back as the list written."""

    schema = TableSchema(
        name="tier_tagged",
        primary_key="id",
        columns=[Column("id", UUID_TYPE), Column("labels", STRING_LIST_TYPE)],
        l1_eviction=TEST_L1_TABLE,
    )


def test_a_list_of_strings_passes_every_tier() -> None:
    assert tier_parity_findings([_Tagged]) == []


def test_a_calendar_date_and_a_float_pass_every_tier() -> None:
    assert tier_parity_findings([_Dated]) == []


def test_an_l2_codec_that_hands_back_a_date_as_text_is_named() -> None:
    findings = tier_parity_findings([_DatedUntypedCodec])
    named = {finding.split(": ")[0] for finding in findings}
    # the float is a JSON number either way; the id and the date come back as text
    assert named == {"_DatedUntypedCodec.id", "_DatedUntypedCodec.date_due"}, findings


def test_a_collection_whose_every_tier_is_exact_passes() -> None:
    assert tier_parity_findings([_Exact]) == []


def test_a_numeric_the_sqlite_l1_cannot_hold_is_named_with_its_collection_column_and_tier() -> None:
    findings = tier_parity_findings([_TooWide])
    assert len(findings) == 1, findings
    assert findings[0].startswith("_TooWide: SQLite L1: tier_too_wide.amount: NUMERIC(20, 2)")


def test_a_numeric_wider_than_the_default_decimal_context_is_sampled_whole() -> None:
    findings = tier_parity_findings([_Widest])
    assert [finding for finding in findings if "DuckDB" in finding] == [], findings
    assert len(findings) == 1, findings
    assert findings[0].startswith("_Widest: SQLite L1: tier_widest.amount: NUMERIC(38, 12)")


def test_a_collection_that_keeps_no_l1_copy_is_checked_on_its_l2_alone() -> None:
    assert tier_parity_findings([_WidestUncached]) == []


def test_an_l2_codec_that_changes_a_type_is_named_per_column() -> None:
    findings = tier_parity_findings([_UntypedCodec])
    named = {(finding.split(": ")[0], finding.split(": ")[1]) for finding in findings}
    columns = ("_UntypedCodec.id", "_UntypedCodec.amount", "_UntypedCodec.blob")
    tiers = ("L2", "L2 (a NUMERIC sent as a float)")
    assert named == {(column, tier) for column in columns for tier in tiers}, findings


def test_an_l2_codec_that_leaves_a_numeric_sent_as_a_float_a_float_is_named() -> None:
    """a JSON number in a NUMERIC field decoded as a float serves ``Decimal * float``, which raises."""
    findings = tier_parity_findings([_FloatBlindCodec])
    assert len(findings) == 1, findings
    assert findings[0].startswith("_FloatBlindCodec.amount: L2 (a NUMERIC sent as a float): read back -0.5 (float)")
