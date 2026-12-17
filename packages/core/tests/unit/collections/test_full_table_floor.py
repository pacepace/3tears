"""``FullTable.floor``: the position a full's table holds every record of its table through, read by a restarted
writer (``DeltaFolds._relearn``), the delta list's walk (``DeltaFolds._fileless_past_full``) and an operator's
read-only check of a retained log (reports' ``scripts/check-fileless-resets.sh``).

The contract: the table's incarnation and the oldest position of its parts of that incarnation; a part of another
incarnation, or of no token, is passed over; with no such part, the table's own version's position; a version that is
no token has no floor.
"""

from __future__ import annotations

from threetears.core.collections.volume_fulls import FullPart, FullTable


def _part(scope: str, version: str) -> FullPart:
    return FullPart(scope=scope, file=f"t/{scope}.arrow", version=version, rows=1)


def test_the_floor_is_the_oldest_part_of_the_tables_incarnation() -> None:
    entry = FullTable(version="inc:90", parts=(_part("state:TX", "inc:70"), _part("state:CA", "inc:40")))

    assert entry.floor() == ("inc", 40)


def test_a_part_of_another_incarnation_or_no_token_is_passed_over() -> None:
    entry = FullTable(
        version="inc:90",
        parts=(_part("state:TX", "old:5"), _part("state:CA", "v8"), _part("state:NY", "inc:60")),
    )

    assert entry.floor() == ("inc", 60)


def test_a_table_with_no_part_of_its_incarnation_is_held_through_its_own_version() -> None:
    assert FullTable(version="inc:90").floor() == ("inc", 90)
    assert FullTable(version="inc:90", parts=(_part("state:TX", "old:5"),)).floor() == ("inc", 90)


def test_a_version_that_is_no_token_has_no_floor() -> None:
    assert FullTable(version="v9", parts=(_part("state:TX", "inc:5"),)).floor() is None
