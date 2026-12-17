"""the prefix-bounded statements' exact shape (:mod:`threetears.interfaces.keyed.prefix_bounds`): a batch of key
prefixes as ONE statement, each prefix its own ``LATERAL`` seek of the primary key, the primary key named to the
planner, each key's newest version judged live as every newest read judges it.

The reads' answers are ``test_keyed_prefix_bounds``' (the runners on DuckDB); their plans on PostgreSQL and
YugabyteDB, ``integration/test_keyed_prefix_bounds_live``'s.
"""

from __future__ import annotations

import pytest

from threetears.interfaces.keyed.keys import VersionedTable
from threetears.interfaces.keyed.prefix_bounds import prefix_heads_statement, prefix_ranges_statement
from threetears.interfaces.keyed.rows import SplitText

_TABLE = VersionedTable(
    "pb_decisions",
    ("state", "tbl", "grp", "instant", "run_id"),
    "epoch",
    "gone",
    "threetears_run_markers",
    0,
    ("text", "text"),
)

_INDEX = "pb_decisions_pkey"

_MARKERS = (
    "LEFT JOIN \"threetears_run_markers\" AS gone_run ON gone_run.table_name = 'pb_decisions' "
    'AND gone_run.scope = (n."state"::text)::text AND gone_run.prefix IN '
    '(array_to_string(ARRAY[(n."state"::text)::text], chr(31)), '
    'array_to_string(ARRAY[(n."state"::text)::text, (n."tbl"::text)::text], chr(31))) '
    'AND gone_run.epoch > n."epoch" WHERE NOT n."gone" AND gone_run.table_name IS NULL'
)


class TestHeads:
    def test_a_two_column_prefix_is_a_backward_seek_then_the_newest_seek(self) -> None:
        """Flips if the heads statement is not each prefix's backward seek of its last key (the key's columns alone,
        LIMIT 1), then that key's newest version (epoch DESC LIMIT 1), judged live, the primary key named to both."""
        sql = prefix_heads_statement(
            _TABLE,
            "pb_decisions",
            prefix=("state", "tbl"),
            casts=("text", "text"),
            kinds=("text", "text"),
            order_by=("grp", "instant", "run_id"),
            columns=("state", "tbl", "grp", "instant", "run_id"),
            index=_INDEX,
        )
        assert sql == (
            "/*+ IndexOnlyScan(h pb_decisions_pkey) IndexOnlyScan(t pb_decisions_pkey) */ "
            'SELECT r."state", r."tbl", r."grp", r."instant", r."run_id" FROM (SELECT n.* FROM '
            "(SELECT unnest($1::text[]) AS k0, unnest($2::text[]) AS k1) AS k "
            'CROSS JOIN LATERAL (SELECT h."grp", h."instant", h."run_id" FROM "pb_decisions" AS h '
            'WHERE h."state" = k.k0 AND h."tbl" = k.k1 '
            'ORDER BY h."grp" DESC, h."instant" DESC, h."run_id" DESC LIMIT 1) AS l '
            'CROSS JOIN LATERAL (SELECT t.* FROM "pb_decisions" AS t WHERE t."state" = k.k0 AND t."tbl" = k.k1 '
            'AND t."grp" = l."grp" AND t."instant" = l."instant" AND t."run_id" = l."run_id" '
            'ORDER BY t."epoch" DESC LIMIT 1) AS n ' + _MARKERS + ") AS r"
        )

    def test_a_reset_table_cuts_both_seeks_at_its_newest_reset(self) -> None:
        """Flips if a table read with a reset cut leaves the floor out of either seek."""
        reset = VersionedTable("pb_reset", ("state", "instant"), "epoch", "gone", resets="threetears_run_markers")
        sql = prefix_heads_statement(
            reset,
            "pb_reset",
            prefix=("state",),
            casts=("text",),
            kinds=("text",),
            order_by=("instant",),
            columns=("state", "instant"),
            index="pb_reset_pkey",
        )
        assert sql.count('."epoch" >= coalesce((SELECT reset_mark.epoch') == 2
        assert 'h."epoch" >= coalesce(' in sql and 't."epoch" >= coalesce(' in sql

    def test_split_text_binds_are_split_in_sql(self) -> None:
        """Flips if an Arrow-bound prefix column (one text split back in SQL) is not cast to its column's type."""
        sql = prefix_heads_statement(
            _TABLE,
            "pb_decisions",
            prefix=("state", "tbl", "grp"),
            casts=("text", "text", "text"),
            kinds=(SplitText(31), SplitText(31), SplitText(31)),
            order_by=("instant", "run_id"),
            columns=("state",),
            index=_INDEX,
        )
        assert "unnest(string_to_array($3::text, chr(31))) AS k2" in sql
        assert 'ORDER BY h."instant" DESC, h."run_id" DESC LIMIT 1' in sql

    @pytest.mark.parametrize(
        ("prefix", "order_by"),
        [
            (("tbl",), ("grp", "instant", "run_id")),
            (("state", "tbl"), ("instant", "run_id")),
            (("state", "tbl", "grp", "instant", "run_id"), ()),
        ],
    )
    def test_anything_but_a_leading_prefix_and_the_rest_of_the_key_is_refused(
        self, prefix: tuple[str, ...], order_by: tuple[str, ...]
    ) -> None:
        """Flips if a prefix that is not the key's lead, an order that is not the rest of the key, or a whole key
        (no head to seek) is written, each of which no seek of the key answers."""
        with pytest.raises(ValueError):
            prefix_heads_statement(
                _TABLE,
                "pb_decisions",
                prefix=prefix,
                casts=("text",) * len(prefix),
                kinds=tuple("text" for _ in prefix),
                order_by=order_by,
                columns=("state",),
                index=_INDEX,
            )


class TestRanges:
    def test_a_two_column_prefix_is_a_range_seek_of_the_next_column(self) -> None:
        """Flips if the ranges statement is not each prefix's own range of the key's next column (BETWEEN its own lo
        and hi, inside the seek), each key's newest by DISTINCT ON in the index order, judged live, the primary key
        named."""
        sql = prefix_ranges_statement(
            _TABLE,
            "pb_decisions",
            prefix=("state", "tbl"),
            casts=("text", "text"),
            kinds=("text", "text"),
            column="grp",
            bound_cast="text",
            bound_kinds=("text", "text"),
            columns=("state", "grp"),
            index=_INDEX,
        )
        assert sql == (
            '/*+ IndexOnlyScan(t pb_decisions_pkey) */ SELECT r."state", r."grp" FROM (SELECT n.* FROM '
            "(SELECT unnest($1::text[]) AS k0, unnest($2::text[]) AS k1, unnest($3::text[]) AS lo, "
            "unnest($4::text[]) AS hi) AS k "
            'CROSS JOIN LATERAL (SELECT DISTINCT ON (t."grp", t."instant", t."run_id") t.* FROM "pb_decisions" AS t '
            'WHERE t."state" = k.k0 AND t."tbl" = k.k1 AND t."grp" BETWEEN k.lo AND k.hi '
            'ORDER BY t."grp", t."instant", t."run_id", t."epoch" DESC) AS n ' + _MARKERS + ") AS r"
        )

    def test_typed_bounds_bind_after_the_prefix(self) -> None:
        """Flips if lo and hi are not the binds after the prefix's, cast to the bounded column's type."""
        sql = prefix_ranges_statement(
            _TABLE,
            "pb_decisions",
            prefix=("state", "tbl", "grp"),
            casts=("text", "text", "text"),
            kinds=("text", "text", "text"),
            column="instant",
            bound_cast="bigint",
            bound_kinds=("text", SplitText(31)),
            columns=("state",),
            index=_INDEX,
        )
        assert "unnest($4::text[]::bigint[]) AS lo, unnest(string_to_array($5::text, chr(31))::bigint[]) AS hi" in sql
        assert 't."instant" BETWEEN k.lo AND k.hi' in sql

    @pytest.mark.parametrize(
        ("prefix", "column"),
        [(("state", "tbl"), "instant"), (("tbl",), "grp"), (("state", "tbl", "grp", "instant", "run_id"), "epoch")],
    )
    def test_a_range_on_anything_but_the_next_key_column_is_refused(self, prefix: tuple[str, ...], column: str) -> None:
        """Flips if a range is written on a column that is not the key's next after a leading prefix: no seek of the
        key would bound it."""
        with pytest.raises(ValueError):
            prefix_ranges_statement(
                _TABLE,
                "pb_decisions",
                prefix=prefix,
                casts=("text",) * len(prefix),
                kinds=tuple("text" for _ in prefix),
                column=column,
                bound_cast="text",
                bound_kinds=("text", "text"),
                columns=("state",),
                index=_INDEX,
            )
