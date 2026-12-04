"""the owed-file holds table: the owed ``keys`` files of a bracket their owner has not yet written, and the cleanup floor
they hold.

**Why** (Pace 2026-12-03, the cleanup floor hold). A lost-write window too large for one record is recorded as a
bracket ``[s_min, s_max]`` naming an owed ``keys`` file (:mod:`~threetears.core.collections.lost_writes`): the table's
owning pod writes that file later, by reading every key stamped in the bracket through the table's restore index. Quiet
cleanup (:mod:`~threetears.core.collections.quiet_cleanup`) removes versions below the restore window's floor F, and F
follows the change log, not the owner: once the bracket's record ages out of the log, F may pass ``s_min`` while the
owner still owes the file, and the versions it would read are gone. So every such file holds its table's cleanup at
``cleanup_floor(s_min)`` until its owner confirms it written.

**Its rows.** One a held file: ``(table_name, s_min, file)``, its key, and ``s_max``. Only owed files that later read
L3 by the restore index get one: ``keys`` files of a bracket (``s_min`` and ``s_max`` both set). A ``cleared`` file
and a ``keys`` file of listed keys or of prefixes read nothing from L3 and get none (ruling 4, 2026-12-03).

- **Written** by the producer that names the file (the hub's lost-write recovery), right AFTER the log append that names
  it, never before (:func:`hold_owed_file`, idempotent). A crash between the two leaves that one file with no hold:
  cleanup is then as it was before holds.
- **Removed** when the owning pod confirms the file written, through the hub's door
  (``threetears.nats.owed_file_requests``), which calls :func:`confirm_owed_file`: one delete by the whole key.
- **Released whole** when the table is dropped (:func:`release_owed_files`, one delete by ``table_name``). A hold whose
  pod is gone stays until then: no time limit, no age rule. It is seen on the gauge
  ``threetears_quiet_cleanup_owed_hold`` (:mod:`~threetears.core.collections.quiet_cleanup`).
- **Read** by cleanup, one row a table a pass (:func:`oldest_owed_hold`). A stuck hold stops only its own table.
- **Offered back to its owner** by that same read: cleanup hands the oldest hold it found (:class:`OwedHold`, the
  row's key) to the owner's reminder, which checks its file on its volume and reports it written again. Why: an owner
  that wrote the file and restarted before the hub answered its report finds nothing else that names the file again
  (its fold hands over only files that do not yet read confirmed), so the hold row itself is the durable reminder; no
  list in memory, no statement more, no age rule.

**Where it lives.** In each owner's own schema, beside its tables and ``threetears_cleanup_progress``
(:data:`~threetears.core.collections.cleanup_progress.CLEANUP_PROGRESS_SCHEMA`): the hub writes the row there (it
names the schema), and the pod's cleanup reads its own. A consumer whose owner writes owed files declares it beside
its tables: its DDL is ``OWED_FILES_SCHEMA.create_statements(yugabyte=...)``.

**Its key.** ``(table_name, s_min, file)``, in that order: the oldest hold of a table is the first row of its
``table_name`` range in key order, one seek (PostgreSQL's btree; on YugabyteDB ``table_name`` is hashed and
``s_min, file`` are range columns ascending, so the range is in that order). No secondary index: a hold is written
once and deleted once, and every read is by the key's prefix or the whole key.
"""

from __future__ import annotations

from dataclasses import dataclass
from typing import Any, Final

from threetears.core.collections.schema_backed import BIGINT_TYPE, STRING_TYPE, Column, TableSchema
from threetears.core.eviction import Declared, Policy
from threetears.core.keyed import Sort, delete_keyed, keyset_page
from threetears.core.sql_fragments import quote_identifier
from threetears.core.tenancy import TENANT_BY_SCHEMA
from threetears.observe.metrics import counter

__all__ = [
    "OWED_FILES_SCHEMA",
    "OWED_FILES_TABLE",
    "OwedHold",
    "confirm_owed_file",
    "hold_owed_file",
    "oldest_owed_hold",
    "release_owed_files",
]

#: the owed-file holds table, in the owner's own schema beside the tables whose owed files it holds
OWED_FILES_TABLE: Final[str] = "threetears_owed_files"

#: the holds' events, by table and event: ``placed`` (:func:`hold_owed_file` ran: idempotent, so a retried append's
#: second call counts again), ``confirmed`` (:func:`confirm_owed_file` removed the hold), ``confirmed_absent`` (its
#: hold was already gone, or never written: a retried report) and ``released`` (:func:`release_owed_files`, one a
#: hold). Counted where each statement returns, nothing read to count it
_HOLDS = counter(
    "threetears_owed_file_holds_total",
    description="owed-file cleanup holds, by table and event (placed; confirmed: the owner reported the file written "
    "and the hold went; confirmed_absent: the hold was already gone; released: the table was dropped)",
    label_names=("table", "event"),
)

#: one row an owed ``keys`` file of a bracket its owner has not yet confirmed written
OWED_FILES_SCHEMA: Final = TableSchema(
    name=OWED_FILES_TABLE,
    primary_key=("table_name", "s_min", "file"),
    columns=[
        Column("table_name", STRING_TYPE),
        Column("s_min", BIGINT_TYPE),
        Column("file", STRING_TYPE),
        Column("s_max", BIGINT_TYPE),
    ],
    # it lives among the owner's tables, in the owner's own schema, so its tenancy is that schema
    tenancy=TENANT_BY_SCHEMA,
    l1_eviction=Declared(Policy.EVICTABLE, "cleanup reads its holds by key from L3; a cache of it may be dropped"),
)


async def hold_owed_file(pool: Any, schema: str, table: str, *, file: str, s_min: int, s_max: int) -> None:
    """hold ``table``'s cleanup for an owed ``keys`` file of the bracket ``[s_min, s_max]``: one insert by the key,
    nothing when the row is there already (idempotent, keyed by the file).

    Call it right AFTER the log append that names ``file`` lands, never before (ruling 2, 2026-12-03): a hold for a
    record never appended would hold cleanup for a file nobody owes. Only for a bracket's ``keys`` file: a ``cleared``
    file, or a ``keys`` file of listed keys or prefixes, reads nothing from L3 and is held by nothing.

    :param pool: the L3 the owner's schema lives in (a pool, a connection or the rail's proxy)
    :ptype pool: Any
    :param schema: the owner's schema, which holds ``table`` and its holds table
    :ptype schema: str
    :param table: the table whose owner owes the file
    :ptype table: str
    :param file: the owed file's name (``<table>/owed-<hex>.arrow``)
    :ptype file: str
    :param s_min: the bracket's lowest row epoch
    :ptype s_min: int
    :param s_max: the bracket's highest row epoch
    :ptype s_max: int
    :return: nothing
    :rtype: None
    :raises ValueError: for a bracket whose ``s_max`` is below its ``s_min``
    """
    if s_max < s_min:
        raise ValueError(f"an owed file's bracket is never empty: s_min {s_min} > s_max {s_max} for {file!r}")
    relation = ".".join(quote_identifier(part) for part in (schema, OWED_FILES_TABLE))
    # one row by its whole key; a second call for the same file (a retried append's caller) changes nothing
    await pool.execute(
        f"INSERT INTO {relation} (table_name, s_min, file, s_max) VALUES ($1, $2, $3, $4) "  # noqa: S608 - trusted identifier
        "ON CONFLICT (table_name, s_min, file) DO NOTHING",
        table,
        s_min,
        file,
        s_max,
    )
    _HOLDS.labels(table=table, event="placed").inc()


async def confirm_owed_file(pool: Any, schema: str, table: str, *, file: str, s_min: int) -> bool:
    """the owner confirmed ``file`` written: its hold goes, one delete by the whole key ``(table_name, s_min, file)``.
    The hub's door calls it for the VERIFIED pod's schema (``threetears.nats.owed_file_requests``).

    :param pool: the L3 the owner's schema lives in
    :ptype pool: Any
    :param schema: the owner's schema
    :ptype schema: str
    :param table: the table
    :ptype table: str
    :param file: the confirmed file's name, as the record named it
    :ptype file: str
    :param s_min: the record's ``s_min``, as it named it
    :ptype s_min: int
    :return: whether a hold was removed (False for one already removed, or never written: a confirm is idempotent)
    :rtype: bool
    """
    # the relation is written out here, the owner's schema before the holds table's own name, so the statement's
    # table (and so its key) is what its text says: a relation built elsewhere is one no reader of this code can tie
    gone = await delete_keyed(
        pool, f"{schema}.{OWED_FILES_TABLE}", by={"table_name": table, "s_min": s_min, "file": file}
    )
    _HOLDS.labels(table=table, event="confirmed" if gone.count > 0 else "confirmed_absent").inc()
    return gone.count > 0


async def release_owed_files(pool: Any, schema: str, table: str) -> int:
    """``table`` was dropped: every hold of it goes, one delete by ``table_name`` (its key's prefix). What releases a
    hold whose owner is gone; nothing else does (no time limit).

    :param pool: the L3 the owner's schema lives in
    :ptype pool: Any
    :param schema: the owner's schema
    :ptype schema: str
    :param table: the dropped table
    :ptype table: str
    :return: the holds released
    :rtype: int
    """
    gone = await delete_keyed(pool, f"{schema}.{OWED_FILES_TABLE}", by={"table_name": table})
    if gone.count:
        _HOLDS.labels(table=table, event="released").inc(gone.count)
    return gone.count


@dataclass(frozen=True, slots=True)
class OwedHold:
    """one hold's key: the table, its bracket's ``s_min`` and the owed file. What the owner reports when it has
    written the file (``threetears.nats.owed_file_requests.report_owed_file_written`` takes these three), so both the
    cleanup's reminder and the owner's write hook hand it over whole.

    :param table: the table whose cleanup it holds
    :ptype table: str
    :param s_min: the bracket's lowest row epoch, as the record named it
    :ptype s_min: int
    :param file: the owed file's name, as the record named it
    :ptype file: str
    """

    table: str
    s_min: int
    file: str


async def oldest_owed_hold(pool: Any, table: str) -> OwedHold | None:
    """``table``'s oldest hold, or None when it holds none: the first row of the key's ``table_name`` range, in key
    order (``s_min``, then ``file``). One keyed statement asking two rows (a page of one and its look past it),
    whatever the holds table holds: its key's prefix seeks the table's range, and its order is the key's. Its ``s_min``
    sets cleanup's floor; its ``file`` is what the owner is reminded of (module docstring, "Offered back to its owner"),
    read by the same statement, so the reminder costs no read.

    It reads the owner's own holds table, :data:`OWED_FILES_TABLE` on its search path, named here and nowhere else:
    the one table this read is ever of, so the statement's table and key are what its text says.

    :param pool: the L3, the pod's own schema on its search path
    :ptype pool: Any
    :param table: the table
    :ptype table: str
    :return: the oldest hold, or None
    :rtype: OwedHold | None
    """
    page = await keyset_page(
        pool,
        OWED_FILES_TABLE,
        columns=("s_min", "file"),
        by={"table_name": table},
        order=(Sort("s_min", cast="bigint"), Sort("file")),
        limit=1,
    )
    if not page.rows:
        return None
    row = page.rows[0]
    return OwedHold(table=table, s_min=int(row["s_min"]), file=str(row["file"]))
