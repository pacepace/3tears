"""Seeded draws for orders fixed by a seed: the package's own generator, never :mod:`random`'s.

An order the package derives from a seed (which cell of a run executes when, the order a bounded test bets on cases
in, the order a projection reads a repeated sample in, the share a second judge is asked about) is a pure function of
that seed. Drawing it through :class:`random.Random` makes it look like something else to whoever watches the
process: a result cache that cannot tell a seeded generator from an unseeded one counts every call to one as reading
entropy, and never serves a test that reaches it from cache. :class:`SeededDraw` is the same arithmetic in plain
Python, so such an order reads nothing but its seed.

**It draws exactly what** ``random.Random(seed)`` **draws on Python 3.14**, from where it was taken, for the calls
the package makes: a string seed hashed as ``random.seed`` hashes one (version 2: the text's UTF-8 bytes followed by
their SHA-512), an integer seed by its absolute value, both fed to the Mersenne Twister's ``init_by_array``; then
``getrandbits``, the rejection draw below a bound, ``shuffle`` and ``sample`` as ``random`` writes them. So no order
already drawn, recorded or reproduced from a run document moves. Being the package's own, it also stops depending on
an algorithm Python does not promise to keep: ``tests/test_seeded_draw.py`` pins it against the Mersenne Twister's
reference outputs, not only against :mod:`random`.
"""

from __future__ import annotations

import hashlib
import math
from collections.abc import MutableSequence, Sequence
from typing import Final

__all__ = ["SeededDraw"]

_N: Final = 624
_M: Final = 397
_MATRIX_A: Final = 0x9908B0DF
_UPPER: Final = 0x80000000
_LOWER: Final = 0x7FFFFFFF
_WORD: Final = 0xFFFFFFFF


def _seed_key(seed: str | int) -> list[int]:
    """The 32-bit words ``init_by_array`` is fed for ``seed``, least significant first, as ``random.seed`` makes
    them: a string becomes the integer of its UTF-8 bytes followed by their SHA-512 digest, read big-endian; an
    integer is taken by its absolute value; zero is the one word 0."""
    if isinstance(seed, str):
        raw = seed.encode()
        number = int.from_bytes(raw + hashlib.sha512(raw).digest())
    else:
        number = abs(seed)
    key = []
    while number:
        key.append(number & _WORD)
        number >>= 32
    return key or [0]


def _initial_state(key: Sequence[int]) -> list[int]:
    """The Mersenne Twister's state after ``init_by_array(key)``, as the reference implementation sets it."""
    mt = [0] * _N
    mt[0] = 19650218
    for i in range(1, _N):
        mt[i] = (1812433253 * (mt[i - 1] ^ (mt[i - 1] >> 30)) + i) & _WORD
    i, j = 1, 0
    for _ in range(max(_N, len(key))):
        mt[i] = ((mt[i] ^ ((mt[i - 1] ^ (mt[i - 1] >> 30)) * 1664525)) + key[j] + j) & _WORD
        i += 1
        j += 1
        if i >= _N:
            mt[0] = mt[_N - 1]
            i = 1
        if j >= len(key):
            j = 0
    for _ in range(_N - 1):
        mt[i] = ((mt[i] ^ ((mt[i - 1] ^ (mt[i - 1] >> 30)) * 1566083941)) - i) & _WORD
        i += 1
        if i >= _N:
            mt[0] = mt[_N - 1]
            i = 1
    mt[0] = _UPPER
    return mt


class SeededDraw:
    """A Mersenne Twister seeded as ``random.Random(seed)`` is, drawing what it draws for the methods below.

    :param seed: A string or an integer. Nothing else: an order fixed by a seed is fixed by one of these.
    """

    def __init__(self, seed: str | int) -> None:
        self._state = _initial_state(_seed_key(seed))
        self._index = _N

    def _twist(self) -> None:
        """The next ``_N`` words of state, from the current ones."""
        mt = self._state
        for kk in range(_N):
            y = (mt[kk] & _UPPER) | (mt[(kk + 1) % _N] & _LOWER)
            mt[kk] = mt[(kk + _M) % _N] ^ (y >> 1) ^ (_MATRIX_A if y & 1 else 0)
        self._index = 0

    def _word(self) -> int:
        """The next tempered 32-bit output."""
        if self._index >= _N:
            self._twist()
        y = self._state[self._index]
        self._index += 1
        y ^= y >> 11
        y ^= (y << 7) & 0x9D2C5680
        y ^= (y << 15) & 0xEFC60000
        y ^= y >> 18
        return y

    def getrandbits(self, k: int) -> int:
        """An integer of ``k`` random bits, built as ``random.Random.getrandbits`` builds it: one output word per 32
        bits, least significant first, the last word cut to the bits left from its top.

        :param k: How many bits; zero gives 0.
        :raises ValueError: For a negative ``k``.
        """
        if k < 0:
            raise ValueError("number of bits must be non-negative")
        if k <= 32:
            return self._word() >> (32 - k) if k else 0
        result = 0
        shift = 0
        while k > 0:
            word = self._word()
            if k < 32:
                word >>= 32 - k
            result |= word << shift
            shift += 32
            k -= 32
        return result

    def below(self, n: int) -> int:
        """A uniform integer in ``[0, n)``, drawn by rejection over ``n.bit_length()`` bits, as ``random`` draws one.

        :param n: The bound, positive.
        :raises ValueError: For an ``n`` below 1.
        """
        if n < 1:
            raise ValueError("the bound must be positive")
        bits = n.bit_length()
        drawn = self.getrandbits(bits)
        while drawn >= n:
            drawn = self.getrandbits(bits)
        return drawn

    def shuffle[T](self, items: MutableSequence[T]) -> None:
        """Shuffle ``items`` in place, as ``random.Random.shuffle`` does: a Fisher-Yates walk from the last place
        down, each place swapped with one drawn at or below it."""
        for place in reversed(range(1, len(items))):
            swap = self.below(place + 1)
            items[place], items[swap] = items[swap], items[place]

    def sample[T](self, population: Sequence[T], k: int) -> list[T]:
        """``k`` distinct members of ``population`` in the order drawn, as ``random.Random.sample`` draws them: from
        a shrinking pool when the population is small beside ``k``, else by redrawing indices already taken.

        :raises ValueError: For a ``k`` below 0 or above the population's size.
        """
        n = len(population)
        if not 0 <= k <= n:
            raise ValueError("sample larger than population or is negative")
        result: list[T] = []
        # random.sample's own threshold: below it a list of n is smaller than a set of k indices.
        set_size = 21
        if k > 5:
            set_size += 4 ** _ceil_log4(k * 3)
        if n <= set_size:
            pool = list(population)
            for i in range(k):
                j = self.below(n - i)
                result.append(pool[j])
                pool[j] = pool[n - i - 1]
        else:
            taken: set[int] = set()
            for _ in range(k):
                j = self.below(n)
                while j in taken:
                    j = self.below(n)
                taken.add(j)
                result.append(population[j])
        return result


def _ceil_log4(x: int) -> int:
    """``math.ceil(math.log(x, 4))`` as ``random.sample`` computes it, in floating point, so a power of 4 whose
    logarithm rounds up still reads as ``random`` reads it."""
    return math.ceil(math.log(x, 4))
