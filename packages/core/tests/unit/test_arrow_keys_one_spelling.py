"""Every ``timestamptz`` column held as text is written in one spelling, and a held row's unchanged instant keeps the
text it was held in.

The fault (cobalt dev, 2026-12-14): a pod's copy held ``lsf_projections.data_time`` as 3,408 rows ending ``Z`` and
110,078 with no zone in one cut, every pair the same instant: a column outside the key kept the spelling of the path
that wrote its row (a warehouse export: no zone; the rail and L3: ``...Z``). ``arrow_keys.instants_respelled`` spells
every such column as ``stored_instants`` spells a key's; ``arrow_keys.held_spellings`` keeps a held row's text where a
write did not change its instant, so a respelling never moves a column token.
"""

from __future__ import annotations

from datetime import datetime
from typing import Any

import pytest

pa = pytest.importorskip("pyarrow")

from threetears.core.arrow_keys import held_spellings, instants_respelled, zoned_instant_texts  # noqa: E402

pc = pytest.importorskip("pyarrow.compute")

#: one instant as each path spells it: a warehouse export, the rail, an offset, the one spelling, Postgres' text
_SPELLINGS = (
    "2026-11-03T23:59:00",
    "2026-11-03T23:59:00Z",
    "2026-11-03T23:59:00+00:00",
    "2026-11-03T23:59:00.000000+00:00",
    "2026-11-03 18:59:00-05",
)
_ONE = "2026-11-03T23:59:00.000000+00:00"


def _rows(values: list[str | None]) -> Any:
    return pa.table(
        {
            "state": ["VA"] * len(values),
            "data_time": pa.array(values, pa.string()),
            "note": pa.array(values, pa.string()),
        }
    )


def test_every_spelling_of_an_instant_is_written_one_way() -> None:
    written = instants_respelled(_rows(list(_SPELLINGS)), {"data_time"})
    assert written.column("data_time").to_pylist() == [_ONE] * len(_SPELLINGS)
    assert written.column("note").to_pylist() == list(_SPELLINGS), "a column not named is left as it is"
    assert written.schema == _rows(list(_SPELLINGS)).schema


def test_the_microsecond_is_kept_and_a_null_stays_null() -> None:
    written = instants_respelled(
        _rows(["2026-11-03T23:59:00.123456Z", "2026-11-03T23:59:00.5", None, "2026-11-03 23:59:00.000001+00"]),
        {"data_time"},
    )
    assert written.column("data_time").to_pylist() == [
        "2026-11-03T23:59:00.123456+00:00",
        "2026-11-03T23:59:00.500000+00:00",
        None,
        "2026-11-03T23:59:00.000001+00:00",
    ]


def test_a_large_text_column_keeps_its_type() -> None:
    rows = pa.table({"data_time": pa.array(["2026-11-03T23:59:00Z"], pa.large_string())})
    written = instants_respelled(rows, {"data_time", "absent"})
    assert written.schema.field("data_time").type == pa.large_string()
    assert written.column("data_time").to_pylist() == [_ONE]


@pytest.mark.parametrize("value", ["not a time", "2026-02-30T00:00:00Z", ""])
def test_a_text_that_is_no_instant_is_refused_loudly(value: str) -> None:
    with pytest.raises(ValueError, match="data_time"):
        instants_respelled(_rows(["2026-11-03T23:59:00Z", value]), {"data_time"})


def test_a_held_rows_unchanged_instant_keeps_its_held_text() -> None:
    held = _rows(["2026-11-03T23:59:00", "2026-11-03T23:59:00Z", "2026-11-03T23:59:00", None])
    written = instants_respelled(
        _rows(["2026-11-03T23:59:00Z", "2026-11-03T23:59:00", "2026-11-04T00:00:00Z", None]), {"data_time"}
    )
    kept = held_spellings(written, held, {"data_time"})
    assert kept.column("data_time").to_pylist() == [
        "2026-11-03T23:59:00",
        "2026-11-03T23:59:00Z",
        "2026-11-04T00:00:00.000000+00:00",
        None,
    ], "the unchanged instants keep their held text; the changed one takes the one spelling"
    assert kept.column("data_time").equals(held.column("data_time")) is False
    unchanged = held_spellings(instants_respelled(held, {"data_time"}), held, {"data_time"})
    assert unchanged.column("data_time").equals(held.column("data_time")), (
        "rows written again with only their spelling changed are the held column, byte for byte"
    )


def test_held_spellings_needs_one_held_row_a_written_row() -> None:
    written = _rows([_ONE])
    assert held_spellings(written, _rows(["2026-11-03T23:59:00", "x"]), {"data_time"}) is written


#: instants at the edges of the spelling: the first year, a year of three digits, the microsecond before the epoch,
#: a whole second, a fraction, the last microsecond Postgres takes
_EDGES = (
    "0001-01-01T00:00:00+00:00",
    "0999-06-15T12:30:45.123456+00:00",
    "1969-12-31T23:59:59.999999+00:00",
    "2026-11-03T23:59:00+00:00",
    "2026-11-03T23:59:00.000001+00:00",
    "9999-12-31T23:59:59.999999+00:00",
)


@pytest.mark.parametrize(("unit", "zone"), [("s", "UTC"), ("ms", "UTC"), ("us", "UTC"), ("us", "Asia/Kolkata")])
def test_an_instant_is_spelled_as_strftime_spelled_it(unit: str, zone: str) -> None:
    """the cast that spells an instant writes, value for value, what ``pc.strftime`` wrote before it (2026-12-20):
    the stored text of every row already held must not move."""
    instants = pa.array([*(datetime.fromisoformat(edge) for edge in _EDGES), None], pa.timestamp("us", tz="UTC"))
    values = pc.cast(instants, pa.timestamp(unit, tz="UTC"), safe=False).cast(pa.timestamp(unit, tz=zone))
    oracle = pc.strftime(pc.cast(values, pa.timestamp("us", tz="UTC")), format="%Y-%m-%dT%H:%M:%S+00:00")
    assert zoned_instant_texts(values).to_pylist() == oracle.to_pylist()
    texts = _rows(oracle.to_pylist())
    assert instants_respelled(texts, ["data_time"]).column("data_time").to_pylist() == oracle.to_pylist()
