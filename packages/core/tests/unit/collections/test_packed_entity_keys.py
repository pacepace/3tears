"""A write's keys packed in Arrow as the one batch the L1 fence records: exactly the batch a key at a time makes.

The batch made in Arrow (``delta_files.packed_entity_keys``) replaces a key's ``BaseCollection._fence_key`` a key
(1.44 M calls, 11 s, over a 12-run LSF load: reports evidence-2026-12-01-lsf-load), so it must name every key as that
did; anything it cannot spell so is left to the caller, which makes it a key at a time as before.
"""

from __future__ import annotations

import pytest

from threetears.core import packed_keys

pa = pytest.importorskip("pyarrow")

# imported after the skip: the batch is made in Arrow
from threetears.core.collections.delta_files import packed_entity_keys  # noqa: E402


def test_the_arrow_batch_is_the_fence_batch_a_key_at_a_time_makes() -> None:
    """Flips if the batch made in Arrow names any key otherwise than :func:`packed_keys.key_text` of its parts' text,
    or if a key the packed text escapes, a value of another type, or keys of another width are not left to the caller
    (None), which then makes them a key at a time exactly as before."""
    keys = [("S01", "00000001"), ("S01", "00000002"), ("S02", "x y")]
    made = packed_entity_keys(keys, 2)
    assert made == packed_keys.packed([packed_keys.key_text(key) for key in keys])
    ints = [1, 22, 333]
    assert packed_entity_keys(ints, 1) == packed_keys.packed([packed_keys.key_text((str(key),)) for key in ints])
    assert packed_entity_keys([("a",), ("b",)], 1) == packed_keys.packed(["a", "b"])
    assert packed_entity_keys([("a\x1fb", "c")], 2) is None, "a part holding the packed text's separator"
    assert packed_entity_keys([(True, "c")], 2) is None, "a bool, which Arrow spells otherwise than str"
    assert packed_entity_keys([("a", 1), ("b", "c")], 2) is None, "a column of mixed types"
    assert packed_entity_keys([("a", "b")], 3) is None, "a key of another width"
