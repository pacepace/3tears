"""A few values or rows out of Arrow as Python (:mod:`threetears.core.few_values`): in order, nulls kept, refused
whole above the caller's cap and before any conversion, and never asked for more than the ceiling."""

from __future__ import annotations

import pickle
import tracemalloc
from datetime import UTC, datetime

import numpy as np
import pyarrow as pa
import pytest

from threetears.core.few_values import FEW_VALUES_CEILING, TooManyValuesError, few_rows, few_values

AT = datetime(2026, 11, 3, 23, tzinfo=UTC)


def test_values_come_back_in_order_with_nulls_as_none() -> None:
    assert few_values(pa.array([3, None, 1]), at_most=5) == [3, None, 1]


def test_a_chunked_array_spanning_chunks_comes_back_in_order() -> None:
    values = pa.chunked_array([["VA", None], [], ["NC"], ["GA", "TX"]])
    assert values.num_chunks == 4
    assert few_values(values, at_most=5) == ["VA", None, "NC", "GA", "TX"]


def test_no_values_is_an_empty_list() -> None:
    assert few_values(pa.array([], pa.int64()), at_most=1) == []
    assert few_values(pa.chunked_array([], pa.string()), at_most=1) == []


def test_exactly_at_most_values_pass_and_one_more_is_refused_naming_both() -> None:
    assert few_values(pa.array(range(5)), at_most=5) == [0, 1, 2, 3, 4]
    with pytest.raises(TooManyValuesError, match="6 values where at most 5") as refused:
        few_values(pa.array(range(6)), at_most=5)
    assert (refused.value.count, refused.value.at_most) == (6, 5)
    assert isinstance(refused.value, ValueError)


def test_the_refusal_crosses_a_process_as_itself() -> None:
    back = pickle.loads(pickle.dumps(TooManyValuesError(7, 5)))
    assert isinstance(back, TooManyValuesError)
    assert (back.count, back.at_most, str(back)) == (7, 5, str(TooManyValuesError(7, 5)))


@pytest.mark.parametrize("at_most", [0, -1, FEW_VALUES_CEILING + 1])
def test_at_most_outside_one_to_the_ceiling_is_refused_naming_it(at_most: int) -> None:
    with pytest.raises(ValueError, match=f"FEW_VALUES_CEILING \\({FEW_VALUES_CEILING}\\)") as refused:
        few_values(pa.array([1]), at_most=at_most)
    assert not isinstance(refused.value, TooManyValuesError)
    with pytest.raises(ValueError, match="FEW_VALUES_CEILING"):
        few_rows(pa.table({"a": [1]}), at_most=at_most)


def test_the_ceiling_itself_is_allowed() -> None:
    assert len(few_values(pa.array(range(FEW_VALUES_CEILING)), at_most=FEW_VALUES_CEILING)) == FEW_VALUES_CEILING


def _table() -> pa.Table:
    return pa.table(
        {
            "state": ["VA", "NC", None],
            "rows": pa.array([3, None, 1], pa.int64()),
            "at": pa.array([AT, AT, None], pa.timestamp("us", tz="UTC")),
        }
    )


def test_rows_come_back_as_dicts_of_every_column_in_order() -> None:
    assert few_rows(_table(), at_most=3) == [
        {"state": "VA", "rows": 3, "at": AT},
        {"state": "NC", "rows": None, "at": AT},
        {"state": None, "rows": 1, "at": None},
    ]


def test_named_columns_come_back_alone_in_the_order_named() -> None:
    rows = few_rows(_table(), at_most=3, columns=["rows", "state"])
    assert rows == [{"rows": 3, "state": "VA"}, {"rows": None, "state": "NC"}, {"rows": 1, "state": None}]
    assert [list(row) for row in rows] == [["rows", "state"]] * 3


def test_a_record_batch_reads_as_a_table_does() -> None:
    batch = _table().to_batches()[0]
    assert few_rows(batch, at_most=3, columns=("state",)) == [{"state": "VA"}, {"state": "NC"}, {"state": None}]


def test_a_table_spanning_chunks_comes_back_in_order() -> None:
    table = pa.concat_tables([_table(), _table().slice(0, 1)])
    assert table.column("state").num_chunks == 2
    assert [row["state"] for row in few_rows(table, at_most=4)] == ["VA", "NC", None, "VA"]


def test_an_unknown_column_is_refused() -> None:
    with pytest.raises(KeyError, match="geo"):
        few_rows(_table(), at_most=3, columns=["state", "geo"])


def test_no_rows_is_an_empty_list() -> None:
    assert few_rows(_table().slice(0, 0), at_most=1) == []
    assert few_rows(_table().slice(0, 0), at_most=1, columns=["state"]) == []


def test_exactly_at_most_rows_pass_and_one_more_is_refused_naming_both() -> None:
    assert len(few_rows(_table(), at_most=3)) == 3
    with pytest.raises(TooManyValuesError, match="3 values where at most 2") as refused:
        few_rows(_table(), at_most=2, columns=["state"])
    assert (refused.value.count, refused.value.at_most) == (3, 2)


def test_an_oversized_input_is_refused_before_any_conversion() -> None:
    """a million values or rows, refused at a cap of five: converted, they would be tens of MiB of Python objects
    (each int 28 bytes and a list slot of 8, a dict per row far more); refused first, the call allocates only the
    error, so Python's peak stays under 64 KiB. The Arrow buffers are Arrow's own memory, outside tracemalloc."""
    values = pa.array(np.arange(1_000_000, dtype=np.int64))
    table = pa.table({"a": values, "b": values})
    tracemalloc.start()
    try:
        with pytest.raises(TooManyValuesError):
            few_values(values, at_most=5)
        with pytest.raises(TooManyValuesError):
            few_values(pa.chunked_array([values, values]), at_most=5)
        with pytest.raises(TooManyValuesError):
            few_rows(table, at_most=5)
        with pytest.raises(TooManyValuesError):
            few_rows(table, at_most=5, columns=["a"])
        _, peak = tracemalloc.get_traced_memory()
    finally:
        tracemalloc.stop()
    assert peak < 64 * 1024, f"the refusal allocated {peak} bytes of Python: the input was converted"
