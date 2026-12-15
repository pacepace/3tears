"""The float4 pgvector stores for one number of a vector's text, modelled exactly, for tests of the vector text a write
sends.

pgvector's ``vector_in`` (``src/vector.c``) reads each number of ``[x,y,...]`` with ``strtof``, "like float4in to avoid
a double-rounding problem": the decimal straight to the nearest float32, ties to even (glibc's ``strtof`` is correctly
rounded in the current rounding mode, round-to-nearest in PostgreSQL). It skips whitespace around each number, refuses
a NaN ("NaN not allowed in vector") or an infinity ("infinite value not allowed in vector"), and refuses a number
``strtof`` overflows to infinity with ``"<text>" is out of range for type vector``; an underflow to zero or a subnormal
is stored.

:func:`float4_bits` is that rounding, exactly: the decimal parsed to float64 first (Python's ``float`` is correctly
rounded) and then to float32 differs from the direct rounding only when the float64 lands exactly on a midpoint of two
float32 (every float32 midpoint is a float64, and rounding to the nearest float64 never crosses one), so those, and
anything past float32's range, are rounded from the exact fraction.
"""

from __future__ import annotations

import math
import struct
from decimal import Decimal
from fractions import Fraction
from typing import Final

import numpy as np

#: the least power of two of a normal float32's exponent, and the bits of its significand after the leading one
_FLOAT32_MIN_EXPONENT: Final = -126
_FLOAT32_FRACTION_BITS: Final = 23
#: the least magnitude ``strtof`` rounds to infinity: float32's greatest value plus half its last place
_FLOAT32_OVERFLOW: Final = Fraction(2**128 - 2**103)
#: float32's greatest finite value, as a float64
_FLOAT32_MAX: Final = float(np.finfo(np.float32).max)


def float32_bits(value: float) -> int:
    """a float32's bits: ``value`` must already be a float32 (as a Python float), or it is rounded once by ``struct``.

    :param value: the value
    :ptype value: float
    :return: its 32 bits
    :rtype: int
    """
    bits: int = struct.unpack("<I", struct.pack("<f", value))[0]
    return bits


def exact_float4_bits(text: str) -> int:
    """the float32 nearest the decimal ``text``, ties to even, rounded once from the exact fraction: ``strtof``.

    :param text: a finite decimal number
    :ptype text: str
    :return: the float32's bits (infinity where ``strtof`` overflows)
    :rtype: int
    """
    sign = 0x80000000 if text.strip().startswith("-") else 0
    magnitude = abs(Fraction(Decimal(text.strip())))
    if magnitude == 0:
        return sign
    exponent = magnitude.numerator.bit_length() - magnitude.denominator.bit_length()
    if Fraction(2) ** exponent > magnitude:
        exponent -= 1
    place = Fraction(2) ** (max(exponent, _FLOAT32_MIN_EXPONENT) - _FLOAT32_FRACTION_BITS)
    rounded = round(magnitude / place) * place  # Fraction's round: to the nearest integer, ties to even
    if rounded >= _FLOAT32_OVERFLOW:
        return sign | float32_bits(math.inf)
    return sign | float32_bits(float(rounded))


def float4_bits(text: str) -> int:
    """the float32 pgvector's ``strtof`` stores for the number ``text``: :func:`exact_float4_bits`, by way of the float64
    wherever that cannot double-round.

    :param text: a finite decimal number, as a vector's text holds it
    :ptype text: str
    :return: the float32's bits
    :rtype: int
    """
    wide = float(text)
    if not abs(wide) <= _FLOAT32_MAX:
        return exact_float4_bits(text)
    narrow = float(np.float32(wide))
    if narrow != wide:
        other = float(np.nextafter(np.float32(narrow), np.float32(math.copysign(math.inf, wide - narrow))))
        if (narrow + other) / 2 == wide:
            return exact_float4_bits(text)
    return float32_bits(narrow)


def vector_float4_bits(text: str | None) -> list[int] | None:
    """each number's float32 as pgvector stores the vector ``text`` (``[x,y,...]``, whitespace around each number
    skipped), or None for a null vector.

    :param text: the vector's text, or None
    :ptype text: str | None
    :return: each number's bits, or None
    :rtype: list[int] | None
    """
    if text is None:
        return None
    inner = text.strip()
    assert inner.startswith("[") and inner.endswith("]"), text
    body = inner[1:-1].strip()
    return [float4_bits(number) for number in body.split(",")] if body else []
