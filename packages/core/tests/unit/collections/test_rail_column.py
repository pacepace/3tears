"""The copy's held rows typed as the L3 rail answers them (:func:`~threetears.core.collections.copy_rail.rail_typed`,
which the copy follower runs on every delta-file merge's held rows) are made in Arrow's kernels for the types the
reports tables carry: a ``NUMERIC`` held as a decimal, an instant held as a timestamp (zoned or naive) or as ISO text, a
date, a boolean. Each is held to the text or instant the old value-by-value path gave (:func:`_per_value`, its oracle
here, the rule that path ran), and proven never to take that path: the slow path's row counter
(``threetears_slow_path_rows_total``, :func:`threetears.observe.slow_path`), counted for every value made one by one,
stays where it was."""

from __future__ import annotations

import time
from collections.abc import Iterator
from datetime import UTC, date, datetime
from decimal import Decimal, localcontext
from typing import Any

import numpy as np
import pyarrow as pa  # type: ignore[import-untyped]
import pytest
from prometheus_client import REGISTRY

from threetears.core.collections.copy_rail import rail_typed
from threetears.core.collections.epoch_change import key_text

TEXT = pa.string()
INSTANT = pa.timestamp("us", tz="UTC")

#: the slow path's site when a value is made one by one
_SITE = {"site": "copy_rail._rail_column"}


def _rail_column(column: pa.ChunkedArray, kind: pa.DataType) -> pa.Array:
    """one column through :func:`rail_typed`, as the copy follower hands it a table of held rows."""
    types = {"value": kind}
    return rail_typed(pa.table({"value": column}), types, pa.schema(list(types.items()))).column("value")


def _rail_value(value: Any, kind: pa.DataType) -> Any:
    """a value as the old path made it, one by one: the oracle's rule."""
    if value is None:
        return value
    if pa.types.is_timestamp(kind) and isinstance(value, str):
        return datetime.fromisoformat(value)
    if not pa.types.is_string(kind) or isinstance(value, str):
        return value
    if isinstance(value, Decimal):
        return format(value, "f")
    return key_text(value)


def _per_value(values: pa.Array, kind: pa.DataType) -> list[Any]:
    """the old path's answer: each value made by :func:`_rail_value` (the oracle)."""
    made: list[Any] = pa.array([_rail_value(value, kind) for value in values.to_pylist()], kind).to_pylist()
    return made


def _slow_rows() -> float:
    return REGISTRY.get_sample_value("threetears_slow_path_rows_total", _SITE) or 0.0


@pytest.fixture
def no_per_value() -> Iterator[None]:
    """fails a test whose column is made value by value: the slow path counts each such value."""
    before = _slow_rows()
    yield
    assert _slow_rows() == before, "a column was made value by value"


def _decimals(kind: pa.DataType, count: int, seed: int) -> pa.Array:
    """``count`` decimals of ``kind``: zero, negatives, the smallest place, the widest whole, nulls, and random digits
    at every magnitude (Arrow's own text goes to exponent form below 1E-6)."""
    rng = np.random.default_rng(seed)
    scale, whole = kind.scale, kind.precision - kind.scale
    with localcontext(prec=kind.precision + 2):
        place = Decimal(1).scaleb(-scale)
        widest = Decimal(10) ** whole - place
        edges = [Decimal(0).scaleb(-scale), place, -place, Decimal(1), Decimal(-1), widest, -widest, None]
        drawn = []
        for _ in range(count):
            digits = int(rng.integers(1, kind.precision + 1))
            unscaled = int("".join(str(d) for d in rng.integers(0, 10, digits)))
            drawn.append(Decimal(unscaled if rng.random() < 0.5 else -unscaled).scaleb(-scale))
    return pa.array(edges + drawn, kind)


@pytest.mark.parametrize(
    "kind",
    [
        pa.decimal128(10, 0),
        pa.decimal128(10, 2),
        pa.decimal128(18, 6),
        pa.decimal128(18, 7),
        pa.decimal128(38, 10),
        pa.decimal128(38, 37),
        pa.decimal256(76, 20),
        pa.decimal256(76, 0),
        pa.decimal32(7, 3),
        pa.decimal64(18, 9),
    ],
    ids=str,
)
def test_a_decimal_is_its_digits_as_the_per_value_path_gave(kind: pa.DataType, no_per_value: None) -> None:
    values = _decimals(kind, 2_000, seed=kind.scale + kind.precision)
    expected = _per_value(values, TEXT)
    assert _rail_column(pa.chunked_array([values[:900], values[900:]]), TEXT).to_pylist() == expected


def test_a_tiny_decimal_is_plain_digits_never_exponent_form(no_per_value: None) -> None:
    """Arrow's own cast spells a value below 1E-6 as ``1E-10`` and a zero at scale 10 as ``0E-10``: the rail's digits
    never take that form."""
    kind = pa.decimal128(38, 10)
    values = pa.array([Decimal("0E-10"), Decimal("1E-10"), Decimal("-1.5E-9"), Decimal("-0.0000001"), None], kind)
    assert _rail_column(pa.chunked_array([values]), TEXT).to_pylist() == [
        "0.0000000000",
        "0.0000000001",
        "-0.0000000015",
        "-0.0000001000",
        None,
    ]


_AWARE = [
    datetime(2026, 11, 3, 21, 45, tzinfo=UTC),
    datetime(2026, 11, 3, 21, 45, 0, 82658, tzinfo=UTC),
    datetime(1969, 12, 31, 23, 59, 59, 1, tzinfo=UTC),
    datetime(1, 1, 1, tzinfo=UTC),
    datetime(9999, 12, 31, 23, 59, 59, 999999, tzinfo=UTC),
    None,
]


@pytest.mark.parametrize("unit", ["s", "ms", "us"])
@pytest.mark.parametrize("zone", ["UTC", "America/New_York", "+05:30"])
def test_a_zoned_instant_is_its_stored_text(unit: str, zone: str, no_per_value: None) -> None:
    # the far ends of the range overflow a zone east or west of UTC in the old path's datetime; kept within it there
    picks = _AWARE if zone == "UTC" else _AWARE[:3] + _AWARE[5:]
    values = pa.array(picks, INSTANT).cast(pa.timestamp(unit, tz=zone), safe=False)
    expected = _per_value(values, TEXT)
    assert _rail_column(pa.chunked_array([values]), TEXT).to_pylist() == expected


@pytest.mark.parametrize("unit", ["s", "ms", "us"])
def test_a_naive_instant_is_its_str(unit: str, no_per_value: None) -> None:
    """a naive time is its ``str``: no fraction on a whole second, six places otherwise."""
    picks = [instant.replace(tzinfo=None) if instant else None for instant in _AWARE]
    picks.append(datetime(2026, 1, 1, 0, 0, 0, 1000))
    values = pa.array(picks, pa.timestamp("us")).cast(pa.timestamp(unit), safe=False)
    expected = _per_value(values, TEXT)
    assert _rail_column(pa.chunked_array([values]), TEXT).to_pylist() == expected


def test_a_date_and_a_boolean_are_their_str(no_per_value: None) -> None:
    dates = pa.array([date(2026, 11, 3), date(1, 1, 1), None])
    flags = pa.array([True, False, None])
    assert _rail_column(pa.chunked_array([dates]), TEXT).to_pylist() == _per_value(dates, TEXT)
    assert _rail_column(pa.chunked_array([flags]), TEXT).to_pylist() == _per_value(flags, TEXT)


def test_iso_text_is_the_instant_it_names(no_per_value: None) -> None:
    texts = pa.array(
        [
            "2026-11-03T21:45:00.000000+00:00",
            "2026-11-03T21:45:00Z",
            "2026-11-03 16:45:00.5-05:00",
            "2026-11-03T21:45:00+05:30",
            None,
        ]
    )
    assert _rail_column(pa.chunked_array([texts]), INSTANT).to_pylist() == _per_value(texts, INSTANT)
    naive = pa.array(["2026-11-03T21:45:00", "2026-11-03T21:45:00.082658", None])
    assert _rail_column(pa.chunked_array([naive]), INSTANT).to_pylist() == _per_value(naive, INSTANT)


@pytest.mark.parametrize("given", [pa.timestamp("us"), pa.timestamp("ms", tz="UTC"), pa.timestamp("us", tz="+05:30")])
def test_another_timestamp_is_the_same_instant(given: pa.DataType, no_per_value: None) -> None:
    values = pa.array([datetime(2026, 11, 3, 21, 45, 0, 82000), None], pa.timestamp("us")).cast(given)
    assert _rail_column(pa.chunked_array([values]), INSTANT).to_pylist() == _per_value(values, INSTANT)


def test_a_type_not_made_in_arrow_goes_value_by_value_and_is_counted() -> None:
    """a float held where the rail answers text keeps its ``str`` (Arrow's text of a float differs), and the slow path
    is counted under its site (``threetears.observe.slow_path``), a row each value: never silent."""
    before = _slow_rows()
    made = _rail_column(pa.chunked_array([pa.array([0.1, 1e20, None])]), TEXT)
    assert made.to_pylist() == ["0.1", "1e+20", None]
    assert _slow_rows() - before == 3.0


#: 100k decimals (decimal128(23, 4)) as text, best of five, Apple M4 2026-11-28: the value-by-value path 129 ms
#: (to_pylist and format(Decimal, "f") a value; the audit's wider values took 1196 ms), Arrow's cast with the
#: exponent-form rewrite 9 ms. The budget sits 3x under the old path and 4x over the new one.
_DECIMAL_100K_SECONDS = 0.04


@pytest.mark.loop_timing
def test_100k_decimals_are_text_within_budget(no_per_value: None) -> None:
    rng = np.random.default_rng(7)
    unscaled = rng.integers(-(10**12), 10**12, 100_000)
    values = pa.chunked_array([pa.array(unscaled, pa.int64()).cast(pa.decimal128(19, 0)).cast(pa.decimal128(23, 4))])
    best = float("inf")
    for _ in range(5):
        started = time.perf_counter()
        _rail_column(values, TEXT)
        best = min(best, time.perf_counter() - started)
    assert best < _DECIMAL_100K_SECONDS, f"100k decimals took {best * 1000:.0f} ms, best of five"
