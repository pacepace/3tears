"""A product's hooks the shared copy's tests hand its apply worker: module-level, so the worker imports them by name."""

from __future__ import annotations

import os
import time
from collections.abc import Sequence
from dataclasses import dataclass

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc

from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.shared_copy import ROWS, AppliedTables, ByCount, ChangePage, DerivedPages, LetGoRows

#: the derived table: each state's votes, from the results' parts a change leaves
TOTALS = "totals"
TOTALS_SCHEMA = pa.schema([pa.field("state", pa.string()), pa.field("votes", pa.int64())])

#: a derived table held as one part, as big as a test asks: a file no change's own tables foretell
BULK = "bulk"
BULK_SCHEMA = pa.schema([pa.field("id", pa.int64()), pa.field("value", pa.int64())])


@dataclass(frozen=True, slots=True)
class StateTotals:
    """derives each touched state's total votes from the results' parts as the change leaves them (one per state)."""

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """the totals of each results part the change leaves.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page of totals
        :rtype: Sequence[ChangePage]
        """
        parts = applied.parts.get("results", {})
        states = sorted(parts)
        votes = [pc.sum(parts[state]["votes"]).as_py() or 0 for state in states]
        rows = pa.table({"state": pa.array(states, pa.string()), "votes": pa.array(votes, pa.int64())})
        return [ChangePage(ROWS, TOTALS, rows)] if states else []


@dataclass(frozen=True, slots=True)
class TouchedTotals:
    """derives the total votes of each state the change touched (``AppliedTables.touched``) alone: one row of
    :data:`TOTALS` a touched state, every other row left as held."""

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """the totals of the touched states' results parts.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page of totals, or none
        :rtype: Sequence[ChangePage]
        """
        parts = applied.parts.get("results", {})
        states = sorted(state for state in applied.touched or () if state in parts)
        votes = [pc.sum(parts[state]["votes"]).as_py() or 0 for state in states]
        rows = pa.table({"state": pa.array(states, pa.string()), "votes": pa.array(votes, pa.int64())})
        return [ChangePage(ROWS, TOTALS, rows)] if states else []


@dataclass(frozen=True, slots=True)
class TotalsReplacedWhole:
    """:class:`StateTotals`' pages, replacing :data:`TOTALS` whole (a change may not, for a table kept across scopes)."""

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """the totals, the table replaced whole.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: the totals, whole
        :rtype: DerivedPages
        """
        return DerivedPages(pages=tuple(StateTotals().derive(applied)), whole=frozenset({TOTALS}))


#: a derived table kept across scopes: each scope's items counted in 7 buckets (``item % 7``), 357 rows for 51 scopes
COUNTS = "counts"
COUNTS_SCHEMA = pa.schema([pa.field("scope", pa.string()), pa.field("bucket", pa.int64()), pa.field("n", pa.int64())])


@dataclass(frozen=True, slots=True)
class BucketCounts:
    """derives :data:`COUNTS` rows of the (scope, bucket) keys the change's ``items`` rows name alone, counted over the
    touched scopes' rows as the change leaves them."""

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """the counts of the keys the change named.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page of counts, or none
        :rtype: Sequence[ChangePage]
        """
        changed = applied.rows.get("items")
        if changed is None or not changed.num_rows:
            return []
        held = applied.table("items", scopes=applied.touched)
        counted = (
            pa.table({"scope": held["scope"], "bucket": pc.cast(_bucket(held["item"]), pa.int64())})
            .group_by(["scope", "bucket"])
            .aggregate([([], "count_all")])
        )
        named = pc.unique(_named_bucket(changed["scope"], _bucket(changed["item"])))
        rows = counted.filter(pc.is_in(_named_bucket(counted["scope"], counted["bucket"]), value_set=named))
        return [
            ChangePage(
                ROWS,
                COUNTS,
                pa.table(
                    {"scope": rows["scope"], "bucket": rows["bucket"], "n": pc.cast(rows["count_all"], pa.int64())},
                    schema=COUNTS_SCHEMA,
                ),
            )
        ]


def _bucket(items: pa.ChunkedArray) -> pa.ChunkedArray:
    """each item's bucket: ``item % 7``."""
    return pc.subtract(items, pc.multiply(pc.divide(items, 7), 7))


def _named_bucket(scopes: pa.ChunkedArray, buckets: pa.ChunkedArray) -> pa.ChunkedArray:
    """each (scope, bucket) as one text, ``scope:bucket``."""
    return pc.binary_join_element_wise(scopes, pc.cast(buckets, pa.string()), ":")


@dataclass(frozen=True, slots=True)
class WaitFor:
    """holds each change in the apply worker until a file exists: a lane's change applying as long as a test wants.

    :ivar path: the file
    """

    path: str

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """wait for the file (60 s at most), then derive nothing.

        :param applied: what the change did (not read)
        :ptype applied: AppliedTables
        :return: no pages
        :rtype: Sequence[ChangePage]
        """
        deadline = time.monotonic() + 60
        while not os.path.exists(self.path) and time.monotonic() < deadline:
            time.sleep(0.01)
        return []


@dataclass(frozen=True, slots=True)
class DiesWhile:
    """kills the apply worker applying a change while a file exists; with ``once``, the dying worker removes it first.

    :ivar path: the file
    :ivar once: whether the first death removes the file
    """

    path: str
    once: bool

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """die while the file exists, else derive nothing.

        :param applied: what the change did (not read)
        :ptype applied: AppliedTables
        :return: no pages
        :rtype: Sequence[ChangePage]
        """
        if os.path.exists(self.path):
            if self.once:
                os.remove(self.path)
            os._exit(9)
        return []


@dataclass(frozen=True, slots=True)
class FailsWhile:
    """fails a change's apply in the worker, the worker kept, while a file exists.

    :ivar path: the file
    """

    path: str

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """raise while the file exists, else derive nothing.

        :param applied: what the change did (not read)
        :ptype applied: AppliedTables
        :return: no pages
        :rtype: Sequence[ChangePage]
        :raises RuntimeError: while the file exists
        """
        if os.path.exists(self.path):
            raise RuntimeError(f"failing while {self.path} exists")
        return []


@dataclass(frozen=True, slots=True)
class LetsGo:
    """lets go, after each change, of the rows of ``table`` equal to one of ``values`` on ``columns`` (a retention's
    let-go, named by the test).

    :ivar table: the table
    :ivar columns: the columns matched
    :ivar values: the rows let go, a tuple of values a row, in ``columns``' order
    """

    table: str
    columns: tuple[str, ...]
    values: tuple[tuple[str | int, ...], ...]

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """the rows let go, nothing derived.

        :param applied: what the change did (not read)
        :ptype applied: AppliedTables
        :return: the let-go rows
        :rtype: DerivedPages
        """
        schema = applied.schemas[self.table]
        rows = pa.table(
            {
                column: pa.array([row[at] for row in self.values], schema.field(column).type)
                for at, column in enumerate(self.columns)
            }
        )
        return DerivedPages(let_go=[LetGoRows(self.table, rows)])


@dataclass(frozen=True, slots=True)
class LetsGoWith:
    """:class:`LetsGo`, only after a change carrying rows of ``when``: a change to ``table`` itself lets nothing go,
    so the table can be left as that change wrote it.

    :ivar table: the table
    :ivar columns: the columns matched
    :ivar values: the rows let go, a tuple of values a row, in ``columns``' order
    :ivar when: the table a change must carry rows of for anything to be let go
    """

    table: str
    columns: tuple[str, ...]
    values: tuple[tuple[str | int, ...], ...]
    when: str

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """the rows let go after a change carrying ``when``'s rows; nothing otherwise.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: the let-go rows
        :rtype: DerivedPages
        """
        if self.when not in applied.rows:
            return DerivedPages()
        return LetsGo(self.table, self.columns, self.values).derive(applied)


#: the settle-inputs tests' derived tables: the rows a change deleted as they were held, and each touched state's rows
#: of an unchanged table read from the version with the change applied
GONE = "gone"
SEEN = "seen"
SEEN_SCHEMA = pa.schema([pa.field("state", pa.string()), pa.field("rows", pa.int64())])


@dataclass(frozen=True, slots=True)
class SettleInputs:
    """derives :data:`GONE` (``results``' deleted rows as the version held them, every column) and :data:`SEEN` (each
    touched state's rows of ``lookup``, a table the change did not carry, read from the applied version)."""

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """the two derived tables' pages.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: their pages
        :rtype: Sequence[ChangePage]
        """
        pages: list[ChangePage] = []
        gone = applied.deleted_rows.get("results")
        if gone is not None:
            pages.append(ChangePage(ROWS, GONE, gone))
        if applied.touched:
            lookup = applied.table("lookup", scopes=applied.touched)
            counts = lookup.group_by("state").aggregate([("state", "count")])
            rows = pa.table({"state": counts["state"], "rows": pc.cast(counts["state_count"], pa.int64())})
            pages.append(ChangePage(ROWS, SEEN, rows))
        return pages


@dataclass(frozen=True, slots=True)
class WholeTotals:
    """derives :data:`TOTALS` of each touched state on a change, and of every state at a whole settle, which also lets
    go of ``results``' rows of no votes."""

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """the touched states' totals.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page of totals
        :rtype: Sequence[ChangePage]
        """
        return [ChangePage(ROWS, TOTALS, _totals(applied.table("results", scopes=applied.touched)))]

    def derive_whole(self, applied: AppliedTables) -> DerivedPages:
        """every state's totals, and the rows of no votes let go.

        :param applied: the version read whole
        :ptype applied: AppliedTables
        :return: the totals, replacing the table whole, and the let-go
        :rtype: DerivedPages
        """
        results = applied.table("results")
        zero = results.filter(pc.equal(results["votes"], 0)).select(["state", "office_key", "candidate_id"])
        return DerivedPages(
            pages=[ChangePage(ROWS, TOTALS, _totals(results))],
            whole=frozenset({TOTALS}),
            let_go=[LetGoRows("results", zero)],
        )


def _totals(results: pa.Table) -> pa.Table:
    summed = results.group_by("state").aggregate([("votes", "sum")])
    return pa.table({"state": summed["state"], "votes": pc.cast(summed["votes_sum"], pa.int64())}, schema=TOTALS_SCHEMA)


@dataclass(frozen=True, slots=True)
class OlderThan:
    """merges a scope's single-run parts whose runs are of ``model`` and more than ``seconds`` behind its newest run,
    by the runs' times the copy's held runs give (a retention merging by age, as reports' ``LetGo`` does).

    :ivar model: the model
    :ivar seconds: the age
    """

    model: str
    seconds: float

    def due(
        self, rule: PartRule, parts: Sequence[tuple[int, int, int, str]], runs: pa.Table | None
    ) -> tuple[int, Sequence[str]] | None:
        """the old runs' parts, two at least.

        :param rule: the table's rule (not read)
        :ptype rule: PartRule
        :param parts: one scope's parts
        :ptype parts: Sequence[tuple[int, int, int, str]]
        :param runs: the scope's held runs
        :ptype runs: pa.Table | None
        :return: level 0 and the group, or None
        :rtype: tuple[int, Sequence[str]] | None
        """
        if runs is None or not runs.num_rows:
            return None
        newest = pc.max(runs["at"]).as_py()
        old = runs.filter(pc.and_(pc.equal(runs["model"], self.model), pc.less(runs["at"], newest - self.seconds)))[
            "run"
        ]
        olds = frozenset(old.to_pylist())
        group = [part for first, last, level, part in parts if level == 0 and first == last and first in olds]
        return (0, group) if len(group) >= 2 else None


def _newest_runs(runs: pa.Table) -> pa.Table:
    """each state's newest run of ``runs`` (``state``, ``run_id``): ``state``, ``newest``."""
    newest = runs.group_by("state").aggregate([("run_id", "max")])
    return pa.table({"state": newest["state"], "newest": newest["run_id_max"]})


def _older_than_newest(rows: pa.Table, newest: pa.Table) -> pa.Table:
    """``rows``' rows of a run older than their state's newest (``newest``): their key."""
    joined = rows.select(["state", "run_id", "candidate_id"]).join(newest, "state", join_type="inner")
    return joined.filter(pc.less(joined["run_id"], joined["newest"])).select(["state", "run_id", "candidate_id"])


@dataclass(frozen=True, slots=True)
class KeepsNewestRun:
    """a retention keeping each state's newest run of ``by_run`` alone: after each change every held row of an older
    run is let go (a backfill's older runs, written then let go at once)."""

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """the touched states' rows of a run older than their newest, let go.

        :param applied: what the change did, the version with it applied
        :ptype applied: AppliedTables
        :return: the let-go rows
        :rtype: DerivedPages
        """
        held = applied.table("by_run", scopes=applied.touched)
        gone = _older_than_newest(held, _newest_runs(held))
        return DerivedPages(let_go=[LetGoRows("by_run", gone)] if gone.num_rows else [])


@dataclass(frozen=True, slots=True)
class LeavesOutOlderRuns:
    """:class:`KeepsNewestRun`, naming before the write the change's own rows it would let go at once
    (``LeaveOutHooks``): a run older than its state's newest, held or written."""

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """as :class:`KeepsNewestRun`.

        :param applied: what the change did, the version with it applied
        :ptype applied: AppliedTables
        :return: the let-go rows
        :rtype: DerivedPages
        """
        return KeepsNewestRun().derive(applied)

    def leave_out(self, change: AppliedTables) -> Sequence[LetGoRows]:
        """the change's rows of a run older than their state's newest, held before it or written by it.

        :param change: the change, and the version before it
        :ptype change: AppliedTables
        :return: the rows left out, by key
        :rtype: Sequence[LetGoRows]
        """
        rows = change.rows.get("by_run")
        if rows is None or not rows.num_rows:
            return []
        held = change.table("by_run", scopes=change.touched).select(["state", "run_id"])
        newest = _newest_runs(pa.concat_tables([held, rows.select(["state", "run_id"]).cast(held.schema)]))
        out = _older_than_newest(rows, newest)
        return [LetGoRows("by_run", out)] if out.num_rows else []


@dataclass(frozen=True, slots=True)
class WaitThenBulk:
    """holds each change in the apply worker until a file exists (:class:`WaitFor`), then derives ``rows`` rows of
    :data:`BULK` (16 bytes each): one part bigger than the change's own tables say its result needs.

    :ivar path: the file
    :ivar rows: the derived rows
    """

    path: str
    rows: int

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """wait for the file, then derive the bulk table's rows.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page of :data:`BULK`
        :rtype: Sequence[ChangePage]
        """
        WaitFor(self.path).derive(applied)
        ids = pa.array(np.arange(self.rows, dtype=np.int64))
        return [ChangePage(ROWS, BULK, pa.table({"id": ids, "value": ids}, schema=BULK_SCHEMA))]


#: the follower's whole-settle test's derived table: each state's votes in the followed ``votes`` table, and ``how``
#: they were derived (``change`` by a change's ``derive``, ``whole`` by the whole settle's ``derive_whole``)
VOTE_TOTALS = "vote_totals"
VOTE_TOTALS_SCHEMA = pa.schema(
    [pa.field("state", pa.string()), pa.field("votes", pa.int64()), pa.field("how", pa.string())]
)


def _vote_totals(votes: pa.Table, how: str) -> pa.Table:
    summed = votes.group_by("state").aggregate([("votes", "sum")])
    return pa.table(
        {
            "state": summed["state"],
            "votes": pc.cast(summed["votes_sum"], pa.int64()),
            "how": pa.array([how] * summed.num_rows, pa.string()),
        },
        schema=VOTE_TOTALS_SCHEMA,
    )


@dataclass(frozen=True, slots=True)
class VoteTotals:
    """derives :data:`VOTE_TOTALS` from the followed ``votes`` table: the changed states' totals marked ``change`` on a
    change, and every state's marked ``whole`` at a whole settle (a ``WholeHooks``)."""

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """the totals of the states the change wrote or deleted, read from the applied version.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page of totals, or none
        :rtype: Sequence[ChangePage]
        """
        rows = applied.rows.get("votes")
        deleted = applied.deleted.get("votes")
        states = set(rows["state"].to_pylist()) if rows is not None else set()
        states |= set(deleted["state"].to_pylist()) if deleted is not None else set()
        if not states:
            return []
        votes = applied.table("votes")
        votes = votes.filter(pc.is_in(votes["state"], value_set=pa.array(sorted(states), pa.string())))
        return [ChangePage(ROWS, VOTE_TOTALS, _vote_totals(votes, "change"))]

    def derive_whole(self, applied: AppliedTables) -> DerivedPages:
        """every state's totals, replacing the table whole.

        :param applied: the version read whole
        :ptype applied: AppliedTables
        :return: the totals
        :rtype: DerivedPages
        """
        totals = _vote_totals(applied.table("votes"), "whole")
        return DerivedPages(pages=[ChangePage(ROWS, VOTE_TOTALS, totals)], whole=frozenset({VOTE_TOTALS}))


#: the change-cost test's derived table kept across scopes (``test_kept_across_scopes_change_cost``): each followed
#: ``votes`` row as a change wrote it, so each state holds its own few rows of it, as reports'
#: ``lsf_model_state_finish`` holds a state's models x long tables
MIRRORED = "mirrored_votes"
MIRRORED_SCHEMA = pa.schema(
    [pa.field("state", pa.string()), pa.field("geo_id", pa.int64()), pa.field("votes", pa.int64())]
)


@dataclass(frozen=True, slots=True)
class MirroredVotes:
    """derives :data:`MIRRORED` from the followed ``votes`` table's change alone: the rows the change wrote, by key,
    no held row read."""

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """the change's own rows of ``votes``, as :data:`MIRRORED`'s.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page, or none
        :rtype: Sequence[ChangePage]
        """
        rows = applied.rows.get("votes")
        pages: list[ChangePage] = []
        if rows is not None and rows.num_rows:
            pages.append(ChangePage(ROWS, MIRRORED, rows.select(MIRRORED_SCHEMA.names).cast(MIRRORED_SCHEMA)))
        return pages


@dataclass(frozen=True, slots=True)
class TotalsOf:
    """:class:`VoteTotals` over another followed table, ``source``: its changed states' totals marked ``change`` on a
    change, every state's marked ``whole`` at a whole settle.

    :ivar source: the followed table the totals are derived from
    """

    source: str

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """the totals of the states the change wrote or deleted of ``source``.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page of totals, or none
        :rtype: Sequence[ChangePage]
        """
        rows = applied.rows.get(self.source)
        deleted = applied.deleted.get(self.source)
        states = set(rows["state"].to_pylist()) if rows is not None else set()
        states |= set(deleted["state"].to_pylist()) if deleted is not None else set()
        if not states:
            return []
        votes = applied.table(self.source)
        votes = votes.filter(pc.is_in(votes["state"], value_set=pa.array(sorted(states), pa.string())))
        return [ChangePage(ROWS, VOTE_TOTALS, _vote_totals(votes, "change"))]

    def derive_whole(self, applied: AppliedTables) -> DerivedPages:
        """every state's totals of ``source``, replacing the table whole.

        :param applied: the version read whole
        :ptype applied: AppliedTables
        :return: the totals
        :rtype: DerivedPages
        """
        totals = _vote_totals(applied.table(self.source), "whole")
        return DerivedPages(pages=[ChangePage(ROWS, VOTE_TOTALS, totals)], whole=frozenset({VOTE_TOTALS}))


#: the lane's whole-settle test's derived table, per run (``PartRule.run_column``): each results state's runs
RUNS = "runs"
RUNS_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("run_id", pa.int64()),
        pa.field("candidate_id", pa.int64()),
        pa.field("votes", pa.int64()),
    ]
)


@dataclass(frozen=True, slots=True)
class WholeRuns:
    """derives nothing on a change, and at a whole settle :data:`RUNS`' runs ``1..runs`` of every state ``source``
    holds, replacing the table whole (a ``WholeHooks``): parts of a per-run table, so the settle makes a tier merge
    due (``ApplyLane``'s merges)."""

    source: str = "votes"
    runs: int = 2
    #: each state's rows a run
    rows: int = 20

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """nothing: the runs are the whole settle's.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: no pages
        :rtype: Sequence[ChangePage]
        """
        return []

    def derive_whole(self, applied: AppliedTables) -> DerivedPages:
        """every state's runs.

        :param applied: the version read whole
        :ptype applied: AppliedTables
        :return: the runs, replacing the table whole
        :rtype: DerivedPages
        """
        states = sorted(set(applied.table(self.source)["state"].to_pylist()))
        pages = [
            ChangePage(
                ROWS,
                RUNS,
                pa.table(
                    {
                        "state": pa.array([state] * self.rows, pa.string()),
                        "run_id": pa.array([run] * self.rows, pa.int64()),
                        "candidate_id": pa.array(np.arange(self.rows), pa.int64()),
                        "votes": pa.array(np.full(self.rows, run), pa.int64()),
                    },
                    schema=RUNS_SCHEMA,
                ),
            )
            for state in states
            for run in range(1, self.runs + 1)
        ]
        return DerivedPages(pages=pages, whole=frozenset({RUNS}))


@dataclass(frozen=True, slots=True)
class MergesNone:
    """merges no tier: a policy keeping every run a part of its own (reports' merge by age, for the runs inside its
    window), so only the copy's tier bound holds a scope's parts."""

    def due(
        self, rule: PartRule, parts: Sequence[tuple[int, int, int, str]], runs: pa.Table | None
    ) -> tuple[int, Sequence[str]] | None:
        """none.

        :param rule: the table's rule (not read)
        :ptype rule: PartRule
        :param parts: one scope's parts (not read)
        :ptype parts: Sequence[tuple[int, int, int, str]]
        :param runs: the scope's held runs (not read)
        :ptype runs: pa.Table | None
        :return: None
        :rtype: None
        """
        return None


#: what the hooks heard of the last change to ``items`` (:class:`HeardRows`): its upserted rows, and its touched scopes
HEARD = "heard"
HEARD_SCHEMA = pa.schema(
    [
        pa.field("scope", pa.string()),
        pa.field("item", pa.int64()),
        pa.field("n", pa.int64()),
        pa.field("epoch", pa.int64()),
    ]
)
HEARD_TOUCHED = "heard_touched"
HEARD_TOUCHED_SCHEMA = pa.schema([pa.field("scope", pa.string())])
#: the ``items`` rows the last change deleted, as the hooks heard them (``AppliedTables.deleted_rows``)
HEARD_GONE = "heard_gone"
HEARD_GONE_SCHEMA = pa.schema([pa.field("scope", pa.string()), pa.field("item", pa.int64())])


@dataclass(frozen=True, slots=True)
class HeardRows:
    """derives :data:`HEARD` (the ``items`` rows the change upserted, as the hooks hear them), :data:`HEARD_TOUCHED`
    (the scopes it touched) and :data:`HEARD_GONE` (the rows it deleted), each replaced whole by every change: what
    the last change told the hooks."""

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """the rows and scopes the change reported.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: both tables, whole
        :rtype: DerivedPages
        """
        rows = applied.rows.get("items", HEARD_SCHEMA.empty_table())
        if "epoch" not in rows.column_names:
            rows = rows.append_column("epoch", pa.nulls(rows.num_rows, pa.int64()))
        heard = rows.select(HEARD_SCHEMA.names).cast(HEARD_SCHEMA)
        touched = pa.table({"scope": pa.array(sorted(applied.touched or ()), pa.string())}, schema=HEARD_TOUCHED_SCHEMA)
        gone = applied.deleted_rows.get("items", HEARD_GONE_SCHEMA.empty_table())
        gone = gone.select(HEARD_GONE_SCHEMA.names).cast(HEARD_GONE_SCHEMA)
        return DerivedPages(
            pages=(
                ChangePage(ROWS, HEARD, heard),
                ChangePage(ROWS, HEARD_TOUCHED, touched),
                ChangePage(ROWS, HEARD_GONE, gone),
            ),
            whole=frozenset({HEARD, HEARD_TOUCHED, HEARD_GONE}),
        )


#: every table and scope a change told the hooks of (:class:`HeardTables`): where it was named, and the name
HEARD_TABLES = "heard_tables"
HEARD_TABLES_SCHEMA = pa.schema([pa.field("where", pa.string()), pa.field("name", pa.string())])


@dataclass(frozen=True, slots=True)
class HeardTables:
    """derives :data:`HEARD_TABLES`, replaced whole by every change: each table the change named to the hooks in any
    of :class:`AppliedTables`' fields, and each scope it named in ``touched``."""

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """every name the change told the hooks.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: the table, whole
        :rtype: DerivedPages
        """
        named = [
            ("rows", applied.rows),
            ("deleted", applied.deleted),
            ("parts", applied.parts),
            ("deleted_rows", applied.deleted_rows),
            ("replaced_rows", applied.replaced_rows),
            ("whole", applied.whole),
            ("reloaded", applied.reloaded),
            ("rules", applied.rules),
            ("schemas", applied.schemas),
            ("touched", applied.touched or ()),
        ]
        pairs = [(where, name) for where, names in named for name in sorted(names) if name != HEARD_TABLES]
        heard = pa.table(
            {"where": [where for where, _ in pairs], "name": [name for _, name in pairs]}, schema=HEARD_TABLES_SCHEMA
        )
        return DerivedPages(pages=(ChangePage(ROWS, HEARD_TABLES, heard),), whole=frozenset({HEARD_TABLES}))


#: the start-from-the-volume settle test's derived table: each followed table's rows a state, and ``how`` they were
#: derived (``change`` by a change's ``derive``, ``whole`` by the whole settle's ``derive_whole``)
TABLE_ROWS = "table_rows"
TABLE_ROWS_SCHEMA = pa.schema(
    [
        pa.field("state", pa.string()),
        pa.field("source", pa.string()),
        pa.field("rows", pa.int64()),
        pa.field("how", pa.string()),
    ]
)


def _table_rows(applied: AppliedTables, sources: Sequence[str], how: str) -> pa.Table:
    pieces = []
    for source in sources:
        counted = applied.table(source).group_by("state").aggregate([("state", "count")])
        pieces.append(
            pa.table(
                {
                    "state": counted["state"],
                    "source": pa.array([source] * counted.num_rows, pa.string()),
                    "rows": pc.cast(counted["state_count"], pa.int64()),
                    "how": pa.array([how] * counted.num_rows, pa.string()),
                },
                schema=TABLE_ROWS_SCHEMA,
            )
        )
    return pa.concat_tables(pieces) if pieces else TABLE_ROWS_SCHEMA.empty_table()


@dataclass(frozen=True, slots=True)
class CountedTableRows:
    """derives :data:`TABLE_ROWS` from ``sources`` (a ``WholeHooks``), and appends a line to the file ``path`` at each
    run: ``derive`` at a change's settle, ``whole`` at the whole settle. The apply worker runs the hooks in its own
    process, so the file is how a test counts them.

    :ivar path: the file each run appends its line to
    :ivar sources: the followed tables counted
    """

    path: str
    sources: tuple[str, ...]

    def _said(self, what: str) -> None:
        with open(self.path, "a", encoding="utf-8") as said:
            said.write(f"{what}\n")

    def derive(self, applied: AppliedTables) -> Sequence[ChangePage]:
        """every source's rows a state, marked ``change``; the run counted.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: one rows page
        :rtype: Sequence[ChangePage]
        """
        self._said("derive")
        return [ChangePage(ROWS, TABLE_ROWS, _table_rows(applied, self.sources, "change"))]

    def derive_whole(self, applied: AppliedTables) -> DerivedPages:
        """every source's rows a state, marked ``whole``, replacing the table whole; the run counted.

        :param applied: the version read whole
        :ptype applied: AppliedTables
        :return: the rows, replacing the table whole
        :rtype: DerivedPages
        """
        self._said("whole")
        return DerivedPages(
            pages=[ChangePage(ROWS, TABLE_ROWS, _table_rows(applied, self.sources, "whole"))],
            whole=frozenset({TABLE_ROWS}),
        )


#: :class:`ThinsSettledRuns`' derived table: a row a (state, run) of its source, the run's rows
SETTLED_RUNS = pa.schema([pa.field("state", pa.string()), pa.field("run_id", pa.int64()), pa.field("rows", pa.int64())])


@dataclass(frozen=True, slots=True)
class ThinsSettledRuns:
    """derives, from each change's rows of ``source``, a row a (state, run) into ``table`` (a derived per-run table,
    as reports' ``lsf_settle_runs``); and when a change's rows of ``source`` hold run ``at``, lets go of ``thin``'s
    runs of ``table`` in the touched states, found by :meth:`AppliedTables.table`'s ``runs`` (a thinning step).

    :ivar source: the table whose changes are settled
    :ivar table: the derived table (:data:`SETTLED_RUNS`)
    :ivar thin: the runs let go
    :ivar at: the run whose arrival lets them go
    """

    source: str
    table: str
    thin: tuple[int, ...]
    at: int

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """the change's runs settled, and the thinned runs let go.

        :param applied: what the change did, the version with it applied
        :ptype applied: AppliedTables
        :return: the derived pages and the let-go rows
        :rtype: DerivedPages
        """
        rows = applied.rows.get(self.source)
        if rows is None or not rows.num_rows:
            return DerivedPages()
        counted = rows.group_by(["state", "run_id"]).aggregate([("run_id", "count")])
        settled = pa.table(
            {"state": counted["state"], "run_id": counted["run_id"], "rows": counted["run_id_count"]},
            schema=SETTLED_RUNS,
        )
        let_go: list[LetGoRows] = []
        if pc.any(pc.equal(rows["run_id"], self.at)).as_py():
            held = applied.table(self.table, scopes=applied.touched, runs=pa.array(self.thin, pa.int64()))
            if held.num_rows:
                let_go.append(LetGoRows(self.table, held.select(["state", "run_id"])))
        return DerivedPages(pages=[ChangePage(ROWS, self.table, settled)], let_go=let_go)


#: the ``items`` rows the last change's writes replaced, as the hooks heard them (``AppliedTables.replaced_rows``)
HEARD_OVER = "heard_over"


def _with_epoch(rows: pa.Table) -> pa.Table:
    """``items`` rows in :data:`HEARD_SCHEMA`, a null epoch where the table holds none."""
    if "epoch" not in rows.column_names:
        rows = rows.append_column("epoch", pa.nulls(rows.num_rows, pa.int64()))
    return rows.select(HEARD_SCHEMA.names).cast(HEARD_SCHEMA)


@dataclass(frozen=True, slots=True)
class HeardReplaced:
    """derives :data:`HEARD_OVER` (the ``items`` rows the change's writes replaced, as the version held them) and
    :data:`HEARD_GONE` (the rows it deleted), each replaced whole by every change, and hands back named counts of what
    it heard (``DerivedPages.counts``): ``heard_rows`` (rows upserted), ``heard_over_rows`` and ``heard_changes``."""

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """the rows the change wrote over and deleted, and counts of them.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: both tables, whole, and the counts
        :rtype: DerivedPages
        """
        over = _with_epoch(applied.replaced_rows.get("items", HEARD_SCHEMA.empty_table()))
        gone = applied.deleted_rows.get("items", HEARD_GONE_SCHEMA.empty_table())
        gone = gone.select(HEARD_GONE_SCHEMA.names).cast(HEARD_GONE_SCHEMA)
        upserted = applied.rows.get("items")
        return DerivedPages(
            pages=(ChangePage(ROWS, HEARD_OVER, over), ChangePage(ROWS, HEARD_GONE, gone)),
            whole=frozenset({HEARD_OVER, HEARD_GONE}),
            counts={
                "heard_rows": 0 if upserted is None else upserted.num_rows,
                "heard_over_rows": over.num_rows,
                "heard_changes": 1,
            },
        )


#: the ``items`` rows each change upserted, written again by key into a derived table: a derived page over held rows
ECHO = "echo"


@dataclass(frozen=True, slots=True)
class HeardAndEchoed:
    """:class:`HeardReplaced`, and the change's ``items`` rows written again by key into :data:`ECHO` (not whole): from
    the second change on, a derived page that writes over the derived table's held rows."""

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """what :class:`HeardReplaced` derives, and the echo.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: the heard tables, whole, and the echo's rows page
        :rtype: DerivedPages
        """
        heard = HeardReplaced().derive(applied)
        upserted = _with_epoch(applied.rows.get("items", HEARD_SCHEMA.empty_table()))
        return DerivedPages(pages=(*heard.pages, ChangePage(ROWS, ECHO, upserted)), whole=heard.whole)

    def derive_whole(self, applied: AppliedTables) -> DerivedPages:
        """every ``items`` row echoed by key, over the echo rows held.

        :param applied: the current version, read whole
        :ptype applied: AppliedTables
        :return: the echo's rows page
        :rtype: DerivedPages
        """
        return DerivedPages(pages=(ChangePage(ROWS, ECHO, _with_epoch(applied.table("items"))),))


@dataclass(frozen=True, slots=True)
class LeavesOutHeard:
    """:class:`HeardReplaced`, leaving the change's own ``items`` rows of ``left`` ((scope, item) pairs) out of the
    write (``LeaveOutHooks``) when written with a negative ``n`` (so a first load of them lands)."""

    left: tuple[tuple[str, int], ...]

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """what :class:`HeardReplaced` derives.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: the heard tables, whole
        :rtype: DerivedPages
        """
        return HeardReplaced().derive(applied)

    def leave_out(self, change: AppliedTables) -> Sequence[LetGoRows]:
        """the rows of ``left`` written with a negative ``n``, never written.

        :param change: the change settled
        :ptype change: AppliedTables
        :return: ``items``' rows left out, by key
        :rtype: Sequence[LetGoRows]
        """
        rows = change.rows.get("items")
        if rows is None:
            return []
        keys = pa.table(
            {
                "scope": pa.array([scope for scope, _ in self.left], pa.string()),
                "item": pa.array([item for _, item in self.left], pa.int64()),
            }
        )
        negative = rows.filter(pc.less(rows["n"], 0)).select(["scope", "item"])
        return [LetGoRows("items", negative.join(keys, keys=["scope", "item"], join_type="inner"))]


@dataclass(frozen=True, slots=True)
class CountsOnly:
    """derives nothing and hands back ``counts`` as given (a whole settle's too, ``derive_whole``), letting go of the
    ``items`` rows of ``let_go`` ((scope, item) pairs) after each change."""

    counts: tuple[tuple[str, int], ...]
    let_go: tuple[tuple[str, int], ...] = ()

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """the counts, and the let-go.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: no pages, the counts
        :rtype: DerivedPages
        """
        gone: tuple[LetGoRows, ...] = ()
        if self.let_go:
            keys = pa.table(
                {
                    "scope": pa.array([scope for scope, _ in self.let_go], pa.string()),
                    "item": pa.array([item for _, item in self.let_go], pa.int64()),
                }
            )
            gone = (LetGoRows("items", keys),)
        return DerivedPages(counts=dict(self.counts), let_go=gone)

    def derive_whole(self, applied: AppliedTables) -> DerivedPages:
        """the counts alone, of a whole settle.

        :param applied: the current version, read whole
        :ptype applied: AppliedTables
        :return: no pages, the counts
        :rtype: DerivedPages
        """
        return DerivedPages(counts=dict(self.counts))


@dataclass(frozen=True, slots=True)
class CountsByItems:
    """derives nothing and hands back one count a written ``items`` item, named by it (``c<item>``): a hook whose
    names grow with the rows it sees."""

    def derive(self, applied: AppliedTables) -> DerivedPages:
        """a count named by each item written.

        :param applied: what the change did
        :ptype applied: AppliedTables
        :return: no pages, the counts
        :rtype: DerivedPages
        """
        rows = applied.rows.get("items")
        items = [] if rows is None else rows["item"].to_pylist()
        return DerivedPages(counts={f"c{item}": 1 for item in items})


@dataclass(frozen=True, slots=True)
class MergesWhile:
    """a merge policy merging by count (``ByCount``) that, while a file exists, fails in the worker (``fail``) or holds
    the merge there until the file is gone (60 s at most): a merge round failing, or running as long as a test wants.

    :ivar path: the file
    :ivar fail: fail, rather than hold
    """

    path: str
    fail: bool = False

    def due(
        self, rule: PartRule, parts: Sequence[tuple[int, int, int, str]], runs: pa.Table | None
    ) -> tuple[int, Sequence[str]] | None:
        """``ByCount``'s merge due, failing or held while the file exists.

        :param rule: the table's rule
        :ptype rule: PartRule
        :param parts: one scope's parts, by first run
        :ptype parts: Sequence[tuple[int, int, int, str]]
        :param runs: the scope's held runs (not read)
        :ptype runs: pa.Table | None
        :return: the level and the group, or None
        :rtype: tuple[int, Sequence[str]] | None
        :raises RuntimeError: while the file exists, with ``fail``
        """
        if self.fail and os.path.exists(self.path):
            raise RuntimeError(f"a merge failing while {self.path} exists")
        deadline = time.monotonic() + 60
        while not self.fail and os.path.exists(self.path) and time.monotonic() < deadline:
            time.sleep(0.01)
        return ByCount().due(rule, parts, runs)


@dataclass(frozen=True, slots=True)
class RecordsRuns:
    """a merge policy merging by count (``ByCount``) that appends, a line a scope it is asked about, the held runs'
    rows it was handed for that scope (0 for none): which scopes a round looked at, and the runs' times it saw.

    :ivar path: the file appended to
    """

    path: str

    def due(
        self, rule: PartRule, parts: Sequence[tuple[int, int, int, str]], runs: pa.Table | None
    ) -> tuple[int, Sequence[str]] | None:
        """``ByCount``'s merge due, the scope's runs' rows recorded.

        :param rule: the table's rule
        :ptype rule: PartRule
        :param parts: one scope's parts, by first run
        :ptype parts: Sequence[tuple[int, int, int, str]]
        :param runs: the scope's held runs
        :ptype runs: pa.Table | None
        :return: the level and the group, or None
        :rtype: tuple[int, Sequence[str]] | None
        """
        with open(self.path, "a", encoding="utf-8") as recorded:
            recorded.write(f"{rule.table} {0 if runs is None else runs.num_rows}\n")
        return ByCount().due(rule, parts, runs)
