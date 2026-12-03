"""``read_all`` returns the whole relation or raises. Never a prefix.

HOW THIS WENT WRONG TWICE, because the tests are shaped by it.

The guard was built on ``DatasourceQueryResult.truncated``. The hub computes
``truncated = total > MAX_RESULT_ROWS`` over what the query returned, and
``read_all`` sends ``LIMIT page_size``. So ``total <= page_size``, and for EVERY
page size at or under the cap that comparison is unsatisfiable: truncated is
permanently false and the guard was unreachable. Not defaulted past. Unreachable.

``truncated`` answers "did the hub CUT an unbounded result". It was read here as
"are there more rows", which is a different question the hub was never asked.

The first round of tests missed it entirely because they SCRIPTED truncated as a
fixture value -- ``_page([...], truncated=True)`` -- and asserted the guard fired
when handed it. A fake agreeing with the code instead of the world. The second
round then "fixed" the default without touching the arithmetic, which is what a
boundary-value reading of the bug produces.

So this fake PAGES A REAL DATASET. It recovers the cursor from the bound
parameters, applies the keyset comparison itself, honours the LIMIT it is given,
and always reports ``truncated=False`` exactly as the hub does under a LIMIT.
Nothing about has-more is scripted: if the implementation stops asking for a
sentinel row, these tests fail.
"""

from __future__ import annotations

import asyncio
import hashlib
import logging
import re
from typing import Any
from uuid import uuid7

import pydantic_core
import pytest

from threetears.datasources import query_client
from threetears.datasources.drivers.sql_fragments import PlaceholderStyle, translate_placeholders
from threetears.datasources.query_client import (
    RESULT_TOO_LARGE,
    DatasourceQueryClient,
    DatasourceQueryError,
    DatasourceQueryResult,
    IncompleteReadError,
    RelationFingerprintRequest,
    RelationFingerprintResult,
    read_all,
)

_KEY = ("jurisdiction", "period")
_COLUMNS = ("jurisdiction", "period")


def _row(jurisdiction: str, period: str) -> dict[str, Any]:
    """one row of a published-files-shaped relation.

    :param jurisdiction: first key column
    :ptype jurisdiction: str
    :param period: second key column
    :ptype period: str
    :return: the row
    :rtype: dict[str, Any]
    """
    return {"jurisdiction": jurisdiction, "period": period}


def _limit_of(sql: str) -> int:
    """read the LIMIT the implementation asked for.

    :param sql: the emitted statement
    :ptype sql: str
    :return: the limit
    :rtype: int
    """
    return int(sql.rsplit("LIMIT", 1)[1].strip())


# parity-with: threetears.datasources.query_client.DatasourceQueryClient
class _PagingWarehouse:
    """a fake that actually pages, rather than replaying scripted answers.

    The cursor is recovered from the BOUND PARAMETERS rather than by parsing the
    predicate: ``_keyset_predicate`` appends each cursor column last within its
    clause, so the final ``len(key)`` parameters are the cursor. That keeps the
    fake honest about the contract without making it a SQL parser.
    """

    def __init__(self, dataset: list[dict[str, Any]]) -> None:
        """
        :param dataset: the relation, in any order; the fake sorts by key
        :ptype dataset: list[dict[str, Any]]
        """
        self._rows = sorted(dataset, key=lambda r: tuple(r[c] for c in _KEY))
        self.statements: list[str] = []
        self.params: list[list[Any]] = []
        # The count is a statement the fake serves but no paging test is asking
        # about. Kept apart so an index into `statements` means the page a reader
        # thinks it means, rather than silently shifting by one.
        self.pages: list[str] = []
        self.page_params: list[list[Any]] = []
        # How many fingerprints have been asked for. `read_all` takes one before
        # the first page and one after the last, so a test can act between them.
        self.fingerprints = 0
        # Called after each fingerprint, so a test can mutate the relation mid-read
        # exactly where a warehouse would.
        self.on_fingerprint: Any = None

    def forwarded_identity_token(self) -> str:
        """
        :return: a placeholder; the paging logic never inspects it
        :rtype: str
        """
        return "fake-identity-token"

    def replace_rows(self, rows: list[dict[str, Any]]) -> None:
        """swap the relation's contents, as a concurrent writer would.

        Public because a test drives it from outside: a mid-read mutation is the
        thing under test, not an internal of the fake.

        :param rows: the relation's new contents, in any order
        :ptype rows: list[dict[str, Any]]
        :return: nothing
        :rtype: None
        """
        self._rows = sorted(rows, key=lambda r: tuple(r[c] for c in _KEY))

    def current_rows(self) -> list[dict[str, Any]]:
        """the relation's contents right now.

        :return: the rows, key order
        :rtype: list[dict[str, Any]]
        """
        return list(self._rows)

    async def query(
        self,
        datasource_name: str,
        query: str,
        *,
        params: list[Any] | None = None,
        **_: Any,
    ) -> DatasourceQueryResult:
        """serve one keyset page from the dataset.

        :param datasource_name: unused; the fake serves one relation
        :ptype datasource_name: str
        :param query: the statement under test
        :ptype query: str
        :param params: bound parameters, ending with the cursor
        :ptype params: list[Any] | None
        :return: the page
        :rtype: DatasourceQueryResult
        """
        self.statements.append(query)
        bound = list(params or [])
        self.params.append(bound)

        self.pages.append(query)
        self.page_params.append(bound)

        candidates = self._rows
        if bound:
            cursor = tuple(bound[-len(_KEY) :])
            candidates = [r for r in self._rows if tuple(r[c] for c in _KEY) > cursor]

        served = candidates[: _limit_of(query)]
        return DatasourceQueryResult(
            rows=served,
            row_count=len(served),
            # The hub sets this only for an UNBOUNDED query it had to cut. Under a
            # LIMIT it is always False, which is the defect these tests pin: the
            # implementation must not depend on it.
            truncated=False,
            correlation_id=uuid7(),
        )

    async def relation_fingerprint(
        self,
        datasource_name: str,
        *,
        relation: str,
        key: Any,
        **_: Any,
    ) -> RelationFingerprintResult:
        """fingerprint the relation the way a warehouse would: over what it HOLDS.

        Computed from the whole dataset, including rows this fake's own keyset
        filter would never serve -- which is the point of the check under test. A
        warehouse knows about rows the predicate cannot reach.

        :param datasource_name: unused; the fake serves one relation
        :ptype datasource_name: str
        :param relation: unused; the fake serves one relation
        :ptype relation: str
        :param key: the ordering columns the digest covers
        :ptype key: Any
        :return: the relation's current count and digest
        :rtype: RelationFingerprintResult
        """
        self.fingerprints += 1
        columns = tuple(key)
        # NULL rendered distinctly from an empty string, mirroring the real key
        # expression -- otherwise a NULL-for-empty swap would fingerprint the same.
        payload = "\x1e".join(
            "\x1f".join("\x00" if row.get(c) is None else str(row[c]) for c in columns) for row in self._rows
        )
        result = RelationFingerprintResult(
            row_count=len(self._rows),
            digest=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        )
        if self.on_fingerprint is not None:
            self.on_fingerprint(self)
        return result


async def _read(warehouse: _PagingWarehouse, **kwargs: Any) -> list[dict[str, Any]]:
    """drive ``read_all`` against the fake.

    :param warehouse: the paging fake
    :ptype warehouse: _PagingWarehouse
    :param kwargs: overrides passed through
    :ptype kwargs: Any
    :return: the rows read
    :rtype: list[dict[str, Any]]
    """
    return await read_all(
        warehouse,  # type: ignore[arg-type]
        "published-files",
        columns=_COLUMNS,
        relation="evd_delivery.published_files",
        key=_KEY,
        **kwargs,
        prove=True,
    )


class TestAUniqueKeyReadsCompletely:
    """the contract, over real paging rather than scripted pages."""

    @pytest.mark.asyncio
    async def test_every_row_comes_back_across_many_pages(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(25)]
        warehouse = _PagingWarehouse(dataset)

        rows = await _read(warehouse, page_size=4)

        assert len(rows) == 25
        assert [r["jurisdiction"] for r in rows] == sorted(r["jurisdiction"] for r in dataset)

    @pytest.mark.asyncio
    async def test_a_relation_smaller_than_one_page_reads_in_one_call(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row("ca", "2026-01"), _row("ny", "2026-01")])

        rows = await _read(warehouse, page_size=10)

        assert len(rows) == 2
        assert len(warehouse.pages) == 1

    @pytest.mark.asyncio
    async def test_an_empty_relation_is_not_an_error(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        assert await _read(_PagingWarehouse([]), page_size=10) == []

    @pytest.mark.asyncio
    async def test_a_relation_that_is_an_exact_multiple_of_the_page_terminates(self) -> None:
        """The boundary a has-more signal most often gets wrong: a full last page
        looks identical to a page with more behind it unless a sentinel separates
        them.

        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row(f"s{i:02d}", "2026-01") for i in range(10)])

        rows = await _read(warehouse, page_size=5)

        assert len(rows) == 10


class TestADuplicateKeyIsReadCompletelyOrRaised:
    """the 3-of-8 shape, walked through real page arithmetic.

    This is the failure the function exists for, and the one three earlier
    rounds could not see. A run of duplicate keys straddles a page boundary,
    the predicate steps past it, and the rest of the run is never returned.

    Detecting it is not enough, and the release that only detected it was still
    wrong: it caught a duplicate run at the END of the relation and stayed
    silent on a run with distinct rows AFTER it, which is the reported shape.
    The run is now carried across the boundary instead, so a duplicate key that
    FITS in a page is read completely and only a run too large to page raises.
    """

    @pytest.mark.asyncio
    async def test_a_run_straddling_a_boundary_with_rows_after_it_reads_completely(self) -> None:
        """The reported shape: a duplicate run in the MIDDLE of the relation.

        In key order the relation is ``aa kk kk kk zb zc zd`` and the page holds
        three, so the run is CUT by the first boundary rather than ending on it.
        The cursor advances to ``kk``, the third ``kk`` is unreachable behind
        ``> kk``, and the next page is neither empty nor short -- so six of
        seven rows came back reported as complete. Every other signal behaved:
        the page was not empty, the cursor did advance, and the sentinel
        arrived exactly as expected.

        The run is deliberately not at the head of the relation. A run that
        ENDS on a boundary, or one with nothing after it, is caught by weaker
        checks; this is the shape that is not.

        :return: nothing
        :rtype: None
        """
        dataset = [
            _row("aa", "2026-01"),
            _row("kk", "2026-01"),
            _row("kk", "2026-01"),
            _row("kk", "2026-01"),
            _row("zb", "2026-01"),
            _row("zc", "2026-01"),
            _row("zd", "2026-01"),
        ]

        rows = await _read(_PagingWarehouse(dataset), page_size=3)

        assert len(rows) == len(dataset), "returned a prefix of a relation it could have read whole"
        assert [row["jurisdiction"] for row in rows] == ["aa", "kk", "kk", "kk", "zb", "zc", "zd"]

    @pytest.mark.asyncio
    async def test_a_run_larger_than_the_page_raises_and_names_the_key(self) -> None:
        """Same relation, a page too small to hold the run: nowhere to step.

        :return: nothing
        :rtype: None
        """
        dataset = [
            _row("aa", "2026-01"),
            _row("kk", "2026-01"),
            _row("kk", "2026-01"),
            _row("kk", "2026-01"),
            _row("zb", "2026-01"),
            _row("zc", "2026-01"),
            _row("zd", "2026-01"),
        ]

        with pytest.raises(IncompleteReadError, match="fills an entire page"):
            await _read(_PagingWarehouse(dataset), page_size=2)

    @pytest.mark.asyncio
    async def test_runs_at_every_page_boundary_read_completely(self) -> None:
        """Duplicates at the head, the middle and the tail, all in one read.

        :return: nothing
        :rtype: None
        """
        dataset = [
            _row("ca", "2026-01"),
            _row("ca", "2026-01"),
            _row("ca", "2026-01"),
            _row("ny", "2026-01"),
            _row("ny", "2026-01"),
            _row("tx", "2026-01"),
            _row("tx", "2026-01"),
            _row("tx", "2026-01"),
        ]

        rows = await _read(_PagingWarehouse(dataset), page_size=3)

        assert len(rows) == len(dataset)

    @pytest.mark.asyncio
    async def test_a_run_ending_the_relation_is_not_dropped(self) -> None:
        """The shape the previous release DID catch, kept so it cannot regress.

        :return: nothing
        :rtype: None
        """
        dataset = [_row("a", "2026-01"), _row("b", "2026-01")] + [_row("z", "2026-01")] * 3

        rows = await _read(_PagingWarehouse(dataset), page_size=4)

        assert len(rows) == len(dataset)

    @pytest.mark.asyncio
    async def test_it_never_returns_a_short_read_as_a_complete_one(self) -> None:
        """The whole contract in one assertion: either every row, or a raise.

        :return: nothing
        :rtype: None
        """
        dataset = [_row("ca", "2026-01")] * 5 + [_row("ny", "2026-01")] * 5
        warehouse = _PagingWarehouse(dataset)

        try:
            rows = await _read(warehouse, page_size=3)
        except IncompleteReadError:
            return
        assert len(rows) == len(dataset), "returned a prefix instead of raising"

    @pytest.mark.asyncio
    async def test_the_same_relation_reads_whole_once_the_page_holds_the_run(self) -> None:
        """A run of five is unreadable at page_size 3 and fine at 6.

        That is what makes the refusal above actionable rather than fatal, and
        it is what the raised message tells the caller to do.

        :return: nothing
        :rtype: None
        """
        dataset = [_row("ca", "2026-01")] * 5 + [_row("ny", "2026-01")] * 5

        rows = await _read(_PagingWarehouse(dataset), page_size=6)

        assert len(rows) == len(dataset)

    @pytest.mark.asyncio
    async def test_a_page_of_identical_keys_raises_rather_than_looping(self) -> None:
        """Every row in a page sharing a key: the cursor cannot move.

        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row("ca", "2026-01")] * 12)

        with pytest.raises(IncompleteReadError, match="fills an entire page"):
            await _read(warehouse, page_size=3)

    @pytest.mark.asyncio
    async def test_the_carried_run_is_not_returned_twice(self) -> None:
        """A run dropped from one page and re-read at the head of the next is
        returned once, not duplicated into the result.

        :return: nothing
        :rtype: None
        """
        dataset = [_row("ca", "2026-01")] * 2 + [_row("ny", f"2026-{index:02d}") for index in range(1, 8)]

        rows = await _read(_PagingWarehouse(dataset), page_size=3)

        assert len(rows) == len(dataset), "the carried run came back twice"


class TestTheHasMoreSignalIsTheSentinelAndNotTruncated:
    """pins the mechanism, because the previous one was structurally dead."""

    @pytest.mark.asyncio
    async def test_the_query_asks_for_one_row_more_than_the_page(self) -> None:
        """The extra row IS the signal.

        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row(f"s{i:02d}", "2026-01") for i in range(3)])

        await _read(warehouse, page_size=7)

        assert _limit_of(warehouse.pages[0]) == 8

    @pytest.mark.asyncio
    async def test_the_sentinel_row_is_not_handed_to_the_caller(self) -> None:
        """It is a signal, not data. Returning it would duplicate a row across
        two pages.

        :return: nothing
        :rtype: None
        """
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(9)]
        warehouse = _PagingWarehouse(dataset)

        rows = await _read(warehouse, page_size=4)

        assert len(rows) == 9
        assert len({(r["jurisdiction"], r["period"]) for r in rows}) == 9

    @pytest.mark.asyncio
    async def test_the_read_does_not_depend_on_truncated(self) -> None:
        """The fake always reports ``truncated=False``, exactly as the hub does
        under a LIMIT. A correct implementation is unaffected; the versions
        shipped in 0.41.0 and 0.41.1 depended on a flag that could never be true.

        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row(f"s{i:02d}", "2026-01") for i in range(20)])

        rows = await _read(warehouse, page_size=6)

        assert len(rows) == 20


class TestThePredicateIsPortableAndBound:
    """nested OR, because row constructors are not portable across backends."""

    @pytest.mark.asyncio
    async def test_the_first_page_carries_no_where_clause(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row("ca", "2026-01")])

        await _read(warehouse, page_size=10)

        assert "WHERE" not in warehouse.pages[0]

    @pytest.mark.asyncio
    async def test_the_next_page_uses_nested_or_not_a_row_constructor(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row(f"s{i:02d}", "2026-01") for i in range(6)])

        await _read(warehouse, page_size=2)

        predicate = warehouse.pages[1]
        assert "(jurisdiction > $1) OR (jurisdiction = $2 AND period > $3)" in predicate
        assert "(jurisdiction, period) >" not in predicate

    @pytest.mark.asyncio
    async def test_the_predicate_survives_translation_for_every_driver_style(self) -> None:
        """The property the emitted spelling exists to satisfy, asserted instead of the spelling.

        Every driver normalises placeholders through `translate_placeholders`, which knows
        ``$N`` and nothing else. This suite's warehouse records SQL rather than executing it, so
        a predicate the drivers cannot translate looks identical here to one they can -- which
        is how a `?` predicate passed for as long as it did, with a test asserting the very
        spelling that could not run.

        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row(f"s{i:02d}", "2026-01") for i in range(6)])

        await _read(warehouse, page_size=2)

        predicate = warehouse.pages[1]
        expected = len(warehouse.page_params[1])
        styles: tuple[tuple[PlaceholderStyle, str], ...] = (("pyformat", "%s"), ("numeric", ":"), ("named-at", "@p"))
        for style, marker in styles:
            translated = translate_placeholders(predicate, style)
            assert "$" not in translated, f"{style} left an untranslated placeholder: {translated}"
            assert translated.count(marker) == expected, (
                f"{style} produced {translated.count(marker)} placeholders for {expected} parameters"
            )

    @pytest.mark.asyncio
    async def test_cursor_values_are_bound_not_interpolated(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row(f"s{i:02d}", "2026-01") for i in range(6)])

        await _read(warehouse, page_size=2)

        assert warehouse.page_params[1] == ["s01", "s01", "2026-01"]
        assert "s01" not in warehouse.pages[1]


class TestArgumentsThatCannotDescribeACompleteRead:
    """refused at the door rather than producing an unverifiable result."""

    @pytest.mark.asyncio
    async def test_an_empty_key_is_refused(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        with pytest.raises(ValueError, match="key must not be empty"):
            await read_all(
                _PagingWarehouse([]),  # type: ignore[arg-type]
                "published-files",
                columns=_COLUMNS,
                relation="t",
                key=(),
                prove=True,
            )

    @pytest.mark.asyncio
    async def test_a_page_size_at_the_cap_is_refused_so_the_sentinel_fits(self) -> None:
        """``page_size + 1`` must stay under the hub's cap, or the cap eats the
        sentinel and "more rows exist" becomes "that was the last page".

        :return: nothing
        :rtype: None
        """
        with pytest.raises(ValueError, match="UNDER the hub's row cap"):
            await _read(_PagingWarehouse([]), page_size=1000)

    @pytest.mark.asyncio
    async def test_the_refusal_explains_the_sentinel(self) -> None:
        """A caller told only "too big" picks one smaller and keeps the bug.

        :return: nothing
        :rtype: None
        """
        with pytest.raises(ValueError) as excinfo:
            await _read(_PagingWarehouse([]), page_size=2000)

        assert "sentinel" in str(excinfo.value)

    @pytest.mark.asyncio
    async def test_the_default_leaves_room_for_the_sentinel(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        import inspect
        import re

        default = inspect.signature(read_all).parameters["page_size"].default
        # the cap as the refusal states it to a caller, read from the front door.
        with pytest.raises(ValueError) as excinfo:
            await _read(_PagingWarehouse([]), page_size=10**9)
        stated = re.search(r"row cap of (\d+)", str(excinfo.value))
        assert stated is not None, str(excinfo.value)

        assert default + 1 <= int(stated.group(1))
        # and a read on the default is admitted, and reads the relation.
        assert len(await _read(_PagingWarehouse([_row("s00", "2026-01")]))) == 1

    @pytest.mark.asyncio
    async def test_a_runaway_read_is_bounded(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        warehouse = _PagingWarehouse([_row(f"s{i:03d}", "2026-01") for i in range(50)])

        with pytest.raises(IncompleteReadError, match="still reading after"):
            await _read(warehouse, page_size=1, max_pages=3)


class TestTheContractHoldsAcrossEveryShape:
    """brute force, because three releases shipped a guard that reasoning said
    was correct.

    Each of those was argued through by hand and each was wrong, so this asserts
    the contract itself over every dataset shape and page size in range rather
    than over the shapes someone thought to name: every read either returns the
    relation entire, or raises. A prefix returned as complete fails, whatever
    produced it.
    """

    @pytest.mark.parametrize("page_size", [1, 2, 3, 4, 5, 6, 7])
    @pytest.mark.parametrize(
        "shape",
        [
            (1,),
            (1, 1),
            (2,),
            (3,),
            (1, 2),
            (2, 1),
            (1, 3, 1),
            (3, 1, 3),
            (2, 2, 2),
            (1, 1, 1, 1, 1),
            (4, 1),
            (1, 4),
            (5, 2, 1),
            (1, 1, 5),
            (2, 3, 2, 1),
            (1, 2, 1, 2, 1),
        ],
    )
    @pytest.mark.asyncio
    async def test_a_read_is_whole_or_it_raises(self, shape: tuple[int, ...], page_size: int) -> None:
        """
        :param shape: run lengths, one per distinct key, in key order
        :ptype shape: tuple[int, ...]
        :param page_size: rows per page
        :ptype page_size: int
        :return: nothing
        :rtype: None
        """
        dataset = [_row(f"j{index:02d}", "2026-01") for index, run in enumerate(shape) for _ in range(run)]

        try:
            rows = await _read(_PagingWarehouse(dataset), page_size=page_size)
        except IncompleteReadError:
            return

        assert len(rows) == len(dataset), f"shape={shape} page_size={page_size} returned a prefix as complete"
        assert rows == sorted(dataset, key=lambda r: tuple(r[column] for column in _KEY))

    @pytest.mark.parametrize("page_size", [1, 2, 3, 4, 5, 6, 7])
    @pytest.mark.parametrize(
        "shape",
        [(1,), (2,), (1, 1), (1, 2), (2, 1), (1, 3, 1), (2, 2, 2), (1, 1, 1, 1, 1), (2, 3, 2, 1)],
    )
    @pytest.mark.asyncio
    async def test_it_raises_only_when_a_run_cannot_fit_a_page(self, shape: tuple[int, ...], page_size: int) -> None:
        """Refusing is only acceptable where paging genuinely cannot proceed.

        Without this a function that raised unconditionally would satisfy the
        test above, and the 0.41.1 release refused page sizes that were fine.

        :param shape: run lengths, one per distinct key, in key order
        :ptype shape: tuple[int, ...]
        :param page_size: rows per page
        :ptype page_size: int
        :return: nothing
        :rtype: None
        """
        dataset = [_row(f"j{index:02d}", "2026-01") for index, run in enumerate(shape) for _ in range(run)]

        if max(shape) > page_size:
            pytest.skip("a run larger than the page has nowhere to step, so refusing is correct")

        rows = await _read(_PagingWarehouse(dataset), page_size=page_size)

        assert len(rows) == len(dataset)


class _WarehouseWithNullKeys(DatasourceQueryClient):
    """a warehouse holding rows a keyset predicate can never reach.

    Models SQL's three-valued logic faithfully, because that is the whole defect:
    ``column > value`` is NULL for a NULL column and SQL does not act on NULL, so
    such a row satisfies no keyset predicate ever built. Under ASC the engines
    this platform admits sort NULLs last, so the rows sit at the end of the
    relation and the read stops short of them -- returning a short page, which is
    what reaching the end also looks like.
    """

    def __init__(self, dataset: list[dict[str, Any]]) -> None:
        """
        :param dataset: the relation, NULL-keyed rows included
        :ptype dataset: list[dict[str, Any]]
        """
        self._rows = sorted(
            dataset,
            key=lambda r: (r[_KEY[0]] is None, tuple(r[c] or "" for c in _KEY)),
        )
        #: how many fingerprints were taken: two a read that is proven, and one more for a read short of its count
        self.fingerprints = 0

    def forwarded_identity_token(self) -> str:
        """
        :return: a placeholder; the paging logic never inspects it
        :rtype: str
        """
        return "token"

    async def query(
        self,
        datasource_name: str,
        query: str,
        params: list[Any] | None = None,
        **_: Any,
    ) -> DatasourceQueryResult:
        """serve a page, or the count, honouring NULL comparison semantics.

        :param datasource_name: unused; the fake serves one relation
        :ptype datasource_name: str
        :param query: the statement under test
        :ptype query: str
        :param params: bound parameters, ending with the cursor
        :ptype params: list[Any] | None
        :return: the page or the count
        :rtype: DatasourceQueryResult
        """
        bound = list(params or [])
        candidates = self._rows
        if bound:
            cursor = tuple(bound[-len(_KEY) :])
            # A NULL on EITHER side makes the comparison NULL, which SQL does not
            # act on. A NULL-keyed row is therefore excluded by every predicate,
            # and a cursor carrying a NULL matches nothing at all -- it does not
            # raise, which is why this is easy to miss in Python and impossible to
            # see in SQL.
            if any(value is None for value in cursor):
                candidates = []
            else:
                candidates = [
                    r for r in self._rows if all(r[c] is not None for c in _KEY) and tuple(r[c] for c in _KEY) > cursor
                ]

        served = candidates[: _limit_of(query)]
        return DatasourceQueryResult(
            rows=served,
            row_count=len(served),
            truncated=False,
            correlation_id=uuid7(),
        )

    async def relation_fingerprint(
        self,
        datasource_name: str,
        *,
        relation: str,
        key: Any,
        **_: Any,
    ) -> RelationFingerprintResult:
        """fingerprint over every row the relation HOLDS, unreachable ones included.

        That is what makes the NULL-keyed row detectable at all: the paging
        predicate can never serve it, so only a count taken by the warehouse itself
        knows it is there.

        :param datasource_name: unused; the fake serves one relation
        :ptype datasource_name: str
        :param relation: unused; the fake serves one relation
        :ptype relation: str
        :param key: the ordering columns the digest covers
        :ptype key: Any
        :return: the relation's current count and digest
        :rtype: RelationFingerprintResult
        """
        self.fingerprints += 1
        columns = tuple(key)
        payload = "\x1e".join(
            "\x1f".join("\x00" if row.get(c) is None else str(row[c]) for c in columns) for row in self._rows
        )
        return RelationFingerprintResult(
            row_count=len(self._rows),
            digest=hashlib.sha256(payload.encode("utf-8")).hexdigest(),
        )


class TestARowTheKeyCannotReachIsNotLost:
    """a NULL in the ordering key, which no keyset predicate can step onto.

    Found by asking what the shape sweep did NOT cover, after three releases whose
    guards were each correct about the mechanism they named and blind to the next
    one. It is why the count exists: the count sees rows the predicate cannot.
    """

    @pytest.mark.parametrize("page_size", [1, 2, 3, 4, 5])
    @pytest.mark.asyncio
    async def test_the_contract_holds_at_every_page_size(self, page_size: int) -> None:
        """Whole relation or raise, with NULL-keyed rows in it.

        Which guard answers depends on the page size, and asserting a particular
        message here would pin the wrong thing. A page large enough to hold the
        relation carries no predicate at all, so the NULL rows arrive and the read
        is genuinely complete; a smaller one loses them and must say so.

        :param page_size: rows per page
        :ptype page_size: int
        :return: nothing
        :rtype: None
        """
        dataset = [
            _row("ca", "2026-01"),
            _row("ny", "2026-01"),
            {"jurisdiction": None, "period": "2026-01"},
            {"jurisdiction": None, "period": "2026-02"},
        ]

        try:
            rows = await read_all(
                _WarehouseWithNullKeys(dataset),
                "published-files",
                columns=_COLUMNS,
                relation="published_files",
                key=_KEY,
                page_size=page_size,
                prove=True,
            )
        except IncompleteReadError:
            return
        assert len(rows) == len(dataset), "returned a prefix instead of raising"

    @pytest.mark.asyncio
    async def test_the_count_is_what_catches_the_otherwise_silent_case(self) -> None:
        """page_size 1 defeats every other guard, and the count still refuses.

        Each page comes back full, the cursor advances every time, no page is
        empty, and the last page is short exactly as a final page should be. The
        NULL-keyed rows are simply never mentioned. Before the count this returned
        2 of 4 and reported success.

        :return: nothing
        :rtype: None
        """
        dataset = [
            _row("ca", "2026-01"),
            _row("ny", "2026-01"),
            {"jurisdiction": None, "period": "2026-01"},
            {"jurisdiction": None, "period": "2026-02"},
        ]

        with pytest.raises(IncompleteReadError, match="counted 4 rows and the read returned 2"):
            await read_all(
                _WarehouseWithNullKeys(dataset),
                "published-files",
                columns=_COLUMNS,
                relation="published_files",
                key=_KEY,
                page_size=1,
                prove=True,
            )

    @pytest.mark.asyncio
    async def test_the_message_names_the_null_key_as_the_usual_cause(self) -> None:
        """An operator reading this must not have to derive the cause.

        :return: nothing
        :rtype: None
        """
        dataset = [
            _row("ca", "2026-01"),
            _row("ny", "2026-01"),
            {"jurisdiction": None, "period": "2026-01"},
            {"jurisdiction": None, "period": "2026-02"},
        ]

        with pytest.raises(IncompleteReadError, match="NULL in"):
            await read_all(
                _WarehouseWithNullKeys(dataset),
                "published-files",
                columns=_COLUMNS,
                relation="published_files",
                key=_KEY,
                page_size=1,
                prove=True,
            )

    @pytest.mark.asyncio
    async def test_a_null_key_short_read_is_raised_after_one_read_and_never_read_again(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        """Nothing moved, so every read loses the same rows: the first read raises, with no warning that the
        relation changed. ``read_partitions`` does the same for a part short of its count, its fingerprint unmoved.

        :return: nothing
        :rtype: None
        """
        dataset = [
            _row("ca", "2026-01"),
            _row("ny", "2026-01"),
            {"jurisdiction": None, "period": "2026-01"},
        ]
        warehouse = _WarehouseWithNullKeys(dataset)
        caplog.set_level(logging.WARNING)

        with pytest.raises(
            IncompleteReadError, match="counted 3 rows and the read returned 2. 1 row\\(s\\) were never"
        ):
            await read_all(
                warehouse,
                "published-files",
                columns=_COLUMNS,
                relation="published_files",
                key=_KEY,
                page_size=1,
                prove=True,
            )

        assert warehouse.fingerprints == 2, "one read: its count, and the reading that shows nothing moved"
        assert "changed while it was read" not in caplog.text

    @pytest.mark.asyncio
    async def test_a_relation_with_no_nulls_is_unaffected(self) -> None:
        """The guard must not refuse a read it could have completed.

        :return: nothing
        :rtype: None
        """
        dataset = [_row("ca", "2026-01"), _row("ny", "2026-01"), _row("tx", "2026-01")]

        rows = await read_all(
            _WarehouseWithNullKeys(dataset),
            "published-files",
            columns=_COLUMNS,
            relation="published_files",
            key=_KEY,
            page_size=2,
            prove=True,
        )

        assert len(rows) == len(dataset)


class TestARelationRewrittenWhileReadIsReadAgain:
    """a relation its source rewrites while it is read is read again, the second reading of the read that moved
    being no part of the next: up to three reads, as ``read_partitions`` reads a batch whose part moved (LSF's ``ok``
    runs, read whole by the reports pod while the warehouse rewrote the table, 2026-11-01). Whatever is returned is
    still one whole state of the relation; a relation still moving on the third read raises as it always has."""

    @pytest.mark.asyncio
    async def test_a_relation_swapped_once_mid_read_is_read_again_and_returned_whole(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(6)]
        warehouse = _PagingWarehouse(dataset)
        settled = [r for r in dataset if r["jurisdiction"] != "s02"] + [_row("s99", "2026-01")]

        def _swap_once(fake: _PagingWarehouse) -> None:
            if fake.fingerprints == 1:
                fake.replace_rows(settled)

        warehouse.on_fingerprint = _swap_once
        caplog.set_level(logging.WARNING)

        rows = await _read(warehouse, page_size=2)

        assert sorted(r["jurisdiction"] for r in rows) == sorted(r["jurisdiction"] for r in settled)
        assert warehouse.fingerprints == 4, "the read that moved, then one read of the settled relation"
        assert "changed while it was read; reading it again" in caplog.text

    @pytest.mark.asyncio
    async def test_a_relation_that_grew_between_its_count_and_its_pages_is_read_again(self) -> None:
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(6)]
        warehouse = _PagingWarehouse(dataset)

        def _grow_once(fake: _PagingWarehouse) -> None:
            if fake.fingerprints == 1:
                fake.replace_rows(fake.current_rows() + [_row("s07", "2026-01")])

        warehouse.on_fingerprint = _grow_once

        rows = await _read(warehouse, page_size=2)

        assert len(rows) == 7
        assert warehouse.fingerprints == 3, "the count disagreed, so the read that moved took no second reading"

    @pytest.mark.asyncio
    async def test_a_relation_that_shrank_between_its_count_and_its_pages_is_read_again(self) -> None:
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(6)]
        warehouse = _PagingWarehouse(dataset)

        def _shrink_once(fake: _PagingWarehouse) -> None:
            if fake.fingerprints == 1:
                fake.replace_rows(fake.current_rows()[1:])

        warehouse.on_fingerprint = _shrink_once

        rows = await _read(warehouse, page_size=2)

        assert len(rows) == 5
        assert warehouse.fingerprints == 4, "the short read took a second reading, which moved: read again"

    @pytest.mark.asyncio
    async def test_a_relation_moving_on_every_read_gives_up_after_three_with_the_same_error(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(6)]
        warehouse = _PagingWarehouse(dataset)

        def _grow_every_time(fake: _PagingWarehouse) -> None:
            # after every reading: each read counts the relation, and a row lands before its pages
            fake.replace_rows(fake.current_rows() + [_row(f"t{fake.fingerprints:02d}", "2026-01")])

        warehouse.on_fingerprint = _grow_every_time
        caplog.set_level(logging.WARNING)

        with pytest.raises(IncompleteReadError, match="MORE than the count arrived"):
            await _read(warehouse, page_size=2)

        assert warehouse.fingerprints == 3, "three reads, each taking its first reading"
        assert len(warehouse.pages) >= 3 * 3
        assert "changed during every read" in caplog.text


class TestARelationReadAgainWaitsFirst:
    """sweep R26: a relation that changed while it was read is read again after a wait that doubles, so an upload in
    flight lands before the re-read instead of being met again at once."""

    @pytest.mark.asyncio
    async def test_each_re_read_follows_a_wait_doubling_from_the_first(self, monkeypatch: pytest.MonkeyPatch) -> None:
        sleeps: list[float] = []

        async def sleep(seconds: float) -> None:
            sleeps.append(seconds)

        # the re-read's wait is asyncio's sleep; nothing else this read awaits sleeps, so each call is one wait
        monkeypatch.setattr(asyncio, "sleep", sleep)
        monkeypatch.setattr(query_client, "CHANGED_READ_BACKOFF_SECONDS", 0.25, raising=False)
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(6)]
        warehouse = _PagingWarehouse(dataset)

        def _grow_every_time(fake: _PagingWarehouse) -> None:
            fake.replace_rows(fake.current_rows() + [_row(f"t{fake.fingerprints:02d}", "2026-01")])

        warehouse.on_fingerprint = _grow_every_time

        with pytest.raises(IncompleteReadError):
            await _read(warehouse, page_size=2)

        # three reads: a wait before the second and a doubled one before the third, none after the last
        assert sleeps == [0.25, 0.5]


class TestARelationThatChangedUnderTheReadIsRefused:
    """the case a row COUNT cannot see, and the reason the check is a fingerprint.

    A delete and an insert landing during the read leave the count identical. The
    rows returned are then half from before the change and half from after -- a
    state of the relation that never existed at any instant -- and a count check
    passes them as complete. `read_all` promises the whole relation, so it has to
    refuse this, and only a digest over the key can tell.
    """

    @pytest.mark.asyncio
    async def test_a_swap_that_preserves_the_row_count_is_still_refused(self) -> None:
        """
        :return: nothing
        :rtype: None
        """
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(6)]
        warehouse = _PagingWarehouse(dataset)

        def _swap_one_row_after_each_first_reading(fake: _PagingWarehouse) -> None:
            # exactly one out, exactly one in: the count is untouched, which is
            # precisely what made this invisible before. After the first reading of
            # every read, so each read again meets a relation moving under it too.
            if fake.fingerprints % 2 == 1:
                kept = [r for r in fake.current_rows() if r["jurisdiction"] != "s02"]
                swapped_in = _row(f"s9{fake.fingerprints}", "2026-01")
                fake.replace_rows(
                    kept + [swapped_in] if len(kept) < len(fake.current_rows()) else kept[1:] + [swapped_in]
                )

        warehouse.on_fingerprint = _swap_one_row_after_each_first_reading

        with pytest.raises(IncompleteReadError, match="changed while it was being read"):
            await _read(warehouse, page_size=2)

    @pytest.mark.asyncio
    async def test_the_row_count_alone_would_have_passed_that_swap(self) -> None:
        """Pins WHY the digest is load-bearing, not merely present.

        If this ever fails, the swap above stopped being count-invisible and the
        test above would pass for the wrong reason.

        :return: nothing
        :rtype: None
        """
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(6)]
        warehouse = _PagingWarehouse(dataset)
        before = await warehouse.relation_fingerprint("d", relation="r", key=_KEY)

        warehouse.replace_rows(
            [r for r in warehouse.current_rows() if r["jurisdiction"] != "s02"] + [_row("s99", "2026-01")]
        )
        after = await warehouse.relation_fingerprint("d", relation="r", key=_KEY)

        assert after.row_count == before.row_count, "the swap was supposed to preserve the count"
        assert after.digest != before.digest, "the digest was supposed to notice"

    @pytest.mark.asyncio
    async def test_a_relation_that_held_still_is_returned(self) -> None:
        """the check must not refuse an honest read; both readings agree.

        :return: nothing
        :rtype: None
        """
        dataset = [_row(f"s{i:02d}", "2026-01") for i in range(6)]
        warehouse = _PagingWarehouse(dataset)

        rows = await _read(warehouse, page_size=2)

        assert len(rows) == 6
        assert warehouse.fingerprints == 2, "one reading before the first page and one after the last"


class _FilteringWarehouse(_PagingWarehouse):
    """a warehouse holding several parts of one relation, honouring equality filters.

    Its fingerprint covers only the rows the filters keep, as a warehouse running the
    filtered statement would; its pages read the filter values off the front of the bound
    parameters, which is where ``read_all`` must put them.
    """

    def __init__(self, dataset: list[dict[str, Any]]) -> None:
        super().__init__(dataset)
        self.fingerprint_filters: list[dict[str, str]] = []

    def _kept(self, where: dict[str, str]) -> list[dict[str, Any]]:
        return [r for r in self.current_rows() if all(str(r[c]) == v for c, v in where.items())]

    async def query(
        self, datasource_name: str, query: str, *, params: list[Any] | None = None, **_: Any
    ) -> DatasourceQueryResult:
        bound = list(params or [])
        self.pages.append(query)
        self.page_params.append(bound)
        filters = {"period": bound[0]} if "period = $1" in query else {}
        candidates = self._kept(filters)
        cursor_params = bound[len(filters) :]
        if cursor_params:
            cursor = tuple(cursor_params[-len(_KEY) :])
            candidates = [r for r in candidates if tuple(r[c] for c in _KEY) > cursor]
        served = candidates[: _limit_of(query)]
        return DatasourceQueryResult(rows=served, row_count=len(served), truncated=False, correlation_id=uuid7())

    async def relation_fingerprint(
        self, datasource_name: str, *, relation: str, key: Any, where: Any = None, **_: Any
    ) -> RelationFingerprintResult:
        filters = dict(where or {})
        self.fingerprint_filters.append(filters)
        kept = self._kept(filters)
        payload = "\x1e".join("\x1f".join(str(row[c]) for c in tuple(key)) for row in kept)
        return RelationFingerprintResult(
            row_count=len(kept), digest=hashlib.sha256(payload.encode("utf-8")).hexdigest()
        )


class TestAFilteredReadIsTheWholeOfItsPart:
    """``where`` names one part of a relation; the read is complete for that part, and only it."""

    @pytest.mark.asyncio
    async def test_every_row_of_the_part_and_no_other_comes_back_across_pages(self) -> None:
        dataset = [_row(f"s{i:02d}", period) for i in range(9) for period in ("2026-01", "2026-02")]
        warehouse = _FilteringWarehouse(dataset)

        rows = await _read(warehouse, page_size=4, where={"period": "2026-02"})

        assert [r["jurisdiction"] for r in rows] == [f"s{i:02d}" for i in range(9)]
        assert {r["period"] for r in rows} == {"2026-02"}
        # both fingerprints describe the part, so the count proves THIS part complete
        assert warehouse.fingerprint_filters == [{"period": "2026-02"}, {"period": "2026-02"}]

    @pytest.mark.asyncio
    async def test_the_filter_is_bound_first_and_the_cursor_after_it(self) -> None:
        dataset = [_row(f"s{i:02d}", "2026-02") for i in range(6)]
        warehouse = _FilteringWarehouse(dataset)

        await _read(warehouse, page_size=4, where={"period": "2026-02"})

        assert warehouse.pages[0].count("$") == 1
        assert warehouse.page_params[0] == ["2026-02"]
        second, params = warehouse.pages[1], warehouse.page_params[1]
        assert "(period = $1) AND (" in second
        assert params[0] == "2026-02"
        # every placeholder names a parameter: none points past the end, none is unused
        numbers = sorted({int(n) for n in re.findall(r"\$(\d+)", second)})
        assert numbers == list(range(1, len(params) + 1))


def test_a_filter_column_that_is_not_an_identifier_is_refused() -> None:
    with pytest.raises(ValueError, match="not plain SQL identifiers"):
        RelationFingerprintRequest(relation="a.b", key_columns=["k"], where={"level; DROP TABLE x": "State"})


def test_the_equality_filter_binds_its_values() -> None:
    from threetears.datasources.drivers.sql_fragments import build_equality_filter

    assert build_equality_filter({"geo_level": "State", "kind": "x"}) == (
        " WHERE geo_level = $1 AND kind = $2",
        ["State", "x"],
    )
    assert build_equality_filter(None) == ("", [])


class _ByteCappedWarehouse(_PagingWarehouse):
    """a hub that refuses a page whose rows weigh more than one reply may carry.

    Each row's weight is its ``period``'s length here; the refusal is the hub's typed code,
    as the broker answers an oversized reply rather than leaving the caller to time out.
    """

    def __init__(self, dataset: list[dict[str, Any]], budget: int) -> None:
        super().__init__(dataset)
        self.budget = budget
        self.limits: list[int] = []

    async def query(
        self, datasource_name: str, query: str, *, params: list[Any] | None = None, **_: Any
    ) -> DatasourceQueryResult:
        page = await super().query(datasource_name, query, params=params)
        self.limits.append(_limit_of(query))
        if sum(len(r["period"]) for r in page.rows) > self.budget:
            raise DatasourceQueryError(RESULT_TOO_LARGE, "too large for one reply")
        return page


class TestAPageTooLargeForOneReplyIsReadInSmallerPages:
    @pytest.mark.asyncio
    async def test_a_heavy_stretch_shrinks_the_page_and_every_row_still_comes_back(self) -> None:
        dataset = [_row(f"s{i:02d}", "x" * (40 if i == 7 else 1)) for i in range(20)]
        warehouse = _ByteCappedWarehouse(dataset, budget=45)

        rows = await _read(warehouse, page_size=8)

        assert [r["jurisdiction"] for r in rows] == [f"s{i:02d}" for i in range(20)]
        # shrank around the heavy row, then grew back toward the asked-for size
        assert min(warehouse.limits) < 9
        assert warehouse.limits[-1] == 9

    @pytest.mark.asyncio
    async def test_a_single_row_too_large_for_a_reply_is_refused_not_looped(self) -> None:
        warehouse = _ByteCappedWarehouse([_row("s00", "x" * 50)], budget=10)
        with pytest.raises(DatasourceQueryError) as raised:
            await _read(warehouse, page_size=8)
        assert raised.value.error_code == RESULT_TOO_LARGE


class _BusCappedWarehouse(_PagingWarehouse):
    """a hub with no reply cap of its own on a bus that carries ``bus_max_payload`` bytes: a page whose rows' JSON
    weighs more is refused ``RESULT_TOO_LARGE`` (the broker's answer to a reply the bus would not carry)."""

    def __init__(self, dataset: list[dict[str, Any]], bus_max_payload: int) -> None:
        super().__init__(dataset)
        self.bus_max_payload = bus_max_payload
        self.refused = 0

    async def query(
        self, datasource_name: str, query: str, *, params: list[Any] | None = None, **_: Any
    ) -> DatasourceQueryResult:
        page = await super().query(datasource_name, query, params=params)
        if len(pydantic_core.to_json(page.rows)) > self.bus_max_payload:
            self.refused += 1
            raise DatasourceQueryError(RESULT_TOO_LARGE, "too large for one reply")
        return page


class TestAfterARefusalPagesAreSizedFromTheReplyBudget:
    """sweep R27: a refused page's warehouse work is discarded, so a read over rows that are all wide meets the refusal
    once, sizes the rest of its pages from the bytes a page weighed and the bus's budget, and the next read of the same
    relation starts at that size."""

    @staticmethod
    def _wide() -> list[dict[str, Any]]:
        # every row about 130 bytes of JSON: a 1,000-byte bus carries 7, and a page of the asked 8 (+1) never fits
        return [_row(f"s{i:02d}", "x" * 100) for i in range(40)]

    @pytest.mark.asyncio
    async def test_rows_that_are_all_wide_are_refused_once_not_on_every_regrowth(self) -> None:
        warehouse = _BusCappedWarehouse(self._wide(), bus_max_payload=1000)

        rows = await _read(warehouse, page_size=8)

        assert [r["jurisdiction"] for r in rows] == [f"s{i:02d}" for i in range(40)]
        # the old pager halved, grew back to 8, and was refused again at every regrowth
        assert warehouse.refused == 1

    @pytest.mark.asyncio
    async def test_the_next_read_of_the_relation_starts_at_the_size_that_fits(self) -> None:
        warehouse = _BusCappedWarehouse(self._wide(), bus_max_payload=1000)
        await _read(warehouse, page_size=8)
        refused_first = warehouse.refused

        rows = await _read(warehouse, page_size=8)

        assert len(rows) == 40
        assert warehouse.refused == refused_first, "the second read met the refusal the first read already sized away"
