"""The parts a copied table is held in: one per value of its declared scope column, at every size; one for a table
with no scope column.

**Why parts.** A copy publishes each version of a table as files, and a change rewrites the files its rows land in
and links every other from the version before. Cut by the scope its table already declares (``delta_state_scope``,
the copy's :attr:`~threetears.core.collections.copy_follower.FollowedTable.scope`: the state, for reports), a change
to one state rewrites that state's rows, not the table's.

**At every size** (Pace, 2026-11-29). A scoped table under a size floor was held whole, so one state's change rewrote
every state's rows of it: on election night's hot path, the copy's one serial apply worker, every small table and
every table the copy derives was rewritten whole a change (reports' change-cost test: 17k rows of a one-state AP
upload, 8,765 of them a 442-row state's geography; ~170k for one 87-row LSF run). A table is now cut by its scope
from its first row, never held whole and re-cut as it grows, so a change costs its scopes' rows at every size. What
the floor bought (``scripts/measure-copy-part-floor.py``, 2026-11-25): a read of a table as 51 chunks is 0.9-1.9 ms
slower than as one, flat with size, against a rebuild of a whole small table per change. The apply worker is the
one every page waits on; the reads spread over the query workers.

**A per-run table's tiers start at a floor** (Pace, 2026-11-29). A per-run table (``PartRule.run_column``) holding
:data:`TIER_FLOOR_BYTES` or more is cut by scope and run, in tiers; under it, a part per scope, all its runs in it.
WHY: cut in tiers at every size, reports' change-cost night (49 states, 2026-11-28) held ~1,200 files a per-run LSF
table and ~9,600 a version, and its replica started in 357-443 s against ~79 s; a part a state is the unit a change
costs (Pace), and a small table's state part is small. A table crossing the floor is cut in tiers from the next change
to it (``shared_copy.SharedCopyBackend``'s ``declared``), once, and stays tiered down to half the floor.

**A scope's tiers are bounded** (Pace, 2026-11-29), whatever the copy's merge policy: :data:`TIER_LIMIT` at most. A
whole change (a start, a reload) lands a scope in what its policy's merges leave, or, where they would leave
:data:`TIER_MERGE_AT` or more, in tiers of about :data:`TIER_BYTES`, :data:`TIER_TARGET` at most; a change lands a
scope's new runs in one part of their own (one a gap between its held tiers, never one a run), or, at the limit, in
its newest tier; and the copy's own merge (``shared_copy``'s, on its clock, never a change's apply) brings a scope at
:data:`TIER_MERGE_AT` back to :data:`TIER_TARGET`. WHY: bounded by its policy alone, a scope held a part a run where
the policy merged none: election night's 2,009 LSF runs were 34,154 files of one table.

**A key without the scope column.** A table keyed without its scope column (a result row keyed by its race) names,
for a deleted key, no row that says its part. Such a table declares a locator: a key column naming one scope value
(the race names one state). :class:`Locator` holds each locator value's part, from the rows the copy held, and
:func:`parts_of_keys` finds each key's part through it, never by a scan of the parts.

**A part's name** is its scope value's text when that is a plain store name (:func:`part_name`), else the value
escaped (``e.`` and each other byte as ``.XX``), or for a value too long even so a hash of it (``h.``): any scope
value names a part the store takes, and a part's name gives its value back (:func:`scope_of_part`; a hashed one's
value is its rows' scope column).

**Small scopes may be packed** (``design-copy-worker-backend.md``, decision 2b), by a copy that asks for it
(``shared_copy.SharedCopyBackend``'s ``pack_below``, where the size and its measure are; none by default): a split
table's scope values holding under it then share a pack (:func:`pack_name`), filled to :data:`PACK_TARGET_BYTES`, so a version
holds fewer files. A change to one packed scope rewrites its whole pack, every other scope of it with it, so a copy
whose changes must cost their own scopes' rows (reports') packs none. The shared copy (``shared_copy``) cuts, routes
and merges the packs; a scope value is in one pack or in parts of its own, never both.

**Arrow end to end.** Rows are split by one sort and one run-end encoding of the scope column, each part a slice of
the sorted rows; a locator is a two-column Arrow table, matched by Arrow's hash kernels (``index_in``, ``is_in``),
never Acero (``tests/enforcement/test_no_acero_tables.py``). Python objects here are one a table or one a part, never
one a row or a key.
"""

from __future__ import annotations

import hashlib
import json
import re
from collections.abc import Collection, Mapping, Sequence
from dataclasses import dataclass, field
from typing import Final, Protocol

import numpy as np
import pyarrow as pa
import pyarrow.compute as pc
import pyarrow.ipc as ipc

from threetears.core.arrow_keys import greatest_rows, instant_seconds
from threetears.core.frozen_state import EMPTY, frozen

# the run list's one key, schema and reader live with the mappings that decode it (core never imports collections);
# re-exported here, where the lists are built and written
from threetears.core.shared_arrow import RUN_LIST_KEY, RUN_LIST_SCHEMA, TablePartNames, run_list_of

__all__ = [
    "DeclaredTable",
    "LOCATED_PREFIX",
    "PACKED_PREFIX",
    "RULE_METADATA",
    "TableShape",
    "PACK_TARGET_BYTES",
    "RUN_LIST_KEY",
    "RUN_LIST_SCHEMA",
    "ScopesUnknown",
    "TIER_BYTES",
    "TIER_FLOOR_BYTES",
    "TIER_LIMIT",
    "TIER_MERGE_AT",
    "TIER_TARGET",
    "WHOLE_PART",
    "is_pack",
    "newest_runs",
    "pack_name",
    "Locator",
    "PartDeclaration",
    "PartRule",
    "part_rules",
    "part_name",
    "part_scope",
    "parts_by_scope",
    "parts_of_keys",
    "recorded_rule_of",
    "run_list",
    "run_list_of",
    "scope_of_part",
    "scopes_held",
    "shape_mismatch",
    "tier_of",
    "tier_part",
    "tier_scope",
    "united_run_lists",
    "with_run_list",
]


def newest_runs(rows: pa.Table, key: Sequence[str], run: str, at: pa.Array, newest_by: Sequence[str] = ()) -> pa.Array:
    """the runs of a per-run table's rows that hold some group's newest row: a group is a key without its run column
    and with ``newest_by``'s columns (each value of them keeps its own newest run), its newest the rows of its latest
    ``at``, ties all newest. The runs flagged hold every group's newest row: what a reader of each group's newest sees
    in full, so a start serves them first and back fills the rest (``volume_fulls.VolumeFulls.stage``).

    **Why ``newest_by``.** A reader may take the newest run per more than the key: the reports' long LSF tables keep each
    race's newest run of each model (their ``newest_by``, office and model). Two models' runs share a race's keys, so
    by the key alone only the later model's run is newest and the other's would arrive in the back fill, its race served
    partial meanwhile.

    :param rows: the rows; they hold the key's, the run's and ``newest_by``'s columns
    :ptype rows: pyarrow.Table
    :param key: the table's key columns
    :ptype key: Sequence[str]
    :param run: its run column (a key column)
    :ptype run: str
    :param at: each row's run time, as numbers (seconds); null is never newest unless all are
    :ptype at: pyarrow.Array
    :param newest_by: columns besides the key each value of which keeps its own newest run
    :ptype newest_by: Sequence[str]
    :return: the distinct runs, in no order
    :rtype: pyarrow.Array
    """
    group = [column for column in key if column != run]
    group += [column for column in newest_by if column not in group and column != run]
    runs = rows.column(run).combine_chunks()
    if group:
        # each group's rows of its greatest ``at`` by key codes (Arrow's hash kernels), never an Acero ``group_by``
        # and ``join``: a plan run can answer a null table that segfaults on first use (threetears.core.arrow_keys)
        holding = runs.take(pa.array(greatest_rows(rows, group, at)))
    else:
        holding = runs.filter(pc.equal(at, pc.max(at)))
    distinct: pa.Array = pc.unique(holding)
    return distinct


def _by_run(runs: np.ndarray, rows: np.ndarray, at: np.ndarray) -> pa.Table:
    """each distinct run of ``runs`` once, by run: its ``rows`` summed and its ``at`` the greatest (one sort and
    NumPy's ``reduceat``, never an Acero ``group_by``: ``threetears.core.arrow_keys``).

    :param runs: each entry's run
    :ptype runs: numpy.ndarray
    :param rows: each entry's rows
    :ptype rows: numpy.ndarray
    :param at: each entry's time; ``fmax`` passes over a NaN, as ``part_runs_job``'s does
    :ptype at: numpy.ndarray
    :return: the run list (:data:`RUN_LIST_SCHEMA`)
    :rtype: pyarrow.Table
    """
    if not len(runs):
        return RUN_LIST_SCHEMA.empty_table()
    order = np.argsort(runs, kind="stable")
    ordered = runs[order]
    distinct, starts = np.unique(ordered, return_index=True)
    return pa.table(
        {
            "run": pa.array(distinct, pa.int64()),
            "rows": pa.array(np.add.reduceat(rows[order], starts), pa.int64()),
            "at": pa.array(np.fmax.reduceat(at[order], starts), pa.float64()),
        },
        schema=RUN_LIST_SCHEMA,
    )


def run_list(rows: pa.Table, run_column: str, time_column: str | None) -> pa.Table:
    """the run list of a per-run part holding ``rows``: each run once, by run, with its rows and its newest time.
    Arrow and NumPy, one value a run at most, never a Python object a row or a run.

    :param rows: the part's rows (its run column and its time column at least)
    :ptype rows: pyarrow.Table
    :param run_column: the table's run column (an integer key column)
    :ptype run_column: str
    :param time_column: its column of the run's time (``arrow_keys.instant_seconds`` reads it); None for a table with
        none: every run's time is then ``-inf``
    :ptype time_column: str | None
    :return: the run list (:data:`RUN_LIST_SCHEMA`)
    :rtype: pyarrow.Table
    :raises ValueError: when a row holds no run
    """
    runs = rows.column(run_column).combine_chunks()
    if runs.null_count:
        raise ValueError(f"{runs.null_count} rows hold no {run_column}, so no run")
    numbers = np.asarray(pc.cast(runs, pa.int64()).to_numpy(zero_copy_only=False), dtype=np.int64)
    if time_column is None:
        at = np.full(len(numbers), -np.inf)
    else:
        seconds = pc.fill_null(instant_seconds(rows.column(time_column)), -np.inf)
        at = np.asarray(seconds.to_numpy(zero_copy_only=False), dtype=np.float64)
    return _by_run(numbers, np.ones(len(numbers), dtype=np.int64), at)


def united_run_lists(lists: Sequence[pa.Table]) -> pa.Table:
    """one run list of several parts' (a merge's inputs, say): each run once, by run, its rows the parts' sum and its
    time the newest of theirs. A run held in two parts (``design-copy-writes-only-what-changed.md`` 2.3) counts the
    rows of both.

    :param lists: the run lists (:data:`RUN_LIST_SCHEMA`)
    :ptype lists: Sequence[pyarrow.Table]
    :return: their union (:data:`RUN_LIST_SCHEMA`)
    :rtype: pyarrow.Table
    """
    if not lists:
        return RUN_LIST_SCHEMA.empty_table()
    joined = pa.concat_tables([held.select(RUN_LIST_SCHEMA.names).cast(RUN_LIST_SCHEMA) for held in lists])
    return _by_run(
        np.asarray(joined.column("run").to_numpy(), dtype=np.int64),
        np.asarray(joined.column("rows").to_numpy(), dtype=np.int64),
        np.asarray(joined.column("at").to_numpy(), dtype=np.float64),
    )


def with_run_list(rows: pa.Table, runs: pa.Table) -> pa.Table:
    """``rows`` with their run list in their schema's metadata (:data:`RUN_LIST_KEY`), so the Arrow IPC file written
    from them carries it in its footer: Arrow IPC stream bytes of ``runs``, about 24 bytes a run. Other metadata (the
    column tokens, ``shared_arrow.stamped``) is kept. A reader that does not know the key reads the rows as before.

    :param rows: the part's rows
    :ptype rows: pyarrow.Table
    :param runs: their run list (:func:`run_list`, :func:`united_run_lists`)
    :ptype runs: pyarrow.Table
    :return: the rows, carrying the list
    :rtype: pyarrow.Table
    """
    sink = pa.BufferOutputStream()
    held = runs.select(RUN_LIST_SCHEMA.names).cast(RUN_LIST_SCHEMA)
    with ipc.new_stream(sink, RUN_LIST_SCHEMA) as writer:
        writer.write_table(held)
    metadata = dict(rows.schema.metadata or {})
    metadata[RUN_LIST_KEY] = sink.getvalue().to_pybytes()
    return rows.replace_schema_metadata(metadata)


#: the one part a table with no scope column is held as
WHOLE_PART: Final = "all"

#: a split table's locator is published beside it as this prefix and its name, a part a scope value; its packs index
#: as the other, one part (:data:`WHOLE_PART`). Named here, below every reader of a version's tables, so a keyed read
#: of a mapped version (``keyed_parts.mapped_keyed_rows``, in the copy's merge worker) finds them as the copy's writer
#: (``shared_copy``, which says why each is cut as it is) publishes them
LOCATED_PREFIX: Final = "__located__"
PACKED_PREFIX: Final = "__packed__"

#: the key of a table's columns file's metadata (``{table}@.arrow``, no rows) recording the rule the version's parts
#: of that table were cut by: JSON of the :class:`PartRule` (``shared_copy.ruled_schema`` writes it; why, there)
RULE_METADATA: Final = b"threetears.copy.rule"

#: a per-run table holding at least this many bytes (Arrow ``nbytes``) is cut by scope and run, in tiers; under it, a
#: part per scope (the module's docstring: why). 16 MiB is the old split floor's (measured 2026-11-25,
#: ``scripts/measure-copy-part-floor.py``: at 16 MiB a whole rebuild saves a change ~40 ms against a part's), now
#: applied to a scope's runs, not to its states
TIER_FLOOR_BYTES: Final = 16 << 20

#: a table tiered stays tiered until it holds under the floor divided by this: a table near the floor (a retention
#: letting runs go, the next run adding them) would otherwise flip shape, and each flip rewrites it whole
_STAY_TIERED_DIVISOR: Final = 2

#: the most tiers a tiered per-run table holds of one scope value, whatever its merge policy: a change bringing runs
#: to a scope holding this many lands them in a tier it holds (the newest, for a run newer than every held one),
#: never a part of their own. A version then holds at most ``TIER_LIMIT`` files a scope value of such a table.
#:
#: **Why** (Pace, 2026-11-29). Bounded only by its ``shared_copy.MergePolicy``, a scope held a part a run whenever the
#: policy merged none (reports' merge by age keeps every run inside its window a part of its own): election night's
#: ~2,009 LSF runs were ~34,000 files of one table, a whole load of them 23 s where held whole it was 0.6 s, and a
#: change appending runs wrote a part a (state, run) (7,362 files for 400 runs in reports; measured 2026-11-29,
#: ``test_copy_tier_bound``). 24 is about what merges by count leave a scope of 2,000 runs (``FAN_OUT *
#: log10(runs)``, ~22), the tiering's own design.
TIER_LIMIT: Final = 24

#: a scope holding this many tiers or more makes a merge due on the copy's own clock (``shared_copy``'s merge, never a
#: change's apply), which leaves it :data:`TIER_TARGET`: the room between is what the night's new runs take, each a
#: part of its own, before a merge is due again, so a scope is merged once in ``TIER_MERGE_AT - TIER_TARGET`` runs,
#: not every run
TIER_MERGE_AT: Final = 20

#: the tiers a merge on the copy's clock leaves a scope, and the most a whole change (a start, a reload) lands a scope
#: in where its merge policy would leave :data:`TIER_MERGE_AT` or more (or takes more than a few merges to say): the
#: scope's runs are then cut by :data:`TIER_BYTES`, into this many tiers at most, the newest run a part of its own.
#: **Why 8**: a change to any held run then rewrites at most about a seventh of its scope's rows, and a merge leaves
#: room for ``TIER_MERGE_AT - TIER_TARGET`` new runs, each a part of its own, before the next is due
TIER_TARGET: Final = 8

#: a whole change's tiers of a scope, past what its merge policy leaves (:data:`TIER_TARGET`), each hold about this
#: many bytes (Arrow ``nbytes``), the newest run aside. **Why 2 MiB**: a tier's rewrite is the cost of a change to any
#: of its runs on the copy's one apply worker, ~3-6 ms at 2 MiB (``PACK_TARGET_BYTES``' measure: 1.5 MB 3.23 ms, 3.8
#: MB 7.59 ms); and a start writes a file a tier, ~0.6 ms each on macOS (written, linked, mapped; 2026-11-29), so a
#: start of 2,009 runs over 51 states (50 MiB) writes ~100 files, not 408, and is held to 1.5 times the start of the
#: table held whole (``test_copy_tier_bound``)
TIER_BYTES: Final = 2 << 20

#: a pack is filled with small scope values (in their parts' name order) until it holds this many bytes, then closed:
#: a pack holds under ``PACK_TARGET_BYTES`` plus the copy's ``pack_below``, and a change to one of its scopes rebuilds
#: it whole.
#:
#: **Why 2 MiB.** The rebuild of a pack lands on the copy's one serial apply worker, which every change waits on (the
#: hot path on election night): at most 3 MiB rebuilt
#: is ~3-6 ms (1.5 MB 3.23 ms, 3.8 MB 7.59 ms measured), against ~0.3 ms for one small scope alone, and only for a
#: change landing in a small scope. In return a table's small scopes are ``bytes / 2 MiB`` files, not one a scope: the
#: 17 MiB table of 52 states is 9 packs at most, not 52 parts. A change replacing held rows one for one writes in place
#: (``shared_copy._in_place``) and pays less.
PACK_TARGET_BYTES: Final = 2 << 20

#: a pack's name: this and the part name of the first scope value it was filled with. The scope's part names never
#: hold this (a plain name holds no ``.``; an escaped one starts ``e.``, a hashed one ``h.``), so a pack's name is no
#: scope value's, and at 98 characters at most it is a name the store takes
_PACK_MARK: Final = "k."

#: between a scope value and its runs in a per-run part's name: ``VA-r000000005001-000000005010-1`` (scope value, first
#: run, last run, level), so a scope's parts sort by their runs and a merged part sorts into its group's place (the
#: store's ``merge_parts`` requires both). Moved from reports (``aibots_reports.pod.follower_parts``)
_TIER_MARK: Final = "-r"

#: a tier's name as :func:`tier_part` writes it: each run zero-padded to 12 digits AT LEAST. WHY "12 or more": a real
#: LSF run id has 14 digits (17937446339260), and a pattern of exactly 12 read no such name as a tier, so every whole
#: change of a per-run table failed its apply ("a merge takes tiers alone", replay of 2026-11-03, run 2026-11-27)
_TIER: Final = re.compile(
    r"^(?P<scope>.+)-r(?P<first>\d{12,})-(?P<last>\d{12,})-(?P<level>\d+)(?:-(?P<origin>[cw])\d+\.\d+)?$"
)

#: a marked per-run part's name without its range (:func:`tier_part`, a scope's name over :data:`_RANGED_SCOPE_MAX`):
#: ``<scope>-r-<level>-c<seq>.<ordinal>``. Only a marked name drops its range, so no name of today's form reads so
_TIER_UNRANGED: Final = re.compile(r"^(?P<scope>.+)-r-(?P<level>\d+)-(?P<origin>[cw])\d+\.\d+$")

#: who made a per-run part, as its name's mark says (:func:`tier_part`): ``c`` the copy, ``w`` the writer's fold.
#: Parts may share a run range (a run held in two parts, ``design-copy-writes-only-what-changed.md`` 2.2), so the
#: mark keeps two names of one range apart; no reader routes by it, or by the range
_ORIGINS: Final = frozenset({"c", "w"})

#: the longest part name the store takes (``shared_arrow.plain_name``); a marked name past it is refused when it is
#: made (:func:`tier_part`), never at the publish after a whole apply
_STORE_NAME_MAX: Final = 128

#: the longest scope name a marked per-run part's name keeps its range for; past it the range is dropped (it is
#: informative only: the part's runs are its run list, :func:`run_list_of`). WHY 60: a marked name is the scope, ``-r``,
#: two runs, a level and a mark. With runs of 19 digits (an int64's most; a real LSF run has 14), a level under 100
#: and a mark of 13 (``-c`` and ``<publish>.<ordinal>``), 60 + 2 + 19 + 1 + 19 + 1 + 2 + 13 = 117, under the store's
#: 128; a scope of 96 (:data:`_PART_NAME_MAX`) with a range would be 159. Reports' scopes are state codes, never near it
#: (``design-copy-writes-only-what-changed.md`` 2.2: 143 with a 96-character scope and 14-digit runs)
_RANGED_SCOPE_MAX: Final = 60

#: the longest a scope value's part name may be: the store takes a part name of 128 at most
#: (``shared_arrow.plain_name``), and a per-run part adds its runs and level to it (:func:`tier_part`, 30 more for
#: levels under 100)
_PART_NAME_MAX: Final = 96

#: a scope value named as it is: the store's name characters but ``.``, which marks an escaped or hashed name, so the
#: three never collide
_PLAIN_PART: Final = re.compile(r"[A-Za-z0-9_-]{1,96}")
#: the same, for Arrow's regex kernels (RE2)
_PLAIN_PART_RE2: Final = r"^[A-Za-z0-9_-]{1,96}$"
#: the characters an escaped name keeps as they are; ``-`` is escaped there, so no escaped name reads as a tier
_ESCAPE_KEEPS: Final = frozenset("abcdefghijklmnopqrstuvwxyzABCDEFGHIJKLMNOPQRSTUVWXYZ0123456789_")
_ESCAPED: Final = "e."
_HASHED: Final = "h."

#: a :class:`Locator`'s columns: a locator value and its part, both as text
_VALUE: Final = "value"
_PART: Final = "part"
_LOCATED: Final = pa.schema(
    [pa.field(_VALUE, pa.string(), nullable=False), pa.field(_PART, pa.string(), nullable=False)]
)


@dataclass(frozen=True, slots=True)
class PartRule:
    """how one table is cut into parts.

    :ivar table: the table
    :ivar key: its key's columns
    :ivar scope_column: the column a part per value is cut by; None for a table held as one part (:data:`WHOLE_PART`)
    :ivar locator: a key column naming one scope value, for a split table whose key holds no ``scope_column``
    :ivar run_column: with ``scope_column``, a key column of runs (an integer): a split table's rows are cut by scope
        value and run, in tiers (:func:`tier_part`): a new run is a level-0 part of its own, merged later with its
        neighbours into parts of higher levels (``shared_copy.merge_due``), so a change to the newest run rewrites
        that run's rows alone; a scope holds :data:`TIER_LIMIT` tiers at most, whatever the merges
    """

    table: str
    key: tuple[str, ...]
    scope_column: str | None = None
    locator: str | None = None
    run_column: str | None = None
    #: a table kept across scopes (:attr:`DeclaredTable.across_scopes`): the most rows a part of it may hold, refused
    #: past it by the apply that would write more (``shared_copy``); None for no bound. With no ``scope_column`` it is
    #: one part (the first shape); with one, a part per scope value that the change's settle still sees whole
    #: (:attr:`across`), so a change rewrites its own scopes' parts alone (owner's ruling 2026-12-11 19:45Z)
    across_scopes: int | None = None

    def __post_init__(self) -> None:
        if self.across_scopes is not None and self.across_scopes < 1:
            raise ValueError(
                f"{self.table}: a table kept across scopes is bounded by a positive row count; got {self.across_scopes!r}"
            )
        if (
            self.across_scopes is not None
            and self.scope_column is not None
            and (self.locator is not None or self.run_column is not None or self.scope_column not in self.key)
        ):
            raise ValueError(
                f"{self.table}: a table kept across scopes in a part per scope is cut by a key column alone, no locator "
                f"and no run; got scope column {self.scope_column!r}, locator {self.locator!r}, run {self.run_column!r}"
            )
        if self.run_column is not None and self.scope_column is None:
            raise ValueError(
                f"{self.table}: a per-run table is cut by its scope too, and a table held as one part has none"
            )
        if self.run_column is not None and self.run_column not in self.key:
            raise ValueError(f"{self.table}: the run column {self.run_column!r} is not a key column {list(self.key)}")
        if self.locator is not None and self.scope_column is None:
            raise ValueError(f"{self.table}: a locator names a scope, and a table held as one part has none")
        if self.locator is not None and self.locator not in self.key:
            raise ValueError(f"{self.table}: the locator {self.locator!r} is not a key column {list(self.key)}")
        if self.scope_column is not None and self.scope_column not in self.key and self.locator is None:
            raise ValueError(
                f"{self.table}: a key without its scope column {self.scope_column!r} needs a locator: a key column "
                f"naming one scope value, so a deleted key finds its part"
            )

    @property
    def split(self) -> bool:
        """whether the table is cut a part per scope value.

        :return: True when cut by :attr:`scope_column`
        :rtype: bool
        """
        return self.scope_column is not None

    @property
    def across(self) -> bool:
        """whether the table is kept across scopes in a part per scope value: cut as a split table is, yet a change's
        settle sees every scope's part (``shared_copy.AppliedTables.table``) and nothing packs its parts.

        :return: True for a table kept across scopes with a scope column
        :rtype: bool
        """
        return self.across_scopes is not None and self.scope_column is not None


class TableShape(Protocol):
    """what :func:`part_rules` reads of a table: its name, its key and its declared scope. A followed table
    (``copy_follower.FollowedTable``) is one; a product's derived table, which L3 does not hold, is declared as a
    :class:`DeclaredTable`."""

    @property
    def name(self) -> str:
        """the table."""
        ...

    @property
    def key(self) -> Sequence[str]:
        """its key's columns."""
        ...

    @property
    def scope(self) -> tuple[str, str] | None:
        """its scope: ``(column, prefix)``, a row's scope being ``prefix + str(row[column])``; None for none."""
        ...

    @property
    def across_scopes(self) -> int | None:
        """for a derived table kept across scopes (its rows replaced by key, its settle seeing every scope), the most
        rows a part of it holds; None for any other table."""
        ...


@dataclass(frozen=True, slots=True)
class DeclaredTable:
    """a table declared by its shape alone (:class:`TableShape`): a product's derived table, which the copy holds and
    L3 does not, so it has no L3 columns to follow.

    :ivar name: the table
    :ivar key: its key's columns
    :ivar scope: its scope, ``(column, prefix)``; None for none (one part at every size)
    :ivar across_scopes: a derived table kept across scopes (``copy_follower.FollowedTable.across_scopes``): the most
        rows a part of it holds, refused by the apply past it; None for none. With a scope, a part per scope value
    """

    name: str
    key: tuple[str, ...]
    scope: tuple[str, str] | None = None
    across_scopes: int | None = None

    def __post_init__(self) -> None:
        object.__setattr__(self, "key", tuple(self.key))
        if not self.key:
            raise ValueError(f"{self.name}: a declared table needs a key")
        if self.across_scopes is not None and self.across_scopes < 1:
            raise ValueError(
                f"{self.name}: a table kept across scopes declares a positive row bound; got {self.across_scopes!r}"
            )


def part_rules(
    tables: Sequence[TableShape],
    sizes: Mapping[str, int] = EMPTY,
    *,
    locators: Mapping[str, str] = EMPTY,
    runs: Mapping[str, str] = EMPTY,
    held: Mapping[str, PartRule] = EMPTY,
    floor: int = TIER_FLOOR_BYTES,
) -> Mapping[str, PartRule]:
    """each table's parts: by its declared scope column, at every size (the module's docstring: why); a per-run table
    by its run too, in tiers, once it holds ``floor`` bytes; a table with no scope column is one part.

    :param tables: the copied tables, each with its declared scope (:class:`TableShape`: ``FollowedTable.scope``, a
        :class:`DeclaredTable`'s)
    :ptype tables: Sequence[TableShape]
    :param locators: each table keyed without its scope column, and the key column naming its scope value
    :ptype locators: Mapping[str, str]
    :param sizes: each table's bytes as the copy holds it (Arrow ``nbytes``); a table not named holds none
    :ptype sizes: Mapping[str, int]
    :param runs: each per-run table and its run column: at ``floor`` bytes or more it is cut by scope value and run,
        in tiers (:attr:`PartRule.run_column`); under it, a part per scope value
    :ptype runs: Mapping[str, str]
    :param held: the rules the copy holds its tables by now: a tiered table stays tiered down to half the floor
    :ptype held: Mapping[str, PartRule]
    :param floor: the bytes a per-run table is tiered at (:data:`TIER_FLOOR_BYTES`)
    :ptype floor: int
    :return: table -> its rule, read-only
    :rtype: Mapping[str, PartRule]
    :raises ValueError: for a scoped table keyed without its scope and no locator, or a locator or run column for a
        table not given or not scoped
    """
    named = frozenset(table.name for table in tables)
    stray = sorted((set(locators) | set(runs)) - named)
    if stray:
        raise ValueError(f"locators or run columns for tables not copied: {stray}")
    rules: list[tuple[str, PartRule]] = []
    for table in tables:
        key = tuple(table.key)
        locator = locators.get(table.name)
        if table.scope is None:
            if locator is not None or table.name in runs:
                raise ValueError(
                    f"{table.name}: a locator or a run column cuts by a scope, and the table declares none"
                )
            rules.append((table.name, PartRule(table.name, key, across_scopes=table.across_scopes)))
            continue
        # the declaration is checked at every size: a run column that is no key column is refused now
        run = runs.get(table.name)
        tiered = PartRule(
            table.name,
            key,
            scope_column=table.scope[0],
            locator=locator,
            run_column=run,
            across_scopes=table.across_scopes,
        )
        if run is not None:
            was = table.name in held and held[table.name].run_column is not None
            if int(sizes.get(table.name, 0)) < _tiered_at(floor, was):
                tiered = PartRule(
                    table.name, key, scope_column=table.scope[0], locator=locator, across_scopes=table.across_scopes
                )
        rules.append((table.name, tiered))
    return frozen(rules)


def _tiered_at(floor: int, tiered: bool) -> int:
    """the bytes a per-run table is held in tiers at: the floor, or half of it for a table held in tiers now
    (:data:`_STAY_TIERED_DIVISOR`'s why)."""
    return floor // _STAY_TIERED_DIVISOR if tiered else floor


@dataclass(frozen=True, slots=True)
class PartDeclaration:
    """what a copy's tables declare about their parts (:meth:`rules`): no table list is written by hand, a table is
    cut by the scope it declares (``FollowedTable.scope``, ``delta_state_scope``) from its first row, and a per-run
    table by its runs too once it holds ``floor`` bytes: the copy sizes its tables after each publish and asks again
    (``shared_copy.SharedCopyBackend``'s ``declared``).

    :ivar tables: the copied tables and a product's derived tables, each by its shape (:class:`TableShape`: a name, a
        key, a scope; a derived table a :class:`DeclaredTable`)
    :ivar locators: each table keyed without its scope column, and the key column naming its scope value
    :ivar runs: each per-run table and its run column
    :ivar floor: the bytes a per-run table is tiered at
    """

    tables: tuple[TableShape, ...]
    locators: Mapping[str, str] = EMPTY
    runs: Mapping[str, str] = EMPTY
    floor: int = TIER_FLOOR_BYTES

    def __post_init__(self) -> None:
        object.__setattr__(self, "tables", tuple(self.tables))
        object.__setattr__(self, "locators", frozen(self.locators))
        object.__setattr__(self, "runs", frozen(self.runs))

    def rules(self, sizes: Mapping[str, int] = EMPTY, held: Mapping[str, PartRule] = EMPTY) -> Mapping[str, PartRule]:
        """each declared table's rule at these sizes (:func:`part_rules`); a table with no size holds nothing yet.

        :param sizes: each table's bytes as the copy holds it
        :ptype sizes: Mapping[str, int]
        :param held: the rules the copy holds its tables by now (a tiered table stays tiered down to half the floor)
        :ptype held: Mapping[str, PartRule]
        :return: table -> its rule, read-only
        :rtype: Mapping[str, PartRule]
        """
        return part_rules(self.tables, sizes, locators=self.locators, runs=self.runs, held=held, floor=self.floor)

    def tiered_at(self, tiered: bool) -> int:
        """the bytes a per-run table is held in tiers at (:meth:`rules`): the floor, or half of it for one held in
        tiers now.

        :param tiered: whether the table is held in tiers now
        :ptype tiered: bool
        :return: bytes
        :rtype: int
        """
        return _tiered_at(self.floor, tiered)


def tier_part(
    scope: str, level: int, first: int, last: int, *, origin: str | None = None, seq: int = 0, ordinal: int = 0
) -> str:
    """a per-run part's name (:attr:`PartRule.run_column`).

    Unmarked (``origin`` None), today's name: ``VA-r000000005001-000000005010-1``. Marked, the name says who made the
    part and when: ``VA-r000000005001-000000005010-0-c812.3`` (the copy's 812th publish, its fourth part of a scope
    there) or ``-w<fold version>.<ordinal>`` (the writer's fold). Two parts may then share a range, as a run may sit
    in two parts (``design-copy-writes-only-what-changed.md`` 2.2), and still have two names; a scope's parts still
    sort together. A marked name of a scope over :data:`_RANGED_SCOPE_MAX` characters drops its range
    (``<scope>-r-<level>-c<seq>.<ordinal>``): its runs are its run list (:func:`run_list_of`), and no reader routes by
    a name's range.

    :param scope: the scope value's part name (:func:`part_name`)
    :ptype scope: str
    :param level: its tier: 0 for one run, or for a change's own part
    :ptype level: int
    :param first: its first run
    :ptype first: int
    :param last: its last run
    :ptype last: int
    :param origin: who made it: ``c`` the copy, ``w`` the writer's fold; None for today's unmarked name
    :ptype origin: str | None
    :param seq: with ``origin``, the publish (the copy's) or the fold version (the writer's) that made it
    :ptype seq: int
    :param ordinal: with ``origin``, the part's place among the scope's parts that publish or fold made
    :ptype ordinal: int
    :return: the name
    :rtype: str
    :raises ValueError: for an origin other than ``c`` or ``w``, a negative ``seq`` or ``ordinal``, or a marked name
        the store would refuse (over :data:`_STORE_NAME_MAX`)
    """
    if origin is None:
        return f"{scope}{_TIER_MARK}{first:012d}-{last:012d}-{level}"
    if origin not in _ORIGINS or seq < 0 or ordinal < 0:
        raise ValueError(f"a part's mark is c or w and a publish and ordinal of 0 or more, not {origin}{seq}.{ordinal}")
    ranged = f"{first:012d}-{last:012d}" if len(scope) <= _RANGED_SCOPE_MAX else ""
    name = f"{scope}{_TIER_MARK}{ranged}-{level}-{origin}{seq}.{ordinal}"
    if len(name) > _STORE_NAME_MAX:
        raise ValueError(f"a part name of {len(name)} characters passes the store's {_STORE_NAME_MAX}: {name!r}")
    return name


def tier_of(part: str) -> tuple[str, int, int, int] | None:
    """a per-run part's scope value, level, first and last run, its name marked or not (:func:`tier_part`); None for
    any other part, and for a marked name that dropped its range (its scope is :func:`tier_scope`'s).

    :param part: the part's name
    :ptype part: str
    :return: ``(scope, level, first, last)``, or None
    :rtype: tuple[str, int, int, int] | None
    """
    found = _TIER.match(part)
    return None if found is None else (found["scope"], int(found["level"]), int(found["first"]), int(found["last"]))


def tier_scope(part: str) -> str | None:
    """a per-run part's scope value's part name, from any form :func:`tier_part` writes (unmarked, marked, marked
    without its range); None for any other part.

    :param part: the part's name
    :ptype part: str
    :return: the scope's part name, or None
    :rtype: str | None
    """
    found = _TIER.match(part) or _TIER_UNRANGED.match(part)
    return None if found is None else found["scope"]


def part_name(value: str) -> str:
    """the part a scope value's text names: the text itself when it is a plain store name (``[A-Za-z0-9_-]``, 96 at
    most, neither :data:`WHOLE_PART` nor a tier's name), else ``e.`` and the text with every byte but ``[A-Za-z0-9_]``
    as ``.XX`` (its UTF-8 in hex), else (still over 96) ``h.`` and 32 hex digits of its SHA-256.

    **Why.** A scope value is any text (a race's name, a county with a space or an apostrophe), and the store refuses a
    part name of other characters at publish: such a value's change failed there, after its whole apply. Escaped, the
    name is the value's, read back by :func:`scope_of_part`; the three forms never collide (a plain name holds no
    ``.``; an escaped one no ``-``, so never reads as a tier's).

    :param value: the scope value's text
    :ptype value: str
    :return: its part's name, a name the store takes
    :rtype: str
    """
    if _PLAIN_PART.fullmatch(value) and value != WHOLE_PART and tier_scope(value) is None:
        return value
    escaped = _ESCAPED + "".join(
        char if char in _ESCAPE_KEEPS else "".join(f".{byte:02X}" for byte in char.encode()) for char in value
    )
    if len(escaped) <= _PART_NAME_MAX:
        return escaped
    return _HASHED + hashlib.sha256(value.encode()).hexdigest()[:32]


def pack_name(scope: str) -> str:
    """the name of a pack filled first with ``scope`` (a scope value's part name, :func:`part_name`).

    :param scope: the first scope value's part name
    :ptype scope: str
    :return: the pack's name
    :rtype: str
    """
    return f"{_PACK_MARK}{scope}"


def is_pack(part: str) -> bool:
    """whether a part is a pack of several scope values (:func:`pack_name`).

    :param part: the part's name
    :ptype part: str
    :return: True for a pack
    :rtype: bool
    """
    return part.startswith(_PACK_MARK)


def scope_of_part(name: str) -> str | None:
    """the scope value's text a part's name (:func:`part_name`, or a tier's scope, :func:`tier_of`) names; None for a
    hashed name (its value is its rows' scope column) and for a pack (:func:`pack_name`: its values are its rows').

    :param name: the part's name
    :ptype name: str
    :return: the value's text, or None
    :rtype: str | None
    """
    if name.startswith(_HASHED) or is_pack(name):
        return None
    if not name.startswith(_ESCAPED):
        return name
    text = name[len(_ESCAPED) :]
    raw = bytearray()
    at = 0
    while at < len(text):
        if text[at] == ".":
            raw += bytes.fromhex(text[at + 1 : at + 3])
            at += 3
        else:
            raw += text[at].encode()
            at += 1
    return raw.decode()


def part_scope(part: str) -> str | None:
    """the one scope value (a state, say) a part of a copy table holds, whatever form its name takes: a part per
    value (:func:`part_name`) and a per-run tier of one (:func:`tier_part`) name it; :data:`WHOLE_PART`, a pack and a
    hashed name hold any number of values (their rows' scope column says which), so None.

    **Why here.** Which form a part's name takes is this module's; a reader that wants a scope's parts had to
    compose :func:`tier_of` and :func:`scope_of_part` itself, and the reports pod did so twice (audit 2026-12-02).

    :param part: the part's name
    :ptype part: str
    :return: the value's text, or None for a part of many
    :rtype: str | None
    """
    if part == WHOLE_PART:
        return None
    # every per-run name form (:func:`tier_scope`: marked or not, ranged or not), else a part a value's own name
    scope = tier_scope(part)
    return scope_of_part(part if scope is None else scope)


@dataclass(frozen=True, slots=True)
class ScopesUnknown:
    """the copy cannot say which scopes of a table hold rows at a version (:func:`scopes_held`): the table is held as
    one part or written whole, or a part of it holds many scopes (a pack, a hashed name, a split table held in one
    part until its next change re-cuts it). Its own answer, never an empty set: a consumer that took "none" from it
    would leave out scopes that hold rows.

    :ivar table: the table
    :ivar reason: why, for a log or a refusal
    """

    table: str
    reason: str


def scopes_held(table: str, prefix: str, names: TablePartNames) -> frozenset[str] | ScopesUnknown:
    """the scopes a table's parts hold rows of, from their names alone (no row or file read): each part's one scope
    value (:func:`part_scope`; a scope's tiers are one scope) as the scope epochs name scopes, ``prefix`` and the
    value (``FollowedTable.scope``: ``state:VA``); :class:`ScopesUnknown` for a table written whole or with any part
    of many scopes.

    Exact both ways for a copy's version: the copy drops every part a change leaves no row
    (``shared_copy._apply_table``, its let-go, reloads and landing), and a version's rows are its named parts' rows.

    :param table: the table, for :class:`ScopesUnknown`
    :ptype table: str
    :param prefix: its declared scope prefix
    :ptype prefix: str
    :param names: its part names in the version (``SharedArrowStore.part_names``)
    :ptype names: TablePartNames
    :return: the scopes holding at least one row; or why the copy cannot say
    :rtype: frozenset[str] | ScopesUnknown
    """
    if names.whole:
        return ScopesUnknown(table, "written whole: one file holds every scope's rows")
    held: set[str] = set()  # function-local: a scope a part, never one a row
    for part in sorted(names.parts):
        scope = part_scope(part)
        if scope is None:
            return ScopesUnknown(table, f"part {part!r} holds many scopes (held as one part, packed, or hashed)")
        held.add(f"{prefix}{scope}")
    return frozenset(held)


def parts_by_scope[T](parts: Mapping[str, T]) -> dict[str | None, dict[str, T]]:
    """a table's parts split by the scope value each holds (:func:`part_scope`), each kept as given (a file, a
    table); the parts of many (:data:`WHOLE_PART`, packs, hashed names) together under None. A reader of one scope
    reads its own parts and those under None, whose rows its scope column then sorts.

    :param parts: part name -> anything (a table's part files, :class:`~threetears.core.shared_arrow.TablePartFiles`'
        ``parts``)
    :ptype parts: Mapping[str, T]
    :return: scope value, or None -> part name -> as given, both in name order
    :rtype: dict[str | None, dict[str, T]]
    """
    split: dict[str | None, dict[str, T]] = {}
    for part in sorted(parts):
        split.setdefault(part_scope(part), {})[part] = parts[part]
    return split


def _part_names(texts: pa.Array) -> pa.Array:
    """each scope value's part name (:func:`part_name`), in Arrow: a column of plain names is itself; else each
    distinct other value is named once (one Python object a part, never a row) and every row takes its value's.

    The names are judged a distinct value, never a row: one hash of the column, then the two patterns over its few
    values (a 1M-row per-run table's whole change spent 40 ms a call matching every row, 2026-11-29)."""
    values: pa.Array = pc.unique(texts)
    plain = pc.and_(
        pc.match_substring_regex(values, _PLAIN_PART_RE2),
        pc.and_(
            pc.not_equal(values, WHOLE_PART),
            pc.invert(
                pc.or_(
                    pc.match_substring_regex(values, _TIER.pattern),
                    pc.match_substring_regex(values, _TIER_UNRANGED.pattern),
                )
            ),
        ),
    )
    if pc.all(plain).as_py() is not False:
        return texts
    named = pa.array([part_name(value) for value in values.to_pylist()], pa.string())
    found: pa.Array = named.take(pc.index_in(texts, value_set=values))
    return found


def _scope_text(rule: PartRule, column: pa.ChunkedArray | pa.Array) -> pa.Array:
    """a scope column's values as part names (:func:`part_name`), refusing a null: a row of no scope has no part."""
    values = column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column
    if values.null_count:
        raise ValueError(f"{rule.table}: {values.null_count} rows hold no {rule.scope_column}, so no part")
    return _part_names(pc.cast(values, pa.string()))


def recorded_rule_of(columns: pa.Schema) -> PartRule | None:
    """the rule a table's columns file records (:data:`RULE_METADATA`), read from its schema: the one reading of it,
    for a keyed read of a version's files (``shared_copy.recorded_rule``) and of a mapped version
    (``keyed_parts.mapped_keyed_rows``) alike.

    :param columns: the columns file's schema, its metadata as written
    :ptype columns: pyarrow.Schema
    :return: the rule; None when the file records none
    :rtype: PartRule | None
    """
    said = (columns.metadata or {}).get(RULE_METADATA)
    if said is None:
        return None
    fields = json.loads(said)
    return PartRule(**{**fields, "key": tuple(fields["key"])})


@dataclass(frozen=True, slots=True)
class Locator:
    """each locator value's part, as the rows the copy held named them: a two-column Arrow table (the value and its
    part, both text), each value once. Replaced whole, never changed in place (:meth:`extended`).

    :ivar located: the pairs
    """

    located: pa.Table = field(default_factory=_LOCATED.empty_table)

    def extended(self, rule: PartRule, rows: pa.Table) -> Locator:
        """this locator with each locator value ``rows`` hold placed in its row's part; a value's newest part wins.

        :param rule: the table's rule, split and keyed without its scope column
        :ptype rule: PartRule
        :param rows: rows the copy now holds of the table (its scope column and locator column at least)
        :ptype rows: pa.Table
        :return: the locator after them
        :rtype: Locator
        :raises ValueError: for a rule with no locator, or rows naming one locator value in two parts
        """
        if rule.locator is None or rule.scope_column is None:
            raise ValueError(f"{rule.table}: only a split table keyed without its scope column is located")
        if not rows.num_rows:
            return self
        values = rows[rule.locator].combine_chunks()
        if values.null_count:
            raise ValueError(f"{rule.table}: {values.null_count} rows hold no {rule.locator}, so locate nothing")
        texts: pa.Array = pc.cast(values, pa.string())
        parts = _scope_text(rule, rows[rule.scope_column])
        # each value once with the part of a row naming it, then every row's part held to its value's: two hash
        # lookups, no sort and no NumPy
        named: pa.Array = pc.unique(texts)
        part_of: pa.Array = parts.take(pc.index_in(named, value_set=texts))
        if not pc.all(pc.equal(part_of.take(pc.index_in(texts, value_set=named)), parts)).as_py():
            raise ValueError(f"{rule.table}: rows name one {rule.locator} in two {rule.scope_column} values")
        kept = self.located.filter(pc.invert(pc.is_in(self.located[_VALUE], value_set=named)))
        pairs = pa.Table.from_arrays([named, part_of], schema=_LOCATED)
        return Locator(pa.concat_tables([kept, pairs]).combine_chunks())

    def overlaid(self, newer: Locator) -> Locator:
        """this locator with every value ``newer`` places placed as it places it (a per-scope reload's locator over the
        copy's): one hash lookup, no row read.

        :param newer: the pairs that win
        :ptype newer: Locator
        :return: the locator after them
        :rtype: Locator
        """
        if not newer.located.num_rows:
            return self
        values = newer.located[_VALUE].combine_chunks()
        kept = self.located.filter(pc.invert(pc.is_in(self.located[_VALUE], value_set=values)))
        return Locator(pa.concat_tables([kept, newer.located.cast(_LOCATED)]).combine_chunks())


def shape_mismatch(rule: PartRule, held: Collection[str], *, any_name_form: bool = False) -> str | None:
    """how a table's held parts, by their names, are not the shape ``rule`` names; None when they are (or none are
    held). A table with no scope column is the one part :data:`WHOLE_PART`; a split table never holds it, and its own
    parts (packs aside: a split table's shape at every rule) are all tiers (:func:`tier_of`) for a per-run rule and
    none for any other; with ``any_name_form``, all per-run parts in any name form :func:`tier_part` writes
    (:func:`tier_scope`: marked or not, ranged or not).

    **Why one judgement.** The copy's apply re-cuts a table whose parts are not its rule's shape
    (``shared_copy._misshapen``), and a keyed read refuses one (``keyed_parts.keyed_rows``): a key's part is named from
    the rule, so in another shape the read finds no such part and would answer a held key absent.

    :param rule: the table's rule
    :ptype rule: PartRule
    :param held: the table's held part names
    :ptype held: Collection[str]
    :param any_name_form: a per-run part's name may drop its range (a marked name of a scope over
        :data:`_RANGED_SCOPE_MAX` characters): the copy's own apply, which routes such a part by its run list
        (``shared_copy._misshapen``). A keyed read leaves it False: it prunes a part with no run list by its name's
        range, so a range-less name is refused there, never answered absent
    :ptype any_name_form: bool
    :return: the shape found, in words, or None
    :rtype: str | None
    """
    if not held:
        return None
    if not rule.split:
        if set(held) == {WHOLE_PART}:
            return None
        return f"{len(held)} parts ({sorted(held)[:3]}...), where the rule holds it whole as {WHOLE_PART!r}"
    if WHOLE_PART in held:
        return f"one whole part {WHOLE_PART!r}, where the rule cuts it by {rule.scope_column}"
    own = [part for part in held if not is_pack(part)]
    per_run = tier_scope if any_name_form else tier_of
    tiered = [part for part in own if per_run(part) is not None]
    if not own or (len(tiered) == len(own) and rule.run_column is not None):
        return None
    if not tiered and rule.run_column is None:
        return None
    if len(tiered) == len(own):
        return f"{len(tiered)} parts cut by run ({sorted(tiered)[0]}...), where the rule does not cut it by run"
    if not tiered:
        return (
            f"{len(own)} parts a {rule.scope_column} not cut by run ({sorted(own)[0]}...), where the rule cuts it by "
            f"{rule.run_column}"
        )
    return f"{len(tiered)} parts cut by run and {len(own) - len(tiered)} not, at once"


def parts_of_keys(rule: PartRule, keys: pa.Table, locator: Locator | None = None) -> pa.Array:
    """each key's part: :data:`WHOLE_PART` for a table held as one part, its scope column's value for a key holding
    it, else its locator value's part (null for a value the copy never held, so a key no part holds).

    :param rule: the table's rule
    :ptype rule: PartRule
    :param keys: the keys (the key's columns; others are not read)
    :ptype keys: pa.Table
    :param locator: the table's locator, for a split table keyed without its scope column
    :ptype locator: Locator | None
    :return: each key's part, a key's at its row number
    :rtype: pa.Array
    :raises ValueError: for a split table keyed without its scope column and no locator given
    """
    found: pa.Array
    if rule.scope_column is None:
        found = pa.repeat(pa.scalar(WHOLE_PART, pa.string()), keys.num_rows)
    elif rule.scope_column in keys.column_names:
        found = _scope_text(rule, keys[rule.scope_column])
    else:
        if locator is None or rule.locator is None:
            raise ValueError(f"{rule.table}: a key without {rule.scope_column} is found through its locator")
        values = pc.cast(keys[rule.locator].combine_chunks(), pa.string())
        at = pc.index_in(values, value_set=locator.located[_VALUE].combine_chunks())
        found = locator.located[_PART].combine_chunks().take(at)
    return found
