"""A vector column handed as Arrow ``list<float32>``/``list<float64>`` is turned to the text the hub casts by Arrow alone
(``arrow_copy._vector_list_text``): not ``json.dumps``' text character for character, but every number lands the float4
today's text lands, bit for bit, through pgvector's ``strtof`` (modelled exactly in ``vector_float4``).

Today's text is ``encode_vector`` of the floats ``to_pylist`` reads: ``json.dumps``, Python's ``repr`` of each float64
(a float32 widened exactly to a float64 first). Arrow's is double-conversion's shortest text of the value at its own
width. For a float64 both are the shortest decimal closest to the value, so the very same decimal (checked below for
every value, which makes any parse of the two agree); for a float32 both texts round, decimal straight to float32, to
the float32 itself.

The database's own word is not runnable here (no Docker): a hub-side test against PostgreSQL and YugabyteDB with
pgvector should write the same vectors once as today's text and once as this text, ``::public.vector(n)`` each, and
compare ``public.vector_send`` of the two columns, byte for byte, for the values below.
"""

from __future__ import annotations

import math
from decimal import Decimal
from typing import Any

import numpy as np
import pyarrow as pa
import pytest
from prometheus_client import REGISTRY

from threetears.core.backends import arrow_copy
from threetears.core.backends.schema_sql import encode_vector

from .vector_float4 import exact_float4_bits, float4_bits, float32_bits, vector_float4_bits

#: the slow-path site of a column converted a value at a time before it is Arrow
_CONVERTED = "arrow_copy.converted_column"

#: the random values' seed and count: bounded to run in seconds (a million float64 swept apart showed the same)
_SEED = 20261203
_RANDOM = 100_000

#: float32's greatest finite value as a float64 (beside a numpy float32, a Python float would compare as a float32)
_FLOAT32_MAX = float(np.finfo(np.float32).max)

#: float64 values awkward to print or to narrow: subnormals, float32's bounds and their neighbours, values the shortest
#: text and the float32 rounding treat differently, integers past float32's significand, large exponents
_AWKWARD_FLOAT64 = [
    27.560086250305176,
    1e-7,
    1e-6,
    1e-5,
    0.1,
    1e16,
    1e21,
    1e22,
    -0.0,
    0.0,
    1.0,
    -1.0,
    2.0**24 + 1,
    2.0**53 + 2,
    123456789012345680.0,
    5e-324,
    2.2250738585072014e-308,
    1e-300,
    1e-46,
    7e-46,
    1.401298464324817e-45,
    1.1754943508222875e-38,
    1.1754942106924411e-38,
    3.4028234663852886e38,
    -3.4028234663852886e38,
    3.4028235e38,
    3.4028235677973366e38,
    1e38,
    1e-38,
    1.0000000596046448,
    1.0000000596046449,
    1.00000005960464477550,
    0.30000000000000004,
    np.nextafter(1.0, 2.0),
    np.nextafter(1.0, 0.0),
    float(np.float32(0.1)),
]


def _slow(site: str) -> int:
    """the times ``site`` took its slow path in this process (``threetears_slow_path_total``)."""
    return int(REGISTRY.get_sample_value("threetears_slow_path_total", {"site": site}) or 0)


def _random_float64(rng: np.random.Generator) -> np.ndarray:
    """finite float64: random bits (every exponent), embedding-like values, and values a few float64 places either side
    of a float32 midpoint (where a narrowing could double-round)."""
    every = rng.integers(0, 2**64, _RANDOM, dtype=np.uint64).view(np.float64)
    every = every[np.isfinite(every)]
    uniform = rng.uniform(-1.0, 1.0, _RANDOM)
    normal = rng.normal(0.0, 0.05, _RANDOM)
    low = rng.uniform(-10.0, 10.0, _RANDOM).astype(np.float32)
    middle = (low.astype(np.float64) + np.nextafter(low, np.float32(np.inf)).astype(np.float64)) / 2
    near = middle + rng.integers(-3, 4, _RANDOM) * np.spacing(middle)
    return np.concatenate([np.array(_AWKWARD_FLOAT64, np.float64), every, uniform, normal, middle, near])


def _edge_float32() -> np.ndarray:
    """float32 edges: zeros, every power of two from the least subnormal to the greatest exponent and its neighbours,
    the greatest subnormal, the least normal, the greatest value, and the awkward float64 narrowed."""
    powers = np.ldexp(np.float32(1.0), np.arange(-149, 128)).astype(np.float32)
    up = np.nextafter(powers, np.float32(np.inf))
    down = np.nextafter(powers, np.float32(0.0))
    tiny = np.finfo(np.float32)
    named = np.array(
        [0.0, -0.0, tiny.smallest_subnormal, tiny.smallest_normal, tiny.max, -tiny.max, 2**24 + 1, 16777215.0],
        np.float32,
    )
    narrowed = np.array([v for v in _AWKWARD_FLOAT64 if abs(v) <= _FLOAT32_MAX], np.float64).astype(np.float32)
    edges = np.concatenate([powers, up, down, named, narrowed])
    return np.concatenate([edges, -edges])


def _vectors(values: np.ndarray, arrow_type: Any, dim: int = 1024) -> Any:
    """``values`` laid out as vectors of ``dim`` (the last one shorter) of ``arrow_type``."""
    offsets = np.append(np.arange(0, len(values), dim), len(values)).astype(np.int32)
    return pa.ListArray.from_arrays(pa.array(offsets), pa.array(values, arrow_type.value_type)).cast(arrow_type)


def _sent(column: Any) -> Any:
    """the vector column as the write's planned table carries it to the hub."""
    planned = arrow_copy.planned_write_table(
        pa.table({"emb": column}), [("emb", "emb", pa.string())], text_cast={"emb": "vector"}
    )
    return planned.column("emb")


def _today(column: Any) -> list[str | None]:
    """today's text: ``encode_vector`` of what ``to_pylist`` reads, as ``save_rows`` binds it."""
    return [encode_vector(vector) for vector in column.to_pylist()]


def _new(column: Any) -> list[str | None]:
    """the text Arrow builds, through the column's whole door, with no value converted in Python."""
    before = _slow(_CONVERTED)
    text = _sent(column)
    assert _slow(_CONVERTED) == before, "a float list vector was read into Python"
    assert text.type == pa.string()
    texts: list[str | None] = text.to_pylist()
    return texts


# -- the model of strtof ---------------------------------------------------------------------------------------------


def test_the_model_rounds_a_decimal_straight_to_float32_never_through_float64() -> None:
    # just above the midpoint of 1 and the next float32: float64 rounds it onto the midpoint, then ties go to 1.0
    text = "1.0000000596046447755"
    assert float(np.float32(float(text))) == 1.0
    assert exact_float4_bits(text) == float4_bits(text) == float32_bits(float(np.nextafter(np.float32(1), 2)))
    # the midpoint itself: ties to even
    assert float4_bits("1.000000059604644775390625") == float32_bits(1.0)
    # past float32's greatest value by half its last place: infinity (pgvector refuses it); just below: the greatest
    assert exact_float4_bits(str(2**128 - 2**103)) == float32_bits(math.inf)
    assert float4_bits(str(2**128 - 2**103 - 1)) == float32_bits(float(np.finfo(np.float32).max))
    # under the least subnormal's half: zero, keeping its sign; just over: the least subnormal
    assert float4_bits("-7e-46") == float32_bits(-0.0)
    assert float4_bits("7.1e-46") == float32_bits(float(np.finfo(np.float32).smallest_subnormal))


def test_the_model_agrees_with_the_exact_fraction_on_awkward_and_random_text() -> None:
    rng = np.random.default_rng(_SEED)
    sample = _random_float64(rng)[: 5_000 + len(_AWKWARD_FLOAT64)]
    texts = [repr(float(v)) for v in sample] + ["1e-7", "-0", "1e+22", "  2.5 "]
    assert [float4_bits(t) for t in texts] == [exact_float4_bits(t) for t in texts]


# -- float64 vectors ---------------------------------------------------------------------------------------------------


def test_a_float64_vector_s_arrow_text_is_today_s_decimal_and_lands_today_s_float4() -> None:
    values = _random_float64(np.random.default_rng(_SEED))
    within = values[np.abs(values) <= _FLOAT32_MAX]
    column = _vectors(within, pa.list_(pa.float64()))
    new, today = _new(column), _today(column)
    assert len(new) == len(today) == len(column)
    spelled_apart = 0
    for new_vector, today_vector in zip(new, today, strict=True):
        assert new_vector is not None and today_vector is not None
        new_numbers = new_vector[1:-1].split(",")
        today_numbers = today_vector[1:-1].split(",")
        assert len(new_numbers) == len(today_numbers)
        for new_number, today_number in zip(new_numbers, today_numbers, strict=True):
            if new_number != today_number.strip():
                spelled_apart += 1
                # the same decimal number: every parse of the two, strtof's among them, lands one float
                assert Decimal(new_number) == Decimal(today_number), (new_number, today_number)
                assert float4_bits(new_number) == float4_bits(today_number)
    assert spelled_apart > 0, "the texts are spelled alike: this test no longer proves anything"
    # the awkward values (and the vector of them), straight through the model
    awkward = _vectors(np.array([v for v in _AWKWARD_FLOAT64 if abs(v) <= _FLOAT32_MAX]), column.type)
    assert vector_float4_bits(_new(awkward)[0]) == vector_float4_bits(_today(awkward)[0])


def test_a_float32_vector_s_arrow_text_lands_the_float32_itself_as_today_s_does() -> None:
    rng = np.random.default_rng(_SEED)
    every = rng.integers(0, 2**32, _RANDOM, dtype=np.uint64).astype(np.uint32).view(np.float32)
    values = np.concatenate([_edge_float32(), every[np.isfinite(every)]])
    column = _vectors(values, pa.list_(pa.float32()))
    stored = [float32_bits(float(v)) for v in values]
    new = [bits for text in _new(column) for bits in vector_float4_bits(text) or []]
    today = [bits for text in _today(column) for bits in vector_float4_bits(text) or []]
    assert new == stored
    assert today == stored


# -- list kinds and nulls ----------------------------------------------------------------------------------------------


@pytest.mark.parametrize(
    "arrow_type",
    [
        pa.list_(pa.float32()),
        pa.list_(pa.float64()),
        pa.large_list(pa.float32()),
        pa.large_list(pa.float64()),
        pa.list_(pa.float64(), 3),
    ],
    ids=str,
)
def test_every_list_kind_sliced_and_chunked_lands_today_s_float4_and_a_null_vector_stays_null(arrow_type: Any) -> None:
    rows = [[27.560086250305176, 1e-7, -0.0], None, [1e22, 5e-324, 1.0], [0.5, 0.25, 0.125]]
    whole = pa.array(rows, arrow_type)
    for column in (whole, whole.slice(1), pa.chunked_array([whole.slice(2), whole.slice(0, 2)])):
        new = _new(column)
        assert [vector_float4_bits(t) for t in new] == [vector_float4_bits(t) for t in _today(column)]
        assert [t is None for t in new] == [r is None for r in column.to_pylist()]


def test_an_empty_vector_is_today_s_text_and_no_rows_are_no_text() -> None:
    assert _new(pa.array([[]], pa.list_(pa.float32()))) == ["[]"] == _today(pa.array([[]], pa.list_(pa.float32())))
    assert _new(pa.array([], pa.list_(pa.float64()))) == []


@pytest.mark.parametrize(
    ("rows", "arrow_type"),
    [
        pytest.param([[1.0, None], [2.0, 3.0]], pa.list_(pa.float32()), id="null-inside"),
        pytest.param([[1.0, math.nan]], pa.list_(pa.float32()), id="nan"),
        pytest.param([[math.inf, 1.0]], pa.list_(pa.float64()), id="infinity"),
        pytest.param([[1.0], [-math.inf]], pa.large_list(pa.float64()), id="minus-infinity"),
        pytest.param([[1e39, 1.0]], pa.list_(pa.float64()), id="past-float32"),
        pytest.param([[3.4028235677973366e38]], pa.list_(pa.float64()), id="past-float32-max-rounding-down"),
        pytest.param([[1, 2, 3]], pa.list_(pa.int64()), id="integers"),
    ],
)
def test_a_vector_the_database_refuses_or_of_another_number_type_keeps_today_s_very_text(
    rows: list[Any], arrow_type: Any
) -> None:
    # refused as today, with today's message: a null inside is "null" (invalid input syntax, quoting the text, never a
    # null vector), NaN and infinities are today's "NaN"/"Infinity", past float32 quotes today's number
    column = pa.array(rows, arrow_type)
    before = _slow(_CONVERTED)
    text = _sent(column)
    assert text.to_pylist() == _today(column)
    assert _slow(_CONVERTED) == before + 1
