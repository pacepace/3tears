"""The world a copy's record of recent deletes is tested end to end in: a real follower (``CopyFollower``) over the
copy's worker backend (``SharedCopyStages`` over ``SharedCopyBackend(records=...)``, through
``testing.published_copy.SharedCopy``), applying real passes from real stamped delta files (the writer's own
``TableDelta``), of a versioned table whose rows carry ``epoch``.

Why a world of its own (2026-12-05, reports design-delta-save-overlaps-the-copy.md, "As built" sections on the record):
the follower harnesses either hold no ``epoch`` column (``copy_start_world_support``) or apply in the DuckDB copy
(``test_copy_follower_delta_files``), so no test combined the record, an epoch column and a delta-file pass. The pieces
it reuses: ``copy_start_world_support``'s L3 that must never be read (``UnreadL3``), the writer's settled scopes
(``SettledScopes``) and its log of change records (``NightLog``, given these tables), and the one copy worker process
every follower test shares (``COPY_WORKERS``).

No clock: each write's row epoch is built from a wall minute the test names (:func:`stamp`), so passes span the
record's 20-minute window by their stamps alone. A support module under plain names; tests import it from here.
"""

from __future__ import annotations

from collections.abc import Sequence
from pathlib import Path
from typing import Any, Final

import pyarrow as pa  # type: ignore[import-untyped]
import pyarrow.compute as pc  # type: ignore[import-untyped]
from prometheus_client import REGISTRY

from packages.core.tests.copy_start_world_support import NightLog, SettledScopes, UnreadL3
from packages.core.tests.copy_workers_support import COPY_WORKERS
from packages.core.tests.unit.collections import copy_hooks
from threetears.core.collections import CollectionRegistry
from threetears.core.collections.copy_follower import CopyFollower, FollowedTable, PartialStamp
from threetears.core.collections.copy_key_work import RECORD_BUCKET, RECORD_DEPTH
from threetears.core.collections.copy_parts import PartRule
from threetears.core.collections.delta_files import RECORD_STAMP, TableDelta, write_delta_file
from threetears.core.collections.epoch_change import ChangedRow, EpochChange
from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, rail_arrow_types
from threetears.core.collections.shared_copy import MARK_TABLE, ApplyHooks
from threetears.core.collections.volume_fulls import FullTable, VolumeFulls, publish_full_manifest, write_full_part
from threetears.core.ddl.row_epoch import EPOCH_COLUMN
from threetears.core.shared_arrow import read_version
from threetears.core.testing.published_copy import SharedCopy

#: the table the copy keeps a record of recent deletes of (``records=``)
RESULTS: Final = "results"
#: a second stamped delta-file table, not in ``records=``
TALLIES: Final = "tallies"
KEY: Final = ("state", "geo_id")
COLUMNS: Final = (
    Column(name="state", column_type=STRING_TYPE),
    Column(name="geo_id", column_type=BIGINT_TYPE),
    Column(name="votes", column_type=BIGINT_TYPE),
    Column(name=EPOCH_COLUMN, column_type=BIGINT_TYPE, nullable=True),
)
NAMES: Final = tuple(column.name for column in COLUMNS)
TYPES: Final = rail_arrow_types(COLUMNS)
#: what a write sets in a row L3 held: never the row epoch, immutable on a versioned table
WRITTEN: Final = ("state", "geo_id", "votes")
TABLES: Final = tuple(
    FollowedTable(name=name, key=KEY, columns=COLUMNS, scope=("state", "state:"), delta_files=True)
    for name in (RESULTS, TALLIES)
)
STATES: Final = ("S00", "S01")
FULL_VERSION: Final = "inc:1"

#: the wall minute every stamp counts from: 2025-11-24 16:00 UTC, on a minute
_FIRST_MINUTE: Final = 29_400_000
_MINUTE_MS: Final = 60_000
#: the row epoch's logical bits below its wall milliseconds (``ddl/row_epoch.epoch_wall_ms``)
_LOGICAL_BITS: Final = 15


def stamp(minute: int, logical: int = 0) -> int:
    """the row epoch of a write ``minute`` minutes after the world's first minute: its wall part, then ``logical``."""
    return ((_FIRST_MINUTE + minute) * _MINUTE_MS << _LOGICAL_BITS) | logical


def bucket(minute: int) -> int:
    """the record's minute bucket of an entry stamped at :func:`stamp` of ``minute``."""
    return _FIRST_MINUTE + minute


class RecordLog(NightLog):
    """``NightLog`` for this world's tables: a keyed commit's record and a prefix clear's, each naming its file and
    the commit's bracket of row epochs (``s_min``, ``s_max``), as a stamping writer's broker records them."""

    def __init__(self) -> None:
        super().__init__()
        self.count = {table.name: 1 for table in TABLES}

    def _token(self, table: str) -> str:
        self.count[table] += 1
        return f"inc:{self.count[table]}"

    def keyed(self, table: str, keys: Sequence[tuple[str, int]], delta_file: str, epoch: int) -> str:
        token = self._token(table)
        self.records[(table, token)] = EpochChange(
            table=table,
            token=token,
            rows=[ChangedRow(ids=[state, str(geo)]) for state, geo in keys],
            delta_file=delta_file,
            s_min=epoch,
            s_max=epoch,
        )
        return token

    def cleared(self, table: str, prefixes: list[dict[str, str]], delta_file: str, epoch: int) -> str:
        token = self._token(table)
        self.records[(table, token)] = EpochChange(
            table=table,
            token=token,
            whole_table=True,
            prefixes=prefixes,
            delta_file=delta_file,
            s_min=epoch,
            s_max=epoch,
        )
        return token


def _full_rows() -> pa.Table:
    """each table's rows in the full: four keys a state, votes 10 + geo, each at the epoch of minute 0."""
    rows = [(state, geo, 10 + geo) for state in STATES for geo in range(4)]
    return pa.table(
        {
            "state": pa.array([r[0] for r in rows], pa.string()),
            "geo_id": pa.array([r[1] for r in rows], pa.int64()),
            "votes": pa.array([r[2] for r in rows], pa.int64()),
            EPOCH_COLUMN: pa.array([stamp(0)] * len(rows), pa.int64()),
        }
    )


class RecordWorld:
    """the copy started from a full on the volume, followed from stamped delta files.

    :param volume: the delta files' directory (``THREETEARS_DELTA_FILES_DIR``)
    :param hooks: the product's hooks on the backend (``copy_hooks``); None for :class:`copy_hooks.HeardTables`
    :param heard: whether the hooks derive ``copy_hooks.HEARD_TABLES`` (read by :meth:`heard`)
    """

    def __init__(self, volume: Path, *, hooks: ApplyHooks | None = None, heard: bool = True) -> None:
        self.volume = volume
        self.log = RecordLog()
        self.lock = SettledScopes()
        self.l3 = UnreadL3()
        self.writes = 0
        derived = (
            {
                copy_hooks.HEARD_TABLES: (
                    copy_hooks.HEARD_TABLES_SCHEMA,
                    PartRule(copy_hooks.HEARD_TABLES, ("where", "name")),
                )
            }
            if heard
            else {}
        )
        self.shared = SharedCopy(
            list(TABLES),
            derived=derived,
            hooks=copy_hooks.HeardTables() if hooks is None else hooks,
            preload=(copy_hooks.__name__,),
            records=(RESULTS,),
        )
        registry = CollectionRegistry()
        for table in TABLES:
            registry.follow_generation(table.name)
        self.follower = CopyFollower(
            registry,
            list(TABLES),
            self.shared.copy,
            self.l3,
            settled=self.lock.settled,
            generation=self.log.current,
            changes=self.log,
            page_size=50,
            stamp_table="scope_epochs",
            fulls=VolumeFulls(volume, list(TABLES), poll_seconds=0.01),
            drift_workers=COPY_WORKERS,
            queries=self.shared.queries,
        )
        spec = self.shared.copy.record_spec(RESULTS)
        assert spec is not None
        #: the record table of :data:`RESULTS`
        self.record = spec.name

    async def started(self) -> RecordWorld:
        """the full published on the volume at :data:`FULL_VERSION`, and the copy started from it and current."""
        rows = _full_rows()
        tables = {}
        for name in (RESULTS, TALLIES):
            parts = tuple(
                write_full_part(
                    self.volume,
                    name,
                    f"state:{state}",
                    rows.filter(pc.equal(rows["state"], state)),
                    FULL_VERSION,
                    key=KEY,
                )
                for state in STATES
            )
            tables[name] = FullTable(version=FULL_VERSION, parts=parts)
        publish_full_manifest(self.volume, term=1, tables=tables)
        self.follower.register()
        await self.shared.started()
        await self.follower.start()
        await self.caught_up()
        return self

    def _saved(self, delta: TableDelta) -> str:
        self.writes += 1
        return write_delta_file(self.volume, delta, f"w{self.writes}")

    def _delta(self, table: str) -> TableDelta:
        return TableDelta(name=table, types=TYPES, key=KEY, stamps=True)

    def upsert(self, table: str, rows: Sequence[tuple[str, int, int]], minute: int) -> None:
        """a commit upserting ``rows`` (state, geo_id, votes), every row stamped at ``minute``."""
        epoch = stamp(minute)
        delta = self._delta(table)
        delta.rows([{"state": s, "geo_id": g, "votes": v, EPOCH_COLUMN: epoch} for s, g, v in rows], list(WRITTEN))
        self.log.keyed(table, [(s, g) for s, g, _ in rows], self._saved(delta), epoch)
        self.lock.commit(*{f"state:{s}" for s, _, _ in rows})

    def delete(self, table: str, keys: Sequence[tuple[str, int]], minute: int) -> None:
        """a commit deleting ``keys``, its delete stamped at ``minute``."""
        epoch = stamp(minute)
        delta = self._delta(table)
        delta.deletes(list(keys), epoch=epoch)
        self.log.keyed(table, keys, self._saved(delta), epoch)
        self.lock.commit(*{f"state:{s}" for s, _ in keys})

    def clear(self, table: str, state: str, minute: int, logical: int = 0) -> None:
        """a key-prefix delete of one state's rows, its clear stamped at ``minute`` (and ``logical``)."""
        epoch = stamp(minute, logical)
        delta = self._delta(table)
        delta.clears([{"state": state}], epoch=epoch)
        self.log.cleared(table, [{"state": state}], self._saved(delta), epoch)
        self.lock.commit(f"state:{state}")

    def clear_beside(
        self, table: str, state: str, rows: Sequence[tuple[str, int, int]], minute: int, logical: int = 0
    ) -> None:
        """one commit clearing ``state``'s rows and upserting ``rows`` (state, geo_id, votes) of other states, the clear
        and every row stamped at ``minute`` (and ``logical``); its record names the rows' keys, so a pass hears those
        keys alone and none under the cleared state."""
        epoch = stamp(minute, logical)
        delta = self._delta(table)
        delta.clears([{"state": state}], epoch=epoch)
        delta.rows([{"state": s, "geo_id": g, "votes": v, EPOCH_COLUMN: epoch} for s, g, v in rows], list(WRITTEN))
        self.log.keyed(table, [(s, g) for s, g, _ in rows], self._saved(delta), epoch)
        for scope in sorted({f"state:{state}", *(f"state:{s}" for s, _, _ in rows)}):
            self.lock.commit(scope)

    async def caught_up(self) -> None:
        """passes until the copy is current with the writer's every commit."""
        for _ in range(50):
            caught = await self.follower.catch_up()
            status = self.follower.status()
            if (
                caught
                and not isinstance(status.stamp, PartialStamp)
                and getattr(status.stamp, "epochs", None) == self.lock.epochs
                and not status.pending
                and not status.waiting_for_full
                and not status.waiting_for_file
            ):
                return
        raise AssertionError(f"not current: {self.follower.status()}")

    def version(self) -> Version:
        """what the copy's current version holds (one version, read once)."""
        store = self.shared.store
        with store.lease() as current, read_version(store.root, current.name) as mapped:
            tables = {name: mapped.tables[name] for name in (RESULTS, TALLIES)}
            # a record holding no entry has no part, and the version names no table of it
            entries = mapped.tables[self.record].to_pylist() if self.record in mapped.tables else []
            mark = mapped.tables[MARK_TABLE].column("mark").to_pylist()
            heard = (
                mapped.tables[copy_hooks.HEARD_TABLES].to_pylist() if copy_hooks.HEARD_TABLES in mapped.tables else []
            )
            return Version(
                name=current.name,
                mark=mark[0] if mark else None,
                rows={name: _keyed(tables[name]) for name in (RESULTS, TALLIES)},
                record=sorted(
                    (row[RECORD_BUCKET], row[RECORD_DEPTH], row["state"], row["geo_id"], row[RECORD_STAMP])
                    for row in entries
                ),
                heard=[(row["where"], row["name"]) for row in heard],
            )

    def close(self) -> None:
        self.follower.stop()


def _keyed(rows: Any) -> dict[tuple[str, int], tuple[int, int | None]]:
    return {(r["state"], r["geo_id"]): (r["votes"], r[EPOCH_COLUMN]) for r in rows.to_pylist()}


class Version:
    """one published version of the copy, as a test reads it: its name and mark, each table's rows (key -> (votes,
    epoch)), the record's entries (bucket, depth, state, geo_id, stamp) and what the hooks heard of its change."""

    def __init__(
        self,
        *,
        name: str,
        mark: int | None,
        rows: dict[str, dict[tuple[str, int], tuple[int, int | None]]],
        record: list[tuple[int, int, str, int, int]],
        heard: list[tuple[str, str]],
    ) -> None:
        self.name = name
        self.mark = mark
        self.rows = rows
        self.record = record
        self.heard = heard

    def buckets(self) -> list[int]:
        return sorted({entry[0] for entry in self.record})


def probes(table: str) -> float:
    """``copy_follower_record_probes_total`` of ``table`` so far."""
    return REGISTRY.get_sample_value("copy_follower_record_probes_total", {"table": table}) or 0.0


def clear_lookups(table: str) -> float:
    """``copy_follower_record_clear_lookups_total`` of ``table`` so far."""
    return REGISTRY.get_sample_value("copy_follower_record_clear_lookups_total", {"table": table}) or 0.0
