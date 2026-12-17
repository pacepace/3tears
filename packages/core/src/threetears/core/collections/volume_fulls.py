"""a full on the delta-files volume: per (table, state) part files and a manifest naming them, fenced by term.

**Why.** A table that opts in to delta files (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_files`)
keeps every change on the shared volume, and nothing there expires on a timer, so a pod copy can always catch up
(``docs/design-pod-delta-files.md``). Its starting point, the full, lives on the same volume instead of the pod's NATS
Object Store (decision 7): a copy loads the full, then applies every delta newer than each part. L3 is never read
whole by a copy: with no full on the volume it waits for the writer to publish one (decision 14).

**Parts and a manifest** (decision 8). A full is one Arrow IPC file per (table, state), its
rows the table's columns typed as the L3 rail answers them, plus a manifest naming, per table, each part's file and the
version (the table's generation token, ``{incarnation}:{count}``) the part is current to, and the version the table as
a whole is current to (a state with no part holds no rows at it). A delta file may be named as a part (decision 16):
its delete markers are dropped as it loads, and any column beyond the table's own is left out. Files never change once
written; a new full is new parts for the states that changed plus a new manifest naming every part.

**Uncompressed, each key once, in key order** (0.96.2, Pace 2026-12-01: EFS space is no concern
here). A part is written with no codec inside (:func:`write_full_part`), so a copy's apply worker maps it and
copies it into the shared store as it is, never decoding it into its own memory: Arrow reads an uncompressed IPC file
off a memory map zero-copy, and a compressed one only by decoding every buffer into new memory. Its rows are each key
once, in the table's key order, and its metadata says so (:data:`ORDERED_METADATA`, the key they are ordered by), so
the copy cuts a state into its parts by slices and checks the order rather than sorting it. Why: cobalt prod
2026-12-01, a reports pod's serving process decoded every zstd part of a table into its own memory and held it until
the table's apply (2.6-3 GB), and the apply worker took, cut and sorted it again; pods reached 24-32 GiB. An older
writer's part (zstd, its rows in the order folded, nothing said of order) and an older delta file named as a part
(decision 16, zstd before 0.96.2) still load: decoded, and put in key order, a part at a time in the apply worker. A
delta file is written so too from 0.96.2 (``delta_files.build_file_table``), so a delta named as a part is uncompressed
and in key order like any part, and says so when its rows are each key once.

**Written as a copy's store holds it** (Pace asked, 2026-12-02, whether the writer should write a format
that is easy to read; it does). The writer's fold names, per state's part, the copy's part it is (``copy_parts.part_name`` of its one scope
value) and :data:`STORE_LAYOUT`, and writes the column tokens a store's part carries: the file's IPC bytes are then the
part. A copy whose rule holds the table a part a scope value (no run tiers, no packs, nothing computed or respelled)
copies those bytes into its store as the part, hashing them as they pass, and converts no row
(``shared_copy._loaded_as_is``): before, it mapped, checked, named, cut and wrote every row of every part again at every
start. A part of no layout (an older writer's, a delta named as the part, a table of no scope) and any table the copy
cuts otherwise load as before, so writers and copies upgrade at different times. The bytes still cross once: the store
is the pod's memory and the volume a network disk, and a store's version is linked, mapped and swept on its own
files. A per-run table loads newest first by its runs' ranges (``start_plan``), never whole files: its tiers are the
copy's own cut, which the writer does not make.

**Pieces with no whole file** (decision 59, :data:`PIECES_2_LAYOUT`: a full is the previous full plus what was
added). A per-run state may instead be written as pieces alone, cut by the stable cut (``full_pieces``):
:func:`write_state_pieces` writes only the pieces a fold's plan names, each a store file and a side file (the fold's
columns of the same rows), plus the state's newest and keep indexes, and names every other piece as before, its files
untouched. The part's rows and fingerprint are its pieces' sums, so what a fold writes follows its change, never the
state's size.

**Fenced by term** (decision 15). Every manifest is named by the writer's term (its write lease's, only ever going up
across handovers) and a sequence within the term: ``full-<term>-<seq>.json``. Readers take the highest term, then the
newest sequence in it. A writer that lost its lease and wakes to publish writes an older term's manifest, which no
reader takes and :func:`deletable_full_files` lists; nothing is overwritten, so a stale writer never replaces the
current writer's work. Where the term comes from is the writer's to settle; this module takes it as given.

**Published by rename** (decision 8). A manifest is written under a temporary name, flushed to disk, renamed to its
own name and the directory flushed: a reader sees the whole manifest or none, never part of one. A name already taken
is refused, never replaced: one writer holds a term (the lease), so nothing else makes a name of it.

**Kept and deleted.** The current manifest and the one it replaced (its ``previous``, which a reader that took it
before the publish may still be loading) are kept with every file they name; :func:`deletable_full_files` lists the
rest for the writer to delete after its own publish. Nothing calls it on a timer. It lists a delta file only when the
writer hands it covered ones, which a fold that keeps its delta files (``retention="keep"``, decision 51) never does.

**Fingerprinted** (decision 32). Each part's manifest entry carries :func:`rows_fingerprint` of its rows: each row's
columns, in name order, made canonical by a column type in Arrow (:data:`_FINGERPRINT_KINDS`, so the rail's types and
a copy's DuckDB types of the same values agree) and rendered as one length-prefixed text in DuckDB, hashed (MD5, 128
bits) and the hashes' two 64-bit halves each summed modulo 2**64, all a column at a time, never a row at a time in
Python: so the order rows are held in never counts and a row held twice does; with the row count and a short hash of
the columns and their kinds, so a copy holding other columns is told apart from one holding other rows, and the
format (:data:`FINGERPRINT_FORMAT`), so a part an older writer fingerprinted another way is never compared. A pod copy
fingerprints its own rows of a state held at the part's version the same way and compares
(:meth:`~threetears.core.collections.copy_follower.CopyFollower.check_drift`); the writer's sample of L3 by key
compares rows by the same per-row hash (:mod:`~threetears.core.collections.delta_drift`). One definition, here, for
both sides.

**Where.** Under the delta files' root (``THREETEARS_DELTA_FILES_DIR``), in ``.fulls/``: ``.fulls/manifests/`` and
``.fulls/parts/<table>/``. A table's delta files are ``<table>/<write>.arrow``; a table is an identifier, which never
begins with a dot, so no table's directory is ``.fulls``, and the delta files' orphan sweep, which looks only at the
files directly under each directory of the root, never reaches a part or a manifest.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import math
import os
import re
import time
import uuid
from collections.abc import Awaitable, Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, field, replace
from pathlib import Path, PurePosixPath
from types import MappingProxyType
from typing import TYPE_CHECKING, Any, Final, Protocol, runtime_checkable

from threetears.observe import get_logger
from threetears.observe.metrics import counter, histogram

from threetears.core.cache.duckdb import STAGE_PREFIX, StagedChange, WholeKind, fetch_arrow_sized
from threetears.core.collections.delta_files import (
    CHECKED_FILE_TYPE,
    FULL_TABLE_METADATA,
    ORDERED_METADATA,
    CheckedFile,
    DeltaFileUnreadableError,
    delta_file_version,
    in_key_order,
    one_batch,
    part_epochs_unknown,
    read_volume_file,
    unverified_volume_body,
    write_volume_file,
)
from threetears.core.collections.generation import split_generation_token
from threetears.core.collections.schema_backed import rail_arrow_types
from threetears.core.collections.volume_lookup import directory_on_volume, file_on_volume, on_volume
from threetears.core.ddl.row_epoch import EPOCH_COLUMN
from threetears.core.keyed import InlineDuckDB, read_state_arrow, run_inline

if TYPE_CHECKING:
    from threetears.core.collections.copy_follower import FollowedTable, FollowerStages
    from threetears.core.collections.copy_reads import CopyReads

try:
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.ipc as pa_ipc

    from threetears.core.arrow_keys import instant_seconds, utc_micros
    from threetears.core.collections.copy_parts import (
        TIER_BYTES,
        TIER_TARGET,
        newest_runs,
        part_name,
        run_list,
        run_list_of,
        tier_of,
        tier_part,
        tier_scope,
        with_run_list,
    )
    from threetears.core.collections.full_newest import PIECES_SCHEMA, newest_flags
    from threetears.core.collections.full_pieces import Piece, PiecesPlan, Written
    from threetears.core.shared_arrow import COLUMN_TOKENS_KEY, stamped

    _PYARROW = True
except ImportError:  # NOSILENT: the snapshot extra is optional; a full refuses without it, saying so
    _PYARROW = False

try:
    import duckdb

    from threetears.core.utils.duckdb_module import release_default_threads

    release_default_threads()

    _DUCKDB = True
except ImportError:  # NOSILENT: the snapshot extra is optional; a fingerprint needs it (the rows are hashed in DuckDB)
    _DUCKDB = False

__all__ = [
    "FINGERPRINT_CHECK_SECONDS",
    "ORDERED_METADATA",
    "FINGERPRINT_FORMAT",
    "FullAbsent",
    "FullManifest",
    "FullPart",
    "FullTable",
    "START_PLAN_ORDER",
    "StagedFull",
    "StaleTermError",
    "StatesNotSplitError",
    "VolumeFulls",
    "acurrent_full_manifest",
    "claim_holding",
    "claimed_holding",
    "current_full_manifest",
    "deletable_full_files",
    "fingerprint_columns",
    "fingerprint_comparable",
    "fingerprint_kinds",
    "fingerprint_sum",
    "every_full_data_mark",
    "full_data_marks",
    "full_table_floor",
    "other_columns_parts",
    "piece_bytes",
    "pieces_of",
    "take_segment",
    "publish_full_manifest",
    "read_full_part",
    "row_digests",
    "rows_fingerprint",
    "state_groups",
    "state_rows",
    "write_full_part",
    "write_state_pieces",
]

log = get_logger(__name__)

#: each copy's check of one part against the full's fingerprint (decision 32,
#: :meth:`~threetears.core.collections.copy_follower.CopyFollower.check_drift`), its seconds by outcome (counted by
#: outcome in ``copy_follower_drift_checks_total``): the copy's read of its rows and their fingerprint in a worker
#: process, observed once the check ends
FINGERPRINT_CHECK_SECONDS = histogram(
    "volume_fulls_fingerprint_check_seconds",
    description="seconds of a copy's check of one part of the full against its fingerprint (its own rows of the "
    "state read and fingerprinted), by outcome (equal, drift, skipped, not_current, version_unknown, no_fingerprint, "
    "other_columns)",
    label_names=("outcome",),
)

#: a copy's checks of each part it loads from the full (:meth:`VolumeFulls.stage`), by outcome: ``ok`` (its checksum
#: verified and its rows the count its manifest says), ``unreadable`` (damaged: its checksum failed), ``missing`` (not
#: on the volume), ``rows_differ`` (another count of rows than its manifest says), ``handed`` (staged by its file for
#: the copy's apply worker, which checks it as it loads it, :class:`_StagesPartFiles`). Any of the three failures fails
#: the copy's start
_PART_CHECKS = counter(
    "volume_fulls_part_checks_total",
    description="a copy's checks of each part of the full it loads (checksum, then the row count its manifest says), "
    "by outcome: ok, unreadable, missing, rows_differ, handed (checked by the copy's apply worker as it loads it); "
    "unreadable, missing or rows_differ fails the start",
    label_names=("outcome",),
)
#: each such check's seconds (the part read off the volume and verified), by outcome, on the copy's worker thread
_PART_CHECK_SECONDS = histogram(
    "volume_fulls_part_check_seconds",
    description="seconds of a copy's check of one part of the full it loads (read off the volume, checksum verified, "
    "rows counted), by outcome",
    label_names=("outcome",),
)

#: a copy's looks at a full holding one of its tables over other columns than the table's schema (a column added or
#: dropped in place by a newer table list, decision 12): the copy waits for the writer's fresh full, reading no L3
_OTHER_COLUMNS = counter(
    "volume_fulls_other_columns_total",
    description="a copy's looks at a full whose parts of a table were made over other columns than the table's "
    "schema: it waits for the writer's fresh full of the table, reading nothing from L3",
    label_names=("table",),
)

#: the fulls' directory under the delta files' root: a name no table's directory can take (a table is an identifier)
_FULLS: Final = ".fulls"
#: the manifests' directory, under :data:`_FULLS`
_MANIFESTS: Final = "manifests"
#: the parts' directory, under :data:`_FULLS`: one directory a table
_PARTS: Final = "parts"
#: a manifest's name: its term and sequence, zero-padded so a listing reads in order
_MANIFEST_NAME: Final = re.compile(r"^full-(\d{20})-(\d{20})\.json$")
#: the manifest's format when it names no :data:`PIECES_2_LAYOUT` part: such a manifest encodes byte for byte as before
#: format 2 existed, so an older reader takes it as it always did
_FORMAT: Final = 1
#: the manifest's format when it names a :data:`PIECES_2_LAYOUT` part, and only then. Why (design "a full is the previous
#: full plus what was added", section E): a pieces-2 part has no whole file, so a reader of format 1 alone (0.96.5,
#: 0.96.6) would misread it; it refuses this number instead. Every other number is refused
_FORMAT_PIECES: Final = 2
#: the newest writer holding's claim (decision 61), one small file under :data:`_FULLS`, read by name: no listing of
#: the manifests or parts lists it, so no clean-up deletes it
_HOLDING: Final = "holding.json"
#: a part's suffix: the delta files' own, so a delta named as a part reads the same way
_SUFFIX: Final = ".arrow"
#: the suffix of a file being written, before its rename; never a name a manifest holds
_PARTIAL_SUFFIX: Final = ".partial"
#: a table name as it may become a directory
_TABLE_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: the column a delta file marks its delete markers by (``delta_files._DELETED_COLUMN``): a delta named as a part
#: loads its rows, never its markers
_DELETED_COLUMN: Final = "_3tears_deleted"
#: a part's layout (:attr:`FullPart.layout`) when its file is one part of a copy's store byte for byte: uncompressed
#: Arrow IPC, one record batch, the rows of one scope value each key once in key order, typed as the rail answers them,
#: its column tokens in its metadata, closed by the volume's checksum trailer (which a copy leaves out). Raise it
#: whenever the shape a copy may take as is changes
STORE_LAYOUT: Final = "store-1"
#: a part's layout when its file holds the writer's own columns (the L3 table's, bookkeeping and all, as the fold reads
#: them) and its pieces (:attr:`FullPart.pieces`) hold the state's rows exactly as a copy's store holds them, each a
#: part byte for byte (:data:`STORE_LAYOUT`'s shape, in the consumer's declared store schema, ``write_full_part``'s
#: ``stored``): a per-run state's run-range tiers, or one piece the state's part. Why (Pace, 2026-12-02: the writer
#: writes the very columns the pod holds): the fold's file never equals the copy's schema (five L3 bookkeeping
#: columns, NUMERIC as text, the copy's computed columns missing), so a copy adopted none of it (reports wiring test:
#: ``parts_adopted`` 0 for every table). The file stays the fold's: the fold, its fingerprint and older copies read it
PIECES_LAYOUT: Final = "pieces-1"
#: a part's layout when it has no whole file (:attr:`FullPart.file` None): each of its pieces names a store file and a
#: side file beside it (:attr:`FullPiece.side`, the fold's columns of the same rows), with their bytes, fingerprint and
#: newest run time, so a fold rewrites only the pieces a change touches and reads no ``stat``. Its rows and fingerprint
#: are the sums over its pieces (:func:`fingerprint_sum`). Written only in a manifest of :data:`_FORMAT_PIECES`
PIECES_2_LAYOUT: Final = "pieces-2"
#: a part's schema metadata: its table, its state and the version it is current to
_TABLE_METADATA: Final = FULL_TABLE_METADATA
_SCOPE_METADATA: Final = b"threetears.full.scope"
_VERSION_METADATA: Final = b"threetears.full.version"

#: how often a copy with no full to load looks for one again (seconds): one listing of the manifests' directory
_DEFAULT_POLL_SECONDS: Final = 1.0
#: the kinds a fingerprint renders a column's value by, one an Arrow type the L3 rail answers
#: (:func:`~threetears.core.collections.schema_backed.rail_arrow_types`): text, an integer, a boolean, an instant; any
#: other renders as DuckDB's text of it
_FINGERPRINT_KINDS: Final = ("text", "int", "bool", "instant", "other")
#: the fingerprint's format, which every fingerprint opens with (``<format>:``): one of another format (``f1``, the
#: per-row BLAKE2b sum in Python, wrote none) is never compared, so a part an older writer fingerprinted reads as
#: ``no_fingerprint`` on a copy, never as drift. Raise it whenever the definition changes.
FINGERPRINT_FORMAT: Final = "f2"
#: the modulus each half of the rows' hashes is summed under
_HALF_MODULUS: Final = 1 << 64
#: an instant's text as :func:`~threetears.core.cache.base.stored_instant` spells it (``%S`` of a microsecond
#: timestamp carries its six places): the spelling the rail's text of an instant arrives in
_STORED_INSTANT_FORMAT: Final = "%Y-%m-%dT%H:%M:%S+00:00"
#: the rows a batch DuckDB scans a fingerprint's rows in: a batch a scan thread
_SCAN_BATCH_ROWS: Final = 32_768


class StaleTermError(RuntimeError):
    """a writer would publish a full under a term older than the current manifest's: another writer took the lease
    since, so this one's full is refused before it is written (readers would ignore it anyway).

    Raised too for a full from a holding of the write lease older than the one claimed on the volume
    (:func:`claim_holding`, decision 61): a later holding began since, maybe at the same term. Every round's stale path
    takes both alike (its files are kept for the next round, the parts it wrote left for the newest holding's
    clean-up), so the message alone tells them apart: no caller catches the holding's case by its own type."""


def fingerprint_kinds(types: Mapping[str, Any]) -> tuple[tuple[str, str], ...]:
    """each column's fingerprint kind (:data:`_FINGERPRINT_KINDS`), from its Arrow type, in column-name order: what
    :func:`rows_fingerprint` renders a row by. A copy passes the types the L3 rail answers its columns as, whatever its
    own backend keeps them as; a part's writer, its rows' own.

    :param types: column -> its Arrow type
    :ptype types: Mapping[str, pyarrow.DataType]
    :return: ``(column, kind)`` pairs, sorted by column
    :rtype: tuple[tuple[str, str], ...]
    """
    kinds: list[tuple[str, str]] = []
    for name, kind in types.items():
        if pa.types.is_string(kind) or pa.types.is_large_string(kind):
            kinds.append((name, "text"))
        elif pa.types.is_integer(kind):
            kinds.append((name, "int"))
        elif pa.types.is_boolean(kind):
            kinds.append((name, "bool"))
        elif pa.types.is_timestamp(kind):
            kinds.append((name, "instant"))
        else:
            kinds.append((name, "other"))
    return tuple(sorted(kinds))


def _canonical_column(values: Any, kind: str) -> Any:
    """one column as the fingerprint renders it, by its kind, in Arrow (a kernel a column, never a value at a time),
    so the rail's type and the type a copy keeps the same values as come out as one text: text stays text, a
    ``NUMERIC`` a copy keeps as a decimal is its digits at its scale, a timestamp a copy keeps in a text column is
    :func:`~threetears.core.cache.base.stored_instant`'s text of it; an integer is its digits; a boolean ``t`` or
    ``f``; an instant is the digits of its microseconds since the epoch in UTC, whether held as a timestamp or as ISO
    text (a timestamp or text naming no zone is the rail's UTC kept without it). Any other kind is left for DuckDB's
    text of it.

    :param values: the column
    :ptype values: pyarrow.ChunkedArray
    :param kind: its kind
    :ptype kind: str
    :return: the column as text; an ``other`` column as it is
    :rtype: pyarrow.ChunkedArray
    """
    held = values.type
    if kind == "instant":
        # the one reading of an instant every comparer takes (the files check's matches too), so a fingerprint, the
        # drift sample and a match never read one spelling apart
        return pc.cast(utc_micros(values), pa.string())
    if kind == "text" and pa.types.is_timestamp(held):
        utc = pc.cast(pc.cast(values, pa.timestamp("us", tz=held.tz), safe=False), pa.timestamp("us", tz="UTC"))
        return pc.strftime(utc, format=_STORED_INSTANT_FORMAT)
    if kind == "int":
        return pc.cast(pc.cast(values, pa.int64()), pa.string())
    if kind == "bool":
        return pc.if_else(pc.cast(values, pa.bool_()), "t", "f")
    if kind == "text":
        # text as it is; a decimal as its digits at its scale (``1.50``, as ``format(Decimal, "f")`` spells it)
        return pc.cast(values, pa.string())
    return values


def _rendered_rows(rows: Any, kinds: Sequence[tuple[str, str]]) -> tuple[Any, str]:
    """the rows made canonical (:func:`_canonical_column`), one column a kind, named by position, cut into batches
    DuckDB scans in parallel, and the SQL of each row's text over them: its columns in ``kinds``' order, each its text
    length-prefixed (``<bytes>:<text>``), a NULL ``-`` (never how a value starts), so the text names one row only.

    :param rows: the rows, holding every column ``kinds`` names
    :ptype rows: pyarrow.Table
    :param kinds: :func:`fingerprint_kinds` of the columns
    :ptype kinds: Sequence[tuple[str, str]]
    :return: the canonical rows and the row text's SQL expression
    :rtype: tuple[pyarrow.Table, str]
    :raises ImportError: without DuckDB
    """
    if not _DUCKDB:
        raise ImportError("a fingerprint hashes rows in DuckDB: install 3tears[snapshot]")
    columns = {f"c{at}": _canonical_column(rows.column(name), kind) for at, (name, kind) in enumerate(kinds)}
    canonical = pa.table(columns) if columns else pa.table({"c": pa.nulls(rows.num_rows)})
    pieces = []
    for at, values in enumerate(columns.values()):
        text = f"c{at}" if pa.types.is_string(values.type) else f"CAST(c{at} AS VARCHAR)"
        pieces.append(f"coalesce(CAST(strlen({text}) AS VARCHAR) || ':' || {text}, '-')")
    # zero-copy slices; one batch would be one scan thread (measured: 337k rows x 15 columns, 210 ms on one thread,
    # 40 ms on ten)
    batched = pa.Table.from_batches(canonical.to_batches(max_chunksize=_SCAN_BATCH_ROWS), canonical.schema)
    return batched, " || ".join(pieces) if pieces else "''"


#: fingerprinting is background work (a copy's drift check every 15 minutes, a fold's part write): one DuckDB thread,
#: never every core the pod sees beside its serving process. Measured on a 337k x 15-column part: 268-274 ms at one
#: thread against 63-67 ms at the default (all cores), well off the event loop either way (2026-11-24)
_FINGERPRINT_THREADS: Final = 1


def row_digests(rows: Any, kinds: Sequence[tuple[str, str]]) -> Any:
    """each row's hash, in the rows' order: the MD5 (hex) of its text (:func:`_rendered_rows`), computed in DuckDB a
    column at a time, never a row at a time in Python. The one per-row rule a full's fingerprint sums and the
    writer's sample compares by. CPU: run it in a worker process (or on a handful of rows).

    :param rows: the rows, holding every column ``kinds`` names
    :ptype rows: pyarrow.Table
    :param kinds: :func:`fingerprint_kinds` of the rows' columns
    :ptype kinds: Sequence[tuple[str, str]]
    :return: each row's hash
    :rtype: pyarrow.ChunkedArray
    """
    canonical, text = _rendered_rows(rows, kinds)
    with duckdb.connect(config={"threads": _FINGERPRINT_THREADS}) as con:
        # a projection over one Arrow scan keeps the rows' order (DuckDB's preserve_insertion_order, on by default)
        # right-sized, never DuckDB's one million-row batch: a writer's sample of a handful of rows keeps
        # buffers sized by its rows (cache.duckdb.fetch_arrow_sized)
        digests: Any = fetch_arrow_sized(con.from_arrow(canonical).select(f"md5({text}) AS digest"))
        return digests.column("digest")


def rows_fingerprint(rows: Any, kinds: Sequence[tuple[str, str]] | None = None) -> str:
    """the fingerprint of some rows (module docstring, "Fingerprinted"): ``f2:<columns>-<rows>-<sums>``, the format,
    the columns' and kinds' hash (8 hex digits), the row count, and each row's 128-bit MD5 (:func:`row_digests`) split
    in two 64-bit halves, each half summed over the rows modulo 2**64 (16 hex digits each), in DuckDB. The order the
    rows are held in never changes it; a row held twice, or a column more, does. Summed, not XORed: XOR cancels a row
    held twice, so ``{a, a, b}`` and ``{b, c, c}`` would agree; a sum moves by every row's hash however often it is
    held, and a changed row moves both halves by independent amounts (a miss is a 2**-128 chance). CPU: run it in a
    worker process.

    :param rows: the rows
    :ptype rows: pyarrow.Table
    :param kinds: :func:`fingerprint_kinds` of the columns to fingerprint; None takes the rows' own columns and types
    :ptype kinds: Sequence[tuple[str, str]] | None
    :return: the fingerprint, compared for equality only
    :rtype: str
    """
    if kinds is None:
        kinds = fingerprint_kinds({field.name: field.type for field in rows.schema})
    canonical, text = _rendered_rows(rows, kinds)
    with duckdb.connect(config={"threads": _FINGERPRINT_THREADS}) as con:
        # one MD5 a row, its two halves summed apart (UBIGINT sums are exact HUGEINTs below 2**64 rows)
        summed = (
            con.from_arrow(canonical)
            .select(f"md5_number({text}) AS h")
            .aggregate(f"count(*), sum((h >> 64)::UBIGINT), sum((h & {_HALF_MODULUS - 1}::UHUGEINT)::UBIGINT)")
            .fetchone()
        )
    assert summed is not None  # noqa: S101 -- an aggregate answers one row
    count, upper, lower = summed
    upper, lower = (upper or 0) % _HALF_MODULUS, (lower or 0) % _HALF_MODULUS
    return f"{FINGERPRINT_FORMAT}:{fingerprint_columns(kinds)}-{count}-{upper:016x}{lower:016x}"


#: a fingerprint of the current format, as :func:`rows_fingerprint` spells it: the columns' hash, the row count, and
#: the two 64-bit sums as 16 hex digits each
_FINGERPRINT_PARTS: Final = re.compile(
    rf"{re.escape(FINGERPRINT_FORMAT)}:(?P<columns>[0-9a-f]{{8}})-(?P<count>\d+)-(?P<upper>[0-9a-f]{{16}})"
    r"(?P<lower>[0-9a-f]{16})"
)


def fingerprint_sum(fingerprints: Sequence[str]) -> str:
    """the fingerprint of some rows put together from the fingerprints of its slices: the counts added and each
    64-bit half added modulo 2**64. It equals :func:`rows_fingerprint` of all the rows at once, whatever the slices
    and their order, because that fingerprint is itself a count and two sums over the rows (a full held as pieces
    fingerprints its state from its pieces' own, never by reading the state's rows). A slice of no rows adds nothing.
    Pure arithmetic over a handful of texts: no rows are read.

    :param fingerprints: each slice's :func:`rows_fingerprint`, all of the current format and of the same columns
    :ptype fingerprints: Sequence[str]
    :return: the fingerprint of all the slices' rows
    :rtype: str
    :raises ValueError: no fingerprints; one not of the current format (:data:`FINGERPRINT_FORMAT`); or two of other
        columns, whose rows are not comparable
    """
    if not fingerprints:
        raise ValueError("fingerprint_sum needs at least one fingerprint: no slices name no columns")
    columns: str | None = None
    count = upper = lower = 0
    for fingerprint in fingerprints:
        parts = _FINGERPRINT_PARTS.fullmatch(fingerprint)
        if parts is None:
            raise ValueError(
                f"fingerprint {fingerprint!r} is not of the current format ({FINGERPRINT_FORMAT}), so it cannot be "
                f"added to others"
            )
        if columns is None:
            columns = parts["columns"]
        elif parts["columns"] != columns:
            raise ValueError(
                f"fingerprints of other columns cannot be added: {parts['columns']} differs from {columns} "
                f"(in {fingerprint!r})"
            )
        count += int(parts["count"])
        upper = (upper + int(parts["upper"], 16)) % _HALF_MODULUS
        lower = (lower + int(parts["lower"], 16)) % _HALF_MODULUS
    return f"{FINGERPRINT_FORMAT}:{columns}-{count}-{upper:016x}{lower:016x}"


def fingerprint_comparable(fingerprint: str | None) -> bool:
    """whether a part's fingerprint is of this format (:data:`FINGERPRINT_FORMAT`), so a copy's own can be compared
    with it; one an older writer wrote (another format, or none) is not.

    :param fingerprint: the part's fingerprint
    :ptype fingerprint: str | None
    :return: whether it is comparable
    :rtype: bool
    """
    return fingerprint is not None and fingerprint.startswith(f"{FINGERPRINT_FORMAT}:")


def fingerprint_columns(kinds: Sequence[tuple[str, str]]) -> str:
    """the hash of some columns and their kinds a fingerprint of their rows opens with: a fingerprint opening with
    another is of other columns (a copy holding fewer than the full), whose rows are not comparable.

    :param kinds: :func:`fingerprint_kinds` of the columns
    :ptype kinds: Sequence[tuple[str, str]]
    :return: 8 hex digits
    :rtype: str
    """
    named = ",".join(f"{name}:{kind}" for name, kind in kinds)
    return hashlib.blake2b(named.encode(), digest_size=4).hexdigest()


@dataclass(frozen=True, slots=True)
class _ColumnKind:
    """a column's name and type tag: all :func:`~threetears.core.collections.schema_backed.rail_arrow_types` reads."""

    name: str
    column_type: str


def _columns_hash(kinds: Sequence[tuple[str, str]]) -> str:
    """the column hash (:func:`fingerprint_columns`) a part of a table made over these columns, typed as the L3 rail
    answers them, is fingerprinted with: what a full's part is compared with to tell a table whose columns changed in
    place (a newer table list adds them, with no reset and no recreate) from one at its schema (decision 12).

    :param kinds: every column of the table and its type tag, ``(column, column_type)``
    :ptype kinds: Sequence[tuple[str, str]]
    :return: 8 hex digits
    :rtype: str
    :raises ValueError: for a column the rail does not answer as one Arrow type
    """
    return fingerprint_columns(fingerprint_kinds(rail_arrow_types([_ColumnKind(name, kind) for name, kind in kinds])))


def other_columns_parts(entry: FullTable, kinds: Sequence[tuple[str, str]]) -> tuple[FullPart, ...]:
    """the parts of a table's full made over other columns than ``kinds``: by each part's fingerprint, whose column
    hash names the columns its rows were written with (decision 32). A part with no fingerprint of this format (an
    older writer's) cannot tell, and is not named.

    :param entry: the table in the full
    :ptype entry: FullTable
    :param kinds: every column of the table now and its type tag, ``(column, column_type)``
    :ptype kinds: Sequence[tuple[str, str]]
    :return: the parts over other columns; empty when every comparable part is over these
    :rtype: tuple[FullPart, ...]
    """
    opening = f"{FINGERPRINT_FORMAT}:{_columns_hash(kinds)}-"
    return tuple(
        part
        for part in entry.parts
        if part.fingerprint is not None
        and fingerprint_comparable(part.fingerprint)
        and not part.fingerprint.startswith(opening)
    )


@dataclass(frozen=True, slots=True)
class FullPiece:
    """one file of a state's part written as a copy's store holds it: a per-run state's tier (:func:`write_full_part`
    with ``runs``), the rows of a contiguous range of runs, highest range first in :attr:`FullPart.pieces`; or, with
    ``stored`` and no runs, the state's whole part (no run range).

    :ivar file: the file, relative to the delta files' root
    :ivar part: the copy's part it is: a tier (``copy_parts.tier_part``: the scope value's part, a level, the first and
        last run), or the state's part (``copy_parts.part_name``)
    :ivar rows: its rows
    :ivar first: its lowest run; None for a state's whole part
    :ivar last: its highest run; None for a state's whole part
    :ivar newest: whether it holds some group's newest row (``copy_parts.newest_runs``): a start loads these before
        it serves (``VolumeFulls.part_plan``), the rest as its back fill. A state's whole part always
    :ivar side: a :data:`PIECES_2_LAYOUT` part's piece only: the side file, relative to the root, holding the fold's
        columns of the same rows (bookkeeping columns included, NUMERIC as text), uncompressed, in key order; None for
        an older piece. The fields below are set exactly when this is
    :ivar bytes: the store file's bytes
    :ivar side_bytes: the side file's bytes
    :ivar fingerprint: :func:`rows_fingerprint` of the side file's rows
    :ivar at: the newest run time in the piece, in seconds since the epoch
    """

    file: str
    part: str
    rows: int
    first: int | None
    last: int | None
    newest: bool
    side: str | None = None
    bytes: int | None = None
    side_bytes: int | None = None
    fingerprint: str | None = None
    at: float | None = None

    def __post_init__(self) -> None:
        """refuse a piece with only some of the side fields: a pieces-2 piece names them all, an older one none.

        :raises ValueError: when some but not all are set
        """
        sides = (self.side, self.bytes, self.side_bytes, self.fingerprint, self.at)
        if any(value is not None for value in sides) and any(value is None for value in sides):
            raise ValueError(f"piece {self.part!r} names only some of its side, bytes, side_bytes, fingerprint and at")

    @property
    def tier(self) -> bool:
        """whether it is a run range of the state (a tier), not the state's whole part.

        :return: whether it is
        :rtype: bool
        """
        return self.first is not None and self.last is not None

    def encode(self) -> dict[str, Any]:
        """the piece as the manifest's JSON holds it.

        :return: the body
        :rtype: dict[str, Any]
        """
        body: dict[str, Any] = {"file": self.file, "part": self.part, "rows": self.rows, "newest": self.newest}
        if self.tier:
            body["first"], body["last"] = self.first, self.last
        if self.side is not None:
            # an older piece writes none of these, so a manifest of format 1 encodes as it always did
            body["side"], body["bytes"], body["side_bytes"] = self.side, self.bytes, self.side_bytes
            body["fingerprint"], body["at"] = self.fingerprint, self.at
        return body

    @classmethod
    def decode(cls, body: Mapping[str, Any]) -> FullPiece:
        """a piece from the manifest's JSON, its file checked to stay under the root.

        :param body: the body :meth:`encode` wrote
        :ptype body: Mapping[str, Any]
        :return: the piece
        :rtype: FullPiece
        """
        side = body.get("side")
        return cls(
            file=_relative_file(str(body["file"])),
            part=str(body["part"]),
            rows=int(body["rows"]),
            first=None if body.get("first") is None else int(body["first"]),
            last=None if body.get("last") is None else int(body["last"]),
            newest=bool(body["newest"]),
            side=None if side is None else _relative_file(str(side)),
            bytes=None if side is None else int(body["bytes"]),
            side_bytes=None if side is None else int(body["side_bytes"]),
            fingerprint=None if side is None else str(body["fingerprint"]),
            at=None if side is None else float(body["at"]),
        )


@dataclass(frozen=True, slots=True)
class FullPart:
    """one (table, state) part of a full.

    :ivar scope: the state, as the writer's seqlock names it (``state:TX``); None for a table with no scope
    :ivar file: the file, relative to the delta files' root: a part's own (``.fulls/parts/<table>/<id>.arrow``) or a
        delta file named as the part (``<table>/<write>.arrow``); None for a :data:`PIECES_2_LAYOUT` part, which has
        no whole file (its pieces' side files hold the fold's rows instead: :meth:`fold_files`)
    :ivar version: the table's generation token the part is current to: deltas of this version or older are in it
    :ivar rows: the rows it holds (a delta named as a part: its rows written, delete markers not counted)
    :ivar fingerprint: :func:`rows_fingerprint` of its rows, the table's columns (decision 32); None for a part an
        older writer wrote: a copy cannot compare it. A part carried to a new version unchanged keeps its own
    :ivar layout: :data:`STORE_LAYOUT` when the file is written as a copy's store holds one part
        (:func:`write_full_part` with ``scope_column``), so a copy whose rule holds the table a part a state takes its
        bytes as that part, no row converted (``shared_copy._loaded_as_is``); :data:`PIECES_LAYOUT` when the file is
        the fold's columns and its :attr:`pieces` are the store's (``stored``); None for any other file (an older
        writer's, a delta named as the part, a table of no scope): a copy converts it as before
    :ivar part: with :attr:`layout`, the copy's part the file is (``copy_parts.part_name`` of its rows' one scope
        value)
    :ivar pieces: a per-run state's rows again, cut by contiguous run range into files a copy's store holds as its
        tiers, highest range first (:class:`FullPiece`); empty for none. Beside :attr:`file`, never instead of it:
        an older copy and the writer's own fold read the state's one file (expand first), a copy that knows pieces
        takes them as its parts as they are. A :data:`PIECES_2_LAYOUT` part's pieces are its rows, each with its side
        file; its :attr:`rows` and :attr:`fingerprint` are their sums (:meth:`of_pieces`)
    :ivar keep: a :data:`PIECES_2_LAYOUT` part's keep index file, relative to the root; None when the table's keep rule
        keeps every row, and for every other layout
    :ivar newest_index: a :data:`PIECES_2_LAYOUT` part's newest-index file, relative to the root; None for every other
        layout
    """

    scope: str | None
    file: str | None
    version: str
    rows: int
    fingerprint: str | None = None
    layout: str | None = None
    part: str | None = None
    pieces: tuple[FullPiece, ...] = ()
    keep: str | None = None
    newest_index: str | None = None

    def __post_init__(self) -> None:
        """refuse a part whose form does not hold: a :data:`PIECES_2_LAYOUT` part has no whole file, a named part, at
        least one piece, every piece with its side file, and its rows and fingerprint the sums over its pieces; every
        other part has its whole file and no keep or newest index.

        :raises ValueError: when the form does not hold
        """
        if self.layout != PIECES_2_LAYOUT:
            if self.file is None or self.keep is not None or self.newest_index is not None:
                raise ValueError(f"part {self.scope!r} of layout {self.layout!r} needs its file and names no index")
            return
        if self.file is not None or self.part is None or not self.pieces:
            raise ValueError(f"part {self.scope!r} of layout {PIECES_2_LAYOUT} needs no file, a part and its pieces")
        if any(piece.side is None for piece in self.pieces):
            raise ValueError(f"part {self.scope!r} of layout {PIECES_2_LAYOUT} has a piece with no side file")
        rows = sum(piece.rows for piece in self.pieces)
        fingerprint = fingerprint_sum([str(piece.fingerprint) for piece in self.pieces])
        if self.rows != rows or self.fingerprint != fingerprint:
            raise ValueError(
                f"part {self.scope!r} holds {self.rows} rows, fingerprint {self.fingerprint!r}; its pieces sum to "
                f"{rows}, {fingerprint!r}"
            )

    @classmethod
    def of_pieces(
        cls,
        *,
        scope: str | None,
        version: str,
        part: str,
        pieces: Sequence[FullPiece],
        keep: str | None = None,
        newest_index: str | None = None,
    ) -> FullPart:
        """a :data:`PIECES_2_LAYOUT` part of ``pieces``, its rows and fingerprint their sums.

        :param scope: the state
        :ptype scope: str | None
        :param version: the generation token it is current to
        :ptype version: str
        :param part: the copy's part it is
        :ptype part: str
        :param pieces: its pieces, each with its side file, highest run range first
        :ptype pieces: Sequence[FullPiece]
        :param keep: its keep index file; None when the keep rule keeps every row
        :ptype keep: str | None
        :param newest_index: its newest-index file
        :ptype newest_index: str | None
        :return: the part
        :rtype: FullPart
        :raises ValueError: when a piece has no side file or two pieces' fingerprints are of other columns
        """
        return cls(
            scope=scope,
            file=None,
            version=version,
            rows=sum(piece.rows for piece in pieces),
            fingerprint=fingerprint_sum([str(piece.fingerprint) for piece in pieces]),
            layout=PIECES_2_LAYOUT,
            part=part,
            pieces=tuple(pieces),
            keep=keep,
            newest_index=newest_index,
        )

    @property
    def whole_file(self) -> str:
        """the part's whole file, for a reader of the old form only (:data:`PIECES_2_LAYOUT` has none).

        :return: the file, relative to the root
        :rtype: str
        :raises ValueError: for a :data:`PIECES_2_LAYOUT` part
        """
        if self.file is None:
            raise ValueError(f"part {self.scope!r} of layout {self.layout!r} has no whole file")
        return self.file

    def fold_files(self) -> tuple[str, ...]:
        """the files holding the part's rows in the fold's columns: the whole file, or each piece's side file.

        :return: the files, relative to the root
        :rtype: tuple[str, ...]
        """
        if self.file is not None:
            return (self.file,)
        return tuple(str(piece.side) for piece in self.pieces)

    def fold_bytes(self, root: Path) -> int:
        """the bytes of the part's rows in the fold's columns: a ``stat`` of the whole file, or the sum of its pieces'
        side bytes from the manifest, nothing read (the same number the whole file's ``stat`` gave).

        :param root: the delta files' root
        :ptype root: Path
        :return: the bytes
        :rtype: int
        """
        if self.file is not None:
            return (root / self.file).stat().st_size
        return sum(int(piece.side_bytes or 0) for piece in self.pieces)

    def store_bytes(self, root: Path) -> int:
        """the bytes of the part as a copy's store holds it: a ``stat`` of the whole file (as a copy sized it before
        format 2), or the sum of its pieces' store bytes from the manifest, nothing read.

        :param root: the delta files' root
        :ptype root: Path
        :return: the bytes
        :rtype: int
        """
        if self.file is not None:
            return (root / self.file).stat().st_size
        return sum(int(piece.bytes or 0) for piece in self.pieces)

    def identity(self) -> tuple[tuple[str, ...], str | None]:
        """what the part is: every file it names and its fingerprint. Two parts of equal identity hold the same rows.

        :return: ``(files, fingerprint)``
        :rtype: tuple[tuple[str, ...], str | None]
        """
        return self.own_files(), self.fingerprint

    @property
    def cut_by_run(self) -> bool:
        """whether the part is cut by run in its pieces: a store's layout whose every piece is a run range (a tier), so a
        copy plans any of its runs from the manifest alone (``VolumeFulls.part_plan``), nothing read. A
        :data:`PIECES_2_LAYOUT` part is too: it has no whole file to fall back to, so a start, a back fill and the
        writer's cut-by-run ask take its store pieces (order 8b).

        :return: whether it is
        :rtype: bool
        """
        layouts = (STORE_LAYOUT, PIECES_LAYOUT, PIECES_2_LAYOUT)
        return self.layout in layouts and bool(self.pieces) and all(p.tier for p in self.pieces)

    def own_files(self) -> tuple[str, ...]:
        """every file the part names: its own, its pieces' and their side files, and its keep and newest indexes.

        :return: the files, relative to the root
        :rtype: tuple[str, ...]
        """
        if self.file is not None:
            return (self.file, *(piece.file for piece in self.pieces))
        sides = tuple(str(piece.side) for piece in self.pieces)
        indexes = tuple(file for file in (self.keep, self.newest_index) if file is not None)
        return (*(piece.file for piece in self.pieces), *sides, *indexes)

    def encode(self) -> dict[str, Any]:
        """the part as the manifest's JSON holds it.

        :return: the body
        :rtype: dict[str, Any]
        """
        body: dict[str, Any] = {"scope": self.scope, "version": self.version, "rows": self.rows}
        if self.file is not None:
            # a pieces-2 part has none, and leaves it out
            body["file"] = self.file
        if self.fingerprint is not None:
            # left out when unknown: a manifest an older reader takes holds only the fields it knows
            body["fingerprint"] = self.fingerprint
        if self.layout is not None and self.part is not None:
            # an older reader ignores both and converts the file as it always did (expand first: pods and writers
            # upgrade at different times)
            body["layout"] = self.layout
            body["part"] = self.part
        if self.pieces:
            body["pieces"] = [piece.encode() for piece in self.pieces]
        if self.keep is not None:
            body["keep"] = self.keep
        if self.newest_index is not None:
            body["newest_index"] = self.newest_index
        return body

    @classmethod
    def decode(cls, body: Mapping[str, Any]) -> FullPart:
        """a part from the manifest's JSON, its file checked to stay under the root.

        :param body: the body :meth:`encode` wrote
        :ptype body: Mapping[str, Any]
        :return: the part
        :rtype: FullPart
        """
        scope = body["scope"]
        fingerprint = body.get("fingerprint")
        layout, part = body.get("layout"), body.get("part")
        known = layout is not None and part is not None
        keep, newest_index = body.get("keep"), body.get("newest_index")
        if known and layout == PIECES_2_LAYOUT:
            return cls(
                scope=None if scope is None else str(scope),
                file=None,
                version=str(body["version"]),
                rows=int(body["rows"]),
                fingerprint=None if fingerprint is None else str(fingerprint),
                layout=PIECES_2_LAYOUT,
                part=str(part),
                pieces=tuple(FullPiece.decode(piece) for piece in body.get("pieces", ())),
                keep=None if keep is None else _relative_file(str(keep)),
                newest_index=None if newest_index is None else _relative_file(str(newest_index)),
            )
        return cls(
            scope=None if scope is None else str(scope),
            file=_relative_file(str(body["file"])),
            version=str(body["version"]),
            rows=int(body["rows"]),
            fingerprint=None if fingerprint is None else str(fingerprint),
            layout=str(layout) if known else None,
            part=str(part) if known else None,
            pieces=tuple(FullPiece.decode(piece) for piece in body.get("pieces", ())) if known else (),
        )


@dataclass(frozen=True, slots=True)
class FullTable:
    """one table in a full.

    :ivar version: the generation token the table as a whole is current to: a state with no part holds no rows at it
    :ivar parts: its parts, one a state
    :ivar folded_below: the write version below which every delta file of the table whose commit landed is folded into
        this full, but those :attr:`open` names (``docs/design-pod-delta-files.md`` decision 53): a file's name carries its
        write's version (:func:`~threetears.core.collections.delta_files.delta_file_version`). None for a manifest an
        older writer published, which claims nothing: every file is then read as before
    :ivar open: the delta files below :attr:`folded_below` not folded into this full (told and not yet due, or waiting
        for the writer to confirm them, or a share of a write that has not committed its state), sorted
    :ivar commit_gated: whether every part was built under the rule "a row counts for a state only once that state
        committed at the row's own write" (owner, 2026-12-13; ``DeltaFolds``' "A share folds only once its write
        committed the state"): no part holds a row of a write that did not commit the part's state. False for a
        manifest an older or ungated writer published, and for a table rebuilt or recovered from L3 (those reads do not
        apply the rule yet). Written only when true, so an ungated full encodes byte for byte as before; an older reader
        ignores the key (``FullTable.decode`` reads its fields by name, as prod's 3tears of 2026-12-13 does; pinned by
        ``test_volume_full_commit_gated.py``). A copy refuses to start a table from a full without it while a scope of
        the table is withheld (``CopyFollower``'s ``UngatedFullRefusedError``)
    :ivar data_mark: ``(floor, data)``: the table's newest record that is not quiet-time cleanup's at or before the
        full's floor (:func:`full_table_floor`), as the writer knew it when it set that floor (the quiet pass's newest
        data read, a fold's own record), with the floor it is of; None when the writer said none (an older writer, a
        rebuild, a recovery). Read through :meth:`data_at`, which answers it only for that very floor, so a publish that
        moves the floor without saying the data drops it rather than lies. A copy loading the full starts with it as
        where its data stands (``GenerationMarks.adopt_full``). Written only when known, so an entry with none encodes
        byte for byte as before, and an older reader ignores the key (:meth:`decode` reads its fields by name).
        Why (cobalt dev 2026-12-16): a quiet move takes a full's floor to the log's head by the manifest alone; a copy
        cold-started from it handed the head (:1050283) out as its data mark until its first catch-up read the data
        (:945032), a file-set pass between recorded the head as the set's position, and 306 cuts were refused
    """

    version: str
    parts: tuple[FullPart, ...] = ()
    folded_below: int | None = None
    open: tuple[str, ...] = ()
    commit_gated: bool = False
    data_mark: tuple[str, str] | None = None

    def data_at(self, floor: str) -> str | None:
        """the table's newest data record at or before ``floor``, when this entry carries it for that very floor
        (:attr:`data_mark`): a mark of the floor's incarnation, naming a record, at or below it. None otherwise.

        :param floor: the floor a copy loads the table at (:func:`full_table_floor`)
        :ptype floor: str
        :return: the data's token, or None
        :rtype: str | None
        """
        if self.data_mark is None or self.data_mark[0] != floor:
            return None
        data, at = split_generation_token(self.data_mark[1]), split_generation_token(floor)
        if data is None or at is None or data[0] != at[0] or not 0 < data[1] <= at[1]:
            return None
        return self.data_mark[1]

    def kept_data_mark(self, table: str, records: Collection[str]) -> tuple[str, str] | None:
        """the data mark this entry is published with by a fold or recovery that may have moved its floor: the one it
        carries when it is of the floor the entry stands at now; else the floor itself when that is one of ``records``
        (a commit of the table the publish carried, so the table's newest data record at or before it is itself); else
        none, and a copy loading the full withholds the table's data mark until it reads it
        (``GenerationMarks.adopt_full``). Never a guess: a floor moved past the mark's onto no record known drops it.

        :param table: the table, for the floor's error
        :ptype table: str
        :param records: the tokens of the table's commits the publish carried, folded or not
        :ptype records: Collection[str]
        :return: ``(floor, data)``, or None
        :rtype: tuple[str, str] | None
        """
        try:
            floor = full_table_floor(table, self)
        except ValueError:
            # NOSILENT: versions that are no tokens, or of two incarnations, have no floor a copy loads at: no mark is
            # said, which only withholds a copy's mark until it reads the table's newest
            return None
        if self.data_at(floor) is not None:
            return self.data_mark
        return (floor, floor) if floor in records else None

    def covers(self, file: str) -> bool:
        """whether this full holds the change of ``file``, a delta file of the table, exactly by its name: its write's
        version below :attr:`folded_below` and not :attr:`open`. A file of the older, unversioned name, or any file
        under a full that claims nothing, is never covered (it is read as before).

        :param file: the file, under the root
        :ptype file: str
        :return: whether it is covered
        :rtype: bool
        """
        if self.folded_below is None:
            return False
        version = delta_file_version(file)
        return version is not None and version < self.folded_below and file not in self.open

    def floor(self) -> tuple[str, int] | None:
        """the position this table holds every record of its table through: its incarnation, and the oldest position
        of its parts of that incarnation (its version with no such part). What a restarted writer walks the log from
        (``DeltaFolds._relearn``), what a reset naming no file is judged history against
        (``DeltaFolds._fileless_past_full``), and what an operator's read-only check of a retained log judges such a
        record by (reports' ``scripts/check-fileless-resets.sh``).

        :return: (incarnation, position), or None when its version is no token
        :rtype: tuple[str, int] | None
        """
        held = split_generation_token(self.version)
        floor = None
        if held is not None:
            floor = (
                held[0],
                min(
                    (
                        parsed[1]
                        for parsed in (split_generation_token(part.version) for part in self.parts)
                        if parsed is not None and parsed[0] == held[0]
                    ),
                    default=held[1],
                ),
            )
        return floor

    def encode(self) -> dict[str, Any]:
        """the table as the manifest's JSON holds it.

        :return: the body
        :rtype: dict[str, Any]
        """
        body: dict[str, Any] = {"version": self.version, "parts": [part.encode() for part in self.parts]}
        if self.folded_below is not None:
            # left out when unknown: a manifest an older reader takes holds only the fields it knows
            body["folded_below"] = self.folded_below
            body["open"] = list(self.open)
        if self.commit_gated:
            # written only when true: an ungated table encodes as before, and an older reader ignores the key
            body["commit_gated"] = True
        if self.data_mark is not None:
            # written only when known: an entry with none encodes as before, and an older reader ignores the key
            body["data_mark"] = {"floor": self.data_mark[0], "data": self.data_mark[1]}
        return body

    @classmethod
    def decode(cls, body: Mapping[str, Any]) -> FullTable:
        """a table from the manifest's JSON; a manifest an older writer published names no coverage (decision 53's
        expand step: read, and claiming nothing).

        :param body: the body :meth:`encode` wrote
        :ptype body: Mapping[str, Any]
        :return: the table
        :rtype: FullTable
        """
        below = body.get("folded_below")
        said = body.get("data_mark")
        # an entry an older writer published says none: its copies withhold the table's data mark until they read it
        data_mark = (
            (said["floor"], said["data"])
            if isinstance(said, Mapping) and isinstance(said.get("floor"), str) and isinstance(said.get("data"), str)
            else None
        )
        return cls(
            version=str(body["version"]),
            parts=tuple(FullPart.decode(part) for part in body["parts"]),
            folded_below=None if below is None else int(below),
            open=tuple(sorted(_relative_file(str(file)) for file in body.get("open", ()))),
            commit_gated=body.get("commit_gated") is True,
            data_mark=data_mark,
        )

    def covered_as(self, *, folded_below: int | None, open_files: Iterable[str]) -> FullTable:
        """this table with the coverage a publish claims (decision 53): every file below ``folded_below`` but
        ``open_files`` folded. A file of the older name, or at or above ``folded_below``, is never listed open.

        :param folded_below: the version; None claims nothing
        :ptype folded_below: int | None
        :param open_files: the table's delta files not folded into the full
        :ptype open_files: Iterable[str]
        :return: the table
        :rtype: FullTable
        """
        if folded_below is None:
            return replace(self, folded_below=None, open=())
        listed = tuple(
            sorted(
                {
                    file
                    for file in open_files
                    if (version := delta_file_version(file)) is not None and version < folded_below
                }
            )
        )
        return replace(self, folded_below=folded_below, open=listed)


@dataclass(frozen=True, slots=True)
class FullManifest:
    """a published full: its term and sequence, the manifest it replaced, and each table's parts.

    :ivar term: the writer's term
    :ivar seq: its sequence within the term, from 1
    :ivar previous: the name of the manifest that was current when this one was published (kept beside it, since a
        reader may still be loading it); None for the first
    :ivar tables: each table's entry
    :ivar holding: the writer's holding of the write lease that published it (decision 61); None for a manifest a
        writer that passed no holding published, which reads as every manifest did before
    """

    term: int
    seq: int
    previous: str | None
    tables: Mapping[str, FullTable]
    holding: int | None = None

    @property
    def name(self) -> str:
        """the manifest's file name: its term, then its sequence.

        :return: the name
        :rtype: str
        """
        return _manifest_name(self.term, self.seq)

    def files(self) -> set[str]:
        """every file it names, relative to the root.

        :return: the files
        :rtype: set[str]
        """
        return {file for entry in self.tables.values() for part in entry.parts for file in part.own_files()}

    def encode(self) -> bytes:
        """the manifest as the JSON bytes its file holds.

        :return: the bytes
        :rtype: bytes
        """
        pieced = any(part.layout == PIECES_2_LAYOUT for entry in self.tables.values() for part in entry.parts)
        body = {
            "format": _FORMAT_PIECES if pieced else _FORMAT,
            "term": self.term,
            "seq": self.seq,
            "previous": self.previous,
            "tables": {name: entry.encode() for name, entry in sorted(self.tables.items())},
        }
        if self.holding is not None:
            # written only when known, so a manifest with none encodes byte for byte as before; an older reader
            # ignores the key (decode reads its fields by name)
            body["holding"] = self.holding
        return json.dumps(body, sort_keys=True).encode()

    @classmethod
    def decode(cls, raw: bytes) -> FullManifest:
        """a manifest read back.

        :raises ValueError: when it is not a manifest of format 1 or 2, or one of format 1 names a pieces-2 part
        :raises KeyError: when a field is missing
        """
        body = json.loads(raw)
        if body.get("format") not in (_FORMAT, _FORMAT_PIECES):
            raise ValueError(f"a full manifest of format {body.get('format')!r}, not {_FORMAT} or {_FORMAT_PIECES}")
        previous = body.get("previous")
        holding = body.get("holding")
        manifest = cls(
            term=int(body["term"]),
            seq=int(body["seq"]),
            previous=None if previous is None else str(previous),
            tables={str(name): FullTable.decode(entry) for name, entry in body["tables"].items()},
            holding=None if holding is None else int(holding),
        )
        pieced = any(part.layout == PIECES_2_LAYOUT for entry in manifest.tables.values() for part in entry.parts)
        if pieced and body["format"] != _FORMAT_PIECES:
            # an older reader would take this manifest as its own and misread the part with no whole file
            raise ValueError(f"a full manifest of format {body['format']!r} names a {PIECES_2_LAYOUT} part")
        return manifest


def _manifest_name(term: int, seq: int) -> str:
    return f"full-{term:020d}-{seq:020d}.json"


def _relative_file(file: str) -> str:
    """a manifest's file name, checked to stay under the root.

    :raises ValueError: when it is absolute or climbs out
    """
    path = PurePosixPath(file)
    if path.is_absolute() or ".." in path.parts or not path.parts:
        raise ValueError(f"a full names a file outside its root: {file!r}")
    return file


def _manifests_dir(root: Path) -> Path:
    return root / _FULLS / _MANIFESTS


def _fsync_directory(directory: Path) -> None:
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _write_renamed(final: Path, write: Any) -> None:
    """write ``final`` under a temporary name beside it, flush it, rename it into place and flush the directory, so a
    reader that opens the name sees the whole file or none. Refuses a name already taken: nothing is overwritten.

    :param final: the file
    :ptype final: Path
    :param write: writes the file's bytes to the open sink
    :ptype write: Callable[[BinaryIO], None]
    :raises FileExistsError: when ``final`` exists
    """
    final.parent.mkdir(parents=True, exist_ok=True)
    # by the volume's answer alone (volume_lookup): a volume error read as nothing there renamed over the file
    if on_volume(final):
        raise FileExistsError(f"{final} exists; a full's files are never overwritten")
    partial = final.parent / f".{final.name}.{uuid.uuid7().hex}{_PARTIAL_SUFFIX}"
    renamed = False
    try:
        with partial.open("wb") as sink:
            write(sink)
            sink.flush()
            os.fsync(sink.fileno())
        os.rename(partial, final)
        renamed = True
    finally:
        if not renamed:
            partial.unlink(missing_ok=True)
    _fsync_directory(final.parent)


def write_full_part(
    root: Path,
    table: str,
    scope: str | None,
    rows: Any,
    version: str,
    *,
    key: Sequence[str] | None = None,
    scope_column: str | None = None,
    runs: tuple[str, ...] | None = None,
    stored: Callable[[Any], Any] | None = None,
) -> FullPart:
    """save one (table, state) part of a full under ``root``: uncompressed Arrow IPC (module docstring), under a new
    name, written and renamed into place. Blocking: run it on a thread (the writer's fold runs it in its worker
    process).

    Given ``key``, the rows are written in its order (sorted here when they are not: the fold leaves the rows it kept,
    then the keys it merged), each key once, and the part says so (:data:`ORDERED_METADATA`). Why here: the writer
    holds one part's rows at a time already, in a worker process; a copy that sorted them would do it for every part
    of every table at every start, in its apply worker (2026-12-01).

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param scope: the state; None for a table with no scope
    :ptype scope: str | None
    :param rows: the part's rows, the table's columns
    :ptype rows: pyarrow.Table
    :param version: the generation token the rows are current to
    :ptype version: str
    :param key: the table's key columns, in key order: the rows are written in its order, each key once; None writes
        them in the order given, saying nothing of order
    :ptype key: Sequence[str] | None
    :param scope_column: with ``key`` and ``scope``, the table's scope column: a part whose rows hold one value of it
        is written as a copy's store holds that value's part (:data:`STORE_LAYOUT`: its column tokens in its metadata,
        ``shared_arrow.stamped``) and its manifest entry names the part (``copy_parts.part_name``), so a copy takes
        the file's bytes as its part, no row converted. Why (Pace asked, 2026-12-02, whether the writer should write a
        format that is easy to read; it does): the writer holds the part's rows in its worker already; a copy that cut,
        checked and re-wrote them did it for every part of every table at every start. None writes no layout
    :ptype scope_column: str | None
    :param runs: with a store layout, a per-run table's runs as its copy follows them (``FollowedTable.runs``: run
        column, time column, then any newest by): the state's rows are also written cut into pieces by contiguous run
        range (:func:`_cut_pieces`), each a file the copy's store holds as a tier, highest range first, beside the
        state's one file, each flagged when it holds a group's newest run
    :ptype runs: tuple[str, ...] | None
    :param stored: with ``scope_column``, the state's rows as a copy's store holds them, from its rows in key order
        (the fold's ``_stored``: the consumer's store schema, its computed columns computed): they are the pieces
        (:data:`PIECES_LAYOUT`; with ``runs`` its tiers, else one piece the state's part), the file stays the rows as
        given. The same rows, one for one in the same order (refused otherwise). None: the file is the store's part
        (:data:`STORE_LAYOUT`), as before
    :ptype stored: Callable[[pyarrow.Table], pyarrow.Table] | None
    :return: the part, to name in a manifest
    :rtype: FullPart
    :raises ValueError: when the table is not an identifier, or a key names more than one of the rows
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a full needs pyarrow: install 3tears[snapshot]")
    if not _TABLE_NAME.match(table):
        raise ValueError(f"a full's table must be an identifier, got {table!r}")
    file = f"{_FULLS}/{_PARTS}/{table}/{uuid.uuid7().hex}{_SUFFIX}"
    metadata = {_TABLE_METADATA: table.encode(), _VERSION_METADATA: version.encode()}
    if scope is not None:
        metadata[_SCOPE_METADATA] = scope.encode()
    if key is not None:
        rows = _in_key_order(table, scope, rows, tuple(key))
        metadata[ORDERED_METADATA] = json.dumps(list(key)).encode()
    part = None
    if key is not None and scope is not None and scope_column is not None:
        part = _store_part(rows, scope_column)
    store_rows = None
    if part is not None and stored is not None and key is not None:
        store_rows = _stored_rows(table, scope, rows, stored(rows), tuple(key))
    elif part is not None:
        # the column tokens a store's written part carries (fresh: this file's own content), so the file is the part
        # byte for byte and a copy's later write of it keeps the tokens of the columns it leaves
        metadata[COLUMN_TOKENS_KEY] = stamped(rows, None).schema.metadata[COLUMN_TOKENS_KEY]
    held = one_batch(rows.replace_schema_metadata(metadata))

    # closed by its checksum, as a delta file is: a damaged part is refused, never staged as other rows. Uncompressed:
    # a copy maps it in place (module docstring)
    _write_renamed(root / file, lambda sink: write_volume_file(sink, held))
    pieces: tuple[FullPiece, ...] = ()
    piece_rows = rows if store_rows is None else store_rows
    piece_metadata = {name: value for name, value in metadata.items() if name != COLUMN_TOKENS_KEY}
    if part is not None and runs is not None and key is not None:
        pieces = _cut_pieces(root, table, part, piece_rows, piece_metadata, tuple(key), runs)
    elif part is not None and store_rows is not None:
        pieces = (_whole_piece(root, table, part, store_rows, piece_metadata),)
    layout = None
    if part is not None:
        layout = STORE_LAYOUT if store_rows is None else PIECES_LAYOUT
    # its rows' fingerprint, taken here where they are written (the fold's worker process): what a copy compares its
    # own rows of the state with (decision 32)
    return FullPart(
        scope=scope,
        file=file,
        version=version,
        rows=held.num_rows,
        # the file's rows (the fold's columns), never the pieces': the fold's schema check and a copy's drift check read
        # it as they always did (other_columns_parts, CopyFollower.check_drift)
        fingerprint=rows_fingerprint(rows),
        layout=layout,
        part=part,
        pieces=pieces,
    )


def piece_bytes(state_bytes: int) -> int:
    """the bytes a per-run state's piece holds at most (a run larger than it alone is a piece of its own): the copy's
    own tier size (``copy_parts.TIER_BYTES``, 2 MiB), or the state's bytes over ``copy_parts.TIER_TARGET`` (8) where
    that is more.

    Why these numbers: they are the cut the copy itself makes of a whole change (``shared_copy._folded``: tiers of
    about ``TIER_BYTES``, ``TIER_TARGET`` at most a scope), so a state lands in at most about 8 pieces and none of the
    copy's merges is due on them (its bound merges a scope at ``copy_parts.TIER_MERGE_AT``, 20 tiers, and would
    rewrite a state cut finer at once). At lsf_projections' size (9,040,089 rows, about 1.1 GB, cobalt prod
    2026-12-01: ~120 bytes a row) a 2 MiB piece is ~17,000 rows and the largest states' ~150 MB an ~19 MB piece of
    ~160,000 rows, each under ``copy_follower.START_SEGMENT_ROWS`` (250,000), the most rows a start's step stages:
    a piece is never cut, so a step stays about that bound.

    :param state_bytes: the state's rows' bytes
    :ptype state_bytes: int
    :return: the bytes
    :rtype: int
    """
    return max(TIER_BYTES, -(-state_bytes // TIER_TARGET))


def _cut_pieces(
    root: Path,
    table: str,
    scope_part: str,
    rows: Any,
    metadata: Mapping[bytes, bytes],
    key: tuple[str, ...],
    runs_named: tuple[str, ...],
) -> tuple[FullPiece, ...]:
    """a per-run state's rows (each key once, in key order) written as pieces: contiguous run ranges, highest first,
    each up to :func:`piece_bytes` (a run never split: one larger alone is a piece of its own), each a store-layout
    file named as the copy's tier of its range (``copy_parts.tier_part``; levels by age, the newest 0 and no two
    alike, as ``shared_copy._folded`` levels them, so no merge by level is due). Arrow and NumPy over the runs, a
    filter a piece: never a Python object a row.

    **The order is by run number.** Ranges of run numbers are disjoint by construction, which is what the copy's tier
    lookup needs (``shared_copy._covered``). Run numbers follow time (a run's number is its start in 0.1 ms units, about
    5-30 s before it finished, in the local replay captures): highest first is newest first, except when upstream
    computes an older time under a new number. Seen once in four local captures (``replay-night-2026-11-02-test2``: a
    feed that replayed the night from its start, 2 of 203 adjacent runs going back in time, up to 37,139 s); 0 of 62,
    395 and 162 in the other three.

    :return: the pieces, highest range first
    """
    run, time_column, *newest_by = runs_named
    runs = rows.column(run).combine_chunks()
    distinct, counts = np.unique(runs.to_numpy(zero_copy_only=False), return_counts=True)  # one entry a run
    if not len(distinct):
        return ()
    row_bytes = rows.nbytes / max(rows.num_rows, 1)
    bound = piece_bytes(int(rows.nbytes))
    # each group's newest run, by its time as the copy's start judges it (``shared_copy.part_runs_job``): a piece
    # holding one loads before the copy serves
    newest = newest_runs(rows, key, run, pc.fill_null(instant_seconds(rows.column(time_column)), -np.inf), newest_by)
    groups: list[tuple[int, int]] = []  # function-local: a (first, last) a piece, highest first
    at = len(distinct)
    while at > 0:
        end, held_bytes = at, 0.0
        while at > 0 and (end == at or held_bytes + counts[at - 1] * row_bytes <= bound):
            held_bytes += counts[at - 1] * row_bytes
            at -= 1
        groups.append((int(distinct[at]), int(distinct[end - 1])))
    pieces: list[FullPiece] = []
    for level, (first, last) in enumerate(groups):
        mask = pc.and_(pc.greater_equal(runs, first), pc.less_equal(runs, last))
        piece_rows = rows.filter(mask)  # in the state's key order: a filter keeps it
        name = tier_part(scope_part, level, first, last)
        file = f"{_FULLS}/{_PARTS}/{table}/{uuid.uuid7().hex}{_SUFFIX}"
        held_metadata = dict(metadata)
        held_metadata[COLUMN_TOKENS_KEY] = stamped(piece_rows, None).schema.metadata[COLUMN_TOKENS_KEY]
        held = one_batch(piece_rows.replace_schema_metadata(held_metadata))
        _write_renamed(root / file, lambda sink, held=held: write_volume_file(sink, held))
        holds_newest = bool(pc.any(pc.and_(pc.greater_equal(newest, first), pc.less_equal(newest, last))).as_py())
        pieces.append(FullPiece(file, name, held.num_rows, first, last, holds_newest))
    return tuple(pieces)


def _stored_rows(table: str, scope: str | None, rows: Any, store_rows: Any, key: tuple[str, ...]) -> Any:
    """the state's rows as the store holds them (``stored``), held to be the file's rows one for one, in their order:
    the same count and the same key columns (Arrow ``equals``, whole columns), else refused.

    :raises ValueError: when they are not
    """
    if store_rows.num_rows != rows.num_rows or not store_rows.select(list(key)).equals(rows.select(list(key))):
        raise ValueError(
            f"a full's part of {table} {scope}: its rows as the store holds them are not its rows one for one in key "
            "order: a piece would serve other rows than the fold's"
        )
    return store_rows


def _whole_piece(root: Path, table: str, part: str, rows: Any, metadata: Mapping[bytes, bytes]) -> FullPiece:
    """a state's rows as the store holds them, written as one piece: the state's part (no run range), its column
    tokens stamped, newest (a start loads it before it serves)."""
    file = f"{_FULLS}/{_PARTS}/{table}/{uuid.uuid7().hex}{_SUFFIX}"
    held_metadata = dict(metadata)
    held_metadata[COLUMN_TOKENS_KEY] = stamped(rows, None).schema.metadata[COLUMN_TOKENS_KEY]
    held = one_batch(rows.replace_schema_metadata(held_metadata))
    _write_renamed(root / file, lambda sink: write_volume_file(sink, held))
    return FullPiece(file, part, held.num_rows, None, None, True)


def _store_part(rows: Any, scope_column: str) -> str | None:
    """the copy's part a state's rows are, as the copy names it (``copy_parts.part_name`` of the scope value's text,
    the cast its ``_scope_text`` makes): None when they hold no row, a null, or more than one value of the column (a
    part of several values is cut by the copy, never taken as one)."""
    if not rows.num_rows or scope_column not in rows.column_names:
        return None
    column = rows.column(scope_column)
    if column.null_count:
        return None
    values = pc.unique(column)  # one a state, never one a row
    if len(values) != 1:
        return None
    return part_name(str(pc.cast(values, pa.string())[0].as_py()))


def _in_key_order(table: str, scope: str | None, rows: Any, key: tuple[str, ...]) -> Any:
    """a part's rows in strictly ascending ``key`` order: as given when they are, else sorted (one part, in the
    writer's worker). A null in the key, or a key named twice, is refused: a part holds each key once.

    :raises ValueError: when a key is null or named twice
    """
    if rows.num_rows < 2:
        return rows
    if not in_key_order(rows, key):
        rows = rows.sort_by([(column, "ascending") for column in key])
        if not in_key_order(rows, key):
            raise ValueError(
                f"a full's part of {table} {scope} names a key more than once, or a null in its key {list(key)}: "
                "a part holds each key once"
            )
    return rows


#: a writer's marked piece name that dropped its range (``copy_parts.tier_part``: a scope over 60 characters,
#: ``<scope>-r-<level>-w<seq>.<ordinal>``): its level, which ``copy_parts.tier_of`` gives only for a ranged name
_UNRANGED_LEVEL: Final = re.compile(r"-r-(?P<level>\d+)-[cw]\d+\.\d+$")


def pieces_of(part: FullPart, root: Path | None = None) -> tuple[Piece, ...]:
    """a :data:`PIECES_2_LAYOUT` part's pieces as the stable cut's planner takes them
    (:class:`~threetears.core.collections.full_pieces.Piece`, for ``full_pieces.reach``), lowest range first: each its
    run range, rows, store bytes and newest time from the manifest, its level from its name (any form
    ``copy_parts.tier_part`` writes: unmarked, marked ``-w<seq>.<ordinal>``, or marked without its range), its store
    file as the piece's ``file``, by which :func:`write_state_pieces` finds the piece a plan keeps, and with ``root``
    its run list (``Piece.runs``) from its side file's footer (:func:`write_state_pieces` writes it there).

    **The run list** (``design-copy-writes-only-what-changed.md`` 2.1 and section 4, order C11) is what the fold
    routes by: a piece holds the runs its list names, so a run no piece holds is new whatever its number, and ranges may
    overlap. It is read from the side file's footer alone (``ipc.open_file`` on the mapped file reads the footer and
    no page of rows): one small read a piece, at most about 20 a state, never a row; it is not checksummed (hashing
    would read the whole state each fold), so it is checked against the manifest instead: its rows must be the piece's
    and its runs inside the piece's range, else the piece is refused. A piece written before the list (no key in its footer) has
    ``runs`` None: it holds every run in its range, as before.

    :param part: the state's part
    :ptype part: FullPart
    :param root: the delta files' root, to read each piece's run list from; None reads nothing (every ``runs`` None)
    :ptype root: Path | None
    :return: the pieces, lowest range first
    :rtype: tuple[Piece, ...]
    :raises ValueError: for a part of another layout, a piece not named as a tier, or a run list that does not match
        its piece
    """
    if part.layout != PIECES_2_LAYOUT:
        raise ValueError(f"part {part.scope!r} of layout {part.layout!r} is not cut by the stable cut")
    pieces: list[Piece] = []  # function-local: one a piece
    for piece in part.pieces:
        level = _piece_level(piece.part)
        if level is None or piece.first is None or piece.last is None:
            raise ValueError(f"piece {piece.part!r} of part {part.scope!r} is not a run range")
        pieces.append(
            Piece(
                first=piece.first,
                last=piece.last,
                rows=piece.rows,
                bytes=int(piece.bytes or 0),
                at=float(piece.at if piece.at is not None else -math.inf),
                level=level,
                part=piece.part,
                file=piece.file,
                runs=None if root is None else _footer_runs(root, piece),
            )
        )
    return tuple(sorted(pieces, key=lambda piece: piece.first))


def _piece_level(name: str) -> int | None:
    """a piece's level from its name, in any form ``copy_parts.tier_part`` writes; None for a name not a tier's."""
    tier = tier_of(name)
    if tier is not None:
        return tier[1]
    found = _UNRANGED_LEVEL.search(name) if tier_scope(name) is not None else None
    return None if found is None else int(found["level"])


def _footer_runs(root: Path, piece: FullPiece) -> Any:
    """a piece's run list from its side file's footer (``copy_parts.run_list_of``), None when it carries none,
    checked against its manifest entry (its rows the piece's, its runs inside the piece's range).

    :raises ValueError: when the list does not match the piece
    """
    if piece.side is None:
        return None
    body, _digest = unverified_volume_body(root / piece.side)
    listed = run_list_of(pa_ipc.open_file(pa.BufferReader(body)).schema.metadata)
    if listed is None:
        return None
    runs = np.asarray(listed.column("run").to_numpy(zero_copy_only=False), dtype=np.int64)
    rows = int(pc.sum(listed.column("rows")).as_py() or 0)
    first, last = int(piece.first or 0), int(piece.last or 0)  # set: pieces_of checked them
    if rows != piece.rows or (len(runs) and (int(runs[0]) < first or int(runs[-1]) > last)):
        raise ValueError(
            f"piece {piece.part!r}: its run list ({rows} rows, runs {runs[:1].tolist()}..{runs[-1:].tolist()}) does "
            f"not match its manifest ({piece.rows} rows, runs {piece.first}..{piece.last})"
        )
    return listed


def write_state_pieces(
    root: Path,
    table: str,
    scope: str,
    version: str,
    rows: Any,
    plan: PiecesPlan,
    *,
    part: str,
    previous: FullPart | None,
    key: Sequence[str],
    runs: Sequence[str],
    stored: Callable[[Any], Any],
    newest: Any,
    keep: Any = None,
) -> FullPart | None:
    """one state's part as the stable cut's plan says (decision 59, ``full_pieces``: a full is the previous full plus
    what was added): each piece the plan writes as a side file (the fold's columns of its rows) and a store file (the
    same rows as the copy's store holds them), the state's newest index and keep index as files beside them, and every
    piece the plan keeps named as the previous part names it, its files untouched. No whole file is written
    (:data:`PIECES_2_LAYOUT`). Blocking, CPU: run it in the writer's fold worker, as :func:`write_full_part`.

    **What is written follows the change.** Only ``rows`` are written, and they must be exactly the rows of the pieces
    the plan writes: every row's run in one written piece's run list (in its range for a piece of no list), and each
    written piece's row count the plan's.
    Anything else is refused, never written partly: a row in no written piece would be lost from the full, a count
    other than the plan's means the fold planned other rows than it hands.

    **Fingerprints.** Each piece's fingerprint is :func:`rows_fingerprint` of its side rows (the fold's columns, as the
    whole file's was); the part's is their sum (:func:`fingerprint_sum`, :meth:`FullPart.of_pieces`), equal to the
    fingerprint of the state's rows at once, so a copy's drift check compares the same value as before. A kept piece
    keeps its own: nothing of it is read.

    **Newest flags** come from the state's newest index (``full_newest.newest_flags``): a written piece's fresh, a
    kept piece's only gaining (its flag as the previous part holds it, or set when the index now names a run its run
    list names, or, with no list, a run in its range), so the flagged pieces always hold every group's newest row.
    Each written piece's side file carries its run list in its footer (:func:`pieces_of` reads it back).

    :param root: the delta files' root
    :ptype root: Path
    :param table: the table
    :ptype table: str
    :param scope: the state
    :ptype scope: str
    :param version: the generation token the rows are current to
    :ptype version: str
    :param rows: the rows of every piece the plan writes, the fold's columns, each key once: the reached pieces' rows
        after the change, the new runs', and the rows of every piece a merge takes (``PiecesPlan.merged_in`` too)
    :ptype rows: pyarrow.Table
    :param plan: ``full_pieces.plan`` of this change
    :ptype plan: PiecesPlan
    :param part: the copy's part the state is (``copy_parts.part_name`` of its scope value; the plan's pieces are named
        from it)
    :ptype part: str
    :param previous: the state's part before the change: a :data:`PIECES_2_LAYOUT` part, whose pieces the plan's kept
        ones are; None when the plan keeps none (a state's first pieces)
    :ptype previous: FullPart | None
    :param key: the table's key columns, in key order: each file's rows are written in it
    :ptype key: Sequence[str]
    :param runs: the table's runs as its copy follows them (``FollowedTable.runs``: run column, time column, then any
        newest by)
    :ptype runs: Sequence[str]
    :param stored: a piece's rows as the copy's store holds them, from its side rows in key order (the fold's
        ``_as_stored``): the same rows one for one, refused otherwise
    :ptype stored: Callable[[pyarrow.Table], pyarrow.Table]
    :param newest: the state's newest index after the change (``full_newest``), written as the part's newest-index file
    :ptype newest: pyarrow.Table
    :param keep: the state's keep index after the change (``DeltaKeepRule.settle``), written as the part's keep file;
        None for a rule that keeps every row (no file)
    :ptype keep: pyarrow.Table | None
    :return: the part, to name in a manifest; None when the plan leaves the state no piece (it holds no rows)
    :rtype: FullPart | None
    :raises ValueError: when the table is not an identifier, a row lies in no written piece, a written piece's rows
        are not the plan's count, a kept piece is not the previous part's, or the store rows are not the side rows
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a full needs pyarrow: install 3tears[snapshot]")
    if not _TABLE_NAME.match(table):
        raise ValueError(f"a full's table must be an identifier, got {table!r}")
    ordered_key = tuple(key)
    run, time_column = runs[0], runs[1]
    written = sorted(plan.written, key=lambda one: one.piece.first)
    rows = _in_key_order(table, scope, rows, ordered_key)
    place = _written_place(table, scope, rows.column(run), written)
    metadata = {
        _TABLE_METADATA: table.encode(),
        _VERSION_METADATA: version.encode(),
        _SCOPE_METADATA: scope.encode(),
    }
    side_metadata = {**metadata, ORDERED_METADATA: json.dumps(list(ordered_key)).encode()}
    fresh: list[FullPiece] = []  # function-local: one a piece written
    fresh_lists: list[Any] = []  # function-local: each written piece's run list, as its side file's footer carries it
    for at, one in enumerate(written):
        # take keeps the rows' key order
        side_rows = rows.take(pa.array(np.flatnonzero(place == at), pa.int64()))
        made, listed = _written_piece(
            root, table, scope, one.piece, side_rows, side_metadata, ordered_key, (run, time_column), stored
        )
        fresh.append(made)
        fresh_lists.append(listed)
    kept = _kept_pieces(scope, plan.kept, previous)
    if not fresh and not kept:
        return None
    kept_lists = {piece.file: piece.runs for piece in plan.kept}  # function-local, read-only: one a piece
    pieces = _flagged(fresh, kept, newest, run, [*fresh_lists, *(kept_lists.get(piece.file) for piece in kept)])
    newest_file = _index_file(root, table, newest, metadata)
    keep_file = None if keep is None else _index_file(root, table, keep, metadata)
    return FullPart.of_pieces(
        scope=scope, version=version, part=part, pieces=pieces, keep=keep_file, newest_index=newest_file
    )


def _written_place(table: str, scope: str, column: Any, written: Sequence[Written]) -> Any:
    """each row's written piece (its place in ``written``, lowest range first), by its run: NumPy over the run column,
    never a Python object a row. Refused when a row lies in no written piece, or a piece's rows are not the plan's
    count.

    **By run list** when every written piece carries one (``Piece.runs``: the plan's, and every plan of a fold that
    routes by run list): a row goes to the piece whose list names its run. Pieces' ranges may then overlap (a run no
    piece held is a piece of its own whatever its number, ``design-copy-writes-only-what-changed.md`` section 4), so a
    range would place a row in the wrong piece. **By range** otherwise (a plan whose merge took a piece written before
    the list, so ranges apart).

    :raises ValueError: when they are not, or two written pieces list one run
    """
    numbers = column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column
    if numbers.null_count:
        raise ValueError(f"a full's part of {table} {scope}: a row's run is null")
    values = np.asarray(numbers.to_numpy(zero_copy_only=False), dtype=np.int64)
    lists = [one.piece.runs for one in written]  # function-local: one a piece
    if written and all(listed is not None for listed in lists):
        place, inside = _listed_place(table, scope, values, lists)
    else:
        firsts = np.fromiter((one.piece.first for one in written), np.int64, len(written))
        lasts = np.fromiter((one.piece.last for one in written), np.int64, len(written))
        place = np.searchsorted(firsts, values, side="right") - 1
        inside = place >= 0
        inside[inside] = values[inside] <= lasts[place[inside]]
    if not inside.all():
        raise ValueError(
            f"a full's part of {table} {scope}: {int((~inside).sum())} rows lie in no piece the plan writes: they would "
            "be lost from the full"
        )
    counts = np.bincount(place, minlength=len(written))
    planned = np.fromiter((one.piece.rows for one in written), np.int64, len(written))
    if not np.array_equal(counts, planned):
        raise ValueError(
            f"a full's part of {table} {scope}: the rows handed per written piece ({counts.tolist()}) are not the "
            f"plan's ({planned.tolist()})"
        )
    return place


def _listed_place(table: str, scope: str, values: Any, lists: Sequence[Any]) -> tuple[Any, Any]:
    """each run's written piece by the pieces' run lists (sorted runs searched, one NumPy step), and whether a list
    names it.

    :raises ValueError: when two written pieces list one run
    """
    runs = np.concatenate(
        [np.asarray(listed.column("run").to_numpy(zero_copy_only=False), np.int64) for listed in lists]
    )
    owner = np.concatenate([np.full(listed.num_rows, at, np.int64) for at, listed in enumerate(lists)])
    order = np.argsort(runs, kind="stable")
    runs, owner = runs[order], owner[order]
    if len(runs) > 1 and bool((runs[1:] == runs[:-1]).any()):
        raise ValueError(f"a full's part of {table} {scope}: two pieces the plan writes list one run")
    found = np.searchsorted(runs, values)
    inside = found < len(runs)
    inside[inside] = runs[found[inside]] == values[inside]
    place = np.full(len(values), -1, np.int64)
    place[inside] = owner[found[inside]]
    return place, inside


def _written_piece(
    root: Path,
    table: str,
    scope: str,
    piece: Piece,
    side_rows: Any,
    metadata: Mapping[bytes, bytes],
    key: tuple[str, ...],
    runs: tuple[str, str],
    stored: Callable[[Any], Any],
) -> tuple[FullPiece, Any]:
    """one piece a plan writes: its side file (the fold's columns, its run list in its footer), its store file (the
    copy's, its column tokens stamped), each under a new name, and its manifest entry with both files' bytes, the side
    rows' fingerprint and newest time. Its newest flag is set later, from the index (:func:`_flagged`).

    **The run list** (``copy_parts.with_run_list``) is computed from the rows written, never taken from the plan: it
    is what the next fold routes by (:func:`pieces_of`), so it must be the file's own runs.

    **Why the side file's footer, not the store file's** (order C11, measured 2026-12-07): an Arrow IPC file carries
    its schema's metadata twice (its first message and its footer), so the list adds 1,136 bytes to a file of one run,
    1,664 to one of 12 runs and 49,088 to one of 1,000. A piece's store bytes are what the planner sizes it by
    (:attr:`FullPiece.bytes`, ``FullPart.store_bytes``), so a list there moves every piece's size and with it every
    cut and merge; the side file's bytes size nothing. The copy's adoption of a piece by its run list
    (``design-copy-writes-only-what-changed.md`` 2.4) needs it in the store file too: that is not written here.

    :return: the manifest entry and the run list
    """
    run, time_column = runs
    store_rows = _stored_rows(table, scope, side_rows, stored(side_rows), key)
    store_metadata = dict(metadata)
    store_metadata[COLUMN_TOKENS_KEY] = stamped(store_rows, None).schema.metadata[COLUMN_TOKENS_KEY]
    listed = run_list(side_rows, run, time_column)
    side = f"{_FULLS}/{_PARTS}/{table}/{uuid.uuid7().hex}{_SUFFIX}"
    file = f"{_FULLS}/{_PARTS}/{table}/{uuid.uuid7().hex}{_SUFFIX}"
    side_held = one_batch(with_run_list(side_rows.replace_schema_metadata(dict(metadata)), listed))
    store_held = one_batch(store_rows.replace_schema_metadata(store_metadata))
    side_bytes = _written_file(root / side, side_held)
    store_bytes = _written_file(root / file, store_held)
    seconds = pc.max(instant_seconds(side_rows.column(time_column))).as_py()
    made = FullPiece(
        file=file,
        part=piece.part,
        rows=side_held.num_rows,
        first=piece.first,
        last=piece.last,
        newest=False,
        side=side,
        bytes=store_bytes,
        side_bytes=side_bytes,
        fingerprint=rows_fingerprint(side_rows),
        # a null time below every other, as the planner and the newest index read it
        at=-math.inf if seconds is None else float(seconds),
    )
    return made, listed


def _kept_pieces(scope: str, kept: Sequence[Piece], previous: FullPart | None) -> list[FullPiece]:
    """the pieces a plan keeps, as the previous part names them (found by their store file): nothing read or written.

    :raises ValueError: when one is not a piece of the previous :data:`PIECES_2_LAYOUT` part
    """
    if not kept:
        return []
    if previous is None or previous.layout != PIECES_2_LAYOUT:
        raise ValueError(f"a plan of {scope} keeps pieces of no {PIECES_2_LAYOUT} part")
    named = {piece.file: piece for piece in previous.pieces}  # function-local, read-only: one a piece
    found = [named.get(str(piece.file)) for piece in kept]
    missing = [piece.part for piece, one in zip(kept, found, strict=True) if one is None]
    if missing:
        raise ValueError(f"a plan of {scope} keeps pieces its previous part does not name: {missing}")
    return [one for one in found if one is not None]


def _flagged(
    fresh: Sequence[FullPiece], kept: Sequence[FullPiece], newest: Any, run: str, lists: Sequence[Any]
) -> tuple[FullPiece, ...]:
    """the state's pieces, highest range first as the manifest lists them, each with its newest flag from the state's
    newest index (``full_newest.newest_flags``, by each piece's run list, by range for a piece with none): a written
    piece's judged fresh, a kept piece's only gaining. One row a piece, never a row of the state. ``lists`` are the
    pieces' run lists, ``fresh`` then ``kept``."""
    held = [*fresh, *kept]  # function-local
    order = sorted(range(len(held)), key=lambda at: int(held[at].first or 0), reverse=True)
    pieces = pa.table(
        {
            "first": pa.array([held[at].first for at in order], pa.int64()),
            "last": pa.array([held[at].last for at in order], pa.int64()),
            "at": pa.array([held[at].at for at in order], pa.float64()),
        },
        schema=PIECES_SCHEMA,
    )
    before = pa.array([None if at < len(fresh) else held[at].newest for at in order], pa.bool_())
    flags = newest_flags(newest, run, pieces, before, lists=[lists[at] for at in order]).to_numpy(zero_copy_only=False)
    return tuple(replace(held[at], newest=bool(flag)) for at, flag in zip(order, flags, strict=True))


def _written_file(final: Path, held: Any) -> int:
    """write one volume file (:func:`_write_renamed`, closed by its checksum) and answer its bytes, as written: no
    ``stat`` after."""
    size = 0

    def write(sink: Any) -> None:
        nonlocal size
        write_volume_file(sink, held)
        size = sink.tell()

    _write_renamed(final, write)
    return size


def _index_file(root: Path, table: str, index: Any, metadata: Mapping[bytes, bytes]) -> str:
    """one of a state's index files (its newest index, its keep index) under a new name beside its pieces: uncompressed
    Arrow IPC closed by its checksum, as every file of a full, read back whole by the fold (``read_volume_file``)."""
    file = f"{_FULLS}/{_PARTS}/{table}/{uuid.uuid7().hex}{_SUFFIX}"
    held = one_batch(index.replace_schema_metadata({**(index.schema.metadata or {}), **metadata}))
    _write_renamed(root / file, lambda sink: write_volume_file(sink, held))
    return file


def read_full_part(root: Path, part: FullPart) -> Any:
    """a part's rows off the volume, its checksum verified first: a delta file named as the part read without its
    delete markers. Blocking: run it on a thread.

    :param root: the delta files' root
    :ptype root: Path
    :param part: the part
    :ptype part: FullPart
    :return: its rows, every column its file holds but the markers' flag
    :rtype: pyarrow.Table
    :raises DeltaFileUnreadableError: when the file is damaged (never read as other rows)
    :raises FileNotFoundError: when it is not on the volume
    """
    rows = read_volume_file(root / part.whole_file)
    if _DELETED_COLUMN in rows.column_names:
        # a delta named as the part: its rows written, never its delete markers
        rows = rows.filter(pc.invert(rows.column(_DELETED_COLUMN))).drop_columns([_DELETED_COLUMN])
    return rows


def _listed_manifests(root: Path) -> list[tuple[int, int, str]]:
    """every published manifest under ``root``, as (term, seq, name), oldest first; a temporary one is not listed."""
    directory = _manifests_dir(root)
    # by the volume's answer alone (volume_lookup): a volume error read as no manifest at all, so a copy saw no full
    # and a writer published one naming no previous, past a higher term's
    if not directory_on_volume(directory):
        return []
    listed = []
    for path in directory.iterdir():
        matched = _MANIFEST_NAME.match(path.name)
        if matched is not None:
            listed.append((int(matched.group(1)), int(matched.group(2)), path.name))
    return sorted(listed)


def _read_manifest(root: Path, name: str) -> FullManifest:
    return FullManifest.decode((_manifests_dir(root) / name).read_bytes())


def current_full_manifest(root: Path) -> FullManifest | None:
    """the manifest readers take: the highest term, then the newest sequence in it; None when none is published.
    Blocking: run it on a thread.

    :param root: the delta files' root
    :ptype root: Path
    :return: the manifest
    :rtype: FullManifest | None
    :raises ValueError: when the current manifest does not read back (never skipped for an older one: an older term's
        may be a stale writer's)
    """
    listed = _listed_manifests(root)
    if not listed:
        return None
    term, seq, name = listed[-1]
    manifest = _read_manifest(root, name)
    if (manifest.term, manifest.seq) != (term, seq):
        raise ValueError(f"full manifest {name} says term {manifest.term} seq {manifest.seq}")
    return manifest


async def acurrent_full_manifest(root: Path) -> FullManifest | None:
    """:func:`current_full_manifest` awaited from the event loop: its directory listing and file read run on a thread
    here, the one place that does so, so no caller (in 3tears or a consumer) starts a thread of its own for it.

    :param root: the delta files' root
    :ptype root: Path
    :return: the manifest
    :rtype: FullManifest | None
    :raises ValueError: when the current manifest does not read back
    """
    return await asyncio.to_thread(current_full_manifest, root)


def full_data_marks(root: str, tables: tuple[str, ...]) -> tuple[tuple[str | None, str | None], ...]:
    """each of ``tables``' floor in the current full (:func:`full_table_floor`) and the writer's data mark for that
    very floor (:meth:`FullTable.data_at`); ``(None, None)`` for a table the full does not hold or whose versions name
    no floor, and for every table when no full is published or the current manifest does not read back: an answer that
    vouches nothing. A worker's job (blocking): the manifest's JSON is decoded there and only these pairs come back.

    What a full's quiet check (``cut_updates.check_full``) asks where the epoch log has aged past the pin and the durable
    list cannot cover the span: the mark says the table's newest data record at or before the floor, so no data record
    lies after it up to the floor.

    Reads, by name: the manifests directory (a current manifest and the one it replaced, :func:`deletable_full_files`
    deleting the rest) and the current manifest.

    :param root: the delta files' root
    :ptype root: str
    :param tables: the tables
    :ptype tables: tuple[str, ...]
    :return: per table, in order, its floor and data mark
    :rtype: tuple[tuple[str | None, str | None], ...]
    """
    manifest = _readable_full_manifest(root)
    return tuple(_data_mark_of(manifest, table) for table in tables)


def every_full_data_mark(root: str) -> tuple[tuple[str, str | None, str | None], ...]:
    """every table's floor and data mark in the current full (:func:`full_data_marks`, each table the manifest holds):
    ``(table, floor, data mark)``; nothing when no full is published or the current manifest does not read back. A
    worker's job (blocking): the manifest's JSON is decoded there and only these triples come back, one a table of the
    full (tens, never rows).

    What a move's checks read once (``delta_list.QuietSpans.full_data_marks``): every refused cut of a move asks the
    same manifest, so one decode answers them all, whatever tables each asks.

    :param root: the delta files' root
    :ptype root: str
    :return: per table of the full, its floor and data mark
    :rtype: tuple[tuple[str, str | None, str | None], ...]
    """
    manifest = _readable_full_manifest(root)
    if manifest is None:
        return ()
    return tuple((table, *_data_mark_of(manifest, table)) for table in sorted(manifest.tables))


def _readable_full_manifest(root: str) -> FullManifest | None:
    """the current full manifest, None when none is published or it does not read back. Blocking."""
    try:
        return current_full_manifest(Path(root))
    except OSError, ValueError, KeyError:
        # NOSILENT: a manifest that cannot be read vouches nothing, and the check that asked refuses loudly (its
        # WARNING and refused-fulls count)
        return None


def _data_mark_of(manifest: FullManifest | None, table: str) -> tuple[str | None, str | None]:
    """``table``'s floor in ``manifest`` and its data mark for that floor; ``(None, None)`` where it vouches nothing."""
    entry = None if manifest is None else manifest.tables.get(table)
    floor: str | None = None
    if entry is not None:
        try:
            floor = full_table_floor(table, entry)
        except ValueError:
            # NOSILENT: versions that are no tokens, or of two incarnations, name no floor: nothing vouched
            floor = None
    return floor, None if entry is None or floor is None else entry.data_at(floor)


def claimed_holding(root: Path) -> tuple[int, int] | None:
    """the newest writer holding's claim on the volume (decision 61, :func:`claim_holding`), as ``(term, holding)``:
    one small file read by name. Blocking: run it on a thread.

    :param root: the delta files' root
    :ptype root: Path
    :return: the claim; None when no writer that passes a holding has claimed the volume
    :rtype: tuple[int, int] | None
    :raises OSError: when the volume fails the read with anything but "not there"
    :raises ValueError: when the file is not a claim
    """
    try:
        raw: bytes | None = (root / _FULLS / _HOLDING).read_bytes()
    except FileNotFoundError:  # NOSILENT: no writer passing a holding has claimed the volume: nothing is fenced by one
        raw = None
    body = json.loads(raw) if raw is not None else None
    return None if body is None else (int(body["term"]), int(body["holding"]))


def _holding_claim(term: int, holding: int) -> bytes:
    """a holding's claim as the file holds it, the text :func:`claimed_holding` parses: two numbers, written once per
    holding of the write lease. No row passes here, so it is no slow path: the JSON is the claim file's own form.

    :param term: the writer's term
    :ptype term: int
    :param holding: the holding's number
    :ptype holding: int
    :return: the claim file's bytes
    :rtype: bytes
    """
    return json.dumps({"term": term, "holding": holding}, sort_keys=True).encode()


def claim_holding(root: Path, *, term: int, holding: int) -> tuple[int, int]:
    """claim the volume for a holding of the write lease (decision 61): from now on a publish or a clean-up of an
    older ``(term, holding)`` is refused (:func:`publish_full_manifest`, :func:`deletable_full_files`). Written only
    when above the claim on the volume, under a temporary name, flushed and renamed over it. Call it at the holding's
    start, before its first round. Blocking: run it on a thread.

    Why a file and not the lease alone: a round runs in a worker process and may go on after its pod let go of the
    lease (the quiet fold before letting go); the volume is what both pods' rounds share. Only a holder of the lease
    calls this, and holdings follow one another, so no two claims race.

    :param root: the delta files' root
    :ptype root: Path
    :param term: the writer's term at its start (the write's version)
    :ptype term: int
    :param holding: the holding's number: the write lease's KV revision when the holding began (``HeldLease.holding``)
    :ptype holding: int
    :return: the claim on the volume after this call: this one, or a later one already there
    :rtype: tuple[int, int]
    :raises OSError: when the volume fails the read or the write
    """
    mine = (term, holding)
    claimed = claimed_holding(root)
    if claimed is None or mine > claimed:
        final = root / _FULLS / _HOLDING
        final.parent.mkdir(parents=True, exist_ok=True)
        partial = final.parent / f".{_HOLDING}.{uuid.uuid7().hex}{_PARTIAL_SUFFIX}"
        raw = _holding_claim(term, holding)
        replaced = False
        try:
            with partial.open("wb") as sink:
                sink.write(raw)
                sink.flush()
                os.fsync(sink.fileno())
            os.replace(partial, final)
            replaced = True
        finally:
            if not replaced:
                partial.unlink(missing_ok=True)
        _fsync_directory(final.parent)
    return mine if claimed is None or mine > claimed else claimed


def publish_full_manifest(
    root: Path, *, term: int, tables: Mapping[str, FullTable], holding: int | None = None
) -> FullManifest:
    """publish a full: a manifest of ``tables`` at ``term``, the next sequence in it, naming the current manifest as
    its previous; written under a temporary name, flushed, renamed into place. Blocking: run it on a thread.

    Every part it names must already be written (:func:`write_full_part`, or a delta file). Only the writer holding the
    write lease publishes, under that lease's term.

    :param root: the delta files' root
    :ptype root: Path
    :param term: the writer's term, from its write lease; only ever higher for a later holder
    :ptype term: int
    :param tables: every table the full holds, each with every part (those it keeps of the previous full, and new ones)
    :ptype tables: Mapping[str, FullTable]
    :param holding: the writer's holding of the write lease (decision 61, :func:`claim_holding`), recorded in the
        manifest; None publishes unfenced by holding, as every writer did before (the expand step)
    :ptype holding: int | None
    :return: the manifest published
    :rtype: FullManifest
    :raises StaleTermError: when the current manifest's term is higher: another writer took the lease since
    :raises StaleTermError: also when a later holding claimed the volume (:func:`claimed_holding` above ``(term,
        holding)``): it may hold this very term, and its parts not yet published are named by no manifest
    :raises FileExistsError: when the name is taken (two writers of one term: the lease was not held)
    """
    if term < 0:
        raise ValueError(f"a term is not negative, got {term}")
    for name in tables:
        if not _TABLE_NAME.match(name):
            raise ValueError(f"a full's table must be an identifier, got {name!r}")
    listed = _listed_manifests(root)
    if listed and listed[-1][0] > term:
        raise StaleTermError(
            f"the current full is of term {listed[-1][0]}, above this writer's {term}: another writer took the lease"
        )
    if holding is not None:
        # Why (decision 61): the term is the write's version, so two holdings with no write between share it. In a
        # cobalt dev replay both reports pods folded at term 5557 after letting go, each publishing in turn over the
        # other's full: the later one named parts the earlier one's clean-up had deleted. One read by name, right
        # before the write: a holding that claims between this read and the rename below is not seen, a window of one
        # rename against the replay's 40 s between the two publishes
        claimed = claimed_holding(root)
        if claimed is not None and claimed > (term, holding):
            raise StaleTermError(
                f"the volume is claimed by holding {claimed[1]} at term {claimed[0]}, past this writer's holding "
                f"{holding} at term {term}: a later holding of the write lease began"
            )
    seq = max((s for t, s, _ in listed if t == term), default=0) + 1
    manifest = FullManifest(
        term=term, seq=seq, previous=listed[-1][2] if listed else None, tables=dict(tables), holding=holding
    )
    for file in manifest.files():
        _relative_file(file)
    raw = manifest.encode()
    _write_renamed(_manifests_dir(root) / manifest.name, lambda sink: sink.write(raw))
    log.info(
        "full published",
        extra={
            "extra_data": {
                "manifest": manifest.name,
                "previous": manifest.previous,
                "tables": len(manifest.tables),
                "parts": len(manifest.files()),
            }
        },
    )
    return manifest


def deletable_full_files(
    root: Path,
    *,
    covered_deltas: Collection[str] = (),
    pinned: Collection[str] | None = (),
    term: int | None = None,
    holding: int | None = None,
) -> list[str]:
    """the files of the fulls the writer may delete: every manifest but the current one, its previous and each one a
    live copy is reading (``pinned``), every part none of them names, every temporary file left by a write that died,
    and each delta in ``covered_deltas`` none names (a delta named as a part is kept, decision 16). Blocking: run it on
    a thread.

    **Pinned** (0.96.4): the manifests the copies' beats name as read now
    (:meth:`~threetears.core.collections.delta_copy_beats.CopyPositions.pinned_fulls`), read by the writer before the
    round that calls this. Why: current and previous alone let a part go two publishes after it was replaced, 5-10 s
    during a back fill, while a copy's reload of one table read its parts for ~25 s (cobalt prod 2026-12-02, three
    reloads of lsf_feed_why failed on a part swept under them). A pin holds at most what its manifest names that newer
    ones replaced: never more than one full's bytes a manifest pinned, however many publish meanwhile, and the first
    round after the pin drops deletes it as any other. A pinned name no longer on the volume pins nothing. None (the
    beats could not be read) lists nothing at all that round: when in doubt, keep.

    Call it only from the writer, after its own publish and before it writes the next full's parts: a part written for
    a manifest not yet published is named by none. With no manifest published nothing is listed (a rebuild's parts
    are written before its first manifest).

    :param root: the delta files' root
    :ptype root: Path
    :param covered_deltas: delta files (``<table>/<write>.arrow``) the current full covers, to delete too; empty from a
        fold that keeps its delta files (decision 51), so then no delta file is listed
    :ptype covered_deltas: Collection[str]
    :param pinned: the manifests live copies read now, kept with every file each names; None when they could not be
        read, which lists nothing
    :ptype pinned: Collection[str] | None
    :param term: the caller's term, with ``holding``
    :ptype term: int | None
    :param holding: the caller's holding of the write lease (decision 61): when a later ``(term, holding)`` claimed the
        volume (:func:`claimed_holding`), nothing is listed, since a part no manifest names yet may be that holding's,
        written and not yet published. None (or no ``term``) lists as before (the expand step)
    :ptype holding: int | None
    :return: the files, relative to ``root``; none when the volume fails a lookup (when in doubt, keep)
    :rtype: list[str]
    """
    listed: list[str] = []
    if pinned is not None:
        try:
            # Why (decision 61): in a cobalt dev replay one pod's clean-up after its publish (496 files deleted) took
            # the parts the other pod's round, at the same term, had written and not yet published; that pod then
            # published them, so every later full named a part no longer on the volume
            outheld = _outheld(root, term, holding)
            listed = [] if outheld else _deletable_full_files(root, covered_deltas, pinned)
            if outheld:
                log.info(
                    "an older writer holding's clean-up deletes nothing: a later holding claimed the volume",
                    extra={"extra_data": {"root": str(root), "term": term, "holding": holding}},
                )
        except OSError as error:
            # NOSILENT: logged; nothing is listed this round (when in doubt, keep), and the next round lists again.
            # Why not raised: every caller lists after its own publish, and a round failed past its publish is tried
            # whole
            log.warning(
                "the fulls' files to delete could not be listed: the volume failed a lookup, so none is deleted this "
                "round",
                extra={"extra_data": {"root": str(root), "error": repr(error)}},
            )
    return listed


def _outheld(root: Path, term: int | None, holding: int | None) -> bool:
    """whether a later writer holding than ``(term, holding)`` claimed the volume (decision 61); False when either is
    None (a caller that passes no holding is fenced by term alone, as before).

    :raises OSError: when the volume fails the claim's read
    """
    claimed = claimed_holding(root) if term is not None and holding is not None else None
    return claimed is not None and term is not None and holding is not None and claimed > (term, holding)


def _deletable_full_files(root: Path, covered_deltas: Collection[str], pinned: Collection[str]) -> list[str]:
    """:func:`deletable_full_files`' listing; blocking.

    :param root: the delta files' root
    :ptype root: Path
    :param covered_deltas: as :func:`deletable_full_files`
    :ptype covered_deltas: Collection[str]
    :param pinned: as :func:`deletable_full_files`, read
    :ptype pinned: Collection[str]
    :return: the files, relative to ``root``
    :rtype: list[str]
    :raises OSError: when the volume fails a lookup with anything but "not there"
    """
    current = current_full_manifest(root)
    if current is None:
        return []
    kept_manifests = {current.name}
    kept_files = current.files()
    # a name is a manifest's own file name, never a path: a beat cannot make the writer read anywhere else
    held = {name for name in pinned if name != current.name and name == PurePosixPath(name).name}
    if current.previous is not None:
        held.add(current.previous)
    for name in sorted(held):
        # by the volume's answer alone (volume_lookup): a volume error read as gone listed the parts a live copy reads
        if file_on_volume(_manifests_dir(root) / name):
            kept_manifests.add(name)
            kept_files |= _read_manifest(root, name).files()
    deletable: list[str] = []
    manifests = _manifests_dir(root)
    for path in sorted(manifests.iterdir()):
        if path.is_file() and path.name not in kept_manifests:
            deletable.append(f"{_FULLS}/{_MANIFESTS}/{path.name}")
    parts = root / _FULLS / _PARTS
    if parts.is_dir():
        for directory in sorted(p for p in parts.iterdir() if p.is_dir()):
            for path in sorted(directory.iterdir()):
                file = f"{_FULLS}/{_PARTS}/{directory.name}/{path.name}"
                if path.is_file() and file not in kept_files:
                    deletable.append(file)
    deletable.extend(sorted(file for file in covered_deltas if file not in kept_files))
    return deletable


def _versions_floor(table: str, versions: Iterable[str]) -> str:
    """the oldest of a table's versions: where a copy of every part of it catches up from.

    :raises ValueError: when a version is not ``{incarnation}:{count}``, or two are of different incarnations (a table
        reset or rebuilt starts fresh: every part is of the new one)
    """
    split = []
    for version in versions:
        parsed = split_generation_token(version)
        if parsed is None:
            raise ValueError(f"{table}: a full's version must be a generation token, got {version!r}")
        split.append((parsed, version))
    incarnations = {incarnation for (incarnation, _), _ in split}
    if len(incarnations) != 1:
        raise ValueError(f"{table}: a full's parts are of incarnations {sorted(incarnations)}, not one")
    return min(split)[1]


def full_table_floor(table: str, entry: FullTable) -> str:
    """the oldest version of a table in a full, of the table and its parts: where a copy loading it catches up from,
    and how a copy waiting after a reset judges whether the full holds the table at or past it.

    :param table: the table, for the error
    :ptype table: str
    :param entry: its entry in the manifest
    :ptype entry: FullTable
    :return: the generation token
    :rtype: str
    :raises ValueError: when a version is not a generation token, or two are of different incarnations
    """
    return _versions_floor(table, [entry.version, *(part.version for part in entry.parts)])


def state_groups(entry: FullTable, states: Collection[str], most_rows: int) -> tuple[frozenset[str], ...]:
    """``states`` of a table cut into groups whose parts in ``entry`` hold at most ``most_rows`` rows between them, by
    the rows the manifest says each part holds (nothing read off the volume): a reload of some states stages and applies
    one group at a time (``CopyFollower._reload_from_volume``), each state whole in one group. A state whose parts alone
    hold more than ``most_rows`` is a group of its own; a state with no part (no rows at the table's version) joins
    any group. In the states' order, so the same ask cuts the same groups.

    Why (2026-12-05, a reports pod back filling lsf_projections from a real warehouse, run 3): a copy past its held cap
    reloaded 51 states, 5,706,290 rows, as one change; its apply worker passed 5.0 GiB of private memory and died, was
    given the change again and died again (``ApplyWorkerDied``), and the pod ran out of memory. The same reload of
    0.85 M rows had peaked at 1.8 GB private, of 1.5 M rows at 3.35 GB (1.5-1.8 KB a row of the change), while a
    start stages at most ``START_SEGMENT_ROWS`` a step. Run 2 died the same way reloading 52 states, 5,185,587 rows.

    :param entry: the table's entry in the full the states are reloaded from
    :ptype entry: FullTable
    :param states: the states, as scopes
    :ptype states: Collection[str]
    :param most_rows: the most rows a group's parts hold, but for a state larger alone
    :ptype most_rows: int
    :return: the groups, in order; none for no state
    :rtype: tuple[frozenset[str], ...]
    """
    wanted = frozenset(states)
    # one entry a state, function-local: the rows its parts hold (never a row's object)
    sizes: dict[str, int] = dict.fromkeys(wanted, 0)
    for part in entry.parts:
        if part.scope in wanted:
            sizes[part.scope] += int(part.rows)
    groups: list[frozenset[str]] = []
    group: list[str] = []
    rows = 0
    for state in sorted(wanted):
        size = sizes[state]
        if group and rows + size > most_rows:
            groups.append(frozenset(group))
            group, rows = [], 0
        group.append(state)
        rows += size
    if group:
        groups.append(frozenset(group))
    return tuple(groups)


@dataclass(frozen=True, slots=True)
class FullAbsent:
    """no full a copy can load yet: it waits for the writer to publish one, never reading L3 whole.

    :ivar reason: why, for the follower's status
    :ivar lacking: the tables no full holds (no manifest at all: every table), or holds over other columns than their
        schema's: the ones the copy asks the writer for (``CopyFollower``'s wait, ``DeltaRecreateRequester.full``), so
        a writer whose fold never started (no write begun) still rebuilds them. Empty when a part of the full is only
        missing for now (a newer full swept it): nothing to ask for, the next look finds the newer full
    """

    reason: str
    lacking: tuple[str, ...] = ()


class StatesNotSplitError(ValueError):
    """a full's table asked to be staged by state (:meth:`VolumeFulls.stage` with ``states``) whose rows are not split
    by state: the table has no scope (:attr:`~threetears.core.collections.copy_follower.FollowedTable.scope`), or its
    entry in the manifest holds a part of no state. Nothing is staged; the caller reloads the table whole instead
    (``states=None``), the only way such a table's full is loaded.
    """


def state_rows(connection: Any, args: Sequence[Any]) -> Any:
    """a job over one state of the copy (``copy_reads``): its rows of one state, pinned by the table's scope column
    (``read_state_arrow``, pinned by its DeclaredScope column), every row it holds of the state, never L3. Run in a
    query worker over a version of the shared copy.

    :param connection: the state's connection or cursor
    :ptype connection: duckdb.DuckDBPyConnection
    :param args: the table (scoped), the state's scope column value as text (the column's type binds it), and the
        columns read
    :ptype args: Sequence[Any]
    :return: the rows
    :rtype: pyarrow.Table
    """
    table, value, columns = args
    assert table.scope is not None  # noqa: S101 -- asked only of a scoped table
    # the job's caller's thread or worker: the read runs inline on the state's connection (InlineDuckDB)
    return run_inline(
        read_state_arrow(
            InlineDuckDB(connection), table.name, scope_column=table.scope[0], state=value, columns=list(columns)
        )
    )


@runtime_checkable
class _StagesPartFiles(Protocol):
    """a copy's backend that stages a full's part by its file, never its rows (``copy_stages.SharedCopyStages``): its
    apply worker maps the file and loads it as it is. Why (0.96.2, cobalt prod 2026-12-01): read here, every part of a
    table was decoded into the serving process's own memory and held there until the table's apply (2.6-3 GB of
    lsf_projections); a copy's own staging tables (the in-process DuckDB copy) still take the rows.
    """

    def stage_part_file(
        self,
        stage: str,
        table: str,
        path: Path,
        *,
        rows: int,
        nbytes: int,
        starts: Any = None,
        lengths: Any = None,
        checked: CheckedFile | None = None,
        part: str | None = None,
        side: str | None = None,
    ) -> int:
        """stage the part at ``path`` (``rows`` rows, ``nbytes`` bytes on the volume) under ``stage``, or only its
        ranges (``starts``, ``lengths``: each range's first row and rows, ascending); ``checked``, the file as the
        start's plan verified it (its apply worker skips the hash while the file is still that one); ``part``, the
        copy's part the file is written as (:data:`STORE_LAYOUT`), which the apply worker takes as is when its rule
        holds the table so; ``side``, with ``part``, the piece's side file, whose footer carries its run list (passed
        only for a piece that has one); the rows staged."""
        ...


@dataclass(frozen=True, slots=True)
class StagedFull:
    """what :meth:`VolumeFulls.stage` staged beside the copy from the current full.

    :ivar manifest: the manifest's name
    :ivar versions: each table's version per state: the part's, or the table's for a state with no part (key None
        for a table with no scope, or a table with no part). A delta at or below a state's version is in the copy. Staged
        by state, only the states asked for (no None key): every other state is as the copy held it
    :ivar marks: each table's oldest version, of the table and its parts: where the copy catches up from (staged by
        state, the oldest of the states asked for)
    :ivar changes: each table's stage, to apply in one transaction: whole, or staged by state the states' keys the copy
        held (``keys``, which leave) and their parts' rows. Empty when each table's was applied as it was staged
        (:meth:`VolumeFulls.stage`'s ``apply_each``)
    :ivar rows: the rows staged
    :ivar entries: the manifest's entry of each table staged (read-only): what the full covers by name
        (:meth:`FullTable.covers`), so a copy that loaded it waits for no file it covers (0.96.2)
    """

    manifest: str
    versions: Mapping[str, Mapping[str | None, str]]
    marks: Mapping[str, str]
    changes: list[StagedChange]
    rows: int
    entries: Mapping[str, FullTable] = field(default_factory=lambda: MappingProxyType({}))
    #: each per-run table's older runs still to load (:data:`START_PLAN_SCHEMA`, newest first), read-only: what the
    #: copy back fills while it serves (``CopyFollower._back_fill``); empty when every table loaded whole
    backfill: Mapping[str, Any] = field(default_factory=lambda: MappingProxyType({}))


#: a start's plan of a per-run table's runs (:meth:`VolumeFulls.start_plan`): a row a run of a part, a run's rows one
#: range of its part's file (``shared_copy.PART_RUNS_SCHEMA``): its state, its file (relative to the root), the rows
#: and bytes its manifest and the volume say the file holds, the run, its time (seconds), its range, whether it
#: holds some key's newest row, and the file as the plan's job verified it (``delta_files.CheckedFile``; null when it
#: changed while read): each step's page carries it, so a start hashes each part once (2026-12-02: its back fill's
#: steps hashed the 9,000,000-row table about 36 times)
START_PLAN_SCHEMA: Final[Any] = (
    pa.schema(
        [
            pa.field("scope", pa.string()),
            pa.field("file", pa.string(), nullable=False),
            pa.field("rows", pa.int64(), nullable=False),
            pa.field("bytes", pa.int64(), nullable=False),
            pa.field("run", pa.int64(), nullable=False),
            pa.field("at", pa.float64(), nullable=False),
            pa.field("start", pa.int64(), nullable=False),
            pa.field("length", pa.int64(), nullable=False),
            pa.field("newest", pa.bool_(), nullable=False),
            pa.field("checked", CHECKED_FILE_TYPE),
            # the copy's part the range's file is as a whole (a piece, FullPiece): staged whole, never cut by a step
            pa.field("part", pa.string()),
            # with ``part``, the piece's side file, absolute (FullPiece.side; null for a piece written before it): its
            # footer carries the piece's run list, which the copy adopts the piece by (shared_copy._side_run_list)
            pa.field("side", pa.string()),
        ]
    )
    if _PYARROW
    else None
)

#: a start's plan in the order it loads: the newest runs first (by their time, then their number), a state's runs of
#: one time together
START_PLAN_ORDER: Final = [("at", "descending"), ("run", "descending"), ("scope", "ascending"), ("start", "ascending")]


def _as_staged(part: FullPart) -> FullPart:
    """the file a whole part is staged by: a state whose one piece is its whole part as the store holds it
    (:data:`PIECES_LAYOUT`, no runs) is staged by that piece, named as the part, so a copy takes its bytes as the part;
    any other part by its own file (its pieces, tiers, go through the start's plan, ``part_plan``)."""
    if part.layout == PIECES_LAYOUT and len(part.pieces) == 1 and not part.pieces[0].tier:
        piece = part.pieces[0]
        return replace(part, file=piece.file, layout=STORE_LAYOUT, part=piece.part, pieces=())
    return part


def take_segment(plan: Any, bound: int) -> tuple[Any, Any]:
    """the plan's first ranges up to ``bound`` rows, a range that crosses it cut there, and the rest: one step of a
    start (``copy_follower.START_SEGMENT_ROWS``). Arrow and numpy over the plan's runs, never a row.

    :param plan: a start's plan (:data:`START_PLAN_SCHEMA`), in the order it loads
    :ptype plan: pyarrow.Table
    :param bound: the most rows the step takes
    :ptype bound: int
    :return: the step's ranges and the plan's rest, each in the plan's order
    :rtype: tuple[pyarrow.Table, pyarrow.Table]
    :raises ValueError: when ``bound`` is not positive
    """
    if bound <= 0:
        raise ValueError(f"a start's step takes a positive number of rows, not {bound}")
    plan = plan.combine_chunks()
    if not plan.num_rows:
        return plan, plan
    ends = np.cumsum(plan.column("length").to_numpy())
    whole = int(np.searchsorted(ends, bound, side="right"))
    taken = int(ends[whole - 1]) if whole else 0
    if whole == plan.num_rows or taken == bound:
        return plan.slice(0, whole), plan.slice(whole)
    if plan.column("part")[whole].is_valid:
        # a piece (a file the copy takes as its part) is never cut: it is the step's last, or its only, range
        return plan.slice(0, max(whole, 1)), plan.slice(max(whole, 1))
    # the range that crosses the bound: its first rows to this step, the others to the next
    crossing = plan.slice(whole, 1)
    left = bound - taken
    start, length = crossing.column("start")[0].as_py(), crossing.column("length")[0].as_py()
    starts, lengths = plan.schema.field("start"), plan.schema.field("length")
    head = crossing.set_column(6, starts, pa.array([start], pa.int64())).set_column(
        7, lengths, pa.array([left], pa.int64())
    )
    tail = crossing.set_column(6, starts, pa.array([start + left], pa.int64())).set_column(
        7, lengths, pa.array([length - left], pa.int64())
    )
    return pa.concat_tables([plan.slice(0, whole), head]), pa.concat_tables([tail, plan.slice(whole + 1)])


class VolumeFulls:
    """a copy follower's start from the full on the delta-files volume, for the tables that opt in.

    :param root: the delta files' root (``delta_files_root()``)
    :ptype root: Path
    :param tables: the copy's tables that opt in to delta files; every other table starts as today
    :ptype tables: Sequence[FollowedTable]
    :param poll_seconds: how often a copy with no full to load looks for one again
    :ptype poll_seconds: float
    """

    def __init__(self, root: Path, tables: Sequence[FollowedTable], *, poll_seconds: float = _DEFAULT_POLL_SECONDS):
        if not _PYARROW:
            raise ImportError("a full needs pyarrow: install 3tears[snapshot]")
        if poll_seconds <= 0:
            raise ValueError("poll_seconds must be positive")
        self.root = root
        self.tables: Final = {table.name: table for table in tables}
        self.poll_seconds = poll_seconds

    async def stage(
        self,
        backend: FollowerStages,
        *,
        manifest: FullManifest | None = None,
        stage_name: Callable[[str], str] | None = None,
        states: Collection[str] | None = None,
        reads: CopyReads | None = None,
        whole_kind: WholeKind = "cold_start",
        apply_each: Callable[[StagedChange], Awaitable[Any]] | None = None,
        loaded: Mapping[str, FullTable] | None = None,
        part_runs: Callable[[FollowedTable, FullPart, Path], Awaitable[Any]] | None = None,
        segment_rows: int = 0,
        on_loaded: Callable[[str, Any], None] | None = None,
        by_prefix: bool = False,
    ) -> StagedFull | FullAbsent:
        """stage each table's parts of the current full beside the copy, a part at a time; :class:`FullAbsent` when no
        full is published, or the current one does not hold every table.

        :param backend: the copy
        :ptype backend: FollowerStages
        :param manifest: the manifest to load, read already; None reads the current one
        :ptype manifest: FullManifest | None
        :param stage_name: each table's stage name; None stages in the table's rows stage, as a start does. A running
            copy's reload stages beside its passes, in a stage of its own (``copy_follower._reload_stage``)
        :ptype stage_name: Callable[[str], str] | None
        :param states: stage only these states (scopes as the manifest names them, ``"state:AZ"``), each table's rows
            of them replaced and every other state left as the copy holds it; None stages every part whole. Why
            (decision 54 (c)): a copy that finds a covered delta file gone reloads only the states it touched from the
            full, never the whole table and never L3. Staged outside the pass lock, the copy's rows of a state are read
            as it holds them then: the caller holds those states' changes back until the stage is applied, as a reload
            does its table's
        :ptype states: Collection[str] | None
        :param reads: the copy's reads (``copy_reads``): staged by state, the keys the copy holds of each state are read
            through them (a job over the state, never a cursor of the serving process over a shared copy). Required with
            ``states``
        :ptype reads: CopyReads | None
        :param whole_kind: the declared whole read a table staged whole is staged under, so its apply empties the table
            under the same declaration: ``cold_start`` for a start from the full, ``recovery`` for a running copy's
            reload of a table waiting for it (``CopyFollower._reload_from_volume``)
        :ptype whole_kind: WholeKind
        :param apply_each: staged whole, each table's change is handed to it (the copy applies it) as soon as the table
            is staged, before the next table is read, and is not returned. Why (0.96.1, cobalt prod 2026-12-01): staged
            all at once, a reports pod's start held the whole full beside the copy (19 tables, 11,212,963 rows,
            lsf_projections 6,829,491) and applied it as one change, and was OOMKilled at 16 GiB about 40 s after the
            full was staged; a table at a time, its peak is the copy so far plus one table. None returns every change,
            to apply in one transaction
        :ptype apply_each: Callable[[StagedChange], Awaitable[Any]] | None
        :param loaded: tables an earlier look of the same start applied already (``apply_each``), each with its entry in
            the manifest it was loaded from: none is staged or applied again; each is returned at that entry's versions
            and marks, so the copy catches each table up from its own full. Why (0.96.2, cobalt prod 2026-12-01): a
            start that met a part a newer full had swept (the writer's folds publish while a start applies table by
            table, and only the current manifest and its previous keep their parts) began the whole full again: the
            restarted pod applied the same tables three times, lsf_projections (9,040,089 rows) each time, 30-72 s and
            6 GiB of the apply worker a time. Empty for a first look
        :ptype loaded: Mapping[str, FullTable] | None
        :param part_runs: with ``apply_each``, each per-run table's (:attr:`FollowedTable.runs`) part as the copy's
            worker verified it (``delta_files.CheckedFile``) and its runs (``shared_copy.PART_RUNS_SCHEMA``, found in
            the copy's worker; None when its runs are not ranges of it): the
            table is then loaded newest first, never whole: the runs holding each key's newest row, of every state, in
            steps of at most ``segment_rows`` (the first whole, emptying the table), and its older runs are left to the
            caller's back fill (``on_loaded``). Why (Pace, 2026-12-02): load the newest first and work back,
            never a full load. None loads every table whole
        :ptype part_runs: Callable[[FollowedTable, FullPart, Path], Awaitable[tuple[CheckedFile | None, Any]]] | None
        :param segment_rows: the most rows a step of a per-run table stages (with ``part_runs``)
        :ptype segment_rows: int
        :param on_loaded: with ``apply_each``, told each table once every step of it this look stages is applied, with
            its older runs left to load (:data:`START_PLAN_SCHEMA`, newest first; None for a table loaded whole): what
            the caller keeps across looks (``loaded``) and back fills
        :ptype on_loaded: Callable[[str, pyarrow.Table | None], None] | None
        :param by_prefix: staged by state, a table whose key leads with its state column has the copy's rows of the
            states leave by that leading column (the keys stage holds each state's value alone, the change keyed by
            it), none of the copy's keys read. Why (a reload landed state by state, ``CopyFollower._stage_by_state``):
            one read of the copy's keys a state was a query worker's round trip a state, which put a 50-state reload
            past its budget; the delete by the state removes every row of it the copy holds, as the keys did
        :ptype by_prefix: bool
        :return: what was staged, or why nothing was
        :rtype: StagedFull | FullAbsent
        :raises FileNotFoundError: when a part the manifest names is not on the volume
        :raises StatesNotSplitError: staged by state, when a table's rows are not split by state (reload it whole)
        :raises ValueError: staged by state, when a state is not one of a table's scopes
        """
        loaded = MappingProxyType({}) if loaded is None else loaded
        if manifest is None:
            manifest = await acurrent_full_manifest(self.root)
        if manifest is None:
            return FullAbsent("no full on the volume yet; the writer publishes one", lacking=tuple(sorted(self.tables)))
        missing = sorted(set(self.tables) - set(manifest.tables) - set(loaded))
        if missing:
            return FullAbsent(
                f"full {manifest.name} does not hold {missing} yet; the writer publishes one that does",
                lacking=tuple(missing),
            )
        for name, table in self.tables.items():
            if name in loaded:
                continue  # applied by an earlier look, from the full it was loaded from
            # a table whose columns changed in place (decision 12): its parts hold the old columns, so the copy waits
            # for the writer's fresh full, as for a missing one, never reading L3
            kinds = table.l3_kinds or tuple((column.name, column.column_type) for column in table.columns)
            other = other_columns_parts(manifest.tables[name], kinds)
            if other:
                _OTHER_COLUMNS.labels(table=name).inc()
                return FullAbsent(
                    f"full {manifest.name} holds {name} over other columns than its schema ({len(other)} parts, "
                    f"{other[0].fingerprint}); the writer starts it fresh and publishes one over its columns",
                    lacking=(name,),
                )
        if states is not None:
            if reads is None:
                raise ValueError("a full staged by state reads the copy's keys of each state: give the copy's reads")
            return await self._stage_states(
                backend, reads, manifest, stage_name, frozenset(states), by_prefix=by_prefix
            )
        versions: dict[str, dict[str | None, str]] = {}
        marks: dict[str, str] = {}
        entries: dict[str, FullTable] = {}
        changes: list[StagedChange] = []
        rows = 0
        for name, table in self.tables.items():
            entry = loaded.get(name, manifest.tables.get(name))
            assert entry is not None  # noqa: S101 -- every table not loaded is in the manifest (missing, above)
            entries[name] = entry
            marks[name] = full_table_floor(name, entry)
            held: dict[str | None, str] = {None: entry.version}
            held.update((part.scope, part.version) for part in entry.parts)
            versions[name] = held
            if name in loaded:
                # applied already by an earlier look of this start: the copy holds it at that full's versions
                continue
            plan = None
            if apply_each is not None and part_runs is not None and table.runs is not None:
                plan = await self.start_plan(table, entry, part_runs)
            if plan is not None and apply_each is not None:
                # newest first, never the whole table: its older runs are the caller's back fill
                rows += await self._newest_first(backend, table, plan, stage_name, whole_kind, apply_each, segment_rows)
                if on_loaded is not None:
                    on_loaded(name, plan.filter(pc.invert(plan.column("newest"))).sort_by(START_PLAN_ORDER))
                continue
            stage = f"{STAGE_PREFIX}{name}__rows" if stage_name is None else stage_name(name)
            await asyncio.to_thread(backend.drop_stage, stage)
            try:
                await asyncio.to_thread(backend.stage_rows, stage, name, pa.table({}), table.key)
                for part in entry.parts:
                    rows += await asyncio.to_thread(self._stage_part, backend, stage, table, part)
            except BaseException:
                await asyncio.to_thread(backend.drop_stage, *[c.rows for c in changes if c.rows], stage)
                raise
            # a start from the full fills an empty copy: its apply empties the table as a cold start, as a checkpoint's;
            # a running copy's reload of a waiting table replaces it as the recovery it is
            change = StagedChange(table=name, key=table.key, rows=stage, whole=True, whole_kind=whole_kind)
            if apply_each is None:
                changes.append(change)
                continue
            try:
                # applied before the next table is read: its stage is let go, so the next one is staged beside the
                # copy alone (a failed apply leaves nothing staged: the next look stages it again)
                await apply_each(change)
            except BaseException:
                await asyncio.to_thread(backend.drop_stage, stage)
                raise
            if on_loaded is not None:
                on_loaded(name, None)
        log.info(
            "full staged from the volume",
            extra={
                "extra_data": {
                    "manifest": manifest.name,
                    "tables": len(self.tables),
                    "rows": rows,
                    "applied_each": apply_each is not None,
                    "loaded_before": len(loaded),
                }
            },
        )
        return StagedFull(
            manifest=manifest.name,
            versions=versions,
            marks=marks,
            changes=changes,
            rows=rows,
            entries=MappingProxyType(entries),
        )

    async def _newest_first(
        self,
        backend: FollowerStages,
        table: FollowedTable,
        plan: Any,
        stage_name: Callable[[str], str] | None,
        whole_kind: WholeKind,
        apply_each: Callable[[StagedChange], Awaitable[Any]],
        bound: int,
    ) -> int:
        """a per-run table's newest runs (each key's newest row's run, of every state) staged and applied in steps of
        at most ``bound`` rows, the first whole (it empties the table, as a whole load's change does), each applied
        before the next is staged.

        :return: the rows staged
        """
        rest = plan.filter(plan.column("newest")).sort_by(START_PLAN_ORDER)
        rows = 0
        first = True
        while first or rest.num_rows:
            segment, rest = take_segment(rest, bound)
            change, staged = await self.stage_segment(
                backend, table.name, segment, stage_name=stage_name, whole_kind=whole_kind if first else None
            )
            rows += staged
            log.info(
                "a start staged a step of a per-run table's newest runs",
                extra={
                    "extra_data": {
                        "table": table.name,
                        "segment_rows": staged,
                        "runs": segment.num_rows,
                        "left": int(pc.sum(rest.column("length")).as_py() or 0),
                        "whole": first,
                    }
                },
            )
            try:
                await apply_each(change)
            except BaseException:
                await asyncio.to_thread(backend.drop_stage, *(stage for stage in (change.rows,) if stage))
                raise
            first = False
        return rows

    async def start_plan(
        self,
        table: FollowedTable,
        entry: FullTable,
        part_runs: Callable[[FollowedTable, FullPart, Path], Awaitable[Any]],
    ) -> Any | None:
        """a per-run table's runs over every part of its entry (:data:`START_PLAN_SCHEMA`), in the parts' order.

        A part whose runs are not ranges of it is planned as one range of all its rows, newest and first
        (:meth:`part_plan`'s ``whole``): that one part loads whole in the first steps, never the table. Why: one such
        part made the whole table load whole, every run of every state, with no newest first and no back fill.

        :return: the plan; None only for an entry with no part planned (never, today: kept for the caller's contract)
        :raises FileNotFoundError: when a part is not on the volume
        """
        began = time.monotonic()
        plans: list[Any] = []  # function-local: a plan a part (a state), never a row
        for part in entry.parts:
            found = await self.part_plan(table, part, part_runs, whole=True)
            if found is None:
                return None
            plans.append(found)
        plan = pa.concat_tables(plans) if plans else START_PLAN_SCHEMA.empty_table()
        # WHY (cobalt prod 2026-12-03): lsf_projections' plan was inferred at 57 s, no line marking its end
        log.info(
            "a start planned a per-run table's runs",
            extra={
                "extra_data": {
                    "table": table.name,
                    "parts": len(entry.parts),
                    "runs": plan.num_rows,
                    "seconds": round(time.monotonic() - began, 3),
                }
            },
        )
        return plan

    async def part_plan(
        self,
        table: FollowedTable,
        part: FullPart,
        part_runs: Callable[[FollowedTable, FullPart, Path], Awaitable[Any]],
        *,
        whole: bool = False,
    ) -> Any | None:
        """one part's runs as a start's plan (:data:`START_PLAN_SCHEMA`), found in the copy's worker (``part_runs``).

        :param whole: a part whose runs are not ranges of it is planned as one range of all its rows, newest, its time
            past every run's so it loads first (:meth:`start_plan`, the one caller, which asks it for every part; a
            back fill's replan plans a swept state's part through :meth:`start_plan` too); False answers None for it
        :ptype whole: bool
        :return: its plan; None when its runs are not ranges of it and not ``whole``
        :raises FileNotFoundError: when it is not on the volume
        """
        if part.cut_by_run:
            return await asyncio.to_thread(self._pieces_plan, part)
        path = self.root / part.whole_file
        size = (await asyncio.to_thread(path.stat)).st_size
        checked, runs = await part_runs(table, part, path)
        if runs is None:
            if not whole:
                return None
            # NOSILENT: said, and the part planned whole: its rows are every run's, so every key's newest row with them
            log.warning(
                "a per-run table's part does not hold each run as one range; that part loads whole, first, the rest "
                "of the table newest first",
                extra={"extra_data": {"table": table.name, "part": part.file, "rows": part.rows}},
            )
            # one range of every row: a run no run is (-1), at a time past every run's, so it sorts first
            runs = pa.table(
                {
                    "run": pa.array([-1], pa.int64()),
                    "at": pa.array([np.inf], pa.float64()),
                    "start": pa.array([0], pa.int64()),
                    "length": pa.array([part.rows], pa.int64()),
                    "newest": pa.array([True], pa.bool_()),
                }
            )
        count = runs.num_rows
        return pa.Table.from_arrays(
            [
                pa.repeat(pa.scalar(part.scope, pa.string()), count),
                pa.repeat(pa.scalar(part.file, pa.string()), count),
                pa.repeat(pa.scalar(part.rows, pa.int64()), count),
                pa.repeat(pa.scalar(size, pa.int64()), count),
                *(runs.column(column) for column in ("run", "at", "start", "length", "newest")),
                pa.repeat(pa.scalar(None if checked is None else checked.as_row(), CHECKED_FILE_TYPE), count),
                pa.nulls(count, pa.string()),
                pa.nulls(count, pa.string()),
            ],
            schema=START_PLAN_SCHEMA,
        )

    def _pieces_plan(self, part: FullPart) -> Any:
        """a part written in pieces (:attr:`FullPart.pieces`) as a start's plan: a range a piece, its whole file, its
        run its highest (the plan's time too: the order is by run number, :func:`_cut_pieces`), newest as the writer
        said. No row read and no hash here: the copy's apply worker hashes each piece as it copies it. Blocking (a stat
        a piece, its bytes on the volume).

        :raises FileNotFoundError: when a piece is not on the volume
        """
        pieces = part.pieces
        count = len(pieces)
        lasts = pa.array([piece.last for piece in pieces], pa.int64())  # one a piece, never one a row (each a tier)
        rows = pa.array([piece.rows for piece in pieces], pa.int64())
        return pa.Table.from_arrays(
            [
                pa.repeat(pa.scalar(part.scope, pa.string()), count),
                pa.array([piece.file for piece in pieces], pa.string()),
                rows,
                pa.array([(self.root / piece.file).stat().st_size for piece in pieces], pa.int64()),
                lasts,
                pc.cast(lasts, pa.float64()),
                pa.repeat(pa.scalar(0, pa.int64()), count),
                rows,
                pa.array([piece.newest for piece in pieces], pa.bool_()),
                pa.nulls(count, CHECKED_FILE_TYPE),
                pa.array([piece.part for piece in pieces], pa.string()),
                pa.array(
                    [None if piece.side is None else str(self.root / piece.side) for piece in pieces], pa.string()
                ),
            ],
            schema=START_PLAN_SCHEMA,
        )

    async def stage_segment(
        self,
        backend: FollowerStages,
        name: str,
        segment: Any,
        *,
        stage_name: Callable[[str], str] | None = None,
        whole_kind: WholeKind | None = None,
    ) -> tuple[StagedChange, int]:
        """one step of a start (:func:`take_segment`) staged beside the copy: each part's ranges of it, in the part's
        order, by its file alone for a backend that loads it in its apply worker (no row read here).

        :param backend: the copy
        :ptype backend: FollowerStages
        :param name: the table
        :ptype name: str
        :param segment: the step's ranges (:data:`START_PLAN_SCHEMA`)
        :ptype segment: pyarrow.Table
        :param stage_name: the table's stage name; None its rows stage
        :ptype stage_name: Callable[[str], str] | None
        :param whole_kind: the declared whole read a whole step is staged under (it empties the table first); None for
            a step that adds its rows to what the copy holds
        :ptype whole_kind: WholeKind | None
        :return: the change and the rows staged
        :rtype: tuple[StagedChange, int]
        :raises FileNotFoundError: when a part is not on the volume (a newer full swept it)
        """
        table = self.tables[name]
        stage = f"{STAGE_PREFIX}{name}__rows" if stage_name is None else stage_name(name)
        await asyncio.to_thread(backend.drop_stage, stage)
        rows = 0
        try:
            await asyncio.to_thread(backend.stage_rows, stage, name, pa.table({}), table.key)
            ordered = segment.sort_by([("file", "ascending"), ("start", "ascending")]).combine_chunks()
            if ordered.num_rows:
                encoded = pc.run_end_encode(ordered.column("file").combine_chunks())
                ends = encoded.run_ends.to_numpy()
                begin = 0
                # one part (a state's file) at a time: a Python object a part, its ranges numpy arrays
                for end in ends:
                    group = ordered.slice(begin, int(end) - begin)
                    as_part = group.column("part")[0].as_py()
                    part = FullPart(
                        scope=group.column("scope")[0].as_py(),
                        file=str(group.column("file")[0].as_py()),
                        version="",
                        rows=int(group.column("rows")[0].as_py()),
                        layout=None if as_part is None else STORE_LAYOUT,
                        part=as_part,
                    )
                    said = group.column("checked")[0].as_py()
                    side = group.column("side")[0].as_py()
                    starts, lengths = group.column("start").to_numpy(), group.column("length").to_numpy()
                    if as_part is not None and len(starts) == 1 and starts[0] == 0 and lengths[0] == part.rows:
                        starts = lengths = None  # a piece, whole: the apply worker takes it as its part
                    rows += await asyncio.to_thread(
                        self._stage_part,
                        backend,
                        stage,
                        table,
                        part,
                        starts,
                        lengths,
                        None if said is None else CheckedFile(**said),
                        side,
                    )
                    begin = int(end)
        except BaseException:
            await asyncio.to_thread(backend.drop_stage, stage)
            raise
        if whole_kind is not None:
            return StagedChange(table=name, key=table.key, rows=stage, whole=True, whole_kind=whole_kind), rows
        return StagedChange(table=name, key=table.key, rows=stage), rows

    async def _stage_states(
        self,
        backend: FollowerStages,
        reads: CopyReads,
        manifest: FullManifest,
        stage_name: Callable[[str], str] | None,
        states: frozenset[str],
        *,
        by_prefix: bool = False,
    ) -> StagedFull:
        """:meth:`stage` of only some states: each table's change is not whole; the keys the copy holds of the states
        leave and their parts' rows go in, so a row the copy holds that the full no longer does goes too. ``by_prefix``
        (:meth:`stage`'s): a table whose key leads with its state column has them leave by that column instead.

        :raises StatesNotSplitError: when a table's rows are not split by state
        :raises ValueError: when a state is not one of a table's scopes
        """
        # every table checked before anything is staged: a refusal leaves no stage behind
        for name, table in self.tables.items():
            if table.scope is None or any(part.scope is None for part in manifest.tables[name].parts):
                raise StatesNotSplitError(
                    f"{name}: its full is not split by state (no scope), so states {sorted(states)} cannot be staged "
                    "alone; reload the table whole (states=None)"
                )
            foreign = sorted(state for state in states if not state.startswith(table.scope[1]))
            if foreign:
                raise ValueError(f"{name}: {foreign} are not scopes of it (its scopes begin {table.scope[1]!r})")
        versions: dict[str, dict[str | None, str]] = {}
        marks: dict[str, str] = {}
        changes: list[StagedChange] = []
        rows = 0
        for name, table in self.tables.items():
            assert table.scope is not None  # noqa: S101 -- checked above
            entry = manifest.tables[name]
            parts = [part for part in entry.parts if part.scope in states]
            # a state with no part holds no rows at the table's version: its rows in the copy only leave
            held: dict[str | None, str] = {state: entry.version for state in states}
            held.update((part.scope, part.version) for part in parts)
            versions[name] = held
            marks[name] = _versions_floor(name, held.values())
            stage = f"{STAGE_PREFIX}{name}__rows" if stage_name is None else stage_name(name)
            # named through stage_name too, so a reload's keys stage is a reload's (is_reload_stage) and no pass sweeps it
            keys_stage = f"{STAGE_PREFIX}{name}__keys" if stage_name is None else stage_name(f"{name}__keys")
            # the columns the copy's rows leave by: the key's leading state column alone (by_prefix), or the key
            column = table.scope[0]
            leaving = (column,) if by_prefix and tuple(table.key[:1]) == (column,) else tuple(table.key)
            try:
                if len(leaving) == 1:
                    # the states' values alone: every row of them the copy holds leaves, none of them read; every
                    # step one turn of a worker thread (_stage_by_value's why)
                    values = pa.table({column: pa.array([state[len(table.scope[1]) :] for state in sorted(states)])})
                    rows += await asyncio.to_thread(
                        self._stage_by_value, backend, stage, keys_stage, table, leaving, values, parts
                    )
                else:
                    await asyncio.to_thread(backend.drop_stage, stage, keys_stage)
                    await asyncio.to_thread(backend.stage_rows, stage, name, pa.table({}), table.key)
                    await asyncio.to_thread(backend.stage_keys, keys_stage, name, leaving, pa.table({}))
                    for state in sorted(states):
                        # the copy's keys of the state, an Arrow table straight into the keys stage, never rows in
                        # Python
                        held_keys = await reads.run_job(
                            state_rows, (table, state[len(table.scope[1]) :], tuple(table.key))
                        )
                        await asyncio.to_thread(backend.stage_keys, keys_stage, name, leaving, held_keys)
                    for part in parts:
                        rows += await asyncio.to_thread(self._stage_part, backend, stage, table, part)
            except BaseException:
                staged = [stage_ for change in changes for stage_ in (change.keys, change.rows) if stage_]
                await asyncio.to_thread(backend.drop_stage, *staged, stage, keys_stage)
                raise
            changes.append(StagedChange(table=name, key=leaving, keys=keys_stage, rows=stage))
        log.info(
            "states staged from the volume's full",
            extra={
                "extra_data": {"manifest": manifest.name, "tables": len(changes), "states": len(states), "rows": rows}
            },
        )
        return StagedFull(
            manifest=manifest.name,
            versions=versions,
            marks=marks,
            changes=changes,
            rows=rows,
            entries=MappingProxyType({name: manifest.tables[name] for name in versions if name in manifest.tables}),
        )

    def _stage_by_value(
        self,
        backend: FollowerStages,
        stage: str,
        keys_stage: str,
        table: FollowedTable,
        leaving: Sequence[str],
        values: Any,
        parts: Sequence[FullPart],
    ) -> int:
        """:meth:`_stage_states`' stages of states left by the key's leading state column (``by_prefix``), made in one
        call on the caller's worker thread: both stages dropped and made again, the states' values staged as the keys
        that leave, and each part's rows staged. Blocking (IO and the backend's statements).

        **Why one call** (2026-12-14): a reload landed state by state stages each state alone (``CopyFollower.
        _stage_by_state``), and each step a thread turn of its own was five turns a state, 260 for a 50-state reload,
        each a wait for the loop on a busy machine; the steps are the backend's and the volume's, never the loop's.

        :param backend: the copy's stages
        :ptype backend: FollowerStages
        :param stage: the rows stage
        :ptype stage: str
        :param keys_stage: the keys stage
        :ptype keys_stage: str
        :param table: the table
        :ptype table: FollowedTable
        :param leaving: the key's leading state column, the one the copy's rows leave by
        :ptype leaving: Sequence[str]
        :param values: the states' values, that column alone
        :ptype values: pyarrow.Table
        :param parts: the states' parts
        :ptype parts: Sequence[FullPart]
        :return: the rows staged
        :rtype: int
        """
        backend.drop_stage(stage, keys_stage)
        backend.stage_rows(stage, table.name, pa.table({}), table.key)
        backend.stage_keys(keys_stage, table.name, leaving, values)
        return sum(self._stage_part(backend, stage, table, part) for part in parts)

    def _stage_part(
        self,
        backend: FollowerStages,
        stage: str,
        table: FollowedTable,
        part: FullPart,
        starts: Any = None,
        lengths: Any = None,
        checked: CheckedFile | None = None,
        side: str | None = None,
    ) -> int:
        """one part read off the volume and staged, on the caller's worker thread, or only its ranges (``starts``,
        ``lengths``: each range's first row and rows, ascending); staged by its file alone for a backend that loads it
        in its apply worker (:class:`_StagesPartFiles`), which checks it there (its checksum, then the rows its
        manifest says, raising as this does), its hash skipped while the file is still the one the start's plan
        verified (``checked``). A piece named as the copy's part is staged with its side file (``side``, absolute):
        its footer carries the run list the copy adopts the piece by.

        A :data:`PIECES_2_LAYOUT` part has no whole file: its rows are staged from its pieces' side files, one at a
        time, each as an old part's whole file (the fold's columns, converted the same way; never adopted as a store
        part), and nothing else of it. Why (build plan "a full is the previous full plus what was added", order 8b):
        the side files are the same rows in the same columns the whole file held, so an asked reload stages exactly
        the asked states' side files and gives the copy the same rows, and no file of another state is named.

        :return: the rows staged
        :raises ValueError: when the part holds other than the rows its manifest says; ranges of a
            :data:`PIECES_2_LAYOUT` part (a start plans its store pieces instead, :meth:`part_plan`)
        :raises FileNotFoundError: when it is not on the volume
        """
        if part.layout == PIECES_2_LAYOUT:
            if starts is not None:
                raise ValueError(f"part {part.scope!r} of layout {PIECES_2_LAYOUT} is staged whole, never by ranges")
            # one call a piece (a few to tens a state), each its side file alone, its rows the manifest's count
            return sum(
                self._stage_part(
                    backend,
                    stage,
                    table,
                    FullPart(scope=part.scope, file=str(piece.side), version=part.version, rows=piece.rows),
                )
                for piece in part.pieces
            )
        if starts is None:
            part = _as_staged(part)
        if isinstance(backend, _StagesPartFiles):
            path = self.root / part.whole_file
            try:
                size = path.stat().st_size  # not on the volume (swept by a newer full): raised here, as a read would
            except FileNotFoundError:
                _PART_CHECKS.labels(outcome="missing").inc()
                raise
            _PART_CHECKS.labels(outcome="handed").inc()
            # a whole file written as the copy's store holds a part: named, so the apply worker can take it as is (and
            # only then: a backend that knows no layout is asked as before)
            named: dict[str, str] = (
                {"part": part.part} if part.layout == STORE_LAYOUT and part.part and starts is None else {}
            )
            if named and side is not None:
                # the piece's run list is in its side file's footer (order C11): the copy adopts it by that list
                named["side"] = side
            return int(
                backend.stage_part_file(
                    stage,
                    table.name,
                    path,
                    rows=part.rows,
                    nbytes=size,
                    starts=starts,
                    lengths=lengths,
                    checked=checked,
                    **named,
                )
            )
        # its checksum verified first: a damaged part raises DeltaFileUnreadableError, never stages other rows
        began = time.monotonic()
        outcome = "ok"
        try:
            # a copy holding the row epoch loads a full's as unknown (delta_files.part_epochs_unknown, 2026-12-05)
            held = rail_arrow_types(table.columns)
            rows = part_epochs_unknown(read_full_part(self.root, part), held.get(EPOCH_COLUMN)).select(list(held))
            if rows.num_rows != part.rows:
                outcome = "rows_differ"
                raise ValueError(f"part {part.file} holds {rows.num_rows} rows, its manifest says {part.rows}")
        except DeltaFileUnreadableError:
            outcome = "unreadable"
            raise
        except FileNotFoundError:
            outcome = "missing"
            raise
        finally:
            _PART_CHECKS.labels(outcome=outcome).inc()
            _PART_CHECK_SECONDS.labels(outcome=outcome).observe(time.monotonic() - began)
        if starts is not None:
            # a slice a range (a run's rows), never a row copied here
            rows = pa.concat_tables(
                [rows.slice(int(start), int(length)) for start, length in zip(starts, lengths, strict=True)]
                or [rows.schema.empty_table()]
            )
        return int(backend.stage_rows(stage, table.name, rows, table.key)) if rows.num_rows else 0
