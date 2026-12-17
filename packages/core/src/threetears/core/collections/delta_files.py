"""a delta file: the rows one commit wrote to a table and the keys it deleted, saved before the commit.

**Why.** Election night failed because L3 was on the hot path: every pod copy read each change's rows back from L3,
and a restarted copy whose checkpoint was older than the change notes could never learn which rows changed. A table
that opts in (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_files`) has every commit's rows
saved as a file on a volume every pod mounts, so a copy applies the change from the file instead of reading L3, and
nothing expires on a timer (``docs/design-pod-delta-files.md``, decisions 5, 6, 9, 11 and 12).

**One file per table per commit.** A commit is one epoch of each table it wrote (the broker advances each table once
for it), so the file holds every row the commit wrote to the table, in key order (a key's rows in the order written),
and a delete marker
(:data:`_DELETED_COLUMN` true, the key columns set, every other column null but, for a table keyed without its
state, the state the delete named in its ``delta_scope`` column, decision 27) for each key it deleted. The columns are
the table's own, typed as the L3 rail answers them (:func:`~threetears.core.collections.schema_backed.rail_arrow_types`):
the same table a copy reads from L3 today, so applying a file and reading the keys from L3 stage the same rows. The
schema's metadata names the table, the write (a unique id: the commit's version is the broker's, known only after the
commit, so the epoch record names the file rather than the file the version) and the key columns.

**Arrow IPC, uncompressed, in key order** (decision 18; 0.96.2, Pace 2026-12-01). An open Apache standard a pod's
Arrow copy maps without decoding: a copy applying a change reads its file off a memory map zero-copy (the file's pages
are the rows' memory), where a zstd file (decision 18 as first built) is decoded into new memory every copy, every
change. The rows are sorted by the table's key where the file is made (:func:`build_file_table`, in the save's worker
process), stably, so a key's rows and markers keep the order written, which is all a copy and the fold apply them by
(:meth:`HeldDeltaRows.apply`: each key's changes in the order written; prefixes clear first). When its rows written are
each key once, the file says so (:data:`ORDERED_METADATA`): the fold names such a delta as a state's part (decision 16)
and a copy loads that part as it is, never sorting it. A file written zstd and in the order written (before 0.96.2)
still reads, applies and loads: Arrow's reader decodes either, and order is never assumed without the metadata. Why
(cobalt prod 2026-12-01): a reused delta was the one part of a full still zstd and unordered, decoded and sorted at
every start, and every copy decoded every nightly change; Pace ruled EFS space no concern here.

**Which columns each write set** (decision 19). L3 merges an upsert of a row it already holds: the ``DO UPDATE``
sets only the columns its statement names (:func:`~threetears.core.backends.schema_sql.upsert_set_columns`), so a
column the write left out keeps its held value, and an immutable column (``date_created``) and the key always keep
theirs. The file shows such a column as null (a new row is inserted so), so it also says, for each row, which columns
its write set: :data:`_WRITTEN_COLUMN` is an index into the distinct column sets the file's metadata lists
(:data:`_WRITTEN_METADATA`), one per kind of write. A bulk write's rows share one set and a single row's names its
own, so a file holds a handful of sets however many rows, and an index a row that zstd packs to almost nothing: a
bitmask or a list a row would cost bytes a row (an LSF table has 179 columns) for what a handful of sets says.
Applied as L3 merged each row (:class:`HeldDeltaRows`, :func:`fold_delta_tables`; the rule a row at a time is
:func:`~threetears.core.testing.delta_files.apply_delta_row`, the tests' reference), a copy or a fold ends exactly as L3
does.

**A versioned table's write sets every column** (owner's ruling, 2026-12-05). Its every write is a plain ``INSERT`` of
the key's whole new version, never a merge, so L3's newest row is the file's row in every column: those the write
named, a nullable one it left out (null), a fixed default it left out (the default), the key, ``date_created`` and
``epoch`` as sent, the gone flag false. Its rows record every column as written
(:func:`~threetears.core.backends.schema_sql.versioned_write_set`, the one rule its writers ask, a load's included), so
a copy holding an older version takes the new one whole, as L3 does, and such a file is whole for any copy's columns
(:meth:`DeltaTable.whole_rows`). Before, its rows recorded the upsert's ``SET`` list, and a copy kept the held version's
values where L3 held null, the default or the new ``date_created`` (reports
design-delta-save-overlaps-the-copy.md, "Diagnosis: on a versioned table a write's file can say less than L3 stored").
The format is unchanged: only the sets are fuller, so a reader of either age reads a file of either age (a file written
before keeps its narrower sets, read as they say).

**A fixed default is written in; anything the database decides is refused** (decision 20). A column with a
``server_default`` that a write leaves out is left out of its ``INSERT``, so a new row takes the default. When the
default is a fixed value (``'active'``, ``0``, ``false``), the writer puts that value in the file's row
(:attr:`TableDelta.defaults`), as the database fills it; it is not among the columns the write set, so a row L3
already held keeps its value, as the ``DO UPDATE`` that never names the column keeps it (on a versioned table it is: the
new version holds the default, above). The file never says whether a row was new: the copy and the fold tell, by
whether they hold the key, which is how L3 told (the conflict). A default the database computes (``now()``, a
sequence) or a guarded write (one the database may skip) cannot be known before
the commit, so such a table is refused where it opts in
(:class:`~threetears.core.collections.schema_backed.TableSchema`).

**A delta can name the key slices it clears** (decision 23). A bulk file load (LSF's, the hub's ``load_files``)
replaces every row under a key prefix, and a delete of gone runs (``delete_prefixes``) removes every row under one;
L3 deletes those rows by prefix, and the writer cannot list them without reading L3. So the file names each prefix
(:attr:`TableDelta.prefixes`, the file's :data:`_PREFIXES_METADATA`): the leading key columns and their values as
text (:func:`_prefix_text`). Every reader answers them typed (:func:`file_prefixes`: one table, each key column typed
as the file holds it, the prefix's width beside them, ``arrow_keys.prefix_table_schema``), never as text dicts. A copy
and the fold apply such a file as L3 took it: every row they hold under each prefix leaves first, then the file's rows
and delete markers are applied. Same result as L3, no L3 read, no delete marker a row. A reset names the one empty
prefix, ``{}``, the whole table (:meth:`TableDelta.clears_table`; width 0 as read): its file is the clear, then the
rows its transaction wrote after it. For a table keyed without its state, the file also names the state each prefix
was cleared in, when its writer's caller named one (:data:`_PREFIX_SCOPES_METADATA`, read as
``arrow_keys.PREFIX_SCOPE``), as a delete marker carries its state (decision 27).

**A copy-only clear applies after the file's rows** (:attr:`TableDelta.copy_prefixes`, the file's
:data:`_COPY_ONLY_METADATA`; the owner's decision of 2026-12-03). A writer names key prefixes whose rows every copy and
the fold drop while L3 keeps them (``CallerTransaction.record_copy_only_prefixes``, ``LoadDelta.copy_only_prefixes``):
no statement is sent, so L3 still holds every row under them, the commit's own included. One commit can hold two runs
of one group (a backfill, a model rebuild) and drop the older, which it wrote itself, so such a clear takes out the
file's own rows under it too: it applies AFTER the file's rows. A clear that deleted from L3 (a key-prefix delete, a
load's replace, a reset) keeps applying before the rows. Both kinds are in :data:`_PREFIXES_METADATA`, so a reader of
what a file cleared sees every prefix; :data:`_COPY_ONLY_METADATA` names which of them apply after the rows. Every
reader of a file's rows answers them as applied (:func:`_applied_rows`): a row or marker under a copy-only clear is
left out, so "every clear, then the rows" stays exact for every applier (a copy's merge, the fold, the browsers' file
sets, a rebuilt file), and none of them orders anything itself. The keys reader (:func:`read_delta_file_keys`) names
every key the file holds, those under a copy-only clear included: a failed load request's file is confirmed from L3 by
those keys (its record names no drop, so the confirmed file clears none).

**Saved before the commit, under a unique name, atomically.** The file is written under a temporary name in its
table's directory, flushed to disk, then renamed to its own name, and the directory flushed: a reader that opens the
name sees the whole file or nothing, never part of one. A crash before the commit leaves a file no committed record
names (an orphan, which :func:`sweep_orphan_delta_files` removes when the fold deletes, :data:`DeltaRetention`; only its
temporary name when it keeps); a crash after it leaves the file in place, so every committed version has its file.

**A checksum closes every file** (decision 29 depends on it). The IPC bytes are followed by their sha256 and a mark
(:data:`_CHECKSUM_MARK`); every reader of the volume's files (this module's, the fold's, a full's parts) verifies it
before Arrow decodes a byte (:func:`_checked_ipc`), and a file whose bytes do not match is
:class:`DeltaFileUnreadableError`, which a copy waits on and the writer recreates. Why: without it about two in five
single-byte flips still read as a valid file holding other values (measured 2026-11-23, a 2,000-row file, a flip every
23 bytes), which a copy would apply as the change. The hash costs about 4 ms for a 12.7 MB file (3 GB/s, measured
2026-11-23 on the builder's machine); it reads the mapped pages and allocates nothing.
"""

from __future__ import annotations

import hashlib
import json
import os
import uuid
import re
from itertools import chain
from collections.abc import Callable, Collection, Iterator, Mapping, Sequence
from contextlib import contextmanager
from dataclasses import dataclass, field
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, BinaryIO, Final, Literal

from threetears.core.backends.arrow_reply import _rail_value
from threetears.core.collections.epoch_change import key_text
from threetears.core.ddl.row_epoch import EPOCH_COLUMN
from threetears.core.frozen_state import frozen, with_chunk, with_entry
from threetears.observe import get_logger
from threetears.observe.metrics import counter

try:
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.ipc as pa_ipc
    import pyarrow.parquet as pa_parquet

    from threetears.core.arrow_keys import (
        PREFIX_WIDTH,
        distinct_keys,
        instants_respelled,
        prefix_table_schema,
        prefix_widths,
    )

    _PYARROW = True
except ImportError:  # NOSILENT: the snapshot extra is optional; a delta file refuses without it, saying so
    _PYARROW = False

__all__ = [
    "FULL_TABLE_METADATA",
    "ORDERED_METADATA",
    "DeltaChange",
    "DeltaFileRefusedError",
    "DeltaFileUnreadableError",
    "DELTA_RETENTIONS",
    "DeltaKeyRows",
    "DeltaKeys",
    "DeltaRetention",
    "DeltaTable",
    "HeldDeltaRows",
    "LoadDelta",
    "OWN_DELTA_SAVES",
    "NO_FLOOR",
    "RECORD_COPY_ONLY",
    "RECORD_STAMP",
    "TableDelta",
    "CHECKED_FILE_TYPE",
    "CheckedFile",
    "build_file_table",
    "check_delta_scope",
    "checked_volume_body",
    "unverified_volume_body",
    "checked_volume_file",
    "delta_file_reads_confirmed",
    "delta_file_version",
    "delta_files_root",
    "entity_key_batch",
    "file_prefix_epochs",
    "file_prefixes",
    "fold_delta_tables",
    "in_key_order",
    "is_keys_only",
    "joined_key_texts",
    "keys_lacking",
    "key_text_table",
    "one_batch",
    "packed_entity_keys",
    "part_rows_of",
    "part_epochs_unknown",
    "read_delta_file_facts",
    "read_delta_file_key_scopes",
    "read_delta_file_keys",
    "read_delta_file_states",
    "read_delta_key_rows",
    "read_delta_table",
    "read_delta_table_checked",
    "read_volume_file",
    "refuse_keys_only",
    "text_key_batch",
    "sweep_orphan_delta_files",
    "under_prefix",
    "versioned_write_id",
    "write_delta_file",
    "write_keys_file",
    "write_table_file",
    "write_volume_file",
]

log = get_logger(__name__)

#: names the directory delta files go in: the shared volume's mount path in a pod. Unset, no delta file can be saved,
#: so a write to a table that opts in is refused rather than committed without its file
_DELTA_FILES_DIR_ENV: Final = "THREETEARS_DELTA_FILES_DIR"

#: what the writer does with a delta file once a full covers it, or once its commit did not land
#: (:class:`~threetears.core.collections.delta_fold.DeltaFolds`' ``retention``, required, no default): ``"keep"``, never
#: deleted by anything (``docs/design-pod-delta-files.md`` decision 51: the history a copy that lags its writer still reads,
#: the front end's time travel; a later plan moves old ones to cold storage), or ``"delete"``, deleted as the fold covers
#: them. Why no default: which a deployment runs changes what a lagging copy finds on the volume, so each consumer says
#: it (the reports pod: ``"keep"``)
DeltaRetention = Literal["keep", "delete"]

#: every :data:`DeltaRetention`, for a check at the fold's construction
DELTA_RETENTIONS: Final[tuple[DeltaRetention, ...]] = ("keep", "delete")

#: the column that marks a row as a deleted key: true for a delete marker, false for a row written
_DELETED_COLUMN: Final = "_3tears_deleted"

#: the column that names which columns a row's write set: an index into the sets :data:`_WRITTEN_METADATA` lists
_WRITTEN_COLUMN: Final = "_3tears_written"

#: the file's schema metadata: the table it holds rows of
_TABLE_METADATA: Final = b"threetears.delta.table"
#: the file's schema metadata: the write that saved it, its unique id (the file's name without its suffix)
_WRITE_METADATA: Final = b"threetears.delta.write"
#: the file's schema metadata: the table's key columns, a JSON list in key order
_KEY_METADATA: Final = b"threetears.delta.key"
#: the file's schema metadata: the distinct sets of columns its writes set, a JSON list of lists of column names,
#: each in the table's column order; :data:`_WRITTEN_COLUMN` indexes it
_WRITTEN_METADATA: Final = b"threetears.delta.written"
#: the file's schema metadata: the key prefixes it clears before its rows apply, a JSON list of objects, each the
#: leading key columns and their values as text (:func:`_prefix_text`); an empty list when it clears none
_PREFIXES_METADATA: Final = b"threetears.delta.prefixes"
#: the file's schema metadata, beside :data:`_PREFIXES_METADATA` on a file of a table keyed without its scope whose
#: writer named the scope of a prefix it cleared (``delete_prefixes(delta_scope=)``, :meth:`TableDelta.clears`): a JSON
#: object, ``{"column": <the table's delta_scope column>, "values": [...]}``, ``values`` one a prefix in the same order,
#: each the scope's text (``key_text``) or null where none was named. One prefix cleared in two scopes is named twice,
#: once a scope. Absent when no prefix names a scope; a reader built before it ignores it (each reads the metadata by
#: key) and clears each prefix as before, so the format's version stays.
#:
#: Why (the owner's decision, 2026-12-03, on a race cleared with nothing written back): a prefix of the key of a table
#: keyed without its scope names no scope, so a reader filing clears by scope (``moved_keys``) sent it to every cut.
#: The writer knows the scope where it clears (its caller names it, as it names a delete's, decision 27; no row is
#: read), so the file says it and the reader reads it off the file, nothing more read
_PREFIX_SCOPES_METADATA: Final = b"threetears.delta.prefix_scopes"
#: the file's schema metadata, beside :data:`_PREFIXES_METADATA` on a file whose writer dropped key prefixes from the
#: copy only (:attr:`TableDelta.copy_prefixes`): a JSON list of positions in that list, ascending, each a prefix that
#: applies AFTER the file's rows (module docstring, "A copy-only clear applies after the file's rows"). Absent when the
#: file names none: every prefix applies before the rows, as before.
#:
#: Why positions in the one list rather than a list of its own: every reader of WHAT a file cleared (the keys reader, a
#: cut's clears, the browsers' file sets) reads the one list and sees every prefix the file clears with no change, and
#: only a reader of its rows reads this key (:func:`_applied_rows`). The format's version stays 4: a reader built before
#: this key applies such a prefix before the file's rows, so it keeps the file's own rows under it; every reader of rows
#: must be at this version before a writer names one (the CHANGELOG says so)
_COPY_ONLY_METADATA: Final = b"threetears.delta.copy_only_prefixes"
#: the file's schema metadata, on a file whose writer stamped every clear (:data:`_STAMPED_METADATA`): a JSON list of
#: integers, one a prefix of :data:`_PREFIXES_METADATA` in the same order (the copy-only ones last, as there), each the
#: row epoch of that clear. A run delete's (a load's replace among them) is its run markers' epoch, a reset's its reset
#: marker's (``ddl/run_markers.py``): the stamp L3 holds for the clear, below which it hides a row. A copy-only clear
#: sends no statement, so it takes its commit's highest row epoch (``s_max``; a load's row constant), covering exactly
#: its commit's rows at or below it (owner's ruling, 2026-12-05). A prefix a run delete cleared after a reset in the same
#: write is named beside the empty prefix with its own, newer stamp (:meth:`TableDelta.clears`). Absent from a file
#: whose writer stamped not every clear (every file written before 2026-12-05; a recreated or confirmed file whose
#: rebuild could not read a stamp exactly; an operator's ``TRUNCATE``, which L3 records no stamp for): a reader then
#: orders its clears by the file, as before.
#:
#: Why (the owner's ruling of 2026-12-04; design "readers keep the row with the newer row epoch", 2026-12-05): a reader
#: comparing row epochs needs each clear's, or a late file's older row lands under a clear L3 already hid it with. The
#: format expands first (owner's ruling, 2026-12-05): the version stays 4, a reader built before reads the metadata by
#: key and ignores this one, and old and new pods read each other's files through a rolling upgrade. Each stamp is
#: about 18 digits a prefix (``test_delta_file_stamps`` measures the bytes)
_PREFIX_EPOCHS_METADATA: Final = b"threetears.delta.prefix_epochs"
#: the file's schema metadata, ``b"1"``, on a file whose every delete marker carries its delete's row epoch in the
#: table's ``epoch`` column (the epoch of the gone version L3 appended, :meth:`TableDelta.deletes`) and whose every
#: prefix is stamped (:data:`_PREFIX_EPOCHS_METADATA`). Absent: a marker's epoch and a prefix's stamp are not known,
#: and a reader falls back to the file's order for them, for good (owner's ruling, 2026-12-05). Written only for a
#: table whose writer draws each write's epoch (``row_versions``, :attr:`TableDelta.stamps`). A file the writer
#: recreated or confirmed from L3 carries it only when the rebuild knew every stamp exactly (owner's ruling,
#: 2026-12-05): every row read back carries its epoch, and it holds no delete marker (the keyed read answers live rows
#: alone, so a gone version's epoch is not read) and no clear but a reset's whose marker row was read
_STAMPED_METADATA: Final = b"threetears.delta.stamped"
#: the file's schema metadata: the format's version
_FORMAT_METADATA: Final = b"threetears.delta.format"
#: the file's schema metadata, on a file the writer wrote again from L3 for a failed load request (ruling C of
#: 2026-11-23): its rows are exactly what L3 holds for the request's keys, so a copy may apply it although its record
#: names it unconfirmed (``EpochChange.delta_file_unconfirmed``). Absent from every other file; a reader built before it
#: ignores it, and the format's version stays: an older reader never reads an unconfirmed record's file at all
_CONFIRMED_METADATA: Final = b"threetears.delta.confirmed"
#: the value of :data:`_CONFIRMED_METADATA`: where the rows were read from
_CONFIRMED_FROM_L3: Final = b"l3"
#: the file's schema metadata, on a file the writer recreated from L3 for a lost or damaged one under the same name
#: (``delta_recreate``, decision 29): the recreate's time, ISO 8601 in UTC (``2026-12-02T03:54:00.123456+00:00``).
#: Absent from every original (and from a failed load's file confirmed from L3, :data:`_CONFIRMED_METADATA`, whose keys
#: are the request's own). A reader built before it ignores it (each reads the metadata by key), and the format's
#: version stays: a copy applies a recreated file as it applies the original.
#:
#: Information, not a verdict (plan T8, 2026-12-02). A recreated file names exactly its commit's keys and prefixes (every
#: record of a commit split over several, ``delta_recreate``'s run), so a reader taking only the changed KEYS from delta
#: files (the reports' browser delta, ``design-frontend-full-and-delta-loads.md``) takes them from it as from the
#: original (:func:`~threetears.core.collections.epoch_change.delta_range_keys`). What still differs
#: (``test_delta_recreate`` pins each): its delete flags and row values are L3's at the recreate, not the commit's, and a
#: delete marker of a table keyed without its state (decision 27) carries a null state, which the keys read reports as
#: state unknown (:attr:`DeltaKeyRows.state_unknown`). Applying it is right for a copy (newest per key, the later records
#: applied after it)
_RECREATED_METADATA: Final = b"threetears.delta.recreated"
#: beside :data:`_RECREATED_METADATA`, on a file recreated from the records of its commit the epoch log still held when
#: the log could not show where the commit's records start or end (its front had passed the epochs before them, or the
#: table's newest epoch could not be read): ``b"1"``. Its keys may be fewer than the commit's, so a keys reader treats the
#: table's keys as unknown (:attr:`DeltaKeyRows.recreated_partial`). Absent from every other file; a reader built before
#: it ignores it
_RECREATED_PARTIAL_METADATA: Final = b"threetears.delta.recreated_partial"
#: the file's schema metadata, on a keys-only file (:func:`_build_keys_file_table`): ``b"1"``. Such a file names the keys
#: a change moved, and the prefixes it cleared, without their rows: "these keys changed; read them". It holds the key
#: columns typed as the table's, the two marker columns (every row written, setting no column) and nothing else.
#:
#: Why (study of unknown keys, 2026-12-02, causes 5 and 6): a writer that knows only WHICH keys a change moved (lost-write
#: recovery reads the keys stamped in a window; a log restore reads them by epoch range) wrote a record naming no file,
#: and every reader following changes by key met "keys unknown" there. The file says the keys in the form every keys
#: reader already reads (:func:`read_delta_file_keys`, :func:`read_delta_key_rows`); a reader taking ROWS from a file
#: must instead read those keys' current rows by key from the durable store, upserting what it finds and deleting what
#: it does not, so a key named that did not change is read again harmlessly. The row reader refuses such a file
#: (:class:`_KeysOnlyRefusedError`), so no copy or fold ever applies its null columns as rows. A record names it under a
#: field of its own (``keys_delta_file``), never ``delta_file``: an older reader ignores the field and reads the record
#: as before (keys unknown, or the whole table), so it never opens the file either. The format's version stays
_KEYS_ONLY_METADATA: Final = b"threetears.delta.keys_only"
#: the file's schema metadata, on a load request's own file (``SchemaBackedCollection._save_load_delta``): ``b"1"``. It
#: says the file's rows, and any copy-only clears it names, are the WHOLE change of its record: a load from files only
#: inserts (a COPY with no conflict clause; a key L3 holds fails it), and the rows it makes obsolete are deleted by a
#: commit of their own whose file names them (``LoadDelta.replaces``) or dropped by the copy-only clears this file
#: names. So a reader taking the changed keys (:func:`~threetears.core.collections.epoch_change.delta_range_keys`) takes
#: them from its rows, although its record is whole-table and names the load's reach (a prefix a state) that the file
#: never clears. Absent from every other file, a file rebuilt from L3 included.
#:
#: Why (reports dev round 1, 2026-12-09): a load's record names its reach, and its file named no prefix, so the keys
#: reader answered ``unnamed_reach`` for every load of ``lsf_projections`` (3 hub loads, 10,445 rows); 565 browser cuts
#: that read the table could not advance and held their position for good. Clearing the reach in the file instead would
#: drop every other run of each state from every reader. A reader built before it ignores it (each reads the metadata by
#: key) and answers as before, so the format's version stays; a file written before it is read by its form
#: (:attr:`DeltaKeyRows.load_form`)
_LOAD_METADATA: Final = b"threetears.delta.load"
#: the file's schema metadata: how it was made, :data:`_ORIGIN_WRITE` or :data:`_ORIGIN_L3`; on every file written
#: (:func:`build_file_table`). Why: a file a write saved holds only that write's rows, but one the writer wrote
#: from L3 (recreated by key for a lost or unreadable file, or confirmed for a failed load request) holds the rows as L3
#: holds them when it was read, which may include a load still running. The copy applies finished loads under a
#: running write only from a write's own files (the decision "the copy applies finished loads under a write"); a file
#: from L3 keeps the older rule, applied once its states are not pending. A file without it (an older writer's) reads
#: None (:attr:`DeltaKeys.origin`) and keeps the older rule too. A reader built before it ignores it: the reads check
#: only format, table and write (:func:`_checked_metadata`), as with :data:`_CONFIRMED_METADATA`, so the format's
#: version stays
_ORIGIN_METADATA: Final = b"threetears.delta.origin"
#: the value of :data:`_ORIGIN_METADATA` on a file a write saved, its rows the write's own
_ORIGIN_WRITE: Final = b"write"
#: the value of :data:`_ORIGIN_METADATA` on a file the writer wrote from L3 (``delta_recreate``: recreated by key, or
#: confirmed for a failed load request, empty or not)
_ORIGIN_L3: Final = b"l3"
#: this format's version: rows and delete markers in one table, as :data:`_DELETED_COLUMN` tells them apart, each
#: row naming the columns its write set (:data:`_WRITTEN_COLUMN`), the key prefixes it clears first
#: (:data:`_PREFIXES_METADATA`), the IPC bytes closed by their checksum (:data:`_CHECKSUM_MARK`). Uncompressed and in
#: key order from 0.96.2, zstd and in the order written before: the format stays 4, since either reader reads either
#: (Arrow decodes a compressed buffer, maps a plain one; order is read from :data:`ORDERED_METADATA` alone). Version 1
#: was plain IPC with no written columns, version 2 named no prefixes, version 3 carried no checksum; none was released
_DELTA_FORMAT: Final = b"4"
#: a full's part's and a delta file's schema metadata, from 0.96.2 (``volume_fulls.write_full_part``,
#: :func:`build_file_table`): the key its rows are in strictly ascending order of (each key once; a delta's rows
#: written, its delete markers left out), as JSON (``["state", "geo_id"]``). A copy whose table is keyed so checks the
#: order and never sorts the part; a part without it (an older writer's, a delta naming a key twice) is put in key
#: order as it loads, a part at a time. Here, beside the volume's file format, so a copy's apply worker reads it
#: without the fulls' module (and its DuckDB)
ORDERED_METADATA: Final = b"threetears.full.ordered"
#: a full's part's schema metadata naming its table (``volume_fulls.write_full_part``: every full's file and every
#: piece carries it, a delta file never): how a copy's apply worker tells a full's part from a delta file applied or
#: named as a part (:func:`part_epochs_unknown`). Here, beside :data:`ORDERED_METADATA`, for the same reason
FULL_TABLE_METADATA: Final = b"threetears.full.table"

#: the mark that ends every file on the volume, after the sha256 of the IPC bytes before it (:func:`write_volume_file`)
_CHECKSUM_MARK: Final = b"3tsha256"
#: the trailer's length: the digest, then the mark
_CHECKSUM_TRAILER: Final = 32 + len(_CHECKSUM_MARK)

#: a delta file's suffix
_SUFFIX: Final = ".arrow"
#: the suffix of a file being written, before its rename; never a name a record holds
_PARTIAL_SUFFIX: Final = ".partial"
#: a table name as it may become a directory: an identifier, so no name reaches outside the root
_TABLE_NAME: Final = re.compile(r"^[A-Za-z_][A-Za-z0-9_]*$")
#: a write id as it may become a file name
_WRITE_ID: Final = re.compile(r"^[A-Za-z0-9_-]+$")
#: a write id that names its write's version (:func:`versioned_write_id`): ``v<version>-<unique>``. Why the version in
#: the name (``docs/design-pod-delta-files.md`` decision 53): a full's manifest then says exactly which files it covers
#: (every file below a version, but those it lists open), so a recovery after a lost epoch log reads only the files no
#: full covers, never the whole kept history, and a fold that deletes knows a file is covered from its name alone. An
#: older file's name (a bare unique id, or ``recovery-<unique>``) has no version: read as before (expand/contract)
_VERSIONED_WRITE_ID: Final = re.compile(r"^v(\d+)-[A-Za-z0-9_-]+$")


class DeltaFileRefusedError(RuntimeError):
    """a write to a table that opts in to delta files would commit without its file, so it is refused.

    Raised before the commit: the transaction rolls back, and nothing of the write reaches L3.
    """


def check_delta_scope(table: str, scope_column: str | None, scope: Any) -> None:
    """refuse a delete whose markers could not name their state: a table whose key does not name a row's state
    (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_scope`) deletes naming the state, and a table
    whose key names it names none (decision 27).

    :param table: the table
    :ptype table: str
    :param scope_column: the row column its markers carry the state in; None when its key names it
    :ptype scope_column: str | None
    :param scope: the state the delete named; None when it named none
    :ptype scope: Any
    :return: nothing
    :rtype: None
    :raises DeltaFileRefusedError: when the markers carry a state and none was named
    :raises ValueError: when a state was named for a table whose markers carry none
    """
    if scope_column is not None and scope is None:
        raise DeltaFileRefusedError(
            f"{table}: its key does not name a row's state, so each delete names the state of the keys it deletes "
            f"(delta_scope=, the value of {scope_column!r} in their rows): its delete markers carry it, and the fold "
            f"files each under that state's part (docs/design-pod-delta-files.md, decision 27)"
        )
    if scope_column is None and scope is not None:
        raise ValueError(
            f"{table}: a delete named the state {scope!r}, but the table declares no delta_scope (its key names the "
            f"state, or it does not opt in to delta files): no marker would carry it"
        )


class DeltaFileUnreadableError(ValueError):
    """a delta file that is on the volume under its name but cannot be applied as that file: truncated, garbage, a
    format this reader does not know, a damaged zstd buffer, a broken footer or array, or another table's or another
    write's file under the name. Never raised for a file that is not there (``FileNotFoundError``), nor for an error the
    volume itself answered (an ``OSError`` carrying an errno): those are not the file's bytes.

    Why one class: a copy that finds a change's file so waits for the writer to recreate it, reading nothing from L3
    (``docs/design-pod-delta-files.md``, decision 29), and it must tell that apart precisely from a failure it should not
    wait on. Measured (2026-11-23, a 2,000-row file, a byte flipped every 23 bytes, one process a flip): without a full
    validation 15 of 509 reads killed the process (a segfault in ``to_pylist`` over a broken offset), the rest raised
    ``MemoryError``, ``UnicodeDecodeError``, ``KeyError`` or ``OSError``; with ``validate(full=True)`` before any row
    is decoded none crashed, and every failure was ``pyarrow.ArrowInvalid`` or an errno-less ``OSError`` (zstd, the
    footer's flatbuffer, a read past the end). About two in five flips still read as a file holding other values,
    so format 4 closes each file with a checksum of its bytes (:func:`_checked_ipc`), verified before Arrow decodes
    one: a flipped byte anywhere is this error.
    """


class _KeysOnlyRefusedError(ValueError):
    """a keys-only delta file (:data:`_KEYS_ONLY_METADATA`) was handed to a reader of a file's ROWS: its columns but the
    key are null, so applying it would write rows of nulls. Its keys' rows are read by key from the durable store
    instead; reaching this is a fault of the caller, raised loudly, never waited on as an unreadable file.
    """


def is_keys_only(metadata: Mapping[bytes, bytes] | None) -> bool:
    """whether a volume file's schema metadata marks it a keys-only delta file (:data:`_KEYS_ONLY_METADATA`).

    :param metadata: the file's schema metadata
    :ptype metadata: Mapping[bytes, bytes] | None
    :return: whether it is keys-only
    :rtype: bool
    """
    return metadata is not None and metadata.get(_KEYS_ONLY_METADATA) == b"1"


def refuse_keys_only(path: Path | str, metadata: Mapping[bytes, bytes] | None) -> None:
    """refuse a keys-only file where its rows would be applied (:class:`_KeysOnlyRefusedError`).

    :param path: the file, for the message
    :ptype path: Path | str
    :param metadata: its schema metadata
    :ptype metadata: Mapping[bytes, bytes] | None
    :return: nothing
    :rtype: None
    :raises _KeysOnlyRefusedError: when it is keys-only
    """
    if is_keys_only(metadata):
        raise _KeysOnlyRefusedError(
            f"{path}: a keys-only delta file names keys without their rows; read those keys' rows by key from the "
            f"durable store, never apply the file's null columns"
        )


def _prefix_text(prefix: Mapping[str, Any]) -> dict[str, str]:
    """a key prefix as a delta file names it: each leading key column's value as a change record names a key's
    (:func:`~threetears.core.collections.epoch_change.key_text`), so a key a copy holds as text matches it as is.

    :param prefix: the leading key columns and their values
    :ptype prefix: Mapping[str, Any]
    :return: the prefix, its values as text
    :rtype: dict[str, str]
    """
    return {column: key_text(value) for column, value in prefix.items()}


def _newer(held: int | None, epoch: int | None) -> int | None:
    """the stamp one clear named twice in a delta keeps: the newer, the one L3's later marker hides rows below; None
    when either is unknown, so the file claims no stamp it cannot vouch for (:attr:`TableDelta.stamped`).

    :param held: the stamp already recorded, or None
    :ptype held: int | None
    :param epoch: the stamp named again, or None
    :ptype epoch: int | None
    :return: the stamp kept, or None
    :rtype: int | None
    """
    return None if held is None or epoch is None else max(held, epoch)


def under_prefix(row: Mapping[str, Any], prefixes: Sequence[Mapping[str, str]]) -> bool:
    """whether a row (or a key, keyed by column) lies under one of ``prefixes``: each of a prefix's columns holds its
    value, compared as text (:func:`_prefix_text`).

    :param row: the row's columns, its key columns among them; values typed or as text
    :ptype row: Mapping[str, Any]
    :param prefixes: the prefixes, as a delta file names them
    :ptype prefixes: Sequence[Mapping[str, str]]
    :return: whether it does
    :rtype: bool
    """
    return any(all(key_text(row[column]) == value for column, value in prefix.items()) for prefix in prefixes)


def delta_files_root() -> Path | None:
    """the directory delta files go in: ``THREETEARS_DELTA_FILES_DIR``, or None when it is not set.

    :return: the directory, or None
    :rtype: Path | None
    """
    named = os.environ.get(_DELTA_FILES_DIR_ENV)
    return Path(named) if named else None


def _delta_file_name(table: str, write_id: str) -> str:
    """a delta file's name under the root: ``<table>/<write id>.arrow``, the name an epoch record holds.

    :param table: the table
    :ptype table: str
    :param write_id: the write's unique id
    :ptype write_id: str
    :return: the name, relative to the root
    :rtype: str
    :raises ValueError: when the table is not an identifier or the write id has a character a file name may not
    """
    if not _TABLE_NAME.match(table):
        raise ValueError(f"a delta file's table must be an identifier, got {table!r}")
    if not _WRITE_ID.match(write_id):
        raise ValueError(f"a delta file's write id must be letters, digits, '-' or '_', got {write_id!r}")
    return f"{table}/{write_id}{_SUFFIX}"


def versioned_write_id(version: int, unique: str) -> str:
    """a write id naming the write's version: ``v<version>-<unique>`` (decision 53). The version is the one
    :meth:`~threetears.core.collections.scope_epochs.ScopeEpochs.begin` gave the write, taken under the write lease, which
    every data write of it already holds (``ScopeEpochs.touch``) before it saves its file.

    :param version: the write's version
    :ptype version: int
    :param unique: the write's own unique part (a uuid7's hex)
    :ptype unique: str
    :return: the write id
    :rtype: str
    :raises ValueError: when the version is negative or the unique part has a character a file name may not
    """
    if version < 0:
        raise ValueError(f"a write's version is not negative, got {version}")
    write_id = f"v{version}-{unique}"
    if not _WRITE_ID.match(write_id):
        raise ValueError(f"a delta file's write id must be letters, digits, '-' or '_', got {write_id!r}")
    return write_id


def delta_file_version(file: str) -> int | None:
    """the write version a delta file's name carries (:func:`versioned_write_id`), or None for a name of the older form
    (no version: a bare unique id, a recovery's ``recovery-<unique>``), which every reader still accepts for one release
    (decision 53's expand step).

    :param file: the file, under the root (``<table>/<write id>.arrow``), or its bare name
    :ptype file: str
    :return: the version, or None
    :rtype: int | None
    """
    stem = file.rsplit("/", 1)[-1].removesuffix(_SUFFIX)
    matched = _VERSIONED_WRITE_ID.match(stem)
    return int(matched.group(1)) if matched is not None else None


#: the columns a write set: one set for every row of a write (a bulk statement's), or one a row (single-row upserts,
#: each naming its own)
Written = Sequence[str] | Sequence[Sequence[str]]


@dataclass(slots=True)
class TableDelta:
    """what one transaction wrote to one table that opts in, in the order written, until its file is saved.

    Each part is kept as the write handed it (rows, an Arrow table, keys deleted, or a load's files' rows), with the
    columns its write set, and typed only when the file is made: dict rows into Arrow where the dicts are
    (:meth:`segments`), everything else in the worker process that builds and saves the file
    (:mod:`~threetears.core.collections.delta_save`).

    :ivar name: the table
    :ivar types: each column's Arrow type, in the table's column order (``rail_arrow_types``)
    :ivar key: the key columns, in key order
    :ivar parts: each write's part, ``("rows", rows, written)``, ``("arrow", table, written)``,
        ``("load", given, counts, constants, written)`` or ``("deletes", keys, ())``; ``written`` is one set of columns
        for every row, or a list of one a row (every column for a versioned table, ``versioned_write_set``). An
        append-only log of immutable chunks, replaced whole (:func:`~threetears.core.frozen_state.with_chunk`): read it
        in order with ``itertools.chain.from_iterable``
    :ivar entries: rows written and keys deleted so far: one a key the transaction enrolled
    :ivar defaults: each column whose database default is a fixed value, and that value as the rail answers it
        (``TableSchema.delta_file_defaults``): a row written without the column was inserted with it, so the file's
        row holds it rather than null
    :ivar prefixes: the key prefixes the write cleared before its rows, as text (:func:`_prefix_text`), each once: a
        key-prefix delete's, or a load's that replaces them (decision 23)
    :ivar scope_column: the row column a delete marker carries its row's state in, for a table whose key does not name
        it (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_scope`, decision 27); None when the key
        names it
    :ivar state_scope: the state each row and delete marker is of, as the writer's seqlock names it,
        ``(column, prefix)`` (:attr:`~threetears.core.collections.schema_backed.TableSchema.delta_state_scope`): what
        :meth:`named_states` reads off the delta; None when the table declares none
    :ivar prefix_scopes: beside :attr:`prefixes`, one a prefix in the same order, the scope its writer cleared it in
        as text (``key_text``), for a table keyed without its scope (:attr:`scope_column`); None where none was named.
        Empty while no prefix is cleared. A prefix cleared in two scopes is in :attr:`prefixes` twice, once a scope
        (:data:`_PREFIX_SCOPES_METADATA`)
    :ivar copy_prefixes: the key prefixes the write dropped from the copy only, as text, each (prefix, scope) once:
        applied AFTER its rows, whenever named (:meth:`copy_clears`, :data:`_COPY_ONLY_METADATA`); L3 keeps every row
        under them
    :ivar copy_prefix_scopes: beside :attr:`copy_prefixes`, one a prefix, the scope its writer named, as
        :attr:`prefix_scopes` is beside :attr:`prefixes`; empty while none is named
    :ivar stamps: the table's writer draws each write's row epoch (``row_versions``), so every delete marker and clear
        of its file can carry the epoch L3 holds for it, and the file says so when every one does
        (:attr:`stamped`, :data:`_STAMPED_METADATA`). False for any other delta. A delta rebuilt from L3 stamps when
        its table's writer does (``delta_recreate``), and its file claims stamps only when every marker and clear it
        holds was given one (2026-12-05)
    :ivar prefix_epochs: beside :attr:`prefixes`, one a prefix, the row epoch of its clear (a run marker's or a reset
        marker's), or None where none was named (:data:`_PREFIX_EPOCHS_METADATA`)
    :ivar copy_prefix_epochs: beside :attr:`copy_prefixes`, one a prefix, the copy-only clears' stamp, their commit's
        highest row epoch, given as the file is saved (:meth:`stamp_copy_clears`), or None until then
    :ivar from_l3: its rows were read from L3 by the writer (``delta_recreate``), not written by a transaction: its
        file says so (:data:`_ORIGIN_METADATA`), so a copy never applies it as a finished write's own rows
    :ivar loaded: one load request's delta (``SchemaBackedCollection._save_load_delta``), its rows the whole change of its
        record: its file says so (:data:`_LOAD_METADATA`). Set by that writer alone; False for any other delta
    :ivar instants: its ``timestamptz`` columns the rail answers as text (``schema_backed.rail_instant_columns``): the
        file holds each in one spelling, whichever path handed the row (:func:`build_file_table`); empty keeps every
        text as handed, as a file was before
    """

    name: str
    types: Mapping[str, Any]
    key: tuple[str, ...]
    parts: tuple[tuple[tuple[Any, ...], ...], ...] = ()
    entries: int = 0
    defaults: Mapping[str, Any] = field(default_factory=dict)
    prefixes: tuple[dict[str, str], ...] = ()
    scope_column: str | None = None
    state_scope: tuple[str, str] | None = None
    prefix_scopes: tuple[str | None, ...] = ()
    copy_prefixes: tuple[dict[str, str], ...] = ()
    copy_prefix_scopes: tuple[str | None, ...] = ()
    stamps: bool = False
    prefix_epochs: tuple[int | None, ...] = ()
    copy_prefix_epochs: tuple[int | None, ...] = ()
    from_l3: bool = False
    loaded: bool = False
    instants: frozenset[str] = frozenset()

    @property
    def stamped(self) -> bool:
        """whether the file says every delete marker and clear it holds carries its row epoch
        (:data:`_STAMPED_METADATA`): the table's writer stamps (:attr:`stamps`), every delete named its epoch, every
        prefix cleared named its, and the copy-only clears were stamped at the save (:meth:`stamp_copy_clears`).
        Reads only what the delta holds, a few entries a write.

        :return: whether it does
        :rtype: bool
        """
        if not self.stamps or EPOCH_COLUMN not in self.types:
            return False
        if any(epoch is None for epoch in (*self.prefix_epochs, *self.copy_prefix_epochs)):
            return False
        if len(self.prefix_epochs) != len(self.prefixes) or len(self.copy_prefix_epochs) != len(self.copy_prefixes):
            return False
        # a delete's part: ("deletes", keys, (), scope, epoch)
        return all(rest[2] is not None for kind, _, *rest in chain.from_iterable(self.parts) if kind == "deletes")

    def stamp_copy_clears(self, epoch: int) -> None:
        """stamp every copy-only clear (:attr:`copy_prefixes`) with ``epoch``, as the file is saved: its commit's
        highest row epoch (``s_max``; a load's row constant). It sends no statement, so L3 holds no stamp for it to
        take. Why that number (owner's ruling, 2026-12-05, correcting the one of the same day that drew a new stamp
        above it): a reader removes rows at or below a copy-only clear's stamp, so ``s_max`` covers exactly its
        commit's rows, and every later writer already stays above it (the commit raises its scopes' ``last_epoch`` to
        it, and the next writer's begin moves its clock past that). A stamp drawn after ``s_max`` is above
        ``last_epoch``, where another process's writer could stamp a row at or below it.

        :param epoch: the stamp, the commit's highest row epoch
        :ptype epoch: int
        :return: nothing
        :rtype: None
        """
        self.copy_prefix_epochs = (epoch,) * len(self.copy_prefixes)

    def named_states(self) -> frozenset[str] | None:
        """every state the delta's rows and delete markers are of, as scopes (``prefix + str(value)``, the form a
        copy's :attr:`~threetears.core.collections.copy_follower.FollowedTable.scope` reads a row's scope in); None
        when they cannot all be told: the table declares no :attr:`state_scope`, a row holds no state, a load's
        rows (read where its file is made), or prefixes cleared (a clear's rows are not named). Blocking, for a thread
        on a large delta.

        Why from the rows (decision 54 (c)): a commit's record that names its states must name every one it wrote, or
        a copy reloading only those states from the full keeps the old rows of one it missed. The scopes the write
        touched (``ScopeEpochs.touch``) are the writer's word for it; the delta is what it wrote. Arrow parts are read
        by ``pyarrow.compute.unique``; rows handed as dicts are read a value each, as the dicts are already held.

        :return: the states, or None
        :rtype: frozenset[str] | None
        """
        if self.state_scope is None or self.prefixes or self.copy_prefixes:
            return None
        column, prefix = self.state_scope
        at = self.key.index(column) if column in self.key else None
        values: set[Any] = set()
        for kind, part, *rest in chain.from_iterable(self.parts):
            if kind == "rows":
                values.update(row.get(column) for row in part)
            elif kind == "arrow":
                if column not in part.column_names:
                    return None
                values.update(pc.unique(part.column(column)).to_pylist())
            elif kind == "deletes":
                if at is None:
                    values.add(rest[1])  # the state the delete named, which every marker carries (decision 27)
                elif isinstance(part, pa.Table):
                    values.update(pc.unique(part.column(at)).to_pylist())
                else:
                    values.update(key[at] for key in part)
            else:
                return None  # a load's rows are read where its file is made
        if None in values:
            return None
        return frozenset(f"{prefix}{value}" for value in values)

    def clears(self, prefixes: Sequence[Mapping[str, Any]], *, scope: Any = None, epoch: int | None = None) -> None:
        """add key prefixes the write cleared: every row under each left L3 before the rows the delta holds went in,
        and, for a table keyed without its scope, the scope the write cleared them in (:attr:`prefix_scopes`).

        A prefix cleared after rows were recorded would clear them too, which no file can say (its prefixes apply
        before its rows), so it is refused. Each (prefix, scope) is recorded once: the same prefix cleared in two
        scopes is two entries.

        **Where the scope is known**: where the write clears, from its caller, as a delete's is
        (:meth:`deletes`, decision 27): a key-prefix delete reads no row back, so the writer itself cannot tell the
        rows' scope, and its caller (a write of one scope's change) names it. None leaves it unknown: a reader then
        takes the prefix as of every scope, as before.

        **The clear's epoch** (``epoch``, :attr:`prefix_epochs`): the stamp of the run markers the clear wrote in L3,
        which hide every row of the prefix below it (2026-12-05, design "readers keep the row with the newer row
        epoch"). A prefix cleared twice in one delta keeps the newer stamp: L3's newer marker is the one that hides,
        and no row of the table lies between the two (a marker after the transaction's own rows is refused).

        **A prefix cleared after the whole table's clear** (:meth:`clears_table`, a reset earlier in the write) lies
        inside it. It is recorded as its own entry, beside the empty prefix, when its stamp is above the reset's;
        otherwise (at or below it, unknown, or a writer that does not stamp) it is not recorded, and the reset's stamp
        stands for the file's one clear, as before. Why (2026-12-05): the run's markers in L3 hide its rows below the
        run's newer stamp, and a reader comparing row epochs that knew only the reset's would take a late row of the
        run stamped between the two. A reader built before reads the extra entry as one more prefix to clear, inside
        the whole table's clear it already applies first, so it reads the file to the same rows
        (``test_delta_file_stamps``, today's reader's twin).

        :param prefixes: each prefix, the leading key columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param scope: the scope the prefixes were cleared in, the value of :attr:`scope_column` in their rows; None for
            none named
        :ptype scope: Any
        :param epoch: the clear's row epoch, as L3's run markers hold it; None for none
        :ptype epoch: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: when rows were recorded first, a prefix names a column that does not lead the key, or a
            scope is named for a table whose key names it (or that declares no scope column)
        """
        if self.parts and prefixes:
            raise ValueError(
                f"{self.name}: key prefixes cleared after rows were written in one delta; a delta file's prefixes "
                f"clear before its rows, so clear them first"
            )
        if scope is not None and self.scope_column is None:
            raise ValueError(
                f"{self.name}: a prefix clear named the scope {scope!r}, but the table declares no delta_scope (its key "
                f"names the scope, or it names none): no prefix of its file would carry it"
            )
        said = None if scope is None else key_text(scope)
        for prefix in prefixes:
            named = _prefix_text(prefix)
            if not named or set(named) != set(self.key[: len(named)]):
                raise ValueError(f"{self.name}: {dict(prefix)} is not a key prefix of {list(self.key)}")
            if self.prefixes[:1] == ({},) and not self._newer_than_reset(epoch):
                continue  # within the whole table's clear (clears_table): a reset's run markers beside it
            scopes = self.prefix_scopes or (None,) * len(self.prefixes)
            epochs = self.prefix_epochs or (None,) * len(self.prefixes)
            held = list(zip(self.prefixes, scopes, strict=True))
            if (named, said) not in held:
                self.prefixes = (*self.prefixes, named)
                self.prefix_scopes = (*scopes, said)
                self.prefix_epochs = (*epochs, epoch)
            else:
                at = held.index((named, said))
                self.prefix_epochs = (*epochs[:at], _newer(epochs[at], epoch), *epochs[at + 1 :])

    def copy_clears(self, prefixes: Sequence[Mapping[str, Any]], *, scope: Any = None) -> None:
        """add key prefixes the write dropped from the copy only: every copy and the fold take out every row they hold
        under each AFTER the file's rows apply (the file's own rows under it included), while L3 keeps them all (module
        docstring, "A copy-only clear applies after the file's rows"); and, for a table keyed without its scope, the
        scope the writer names them in, as :meth:`clears` takes it.

        Named before or after the write's rows alike: the clear applies after them either way. Each (prefix, scope) is
        recorded once.

        :param prefixes: each prefix, the leading key columns and their values
        :ptype prefixes: Sequence[Mapping[str, Any]]
        :param scope: the scope of every row under them, the value of :attr:`scope_column` in their rows; None for none
            named
        :ptype scope: Any
        :return: nothing
        :rtype: None
        :raises ValueError: when a prefix names a column that does not lead the key, or a scope is named for a table
            whose key names it (or that declares no scope column)
        """
        if scope is not None and self.scope_column is None:
            raise ValueError(
                f"{self.name}: a copy-only clear named the scope {scope!r}, but the table declares no delta_scope (its "
                f"key names the scope, or it names none): no prefix of its file would carry it"
            )
        said = None if scope is None else key_text(scope)
        for prefix in prefixes:
            named = _prefix_text(prefix)
            if not named or set(named) != set(self.key[: len(named)]):
                raise ValueError(f"{self.name}: {dict(prefix)} is not a key prefix of {list(self.key)}")
            scopes = self.copy_prefix_scopes or (None,) * len(self.copy_prefixes)
            if (named, said) not in zip(self.copy_prefixes, scopes, strict=True):
                # unstamped until the file is saved (stamp_copy_clears), with the commit's highest row epoch
                epochs = self.copy_prefix_epochs or (None,) * len(self.copy_prefixes)
                self.copy_prefixes = (*self.copy_prefixes, named)
                self.copy_prefix_scopes = (*scopes, said)
                self.copy_prefix_epochs = (*epochs, None)

    def clears_table(self, *, epoch: int | None = None) -> None:
        """record that the write cleared the whole table first: a reset (``reset_table``'s marker, ``reset``'s
        ``TRUNCATE``). Named as the one empty prefix, ``{}``, in the same list a prefix clear is named in
        (:data:`_PREFIXES_METADATA`): every key lies under it (:func:`under_prefix`, :func:`_under_texts`), so a copy and
        the fold apply it as they apply any prefix a file clears, every row first, then the file's rows.

        Why (study of unknown keys, 2026-12-02, cause 2): a reset's record named no file, so a reader following changes
        by key met "keys unknown" at every reset and started again from a full. The empty prefix says the clear in the
        form every reader already reads; nothing about the row format changes, and the file's bytes are the rows the
        reset's transaction wrote after its clear plus a two-byte prefix entry.

        **The reset's epoch** (``epoch``): its reset marker's stamp, below which L3 hides every row (2026-12-05, as
        :meth:`clears` takes a run marker's); a table reset twice in one delta keeps the newer. None for a reset L3
        records no stamp for (an operator's ``TRUNCATE``): the file then claims no stamps (:attr:`stamped`). A reset
        again after a reset and a prefix kept beside it (:meth:`clears`) leaves the one empty prefix with the newest
        stamp of them all: the newest reset hides every row below it, the prefix's among them.

        :param epoch: the reset marker's row epoch; None for none
        :ptype epoch: int | None
        :return: nothing
        :rtype: None
        :raises ValueError: when rows or other prefixes were recorded first: the clear would take them out too, which
            the transaction did not do
        """
        if self.parts or (self.prefixes and self.prefixes[0] != {}):
            raise ValueError(
                f"{self.name}: the table was cleared whole after other writes in one delta; a reset clears first, "
                f"before any row of its transaction"
            )
        stamp = epoch
        for held in self.prefix_epochs or (None,) * len(self.prefixes):
            stamp = _newer(held, stamp)
        self.prefix_epochs = (stamp,)
        self.prefixes = ({},)
        self.prefix_scopes = (None,)  # the whole table: every scope's rows

    def _newer_than_reset(self, epoch: int | None) -> bool:
        """whether a prefix cleared after the whole table's clear (:meth:`clears_table`) is kept as its own entry: the
        writer stamps, and ``epoch`` and the reset's stamp are both known and ``epoch`` is above it (:meth:`clears`).

        :param epoch: the prefix's clear's stamp, or None
        :ptype epoch: int | None
        :return: whether it is kept
        :rtype: bool
        """
        reset = self.prefix_epochs[0] if self.prefix_epochs else None
        return self.stamps and reset is not None and epoch is not None and epoch > reset

    def rows(self, rows: Sequence[Mapping[str, Any]], written: Written) -> None:
        """add rows written, each keyed by column, and the columns their write set.

        :param rows: the rows, as written
        :ptype rows: Sequence[Mapping[str, Any]]
        :param written: the columns the write set in a row L3 already held (``upsert_set_columns``): one list for
            every row, or one list a row
        :ptype written: Sequence[str] | Sequence[Sequence[str]]
        :return: nothing
        :rtype: None
        """
        if rows:
            self.parts = with_chunk(self.parts, (("rows", rows, written),))
            self.entries += len(rows)

    def arrow(self, rows: Any, written: Sequence[str]) -> None:
        """add rows written, already an Arrow table, and the columns their write set.

        :param rows: the rows, a column each
        :ptype rows: pyarrow.Table
        :param written: the columns the write set in a row L3 already held, the same for every row
        :ptype written: Sequence[str]
        :return: nothing
        :rtype: None
        """
        if rows.num_rows:
            self.parts = with_chunk(self.parts, (("arrow", rows, written),))
            self.entries += int(rows.num_rows)

    def deletes(self, keys: Sequence[Sequence[Any]] | Any, *, scope: Any = None, epoch: int | None = None) -> None:
        """add keys deleted, each its values in key order (or an Arrow table of the key columns, typed as the table's,
        which no key leaves), and, for a table whose key does not name a row's state, the state of them all: each
        marker carries it in :attr:`scope_column`, so the fold files the delete under that state's part (decision 27).

        **The delete's epoch** (``epoch``): the stamp the delete's gone versions were appended at in L3, which each
        marker carries in the table's ``epoch`` column. Why (2026-12-05, design "readers keep the row with the newer row
        epoch", gap 1): a reader comparing row epochs turns a late older row of a deleted key away only by the delete's
        stamp, and the marker is the only place a copy can learn it. The writer draws it before recording the delete
        (``SchemaBackedCollection.delete_rows``), so the marker's and L3's are one stamp. None leaves it null, as every
        marker was before (a table with no row epoch, a recreated file).

        :param keys: the keys
        :ptype keys: Sequence[Sequence[Any]] | pyarrow.Table
        :param scope: the keys' state, the value of :attr:`scope_column` in each of their rows; None for a table whose
            key names it
        :ptype scope: Any
        :param epoch: the delete's row epoch, as L3 holds it on each gone version; None for none
        :ptype epoch: int | None
        :return: nothing
        :rtype: None
        :raises DeltaFileRefusedError: when the table's markers carry a state and none is given: the marker would be
            filed under no state's part, and the deleted row would stay in the full
        :raises ValueError: when a state is given for a table whose markers carry none, or an epoch for a table whose
            rows carry none
        """
        if len(keys):
            check_delta_scope(self.name, self.scope_column, scope)
            if epoch is not None and EPOCH_COLUMN not in self.types:
                raise ValueError(f"{self.name}: a delete's epoch was named, and the table's rows carry no row epoch")
            self.parts = with_chunk(self.parts, (("deletes", keys, (), scope, epoch),))
            self.entries += len(keys)

    def load(
        self, given: Sequence[Any], counts: Sequence[int], constants: Mapping[str, Any], written: Sequence[str] = ()
    ) -> None:
        """add one request of a load from files: each file's rows the caller gave (:attr:`LoadDelta.rows`: an Arrow
        table or record batch, or a parquet file's path), the rows each file holds, the load's constants, and the
        columns its rows write. A copy inserts and sets no column of a row already held (it fails the load instead), so
        on a table that keeps no versions its rows name no column written; on a versioned table each row is the key's
        whole new version, every column written (``schema_sql.versioned_write_set``). Joined and checked against the
        counts where the file is made (:func:`_load_delta_rows`).

        :param given: the request's files' rows, one entry a file
        :ptype given: Sequence[Any]
        :param counts: the rows each file holds, in the same order
        :ptype counts: Sequence[int]
        :param constants: column -> the value every row takes for it
        :ptype constants: Mapping[str, Any]
        :param written: the columns every row of the load writes; none for a table that keeps no versions
        :ptype written: Sequence[str]
        :return: nothing
        :rtype: None
        """
        if given:
            self.parts = with_chunk(self.parts, (("load", list(given), list(counts), dict(constants), tuple(written)),))
            self.entries += sum(counts)

    def segments(self) -> list[tuple[Any, ...]]:
        """each part as the file is made from it, in the order written: rows a write handed as dicts typed here (the
        one step that must run where the dicts are: Arrow's own conversion, :func:`_rows_table`), every other part as
        it was handed. Blocking: run it on a thread.

        :return: each segment: ``("typed", table, written)``, ``("arrow", table, written)``, ``("deleted", table)``
            or ``("load", given, counts, constants, written)``
        :rtype: list[tuple]
        :raises ImportError: without pyarrow
        """
        if not _PYARROW:
            raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
        segments: list[tuple[Any, ...]] = []
        for kind, part, *rest in chain.from_iterable(self.parts):
            if kind == "rows":
                segments.append(("typed", _rows_table(part, self.types, self.defaults), rest[0]))
            elif kind == "arrow":
                segments.append(("arrow", part, rest[0]))
            elif kind == "load":
                segments.append(("load", part, *rest))
            else:
                # a marker of a table keyed without its state carries the state the delete named (decision 27)
                state = {} if self.scope_column is None else {self.scope_column: rest[1]}
                # and the delete's row epoch, when its writer named one (deletes: why)
                segments.append(("deleted", _marker_table(part, self.key, state, self.types, epoch=rest[2])))
        return segments

    def table(
        self,
        write_id: str,
        *,
        confirmed: bool = False,
        recreated_at: datetime | None = None,
        recreated_partial: bool = False,
    ) -> Any:
        """every part as one Arrow table, rows and delete markers in key order (a key's in the order written), each row
        naming the columns its write set, with the file's metadata. Blocking: run it on a thread.

        :param write_id: the write's unique id
        :ptype write_id: str
        :param confirmed: the rows were read from L3 for a failed load request's keys (:data:`_CONFIRMED_METADATA`)
        :ptype confirmed: bool
        :param recreated_at: when the writer recreated a lost or damaged file from L3 (:data:`_RECREATED_METADATA`);
            None for an original
        :ptype recreated_at: datetime | None
        :param recreated_partial: beside ``recreated_at``, the recreate may lack records of its commit
            (:data:`_RECREATED_PARTIAL_METADATA`)
        :ptype recreated_partial: bool
        :return: the file's table
        :rtype: pyarrow.Table
        :raises ImportError: without pyarrow
        :raises ValueError: when a write names a column the table does not have, or ``recreated_at`` is naive
        """
        return build_file_table(
            self.name,
            self.types,
            self.key,
            self.defaults,
            self.prefixes,
            self.segments(),
            write_id,
            confirmed=confirmed,
            recreated_at=recreated_at,
            recreated_partial=recreated_partial,
            prefix_scopes=self.prefix_scopes,
            scope_column=self.scope_column,
            copy_prefixes=self.copy_prefixes,
            copy_prefix_scopes=self.copy_prefix_scopes,
            # WHY (2026-12-05, owner's ruling "files rebuilt from L3 are written with their stamps"): a file read back
            # from L3 is stamped exactly as an original is, when its delta says every marker and clear carries its
            # stamp (stamped); the rebuild builds its delta stamping only where it knows each one exactly
            # (delta_recreate), so a recreated or confirmed file claims none it cannot vouch for
            prefix_epochs=self.stamped_epochs(),
            from_l3=self.from_l3,
            load=self.loaded,
            instants=self.instants,
        )

    def stamped_epochs(self) -> tuple[int, ...] | None:
        """every clear's stamp, in the order the file names its prefixes (the copy-only ones last), when the file says
        it is stamped (:attr:`stamped`); None when it does not.

        :return: the stamps, or None
        :rtype: tuple[int, ...] | None
        """
        if not self.stamped:
            return None
        return tuple(epoch for epoch in (*self.prefix_epochs, *self.copy_prefix_epochs) if epoch is not None)


def _rows_table(rows: Sequence[Mapping[str, Any]], types: Mapping[str, Any], defaults: Mapping[str, Any]) -> Any:
    """rows a write handed as dicts, as the table's columns typed as the rail answers them, each column a write left
    out of a row holding its fixed database default (:attr:`TableDelta.defaults`): Arrow's own conversion with the
    declared schema (no type inferred), each value converted in C, never a Python object made a row. A value Arrow will
    not take as its column's type (a ``Decimal`` or a UUID in a text column, which the rail's JSON carries as its text)
    sends that column through the rail's value-by-value conversion
    (:func:`~threetears.core.backends.arrow_reply._rail_value`).

    Why: the rows were typed a value at a time in Python (and copied a row at a time where a default was left out),
    on the serving process (2026-11-23 audit).

    :param rows: the rows, by column name
    :ptype rows: Sequence[Mapping[str, Any]]
    :param types: column name -> its Arrow type, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :param defaults: column -> its fixed default, as the rail answers it
    :ptype defaults: Mapping[str, Any]
    :return: the rows
    :rtype: pyarrow.Table
    """
    listed = rows if isinstance(rows, list) else list(rows)
    schema = pa.schema([pa.field(name, kind) for name, kind in types.items()])
    try:
        typed = pa.Table.from_pylist(listed, schema=schema)
    except pa.ArrowInvalid, pa.ArrowTypeError, TypeError:  # NOSILENT: a value Arrow will not take as its type
        columns = []
        for name, kind in types.items():
            values = [row.get(name) for row in listed]
            try:
                columns.append(pa.array(values, kind))
            except pa.ArrowInvalid, pa.ArrowTypeError, TypeError:  # NOSILENT: the rail's text of the value
                columns.append(pa.array([_rail_value(value, kind) for value in values], kind))
        typed = pa.Table.from_arrays(columns, schema=schema)
    for name, value in defaults.items():
        if name not in types:
            continue
        # a row that names the column, None included, keeps what it named: the INSERT sent it
        absent = np.fromiter((name not in row for row in listed), dtype=bool, count=len(listed))
        if absent.any():
            at = typed.schema.get_field_index(name)
            filled = pc.if_else(pa.array(absent), pa.scalar(value, types[name]), typed.column(name))
            typed = typed.set_column(at, schema.field(name), filled)
    return typed


def _marker_table(
    keys: Sequence[Sequence[Any]] | Any,
    key: Sequence[str],
    state: Mapping[str, Any],
    types: Mapping[str, Any],
    *,
    epoch: int | None = None,
) -> Any:
    """delete markers as the table's columns: the key columns set, the state a table keyed without it carries
    (decision 27), the delete's row epoch when its writer named one (:meth:`TableDelta.deletes`), every other column
    null; a column at a time, never a row made.

    :param keys: the keys deleted, each its values in key order; or an Arrow table of the key columns, taken as it is
    :ptype keys: Sequence[Sequence[Any]] | pyarrow.Table
    :param key: the key columns, in key order
    :ptype key: Sequence[str]
    :param state: the state column and the value every marker carries; empty for a table whose key names it
    :ptype state: Mapping[str, Any]
    :param types: column name -> its Arrow type, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :param epoch: the delete's row epoch, every marker's ``epoch``; None leaves the column null
    :ptype epoch: int | None
    :return: the markers
    :rtype: pyarrow.Table
    """
    count = len(keys)
    columns = []
    for name, kind in types.items():
        if name == EPOCH_COLUMN and epoch is not None:
            # one stamp for every marker of the delete: laid out by Arrow, no Python value a marker
            columns.append(pa.repeat(pa.scalar(epoch, kind), count))
        elif name in key and isinstance(keys, pa.Table):
            columns.append(keys.column(name).combine_chunks().cast(kind))
        elif name in key:
            at = list(key).index(name)
            values = [values[at] for values in keys]
            try:
                columns.append(pa.array(values, kind))
            except pa.ArrowInvalid, pa.ArrowTypeError, TypeError:  # NOSILENT: the rail's text of the value
                columns.append(pa.array([_rail_value(value, kind) for value in values], kind))
        elif name in state:
            columns.append(pa.array([_rail_value(state[name], kind)] * count, kind))
        else:
            columns.append(pa.nulls(count, kind))
    return pa.Table.from_arrays(columns, schema=pa.schema([pa.field(name, kind) for name, kind in types.items()]))


def in_key_order(rows: Any, key: Sequence[str], *, strict: bool = True) -> bool:
    """whether ``rows`` are in ascending ``key`` order: strictly (each key once) or not (a key's rows together). One
    pass over the key columns; a null in the key is never in order. The one comparison the writer's parts and deltas
    (:func:`build_file_table`, ``volume_fulls.write_full_part``) and a copy's load (``shared_copy._ascending``) judge
    order by.

    :param rows: the rows
    :ptype rows: pyarrow.Table
    :param key: the key columns, in key order
    :ptype key: Sequence[str]
    :param strict: each key once; False lets a key name several rows in a row
    :ptype strict: bool
    :return: whether they are in that order (two rows or fewer always are)
    :rtype: bool
    """
    count = rows.num_rows
    if count < 2:
        return True
    before: Any = None
    for at, column in enumerate(reversed(key)):
        values = rows.column(column)
        this, after = values.slice(0, count - 1), values.slice(1)
        less = pc.less(this, after) if strict or at else pc.less_equal(this, after)
        before = less if before is None else pc.or_(less, pc.and_(pc.equal(this, after), before))
    return bool(pc.all(pc.fill_null(before, False)).as_py())


def one_batch(rows: Any) -> Any:
    """``rows`` as one record batch, so a reader maps each column as one array: a table of several chunks (a fold's
    kept rows then its merged ones, a delta's segments) is several batches, which a copy's write joins into its own
    memory. A column too big for one array (a string column past 2 GiB of text) stays in its chunks.

    :param rows: the rows
    :ptype rows: pyarrow.Table
    :return: the rows, one chunk a column where they fit
    :rtype: pyarrow.Table
    """
    try:
        return rows.combine_chunks()
    except pa.ArrowInvalid:  # NOSILENT: offsets past one array's: written as its chunks, which a reader reads alike
        return rows


def _in_key_order(joined: Any, key: Sequence[str]) -> tuple[Any, bool]:
    """a delta file's rows and markers in ``key`` order, a key's in the order written (a stable sort), as one batch;
    and whether its rows written are each key once (:data:`ORDERED_METADATA`). In the save's worker process.

    Why here (0.96.2, Pace 2026-12-01): the fold names a delta that replaces a state whole as the state's part
    (decision 16), which a copy loads as it is only in key order; sorted once where the file is made, never at every
    copy's start. Measured cost in the CHANGELOG under 0.96.2 and ``test_delta_files``.
    """
    if not key:
        return joined, False
    if not in_key_order(joined, key, strict=False):
        # stable (Arrow's sort_indices): a key's changes keep the order written, the order a copy applies them in
        joined = joined.sort_by([(column, "ascending") for column in key])
    joined = one_batch(joined)
    deleted = joined.column(_DELETED_COLUMN)
    written = joined.filter(pc.invert(deleted)) if pc.any(deleted).as_py() else joined
    return joined, in_key_order(written, key)


def build_file_table(
    name: str,
    types: Mapping[str, Any],
    key: Sequence[str],
    defaults: Mapping[str, Any],
    prefixes: Sequence[Mapping[str, str]],
    segments: Sequence[tuple[Any, ...]],
    write_id: str,
    *,
    confirmed: bool = False,
    recreated_at: datetime | None = None,
    recreated_partial: bool = False,
    prefix_scopes: Sequence[str | None] = (),
    scope_column: str | None = None,
    copy_prefixes: Sequence[Mapping[str, str]] = (),
    copy_prefix_scopes: Sequence[str | None] = (),
    prefix_epochs: Sequence[int] | None = None,
    from_l3: bool = False,
    load: bool = False,
    instants: Collection[str] = (),
) -> Any:
    """a delta file's table from its segments (:meth:`TableDelta.segments`): each typed as the table's columns, its
    rows marked deleted or not and each naming the columns its write set, joined, put in key order (a key's rows in the
    order written, :func:`_in_key_order`), with the file's metadata (:data:`ORDERED_METADATA` when its rows written
    are each key once).
    Blocking; where a write saves its files, in a worker process (:mod:`~threetears.core.collections.delta_save`).

    :param name: the table
    :ptype name: str
    :param types: each column's Arrow type, in the table's column order
    :ptype types: Mapping[str, pyarrow.DataType]
    :param key: the key columns, in key order
    :ptype key: Sequence[str]
    :param defaults: each column's fixed database default (:attr:`TableDelta.defaults`)
    :ptype defaults: Mapping[str, Any]
    :param prefixes: the key prefixes the write cleared, as text
    :ptype prefixes: Sequence[Mapping[str, str]]
    :param segments: the segments, in the order written
    :ptype segments: Sequence[tuple]
    :param write_id: the write's unique id
    :ptype write_id: str
    :param confirmed: mark the file confirmed from L3 (:data:`_CONFIRMED_METADATA`)
    :ptype confirmed: bool
    :param recreated_at: mark the file recreated from L3 at this time (:data:`_RECREATED_METADATA`); None for an
        original
    :ptype recreated_at: datetime | None
    :param recreated_partial: beside ``recreated_at``, mark it partial (:data:`_RECREATED_PARTIAL_METADATA`)
    :ptype recreated_partial: bool
    :param prefix_scopes: beside ``prefixes``, the scope each was cleared in as text, or None
        (:attr:`TableDelta.prefix_scopes`); empty for none named. Written (:data:`_PREFIX_SCOPES_METADATA`) when one is
        named
    :ptype prefix_scopes: Sequence[str | None]
    :param scope_column: the table's ``delta_scope`` column, which the scopes are values of; needed when one is named
    :ptype scope_column: str | None
    :param copy_prefixes: the key prefixes the write dropped from the copy only, as text
        (:attr:`TableDelta.copy_prefixes`): written after ``prefixes`` in :data:`_PREFIXES_METADATA`, their positions in
        :data:`_COPY_ONLY_METADATA`, so they apply after the rows
    :ptype copy_prefixes: Sequence[Mapping[str, str]]
    :param copy_prefix_scopes: beside ``copy_prefixes``, the scope each was named in as text, or None
        (:attr:`TableDelta.copy_prefix_scopes`); empty for none named
    :ptype copy_prefix_scopes: Sequence[str | None]
    :param prefix_epochs: for a file whose every delete marker and clear is stamped (:meth:`TableDelta.stamped_epochs`),
        each clear's stamp, ``prefixes`` then ``copy_prefixes``: written (:data:`_PREFIX_EPOCHS_METADATA`) with the
        file's word that it is stamped (:data:`_STAMPED_METADATA`). None for a file that claims no stamps
    :ptype prefix_epochs: Sequence[int] | None
    :param from_l3: mark the file made from L3, not saved by a write (:data:`_ORIGIN_METADATA`); ``confirmed`` implies
        it, since a confirmed file's rows are read from L3
    :ptype from_l3: bool
    :param load: mark it one load request's own file, its rows the whole change of its record (:data:`_LOAD_METADATA`):
        every segment a load's, no prefix cleared before the rows (its copy-only clears allowed), and saved by the write
    :ptype load: bool
    :param instants: the table's ``timestamptz`` columns held as text (:attr:`TableDelta.instants`): each in one
        spelling (``arrow_keys.instants_respelled``), rows and delete markers alike. Why: a warehouse export's rows
        spelled an instant with no zone, the rail's and L3's ``...Z``, and a delete marker of a datetime key its
        ``isoformat``; the file, the full folded from it and every copy loading that full held the spelling of the path
        that wrote each row. Respelled here, over the file's own rows, where they are typed (the save's worker): the
        cost is the write's, and no row is added, read or compared for it
    :ptype instants: Collection[str]
    :return: the file's table
    :rtype: pyarrow.Table
    :raises ImportError: without pyarrow
    :raises ValueError: when a write names a column the table does not have, a load's rows are not as many as its
        files hold, ``recreated_at`` is naive, or ``recreated_partial`` is given without it; when ``prefix_scopes``
        name a scope but are not one a prefix, or name no ``scope_column`` of the table outside its key; when
        ``prefix_epochs`` are not one integer a prefix, or a delete marker of a file said stamped has no epoch; when
        ``load`` is given for a file holding anything but a load's rows, clearing a prefix before them, or made from L3
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    if load and (
        prefixes or from_l3 or confirmed or recreated_at is not None or any(seg[0] != "load" for seg in segments)
    ):
        raise ValueError(
            f"{name}: only a load request's own file says its rows are its whole change: a load's rows alone, no "
            f"prefix cleared before them, saved by the write"
        )
    if recreated_at is not None and recreated_at.tzinfo is None:
        raise ValueError(f"{name}: a recreate's time must name its zone, not {recreated_at!r}")
    if recreated_partial and recreated_at is None:
        raise ValueError(f"{name}: only a recreated file is marked partial")
    if copy_prefixes:
        # one list of every prefix the file clears, the copy-only ones last and named by position (_COPY_ONLY_METADATA)
        before = len(prefixes)
        prefix_scopes = [
            *(prefix_scopes or (None,) * before),
            *(copy_prefix_scopes or (None,) * len(copy_prefixes)),
        ]
        if len(copy_prefix_scopes or copy_prefixes) != len(copy_prefixes):
            raise ValueError(
                f"{name}: a copy-only prefix's scope is one a prefix: {len(copy_prefix_scopes)} scopes for "
                f"{len(copy_prefixes)} prefixes"
            )
        prefixes = [*prefixes, *copy_prefixes]
    scoped = any(scope is not None for scope in prefix_scopes)
    if scoped and (len(prefix_scopes) != len(prefixes) or scope_column not in types or scope_column in key):
        raise ValueError(
            f"{name}: a cleared prefix's scope is one a prefix, a value of the table's delta_scope column outside its "
            f"key: {len(prefix_scopes)} scopes for {len(prefixes)} prefixes, column {scope_column!r}"
        )
    order = {column: position for position, column in enumerate(types)}
    sets: dict[tuple[str, ...], int] = {}

    def index(columns: Sequence[str]) -> int:
        unknown = [column for column in columns if column not in order]
        if unknown:
            raise ValueError(f"{name}: a write set {unknown[0]!r}, not a column of the table")
        # in the table's column order, so one set written in two orders is one set
        named = tuple(sorted(set(columns), key=order.__getitem__))
        return sets.setdefault(named, len(sets))

    joined_segments = []
    for kind, part, *rest in segments:
        written: Any = ()
        if kind == "typed":
            segment, written = part, rest[0]
        elif kind == "arrow":
            segment, written = _typed(part, types, defaults), rest[0]
        elif kind == "load":
            # a COPY inserts and sets no column of a row already held: none written, but on a versioned table, whose
            # rows are each key's whole new version: every column (TableDelta.load). A segment of four (one made
            # before the written columns rode with it) names none
            segment = _typed(_load_delta_rows(part, rest[0], rest[1]), types, defaults)
            written = rest[2] if len(rest) > 2 else ()
        else:
            segment = part
        if written and not isinstance(written[0], str):
            # single-row upserts, each naming its own columns: one index a row (a handful of distinct sets)
            indices = pa.array([index(columns) for columns in written], pa.int32())
        else:
            indices = pa.array(np.full(segment.num_rows, index(written), dtype=np.int32))
        marker = pa.array(np.full(segment.num_rows, kind == "deleted", dtype=bool))
        segment = segment.append_column(pa.field(_DELETED_COLUMN, pa.bool_(), nullable=False), marker)
        joined_segments.append(segment.append_column(pa.field(_WRITTEN_COLUMN, pa.int32(), nullable=False), indices))
    schema = pa.schema(
        [
            *(pa.field(column, kind) for column, kind in types.items()),
            pa.field(_DELETED_COLUMN, pa.bool_(), False),
            pa.field(_WRITTEN_COLUMN, pa.int32(), False),
        ]
    )
    joined = pa.concat_tables(joined_segments) if joined_segments else schema.empty_table()
    # in one spelling before the rows are put in key order: an instant in the key orders as its one text
    joined = instants_respelled(joined, instants)
    joined, ordered = _in_key_order(joined, key)
    metadata = {
        _TABLE_METADATA: name.encode(),
        _WRITE_METADATA: write_id.encode(),
        _KEY_METADATA: json.dumps(list(key)).encode(),
        _WRITTEN_METADATA: json.dumps([list(named) for named in sets]).encode(),
        _PREFIXES_METADATA: json.dumps(list(prefixes)).encode(),
        _FORMAT_METADATA: _DELTA_FORMAT,
        _ORIGIN_METADATA: _ORIGIN_L3 if from_l3 or confirmed else _ORIGIN_WRITE,
    }
    if scoped:
        metadata[_PREFIX_SCOPES_METADATA] = json.dumps({"column": scope_column, "values": list(prefix_scopes)}).encode()
    if copy_prefixes:
        metadata[_COPY_ONLY_METADATA] = json.dumps(list(range(before, len(prefixes)))).encode()
    if prefix_epochs is not None:
        metadata.update(_stamped_metadata(name, joined, len(prefixes), prefix_epochs))
    if confirmed:
        metadata[_CONFIRMED_METADATA] = _CONFIRMED_FROM_L3
    if recreated_at is not None:
        metadata[_RECREATED_METADATA] = recreated_at.astimezone(UTC).isoformat().encode()
    if recreated_partial:
        metadata[_RECREATED_PARTIAL_METADATA] = b"1"
    if load:
        metadata[_LOAD_METADATA] = b"1"
    if ordered:
        metadata[ORDERED_METADATA] = json.dumps(list(key)).encode()
    return joined.replace_schema_metadata(metadata)


def _stamped_metadata(name: str, joined: Any, count: int, prefix_epochs: Sequence[int]) -> dict[bytes, bytes]:
    """the metadata of a file whose writer stamped every delete marker and clear: each clear's stamp, one a prefix
    (:data:`_PREFIX_EPOCHS_METADATA`), and the word that every one is stamped (:data:`_STAMPED_METADATA`). Checked
    first, so a file never says it is stamped when it is not: one integer a prefix, and no delete marker with a null
    ``epoch`` (one vectorised pass over two columns the file holds).

    :param name: the table
    :ptype name: str
    :param joined: the file's rows and markers
    :ptype joined: pyarrow.Table
    :param count: how many prefixes the file names
    :ptype count: int
    :param prefix_epochs: each clear's stamp, in the file's order
    :ptype prefix_epochs: Sequence[int]
    :return: the two entries
    :rtype: dict[bytes, bytes]
    :raises ValueError: when the stamps are not one integer a prefix, or a marker carries no epoch
    """
    stamps = list(prefix_epochs)
    if len(stamps) != count or any(not isinstance(stamp, int) or isinstance(stamp, bool) for stamp in stamps):
        raise ValueError(f"{name}: a stamped file's clears carry one integer stamp a prefix: {stamps!r} for {count}")
    if EPOCH_COLUMN not in joined.column_names:
        raise ValueError(f"{name}: a stamped file's rows carry a row epoch, and the table has no {EPOCH_COLUMN!r}")
    unstamped = pc.and_(joined.column(_DELETED_COLUMN), pc.is_null(joined.column(EPOCH_COLUMN)))
    if pc.any(unstamped).as_py():
        raise ValueError(f"{name}: a stamped file's delete marker carries no epoch")
    return {_PREFIX_EPOCHS_METADATA: json.dumps(stamps).encode(), _STAMPED_METADATA: b"1"}


def _build_keys_file_table(
    name: str,
    key_types: Mapping[str, Any],
    keys: Any,
    prefixes: Sequence[Mapping[str, Any]],
    write_id: str,
    *,
    confirmed: bool = False,
    partial: bool = False,
) -> Any:
    """a keys-only delta file's table (:data:`_KEYS_ONLY_METADATA`): the keys a change moved, each once in key order,
    their key columns typed as the table's, and the prefixes it cleared; no other column. Blocking: CPU a key, for a
    worker process or a thread on a small set.

    Why the key columns typed as the table's (not text): a reader taking the moved keys (:func:`read_delta_key_rows`)
    reads its copy by them as it reads an ordinary file's, typed alike. The keys may be more than the change moved (a
    lost write's window names every key stamped in it): a reader decides upsert or delete from the key's current row,
    so a key that did not change is read again harmlessly.

    :param name: the table
    :ptype name: str
    :param key_types: each key column, in key order, onto its Arrow type as the rail answers it
    :ptype key_types: Mapping[str, pyarrow.DataType]
    :param keys: the keys, a column each (text or typed; cast to ``key_types``)
    :ptype keys: pyarrow.Table
    :param prefixes: the key prefixes the change cleared, the leading key columns and their values; ``{}`` the table
    :ptype prefixes: Sequence[Mapping[str, Any]]
    :param write_id: the file's unique id
    :ptype write_id: str
    :param confirmed: mark it confirmed (:data:`_CONFIRMED_METADATA`): an owed file its table's owner wrote, which a
        record naming it owed may be applied from (``epoch_change``, owed files)
    :ptype confirmed: bool
    :param partial: mark it partial (:data:`_RECREATED_PARTIAL_METADATA`): its keys may be fewer than the change's, so
        a keys reader treats the table's keys as unknown
    :ptype partial: bool
    :return: the file's table
    :rtype: pyarrow.Table
    :raises ImportError: without pyarrow
    :raises ValueError: when a prefix is not a leading slice of the key, or the keys lack a key column
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    key = tuple(key_types)
    named: list[dict[str, str]] = []
    for prefix in prefixes:
        text = _prefix_text(prefix)
        if set(text) != set(key[: len(text)]):
            raise ValueError(f"{name}: {dict(prefix)} is not a key prefix of {list(key)}")
        if text not in named:
            named.append(text)
    missing = [column for column in key if column not in keys.column_names]
    if missing:
        raise ValueError(f"{name}: the keys lack key column {missing[0]!r}")
    typed = pa.table({column: keys.column(column).cast(kind) for column, kind in key_types.items()})
    if typed.num_rows:
        # each key once, in key order: the order an ordinary file's rows are in, and nothing a reader must sort. Each
        # key once by its codes (arrow_keys.distinct_keys), never Acero's group_by (test_no_acero_tables)
        typed = distinct_keys(typed, key).sort_by([(c, "ascending") for c in key])
    count = typed.num_rows
    typed = typed.append_column(pa.field(_DELETED_COLUMN, pa.bool_(), False), pa.array(np.zeros(count, dtype=bool)))
    typed = typed.append_column(pa.field(_WRITTEN_COLUMN, pa.int32(), False), pa.array(np.zeros(count, dtype=np.int32)))
    metadata = {
        _TABLE_METADATA: name.encode(),
        _WRITE_METADATA: write_id.encode(),
        _KEY_METADATA: json.dumps(list(key)).encode(),
        # one written set, empty: a keys-only row sets no column, so a row reader that ignored the mark would still
        # keep every held column; it never gets that far (_KeysOnlyRefusedError)
        _WRITTEN_METADATA: json.dumps([[]]).encode(),
        _PREFIXES_METADATA: json.dumps(named).encode(),
        _FORMAT_METADATA: _DELTA_FORMAT,
        _KEYS_ONLY_METADATA: b"1",
    }
    if confirmed:
        metadata[_CONFIRMED_METADATA] = _CONFIRMED_FROM_L3
    if partial:
        metadata[_RECREATED_METADATA] = datetime.now(UTC).isoformat().encode()
        metadata[_RECREATED_PARTIAL_METADATA] = b"1"
    return one_batch(typed).replace_schema_metadata(metadata)


def write_keys_file(
    root: Path,
    name: str,
    key_types: Mapping[str, Any],
    keys: Any,
    prefixes: Sequence[Mapping[str, Any]],
    write_id: str,
    *,
    confirmed: bool = False,
    partial: bool = False,
    racing: bool = False,
) -> str:
    """write a keys-only delta file: the keys a change moved and the prefixes it cleared, without their rows
    (:func:`_build_keys_file_table`), saved under its name as every delta file is saved (:func:`write_table_file`: a
    temporary name, flushed, renamed, the directory flushed). Its caller is the owner of a lost write's owed file
    (:class:`~threetears.core.collections.delta_recreate.DeltaRecreator`), which knows the change's keys but not its
    rows. Blocking (file IO): an async caller runs it in a thread.

    :param root: the delta files' directory
    :ptype root: Path
    :param name: the table
    :ptype name: str
    :param key_types: each key column onto its Arrow type
    :ptype key_types: Mapping[str, pyarrow.DataType]
    :param keys: the keys
    :ptype keys: pyarrow.Table
    :param prefixes: the prefixes cleared
    :ptype prefixes: Sequence[Mapping[str, Any]]
    :param write_id: the file's unique id
    :ptype write_id: str
    :param confirmed: mark it confirmed (an owed file its owner wrote)
    :ptype confirmed: bool
    :param partial: mark it partial (its keys may be fewer than the change's)
    :ptype partial: bool
    :param racing: another process may write the same name at once (:func:`write_table_file`)
    :ptype racing: bool
    :return: the file's name under ``root``
    :rtype: str
    :raises ValueError: when the table, write id, a prefix or the keys cannot make a file
    :raises OSError: when the file cannot be written
    """
    return write_table_file(
        root,
        name,
        write_id,
        _build_keys_file_table(name, key_types, keys, prefixes, write_id, confirmed=confirmed, partial=partial),
        racing=racing,
    )


@dataclass(frozen=True, slots=True)
class DeltaChange:
    """one row of a delta file: a row a write upserted, or a key it deleted.

    :ivar row: the row as the file holds it, keyed by the table's columns (a delete marker's key columns alone set)
    :ivar deleted: the write deleted the key
    :ivar written: the columns the write set in a row L3 already held; every other column kept its held value
    """

    row: dict[str, Any]
    deleted: bool
    written: frozenset[str]


@dataclass(frozen=True, slots=True)
class DeltaTable:
    """a delta file read back as Arrow, never a Python row of it built: what a copy applies a file from
    (:class:`HeldDeltaRows`).

    Why not Python rows (a test's reader: :func:`threetears.core.testing.delta_files.read_delta_file`): a row as a
    dict costs about ten times its Arrow (291 MB for a 200,000-row file of 15 text columns, 2026-11-23 audit), and a
    copy holding every epoch's file that way through a pass ran out of memory before it was CPU bound.

    :ivar table: the table
    :ivar write: the write's unique id
    :ivar key: the table's key columns, in key order
    :ivar rows: every row and delete marker, in the order the file holds them (key order from 0.96.2, a key's in the
        order written; the order written before): the table's columns as the file holds them (a
        delete marker's key columns alone set), the file's two marker columns left out
    :ivar deleted: per row, whether the write deleted the key
    :ivar written: per row, an index into ``sets``: the columns its write set in a row L3 already held
    :ivar sets: the distinct column sets the rows' writes set
    :ivar prefixes: every key prefix the write cleared, typed (:func:`file_prefixes`), applied before :attr:`rows`;
        None for none. A copy-only clear among them applies after the file's rows, so :attr:`rows` leaves out every
        row and marker under one (:func:`_applied_rows`): applying the prefixes first is then exact
    :ivar confirmed: the writer wrote it again from L3 for a failed load request's keys (:data:`_CONFIRMED_METADATA`)
    :ivar ordered: its writer wrote it in the table's key order, each key once (:data:`ORDERED_METADATA`)
    :ivar copy_only_rows: the file's rows and markers under a copy-only clear, left out of :attr:`rows`: the file's
        bytes hold them, so it is never applied as it is (:meth:`whole_rows`) while any is
    :ivar copy_prefixes: the copy-only clears among :attr:`prefixes` (:data:`_COPY_ONLY_METADATA`), typed as they are;
        None for none. A copy's merge marks the keys they leave not held (:meth:`HeldDeltaRows.dropped`), so the rows
        a writer's copy-only drop removed are counted as let go where the copy removes them
    :ivar prefix_epochs: beside :attr:`prefixes`, one a prefix in the same order, each clear's stamp
        (:func:`file_prefix_epochs`), when the file says every delete marker and clear it holds is stamped
        (:func:`_file_stamped`); None for a file that does not: its deletes and clears keep the order of the files
    :ivar copy_only: the positions, among :attr:`prefixes`, of the copy-only clears (:data:`_COPY_ONLY_METADATA`): a
        reader of stamps removes rows at or below a copy-only clear's stamp, and below any other clear's
    """

    table: str
    write: str
    key: tuple[str, ...]
    rows: Any
    deleted: Any
    written: Any
    sets: tuple[frozenset[str], ...]
    prefixes: Any = None
    confirmed: bool = False
    ordered: bool = False
    copy_only_rows: int = 0
    copy_prefixes: Any = None
    prefix_epochs: Any = None
    copy_only: tuple[int, ...] = ()

    @property
    def stamped(self) -> bool:
        """whether the file says every delete marker (its ``epoch``) and clear (:attr:`prefix_epochs`) carries its row
        epoch (:func:`_file_stamped`).

        :return: whether it does
        :rtype: bool
        """
        return self.prefix_epochs is not None

    def whole_rows(self, columns: Collection[str]) -> bool:
        """whether applying this file leaves each key it holds exactly its row here, whatever a copy held of it: in key
        order each key once, no delete marker, no row under a copy-only clear, every one of ``columns`` in the file, and
        every row's write set every
        one of them (a held row keeps nothing). Such a file is applied as it is, by its rows, no held row read and no merge
        (``copy_key_work.as_is_of``).

        :param columns: the copy's columns of the table
        :ptype columns: Collection[str]
        :return: whether it is
        :rtype: bool
        """
        if self.copy_only_rows or not self.ordered or not self.rows.num_rows or bool(pc.any(self.deleted).as_py()):
            # a file whose bytes hold rows a copy-only clear takes out is never staged by its name as it is
            return False
        if not frozenset(columns) <= frozenset(self.rows.column_names):
            return False
        used = pc.unique(self.written).to_pylist()  # one a write set (a handful), never one a row
        return all(frozenset(columns) <= self.sets[int(at)] for at in used)


@dataclass(frozen=True, slots=True)
class DeltaKeys:
    """what a delta file reaches, as Arrow: the keys it names, each once in the order first written, and the prefixes
    it clears. Never a Python object a key.

    :ivar key: the table's key columns, in key order
    :ivar keys: one row a key, each key column's values as text (``key_text``), named as the key's columns
    :ivar prefixes: every key prefix it clears, as text: before its rows, and its copy-only clears after them
        (:data:`_COPY_ONLY_METADATA`). :attr:`keys` names every key the file holds, those under a copy-only clear too
        (a failed load request's file is confirmed from L3 by them)
    :ivar table: the table the file holds rows of
    :ivar confirmed: the writer wrote it again from L3 for a failed load request's keys (:data:`_CONFIRMED_METADATA`):
        a record naming it unconfirmed may be applied from it
    :ivar keys_only: the file names keys without their rows (:data:`_KEYS_ONLY_METADATA`): a reader of rows reads
        these keys' current rows by key from the durable store
    :ivar copy_only: the positions, among :attr:`prefixes`, of the copy-only clears (:data:`_COPY_ONLY_METADATA`), as
        :attr:`DeltaTable.copy_only` names them. Why (2026-12-05): a failed load's unconfirmed file can carry its
        load's drops, and the writer confirming it took every prefix here for an ordinary clear and read L3 under
        each; a failed request's drops never apply, so the confirm leaves these out
        (``DeltaRecreator._confirmed_delta``)
    :ivar origin: how the file was made (:data:`_ORIGIN_METADATA`): ``"write"`` saved by a write, its rows the write's
        own; ``"l3"`` written by the writer from L3; None for a file without the key (an older writer's): read as
        ``"l3"`` is, never as a write's own rows
    """

    key: tuple[str, ...]
    keys: Any
    prefixes: tuple[dict[str, str], ...]
    table: str = ""
    confirmed: bool = False
    keys_only: bool = False
    copy_only: tuple[int, ...] = ()
    origin: Literal["write", "l3"] | None = None


@contextmanager
def _decoding(path: Path) -> Iterator[None]:
    """what decoding a delta file raises for its bytes, as :class:`DeltaFileUnreadableError`; the rest as raised.

    :param path: the file
    :ptype path: Path
    :return: a context the file is decoded in
    :rtype: Iterator[None]
    :raises DeltaFileUnreadableError: when the file's bytes are not a delta file this reader applies
    """
    try:
        yield
    except DeltaFileUnreadableError:
        raise
    except FileNotFoundError:
        raise  # not there: the caller says so, never "unreadable"
    except OSError as exc:
        if exc.errno is not None:
            raise  # the volume's own error (EIO, EACCES): a failed read to try again, not the file's bytes
        # Arrow's decode failures carry no errno: a damaged zstd buffer, a footer that fails verification, a read past
        # the end of a truncated file
        raise DeltaFileUnreadableError(f"{path}: not a readable delta file: {exc}") from exc
    except (pa.ArrowInvalid, KeyError, IndexError, UnicodeDecodeError, json.JSONDecodeError) as exc:
        # ArrowInvalid: not an Arrow file, too small, an array that fails validation. KeyError: metadata a delta file
        # always holds is missing. IndexError: a row names a column set the file does not list. The JSON and its text
        # in the metadata do not decode
        raise DeltaFileUnreadableError(f"{path}: not a readable delta file: {type(exc).__name__}: {exc}") from exc


def _checked_metadata(path: Path, metadata: Mapping[bytes, bytes], table: str | None) -> tuple[str, str]:
    """a delta file's format, table and write as its metadata names them, checked against its path and the table
    expected.

    :param path: the file
    :ptype path: Path
    :param metadata: its schema's metadata
    :ptype metadata: Mapping[bytes, bytes]
    :param table: the table the caller expects its rows of; None checks none
    :ptype table: str | None
    :return: the table and the write it names
    :rtype: tuple[str, str]
    :raises DeltaFileUnreadableError: when the format is not this reader's, or the file is another table's, or another
        write's than its name says
    :raises KeyError: when a name is missing (raised as unreadable by :func:`_decoding`)
    """
    if metadata.get(_FORMAT_METADATA) != _DELTA_FORMAT:
        raise DeltaFileUnreadableError(
            f"{path}: a delta file of format {metadata.get(_FORMAT_METADATA)!r}, not this reader's {_DELTA_FORMAT!r}"
        )
    named, write = metadata[_TABLE_METADATA].decode(), metadata[_WRITE_METADATA].decode()
    if table is not None and named != table:
        raise DeltaFileUnreadableError(f"{path}: a delta file of table {named!r}, not {table!r}")
    if path.suffix == _SUFFIX and write != path.stem:
        # every file is saved under its write's own id (_delta_file_name): another name holds another commit's rows
        raise DeltaFileUnreadableError(f"{path}: the delta file of write {write!r}, not of {path.stem!r}")
    return named, write


def file_prefixes(schema: Any, scope_column: str | None = None) -> Any:
    """every key prefix a delta file clears (:data:`_PREFIXES_METADATA`): before its rows, and its copy-only clears
    (:data:`_COPY_ONLY_METADATA`) after them, which a reader of its rows applies first as well since it reads the rows
    as applied (:func:`_applied_rows`). Typed: one table of the
    declared ``arrow_keys.prefix_table_schema`` (each key column typed as the file's ``schema`` holds it, null past the
    prefix's width, then ``arrow_keys.PREFIX_WIDTH``), one row a prefix in the order the file names them; the empty
    prefix (a reset's clear) is width 0. No row when it clears none. Blocking and CPU a prefix (a few a file): the
    metadata's JSON is decoded here, each key column's texts made one Arrow string array and cast to the column's type
    (an integer's digits, an instant's ISO text, a boolean's ``True``), never a Python object handed out.

    **The bytes on disk are unchanged**: the metadata still holds each prefix as its key columns' texts
    (:func:`_prefix_text`), so every file written before reads so and a reader built before reads every file written
    since; the typing is the reader's.

    **The scope a prefix was cleared in** (``scope_column``, a table keyed without its scope): read off the file's
    :data:`_PREFIX_SCOPES_METADATA`, the writer's word, typed as the file holds ``scope_column`` (text for a keys-only
    file, which holds no such column), as ``arrow_keys.PREFIX_SCOPE``; null for a prefix whose writer named none, and
    every prefix of a file naming none. Nothing is read beyond the metadata already decoded: no row, no column.

    :param schema: the file's schema, its metadata with it (its key columns among its fields)
    :ptype schema: pyarrow.Schema
    :param scope_column: the table's ``delta_scope`` column (outside its key), to answer each prefix's scope in; None,
        or a key column, for none (a prefix of a table keyed with its scope names it by its width)
    :ptype scope_column: str | None
    :return: the prefixes
    :rtype: pyarrow.Table
    :raises KeyError: when the metadata names no key or no prefixes, or a key column the schema lacks (raised as
        unreadable by :func:`_decoding`)
    :raises DeltaFileUnreadableError: when a prefix is not a leading slice of the key, or the scopes are not one a
        prefix
    :raises ValueError: when the file's scopes are of another column than ``scope_column`` (a reader's definition the
        writer does not match)
    :raises pyarrow.ArrowInvalid: when a prefix's text does not cast to its column's type (raised as unreadable by
        :func:`_decoding`)
    """
    metadata = schema.metadata or {}
    key = list(json.loads(metadata[_KEY_METADATA]))
    fields = []
    for column in key:
        at = schema.get_field_index(column)
        if at < 0:
            raise KeyError(f"the file has no key column {column!r}")
        fields.append(schema.field(at))
    scoped = scope_column is not None and scope_column not in key
    scope_type: Any = None
    if scoped:
        at = schema.get_field_index(scope_column)
        scope_type = schema.field(at).type if at >= 0 else pa.string()
    declared = prefix_table_schema(fields, scope_type)
    # function-local: the metadata's JSON, a list of a few small objects, gone when the typed columns are made
    named = json.loads(metadata[_PREFIXES_METADATA])
    widths: list[int] = []
    for prefix in named:
        if not isinstance(prefix, dict) or set(prefix) != set(key[: len(prefix)]):
            raise DeltaFileUnreadableError(f"a cleared prefix {prefix!r} is not a leading slice of the key {key}")
        widths.append(len(prefix))
    columns = [
        pa.array([prefix.get(column) for prefix in named], pa.string()).cast(field.type)
        for column, field in zip(key, fields, strict=True)
    ]
    if scoped:
        columns.append(_prefix_scopes(metadata, len(named), scope_column).cast(scope_type))
    return pa.Table.from_arrays(
        [*columns[: len(key)], pa.array(widths, pa.int32()), *columns[len(key) :]], schema=declared
    )


def _file_stamped(metadata: Mapping[bytes, bytes] | None) -> bool:
    """whether a delta file says every delete marker and clear it holds carries its row epoch
    (:data:`_STAMPED_METADATA`): a marker's in the table's ``epoch`` column, a clear's in :func:`file_prefix_epochs`.
    False for every file written before 2026-12-05 and every file recreated or confirmed from L3: a reader orders their
    deletes and clears by the file, as before (owner's ruling, 2026-12-05: that fallback stays).

    :param metadata: the file's schema metadata
    :ptype metadata: Mapping[bytes, bytes] | None
    :return: whether it does
    :rtype: bool
    """
    return metadata is not None and metadata.get(_STAMPED_METADATA) == b"1"


def file_prefix_epochs(schema: Any) -> Any:
    """each key prefix a delta file clears' row epoch, one a prefix in the order :func:`file_prefixes` answers them (the
    copy-only clears last): a run delete's or a load's replace its run markers' epoch, a reset its reset marker's, a
    copy-only clear its commit's highest row epoch (:data:`_PREFIX_EPOCHS_METADATA`). None for a file that is not
    stamped (:func:`_file_stamped`): its clears are ordered by the file. Reads the metadata already decoded, no row.

    :param schema: the file's schema, its metadata with it
    :ptype schema: pyarrow.Schema
    :return: the stamps, an int64 array (empty for a stamped file clearing nothing), or None
    :rtype: pyarrow.Int64Array | None
    :raises DeltaFileUnreadableError: when a file said stamped names no stamps, or not one integer a prefix
    :raises KeyError: when the metadata names no prefixes (raised as unreadable by :func:`_decoding`)
    """
    metadata = schema.metadata or {}
    if not _file_stamped(metadata):
        return None
    count = len(json.loads(metadata[_PREFIXES_METADATA]))
    said = json.loads(metadata.get(_PREFIX_EPOCHS_METADATA, b"null"))
    if (
        not isinstance(said, list)
        or len(said) != count
        or any(not isinstance(stamp, int) or isinstance(stamp, bool) for stamp in said)
    ):
        raise DeltaFileUnreadableError(f"a stamped file's clears' stamps {said!r} are not one integer a prefix")
    return pa.array(said, pa.int64())


def _copy_only_positions(metadata: Mapping[bytes, bytes], count: int) -> list[int]:
    """the positions, among a file's ``count`` cleared prefixes, of those that apply after its rows: the copy-only
    clears (:data:`_COPY_ONLY_METADATA`); empty for a file naming none.

    :raises DeltaFileUnreadableError: when they are not ascending positions among the prefixes
    """
    said = metadata.get(_COPY_ONLY_METADATA)
    if said is None:
        return []
    positions = json.loads(said)
    if (
        not isinstance(positions, list)
        or any(not isinstance(at, int) or isinstance(at, bool) or not 0 <= at < count for at in positions)
        or positions != sorted(set(positions))
    ):
        raise DeltaFileUnreadableError(f"the copy-only clears {positions!r} are not positions among {count} prefixes")
    return positions


def _applied_rows(rows: Any) -> tuple[Any, int]:
    """a delta file's rows and markers as a reader applies them: each under a prefix the file clears after its rows (a
    copy-only clear, :data:`_COPY_ONLY_METADATA`) left out, since that clear takes it out again; and how many were.
    Every other row kept, in its order, the table's metadata kept. One pass over the file's key columns, only when the
    file names a copy-only clear (a hash lookup a prefix width, :func:`_under_prefix_table`); a file naming none is
    handed back as it is, nothing read.

    Why here, once (the owner's decision of 2026-12-03, module docstring): a file's every clear then applies before
    its rows for every reader, so a copy's merge, the fold, a cut's moved keys and a rebuilt file stay exact, none
    ordering anything itself.

    :param rows: the file's table (or a projection holding its key columns), its schema's metadata the file's
    :ptype rows: pyarrow.Table
    :return: the rows applied, and how many were left out
    :rtype: tuple[pyarrow.Table, int]
    :raises DeltaFileUnreadableError: when the metadata's copy-only positions are not positions among its prefixes
    :raises KeyError: when the metadata names no key or no prefixes (raised as unreadable by :func:`_decoding`)
    """
    metadata = rows.schema.metadata or {}
    if _COPY_ONLY_METADATA not in metadata or not rows.num_rows:
        return rows, 0
    prefixes = file_prefixes(rows.schema)
    after = _copy_only_positions(metadata, prefixes.num_rows)
    if not after:
        return rows, 0
    key = list(json.loads(metadata[_KEY_METADATA]))
    # both sides in one spelling (_text_column of the file's own typed columns): the prefixes are typed as the file's
    columns = {column: _text_column(rows.column(column)) for column in key}
    under = _under_prefix_table(columns, rows.num_rows, prefixes.take(pa.array(after, pa.int64())))
    dropped = int(np.count_nonzero(under))
    if not dropped:
        return rows, 0
    return rows.filter(pa.array(~under)), dropped


def _prefix_scopes(metadata: Mapping[bytes, bytes], count: int, scope_column: Any) -> Any:
    """each of a file's ``count`` cleared prefixes' scope as text (:data:`_PREFIX_SCOPES_METADATA`), null where its
    writer named none; every one null when the file names none.

    :raises DeltaFileUnreadableError: when the scopes are not a list of texts, one a prefix
    :raises ValueError: when they are of another column than ``scope_column``
    """
    if _PREFIX_SCOPES_METADATA not in metadata:
        return pa.nulls(count, pa.string())
    said = json.loads(metadata[_PREFIX_SCOPES_METADATA])
    values = said.get("values") if isinstance(said, dict) else None
    if (
        not isinstance(values, list)
        or len(values) != count
        or any(not isinstance(v, (str, type(None))) for v in values)
    ):
        raise DeltaFileUnreadableError(f"the cleared prefixes' scopes {said!r} are not one text or null a prefix")
    if said.get("column") != scope_column:
        raise ValueError(
            f"the file's cleared prefixes name scopes of {said.get('column')!r}; the reader's scope column is "
            f"{scope_column!r}"
        )
    return pa.array(values, pa.string())


class _HashingSink:
    """a binary file Arrow writes IPC bytes to, hashing each as it passes: the checksum costs no second read.

    :param sink: the open file
    :ptype sink: BinaryIO
    """

    def __init__(self, sink: BinaryIO) -> None:
        self._sink = sink
        self._hash = hashlib.sha256()
        self._written = 0
        self.closed = False

    def write(self, data: Any) -> int:
        """hash ``data``, count it and pass it on to the file.

        :param data: the bytes Arrow writes
        :ptype data: bytes-like
        :return: the number of bytes written
        :rtype: int
        """
        self._hash.update(data)
        self._written += len(memoryview(data))
        self._sink.write(data)
        return len(memoryview(data))

    def flush(self) -> None:
        """flush the file."""
        self._sink.flush()

    def tell(self) -> int:
        """the bytes written so far: Arrow asks where it is in the stream.

        :return: the count
        :rtype: int
        """
        return self._written

    def writable(self) -> bool:
        """always writable: Arrow checks before writing.

        :return: True
        :rtype: bool
        """
        return True

    def close(self) -> None:
        """mark the sink closed for Arrow, leaving the caller's file open."""
        self.closed = True  # the caller's file stays open for the trailer

    def digest(self) -> bytes:
        """the sha256 of every byte written: the file's checksum trailer.

        :return: the digest
        :rtype: bytes
        """
        return self._hash.digest()


def write_volume_file(sink: BinaryIO, table: Any, *, compression: str | None = None) -> None:
    """write ``table`` to ``sink`` as Arrow IPC, then its checksum trailer: the sha256 of every IPC byte, then
    :data:`_CHECKSUM_MARK`. Blocking. Every file on the delta-files volume is written so (module docstring), from
    0.96.2 uncompressed: a delta file and a full's part alike, so a reader maps it in place. A reader reads a zstd file
    too (an older writer's, or a test's ``compression="zstd"``): Arrow's IPC reader decodes a compressed buffer.

    :param sink: the open binary file, at its start
    :ptype sink: BinaryIO
    :param table: the rows
    :ptype table: pyarrow.Table
    :param compression: the codec inside its buffers; None (every writer's) for none: the file's pages are the rows'
        memory, mapped
    :ptype compression: str | None
    :return: nothing
    :rtype: None
    """
    hashing = _HashingSink(sink)
    with pa_ipc.new_file(
        pa.PythonFile(hashing, mode="w"), table.schema, options=pa_ipc.IpcWriteOptions(compression=compression)
    ) as writer:
        writer.write_table(table)
    sink.write(hashing.digest() + _CHECKSUM_MARK)


@dataclass(frozen=True, slots=True)
class CheckedFile:
    """a volume file as it stood when its checksum was verified (:func:`checked_volume_file`): its bytes, its last
    write and its last status change (ns: a write, a rename onto it, or a reset of its write time each move this one),
    its inode and device, and the digest its trailer carries. An immutable value handed along with the
    file's name (a start's plan, a step's page), never kept in shared state: a later read of the file skips the hash
    only while the file on disk is still this one (:func:`checked_volume_body`).

    **Why** (2026-12-02, ``test_copy_start_newest_first_budget``): a start's back fill steps each re-read and hashed
    every part they touched, and with runs ordered by time across states nearly every step touched every part: the
    9,000,000-row table was hashed about 36 times in one start. Now its plan's job verifies each part once and every
    step's page carries this identity.
    """

    size: int
    mtime_ns: int
    ctime_ns: int
    inode: int
    device: int
    digest: bytes

    def as_row(self) -> dict[str, Any]:
        """this identity as a value of :data:`CHECKED_FILE_TYPE` (a plan's or a page's column)."""
        return {
            "size": self.size,
            "mtime_ns": self.mtime_ns,
            "ctime_ns": self.ctime_ns,
            "inode": self.inode,
            "device": self.device,
            "digest": self.digest,
        }

    def as_plain(self) -> tuple[int, int, int, int, int, bytes]:
        """this identity as plain data: what a worker process's job answers (``process_workers`` hands nothing else)."""
        return (self.size, self.mtime_ns, self.ctime_ns, self.inode, self.device, self.digest)

    @classmethod
    def from_plain(cls, plain: tuple[int, int, int, int, int, bytes]) -> CheckedFile:
        """an identity from :meth:`as_plain`'s plain data."""
        size, mtime_ns, ctime_ns, inode, device, digest = plain
        return cls(size=size, mtime_ns=mtime_ns, ctime_ns=ctime_ns, inode=inode, device=device, digest=digest)

    @classmethod
    def of(cls, stat: os.stat_result, digest: bytes) -> CheckedFile:
        """the identity of a file as ``stat`` saw it, its trailer's digest ``digest``."""
        return cls(
            size=int(stat.st_size),
            mtime_ns=int(stat.st_mtime_ns),
            ctime_ns=int(stat.st_ctime_ns),
            inode=int(stat.st_ino),
            device=int(stat.st_dev),
            digest=bytes(digest),
        )


#: a :class:`CheckedFile` as an Arrow value: a start's plan's column and a step's page's (null when none verified it).
#: The inode and the device are unsigned, as the kernel's ``st_ino`` and ``st_dev`` are (and as ``held_files`` and
#: ``shared_arrow`` type them). **Why** (2026-12-03, prod): as signed 64-bit numbers, a part on EFS whose inode was
#: above 2**63 failed every start's plan with ``OverflowError: Python int too large to convert to C long``, so no
#: replica of the release opened its copy; a volume with small inodes (a laptop, a fresh claim) never showed it.
CHECKED_FILE_TYPE: Final[Any] = (
    pa.struct(
        [
            ("size", pa.int64()),
            ("mtime_ns", pa.int64()),
            ("ctime_ns", pa.int64()),
            ("inode", pa.uint64()),
            ("device", pa.uint64()),
            ("digest", pa.binary()),
        ]
    )
    if _PYARROW
    else None
)


def checked_volume_body(path: Path, checked: CheckedFile | None = None) -> Any:
    """a volume file's IPC bytes, its checksum verified, mapped (:func:`_checked_ipc`): what a reader that opens the
    file itself (a copy's apply worker loading a full's part, ``shared_copy``) opens the IPC file from. Blocking.

    With ``checked`` (the file as an earlier read of this start verified it, :func:`checked_volume_file`), the hash is
    skipped only when the file is still that one: its size, last write, last status change, inode and device the same
    before and after it is mapped, and its trailer the same digest. Anything else (the file replaced or written since) is verified in
    full, as with no ``checked``: a file whose identity changed is never trusted.

    :param path: the file
    :ptype path: Path
    :param checked: the file as it was verified earlier; None verifies it
    :ptype checked: CheckedFile | None
    :return: the IPC bytes, mapped
    :rtype: pyarrow.Buffer
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it carries no trailer, or its bytes do not match the checksum
    """
    if checked is not None:
        before = os.stat(path)
        if CheckedFile.of(before, checked.digest) == checked:
            whole, digest = _mapped_with_trailer(path)
            if digest == checked.digest and CheckedFile.of(os.stat(path), digest) == checked:
                return whole.slice(0, whole.size - _CHECKSUM_TRAILER)
    return _checked_ipc(path)[0]


def unverified_volume_body(path: Path) -> tuple[Any, bytes]:
    """a volume file's IPC bytes, mapped, and the digest its trailer carries, its checksum NOT verified: for a reader
    that verifies the bytes as it passes them through once (``shared_copy``'s copy of a part written as its store holds
    one, hashed as it is copied), never one that reads a row of them first. Blocking.

    :param path: the file
    :ptype path: Path
    :return: the IPC bytes, mapped, and the trailer's digest
    :rtype: tuple[pyarrow.Buffer, bytes]
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it carries no trailer
    """
    whole, digest = _mapped_with_trailer(path)
    return whole.slice(0, whole.size - _CHECKSUM_TRAILER), digest


def checked_volume_file(path: Path) -> tuple[Any, CheckedFile | None]:
    """a volume file's IPC bytes, its checksum verified (:func:`_checked_ipc`), and its identity as verified: what a
    later read of the same file this start hands to :func:`checked_volume_body` to skip the hash. None for the identity
    when the file changed while it was read (its stat before and after differ): nothing later skips its hash. Blocking.

    :param path: the file
    :ptype path: Path
    :return: the IPC bytes, mapped, and the file's identity
    :rtype: tuple[pyarrow.Buffer, CheckedFile | None]
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it carries no trailer, or its bytes do not match the checksum
    """
    before = os.stat(path)
    body, digest = _checked_ipc(path)
    after = os.stat(path)
    identity = CheckedFile.of(after, digest)
    return body, identity if CheckedFile.of(before, digest) == identity else None


def _mapped_with_trailer(path: Path) -> tuple[Any, bytes]:
    """a volume file mapped whole and the digest its trailer carries. Blocking.

    :raises DeltaFileUnreadableError: when it carries no trailer
    """
    with pa.memory_map(str(path)) as source:
        whole = source.read_buffer()
    size = whole.size
    if size < _CHECKSUM_TRAILER or whole.slice(size - len(_CHECKSUM_MARK)).to_pybytes() != _CHECKSUM_MARK:
        raise DeltaFileUnreadableError(f"{path}: no checksum trailer: not a file of this format, or cut short")
    return whole, whole.slice(size - _CHECKSUM_TRAILER, 32).to_pybytes()


def _volume_digest(body: Any) -> bytes:
    """the sha256 of a volume file's IPC bytes (its trailer's checksum). Blocking: the bytes' one hash a read."""
    return hashlib.sha256(memoryview(body)).digest()


def _checked_ipc(path: Path) -> tuple[Any, bytes]:
    """a volume file's IPC bytes, its checksum verified before any is decoded, and that checksum. Blocking.

    :param path: the file
    :ptype path: Path
    :return: the IPC bytes, mapped (``pa.memory_map``: the map outlives the file's handle), for ``pa_ipc.open_file``,
        and the digest verified
    :rtype: tuple[pyarrow.Buffer, bytes]
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it carries no trailer, or its bytes do not match the checksum
    """
    whole, digest = _mapped_with_trailer(path)
    body = whole.slice(0, whole.size - _CHECKSUM_TRAILER)
    if _volume_digest(body) != digest:
        raise DeltaFileUnreadableError(f"{path}: its bytes do not match its checksum: the file is damaged")
    return body, digest


def part_epochs_unknown(rows: Any, epoch_type: Any) -> Any:
    """a part file's rows as a copy holding the row epoch (``ddl/row_epoch.EPOCH_COLUMN``) loads them: a full's part
    (:data:`FULL_TABLE_METADATA`) with every row's epoch null, a file with no epoch column given one, null; a delta
    file's rows (applied as it is, or named as a part) as they are. Blocking: the copy's apply worker, or a thread.

    **Why null** (2026-12-05, the owner's ruling that the copy keeps the row epoch): a full's rows are the fold's, and
    the fold's epoch is not known exact. Until 2026-12-05 it kept a key's first epoch when a later file rewrote the
    row (``HeldDeltaRows._changes``), and a part carries its held rows forward round after round, so a part written
    today can still hold such an epoch. A copy loading it as exact would turn away a later file's row whose epoch lies
    between the stale one and the true one. Null is "of an unknown version": the next file's row wins it by order, as
    every copy applied before it held the epoch. Until a part says its epochs are exact (the fold's flag, not built),
    every full's part loads so. A delta file's rows carry the epoch their writer stamped them with in L3: kept.

    :param rows: the file's rows, its schema's metadata with them (``part_rows_of``, ``read_volume_file``)
    :ptype rows: pyarrow.Table
    :param epoch_type: the copy's type of the epoch column; None for a copy not holding it (the rows as they are)
    :ptype epoch_type: pyarrow.DataType | None
    :return: the rows
    :rtype: pyarrow.Table
    """
    if epoch_type is None:
        return rows
    held = EPOCH_COLUMN in rows.column_names
    if held and FULL_TABLE_METADATA not in (rows.schema.metadata or {}):
        return rows
    unknown = pa.nulls(rows.num_rows, epoch_type)
    if held:
        return rows.set_column(rows.schema.get_field_index(EPOCH_COLUMN), EPOCH_COLUMN, unknown)
    return rows.append_column(EPOCH_COLUMN, unknown)


def part_rows_of(body: Any) -> Any:
    """a part's rows from its checked IPC bytes (``delta_files.checked_volume_body``): mapped in place when the part is
    uncompressed, decoded when it is zstd (an older writer's part or delta), a delta's delete markers left out. Blocking: the copy's apply worker runs it, a part at a time.

    :param body: the part's IPC bytes, its checksum verified
    :ptype body: pyarrow.Buffer
    :return: its rows, its schema's metadata with them
    :rtype: pyarrow.Table
    """
    rows = pa_ipc.open_file(pa.BufferReader(body)).read_all()
    if _DELETED_COLUMN in rows.column_names:
        # a delta named as the part: its rows written, never its delete markers
        rows = rows.filter(pc.invert(pc.fill_null(rows.column(_DELETED_COLUMN), False))).drop_columns([_DELETED_COLUMN])
    return rows


def read_volume_file(path: Path, *, columns: Sequence[str] | None = None) -> Any:
    """a volume file's table, its checksum verified first (:func:`_checked_ipc`); Arrow's own decode failures raised
    as Arrow raises them (a caller in :func:`_decoding` gets them as unreadable). Blocking.

    :param path: the file
    :ptype path: Path
    :param columns: only these columns; None reads every one
    :ptype columns: Sequence[str] | None
    :return: its table, its schema's metadata with it
    :rtype: pyarrow.Table
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when its checksum does not hold
    """
    body = _checked_ipc(path)[0]
    if columns is None:
        return pa_ipc.open_file(pa.BufferReader(body)).read_all()
    schema = pa_ipc.open_file(pa.BufferReader(body)).schema
    options = pa_ipc.IpcReadOptions(included_fields=[schema.get_field_index(column) for column in columns])
    return pa_ipc.open_file(pa.BufferReader(body), options=options).read_all()


def read_delta_table(path: Path, *, table: str | None = None) -> DeltaTable:
    """read a delta file saved by :func:`write_delta_file` as Arrow. Blocking: run it on a thread.

    Every array is validated in full, and every row's written set checked to be one the file lists, before anything is
    applied from it: a damaged file raises, never crashes the process (:class:`DeltaFileUnreadableError`). No Python
    row of it is built: the file's IPC buffers are its memory (zero-copy off the checked bytes).

    :param path: the file
    :ptype path: Path
    :param table: the table whose file it must be; None checks none
    :ptype table: str | None
    :return: the file's table, write, key, rows and markers
    :rtype: DeltaTable
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is there but not a delta file of this format, of ``table`` and of the
        write its name says
    :raises OSError: when the volume cannot read it (an errno)
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    with _decoding(path):
        read = read_volume_file(path)
        read.validate(full=True)
        metadata = read.schema.metadata or {}
        named, write = _checked_metadata(path, metadata, table)
        # a keys-only file has no rows to apply: refused loudly, never its null columns applied (_KEYS_ONLY_METADATA)
        refuse_keys_only(path, metadata)
        sets = tuple(frozenset(columns) for columns in json.loads(metadata[_WRITTEN_METADATA]))
        prefixes = file_prefixes(read.schema)
        # the copy-only clears among them: a few a file, named by position in the metadata already decoded
        copy_only = _copy_only_positions(metadata, prefixes.num_rows)
        copy_prefixes = prefixes.take(pa.array(copy_only, pa.int64())) if copy_only else None
        # each clear's stamp, read off the metadata already decoded; None for a file that claims no stamps
        prefix_epochs = file_prefix_epochs(read.schema)
        key = tuple(json.loads(metadata[_KEY_METADATA]))
        # as applied: a row under a copy-only clear left out, so every clear applies before the rows here
        read, left_out = _applied_rows(read)
        written = read.column(_WRITTEN_COLUMN)
        deleted = read.column(_DELETED_COLUMN)
        if read.num_rows:
            low, high = pc.min_max(written).values()
            if low.as_py() < 0 or high.as_py() >= len(sets):
                raise IndexError(f"a row names written set {high.as_py()} of the file's {len(sets)}")
        rows = read.drop_columns([_DELETED_COLUMN, _WRITTEN_COLUMN])
        confirmed = metadata.get(_CONFIRMED_METADATA) == _CONFIRMED_FROM_L3
        said = metadata.get(ORDERED_METADATA)
        ordered = said is not None and tuple(json.loads(said)) == key
    return DeltaTable(
        table=named,
        write=write,
        key=key,
        rows=rows,
        deleted=deleted,
        written=written,
        sets=sets,
        prefixes=prefixes,
        confirmed=confirmed,
        ordered=ordered,
        copy_only_rows=left_out,
        copy_prefixes=copy_prefixes,
        prefix_epochs=prefix_epochs,
        copy_only=tuple(copy_only),
    )


def read_delta_table_checked(path: Path, *, table: str | None = None) -> tuple[DeltaTable, CheckedFile | None]:
    """:func:`read_delta_table`, and the file as it was verified (:class:`CheckedFile`; None when it changed while it
    was read): what a copy hands its apply worker with the file's name, so the worker skips the hash while the file is
    still that one. Blocking.

    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: as :func:`read_delta_table`
    """
    before = os.stat(path)
    delta = read_delta_table(path, table=table)
    after = os.stat(path)
    _, digest = _mapped_with_trailer(path)
    identity = CheckedFile.of(after, digest)
    same = CheckedFile.of(before, digest) == identity == CheckedFile.of(os.stat(path), digest)
    return delta, identity if same else None


def read_delta_file_keys(path: Path, *, table: str | None = None) -> DeltaKeys:
    """the keys a delta file names, rows and delete markers alike, each once in the order first written, as Arrow
    text (``key_text``'s spelling), and the key prefixes it clears: its key columns and its metadata alone are read,
    the key columns validated in full before a key is decoded, as the full read (:func:`read_delta_table`) validates every column.
    Blocking: run it on a thread.

    Why: a copy hears a commit too big to list (337,000 keys in the 2026-11-23 audit) and a load's keys from the file;
    a Python tuple a key, then a row message a key, cost the event loop a key at a time and left the collector a
    tuple a key to walk (``docs/design-pod-delta-files.md``, decision 35). Here no key becomes a Python object.

    :param path: the file
    :ptype path: Path
    :param table: the table whose file it must be; None checks none
    :ptype table: str | None
    :return: its key columns, keys and prefixes
    :rtype: DeltaKeys
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is there but not a delta file of this format, of ``table`` and of the
        write its name says, or its key columns do not decode
    :raises OSError: when the volume cannot read it (an errno)
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    with _decoding(path):
        body = _checked_ipc(path)[0]
        schema = pa_ipc.open_file(pa.BufferReader(body)).schema
        metadata = schema.metadata or {}
        named, _write = _checked_metadata(path, metadata, table)
        key = tuple(json.loads(metadata[_KEY_METADATA]))
        prefixes = tuple(dict(prefix) for prefix in json.loads(metadata[_PREFIXES_METADATA]))
        options = pa_ipc.IpcReadOptions(included_fields=[schema.get_field_index(column) for column in key])
        keys = pa_ipc.open_file(pa.BufferReader(body), options=options).read_all()
        keys.validate(full=True)
        texts = key_text_table(keys, key)
        confirmed = metadata.get(_CONFIRMED_METADATA) == _CONFIRMED_FROM_L3
        # the copy-only clears among them, by position: the metadata already decoded, a few a file
        copy_only = _copy_only_positions(metadata, len(prefixes))
        said_origin = metadata.get(_ORIGIN_METADATA)
        # any other value (none, an older writer's file) reads None: the older rule, never a write's own rows
        origin: Literal["write", "l3"] | None = (
            "write" if said_origin == _ORIGIN_WRITE else "l3" if said_origin == _ORIGIN_L3 else None
        )
    return DeltaKeys(
        key=key,
        keys=_first_written(texts, key),
        prefixes=prefixes,
        table=named,
        confirmed=confirmed,
        keys_only=is_keys_only(metadata),
        copy_only=tuple(copy_only),
        origin=origin,
    )


def delta_file_reads_confirmed(path: Path, *, table: str) -> bool:
    """whether one delta file is marked confirmed (:data:`_CONFIRMED_METADATA`), read off its schema's metadata alone.
    Blocking IO and no CPU sized to the file: run it on a thread
    (:func:`~threetears.core.collections.delta_recreate.owed_file_confirmed` does).

    **What is read.** The file is memory mapped (nothing is read by the map itself); its checksum trailer's mark, the
    last bytes, is checked as every volume read checks it (:func:`_mapped_with_trailer`); then Arrow's IPC file reader
    reads the footer at the end of the IPC bytes, which holds the schema and its metadata. No record batch is read, no
    column is decoded or validated, and no byte of the body is hashed, so the pages touched are the file's last ones
    whatever its key count. Why: the reports pod's cleanup pass asks this of each held table's owed file in its serving
    process, and the full keys read (:func:`read_delta_file_keys`) hashed the whole file and decoded and validated
    every key column first: CPU sized to the file (337,000 keys in one commit of the 2026-11-23 audit), where the
    serving process may spend none.

    **Why the checksum is not verified here, and why that is safe.** This answer only lets the owner report a file
    written again, so the hub drops its cleanup hold; it never hands a row of the file to anyone. Every reader of the
    rows verifies the checksum itself before it decodes a byte (:func:`_checked_ipc`, through :func:`read_delta_table`,
    :func:`read_delta_table_checked` and :func:`read_delta_file_keys`). A copy that finds the file damaged waits for it
    as unreadable (``copy_follower``, decision 29) and asks the writer to recreate it; the writer's
    ``DeltaRecreator._confirm_owed`` reads it again with the checksum verified, finds it unreadable, and writes it again
    from its record; a bracket the cleanup has since passed is written marked partial, and a keys reader then treats
    the table's keys as unknown, never as the change's (``delta_recreate``'s module docstring, "What a bracket can still
    say"). The fold's own check of the files it hands over (``delta_fold._not_confirmed``) still verifies the checksum.
    And a checksum verified here would hold only for this instant: damage after it is found by the same reader checks.

    Refuses exactly as the full reads do: a file not of this format, of another table, or of another write than its
    name says (:func:`_checked_metadata`); a file with no trailer, a footer that does not decode, or metadata missing a
    name, as unreadable (:func:`_decoding`).

    :param path: the file
    :ptype path: Path
    :param table: the table whose file it must be
    :ptype table: str
    :return: whether its metadata marks it confirmed from L3
    :rtype: bool
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is there but not a delta file of this format, of ``table`` and of the
        write its name says
    :raises OSError: when the volume cannot read it (an errno)
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    with _decoding(path):
        whole, _digest = _mapped_with_trailer(path)
        body = whole.slice(0, whole.size - _CHECKSUM_TRAILER)
        # the IPC file's footer alone: Arrow reads a record batch only when one is asked for, and none is here
        metadata = pa_ipc.open_file(pa.BufferReader(body)).schema.metadata or {}
        _checked_metadata(path, metadata, table)
        return bool(metadata.get(_CONFIRMED_METADATA) == _CONFIRMED_FROM_L3)


@dataclass(frozen=True, slots=True)
class DeltaKeyRows:
    """what a delta file moved, as typed Arrow and nothing else: per row and delete marker of the file, its key
    columns, its state, and whether the write deleted the key; and the key prefixes it clears. Never a Python object a
    row, never a payload column: what :func:`read_delta_key_rows` answers.

    Why a sibling of :class:`DeltaKeys` and not it: that answer is each key once, as text, which a copy waiting for a
    file matches against the keys it heard. A reader making a change from the file (the reports' browser delta,
    ``design-frontend-full-and-delta-loads.md``, "Rework") needs a key's last word (written or deleted) and the state it
    files the key under, typed as the copy holds them, so it can read the moved keys' rows from its copy by key.

    :ivar table: the table the file holds rows of
    :ivar write: the write's unique id (the file's name without its suffix)
    :ivar key: the table's key columns, in key order
    :ivar state_column: the column of :attr:`rows` that names a row's state: a key column for a table keyed with it,
        else the table's ``delta_scope`` column (decision 27); None when the caller asked for none
    :ivar rows: one row per row and delete marker of the file, in the file's order (key order from 0.96.2, a key's in
        the order written; so a key's last row is its last word): the key columns and :attr:`state_column` typed as the
        file holds them, then :data:`_DELETED_COLUMN`; zero-copy off the file's mapped pages where it is uncompressed.
        A row under a copy-only clear (:data:`_COPY_ONLY_METADATA`, which applies after the file's rows) is left out:
        the clear takes it out
    :ivar prefixes: every key prefix the write cleared, typed (:func:`file_prefixes`, the declared
        ``arrow_keys.prefix_table_schema``): one row a prefix in the file's order, each key column typed as
        :attr:`rows` holds it (null past the prefix's width), then ``arrow_keys.PREFIX_WIDTH`` (``int32``: how many
        leading key columns it names; 0 the empty prefix, every row of the table); no row when it clears none. For a
        :attr:`state_column` outside the key (a table keyed without its state), then ``arrow_keys.PREFIX_SCOPE``, typed
        as :attr:`rows` holds that column: the state the writer cleared each prefix in, null where it named none (a
        reader files such a prefix as of every state); a prefix cleared in two states is a row each. Every
        row the reader holds under one is gone, and the file lists none of them. ``arrow_keys.prefix_widths`` splits
        it into one table a width, the form a range read and ``FileSetWriter.write_version(cleared=)`` take (which
        also takes it whole)
    :ivar confirmed: the writer wrote it again from L3 for a failed load request's keys (:data:`_CONFIRMED_METADATA`)
    :ivar recreated: the writer recreated it from L3 for a lost or damaged file under the same name
        (:data:`_RECREATED_METADATA`, read from the metadata alone). Information, not a verdict: its keys are its
        commit's, its delete flags and states L3's at the recreate (the mark's comment says how)
    :ivar recreated_partial: the recreate may lack records of its commit (:data:`_RECREATED_PARTIAL_METADATA`): a reader
        taking the changed keys from it treats the table as keys unknown
        (:func:`~threetears.core.collections.epoch_change.delta_range_keys`)
    :ivar state_unknown: beside :attr:`rows`, one boolean a row: True for a delete marker whose state the file does not
        hold (a null :attr:`state_column` that is not a key column: a recreated delete of a table keyed without its
        state, decision 27, or a file older than it). A reader filing deletes by state cannot place such a key and must
        treat it as of every state, never as of none. All False for a key column, whose state every row holds; None
        when the caller asked for no state column. On a keys-only file of a table keyed without its state, True for
        every row: the file names keys alone, so the reader places each in every state
    :ivar keys_only: the file names keys without their rows (:data:`_KEYS_ONLY_METADATA`): every row reads as written
        and none as deleted, which is no verdict; the reader decides upsert or delete from each key's current row
    :ivar clears_table: one of :attr:`prefixes` is the empty prefix (width 0): the write cleared the whole table first
        (a reset's file), so the reader holds nothing of the table from before it
    :ivar load: the file says it is one load request's own (:data:`_LOAD_METADATA`): its rows and the clears it names
        are the whole change of its record, which names the load's reach and never clears it
    :ivar load_form: a file without that word, in the form only a load request's file takes (one written before the
        word, or a failed load request's file confirmed from L3): no prefix cleared, not keys-only, not recreated, and
        either confirmed from L3 (:attr:`confirmed`: written only for a failed load request) or saved by its write with
        no delete marker and one set of columns written, none (a COPY onto a table that keeps no versions) or every
        column of the file (a versioned table's load). Read with the record by
        :func:`~threetears.core.collections.epoch_change.delta_range_keys`, which says why the form is a load's alone
    """

    table: str
    write: str
    key: tuple[str, ...]
    state_column: str | None
    rows: Any
    prefixes: Any
    confirmed: bool = False
    recreated: bool = False
    recreated_partial: bool = False
    state_unknown: Any = None
    keys_only: bool = False
    clears_table: bool = False
    load: bool = False
    load_form: bool = False


def read_delta_key_rows(path: Path, *, state_column: str | None, table: str | None = None) -> DeltaKeyRows:
    """the keys a delta file moved, its states and its delete flags, as typed Arrow: only the key columns,
    ``state_column`` and :data:`_DELETED_COLUMN` are decoded (an IPC column projection), validated in full; every other
    column is never materialised. The checksum is verified over the whole file first, as every reader verifies it
    (:func:`_checked_ipc`), which reads its mapped pages once and allocates nothing. Blocking, and needs no event loop:
    run it in a worker process (or a thread for a small file). Its answer pickles, and :attr:`DeltaKeyRows.rows` is a
    plain Arrow table a worker hands on as shared Arrow.

    Why (the reports' browser delta, ``design-frontend-full-and-delta-loads.md``, "Rework: how the browser files are
    made"): a browser delta is sized to the change, so its maker reads from each pipeline file only which keys moved, in
    which state, deleted or not, and the prefixes cleared; the values come from its copy, by key, since a file's row
    carries only the columns its write set. An LSF table's file holds 179 columns; decoding them all to learn its keys
    would make the work the file's size, not the keys'.

    :param path: the file
    :ptype path: Path
    :param state_column: the column naming a row's state: a key column, or the table's ``delta_scope`` for a table
        keyed without it (its delete markers carry the state there, decision 27); None reads none
    :ptype state_column: str | None
    :param table: the table whose file it must be; None checks none
    :ptype table: str | None
    :return: its keys, states, delete flags and prefixes
    :rtype: DeltaKeyRows
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is there but not a delta file of this format, of ``table`` and of the
        write its name says, its checksum does not hold, it has no ``state_column``, or a projected column does not
        decode
    :raises OSError: when the volume cannot read it (an errno)
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    with _decoding(path):
        body = _checked_ipc(path)[0]
        schema = pa_ipc.open_file(pa.BufferReader(body)).schema
        metadata = schema.metadata or {}
        named, write = _checked_metadata(path, metadata, table)
        key = tuple(json.loads(metadata[_KEY_METADATA]))
        # a table keyed without its state: each prefix's state as its writer named it, off the metadata just read
        prefixes = file_prefixes(schema, state_column)
        keys_only = is_keys_only(metadata)
        # a keys-only file holds the key columns alone: a state column outside the key is not in it, read as unknown
        stateless = keys_only and state_column is not None and state_column not in key
        wanted = [
            *key,
            *(() if state_column is None or state_column in key or stateless else (state_column,)),
            _DELETED_COLUMN,
        ]
        missing = [column for column in wanted if schema.get_field_index(column) < 0]
        if missing:
            raise KeyError(f"the file has no column {missing[0]!r}")
        # in the file's own column order (IPC reads included fields so), then put in the order asked
        options = pa_ipc.IpcReadOptions(included_fields=sorted(schema.get_field_index(column) for column in wanted))
        rows = pa_ipc.open_file(pa.BufferReader(body), options=options).read_all().select(wanted)
        rows.validate(full=True)
        # as applied: a row under a copy-only clear left out, so the clears, then these rows, are exact
        rows, _left_out = _applied_rows(rows.replace_schema_metadata(metadata))
        if stateless:
            assert state_column is not None  # noqa: S101 -- stateless says so
            # placed where an ordinary file holds it (before the delete flag), every value null: no state is known
            rows = rows.add_column(len(key), state_column, pa.nulls(rows.num_rows, pa.string()))
        confirmed = metadata.get(_CONFIRMED_METADATA) == _CONFIRMED_FROM_L3
        recreated = _RECREATED_METADATA in metadata
        partial = _RECREATED_PARTIAL_METADATA in metadata
        # a delete marker whose state the file does not hold: typed, never a null a reader could take for a state; on a
        # keys-only file without its state, every key (written or gone, the reader tells from its current row)
        state_unknown = (
            None
            if state_column is None
            else pa.array(np.ones(rows.num_rows, dtype=bool))
            if stateless
            else pc.and_(
                pc.fill_null(rows.column(_DELETED_COLUMN), False),
                pc.is_null(rows.column(state_column)),
            ).combine_chunks()
        )
    return DeltaKeyRows(
        table=named,
        write=write,
        key=key,
        state_column=state_column,
        rows=rows.replace_schema_metadata(None),
        prefixes=prefixes,
        confirmed=confirmed,
        recreated=recreated,
        recreated_partial=partial,
        state_unknown=state_unknown,
        keys_only=keys_only,
        clears_table=bool(prefixes.num_rows) and bool(pc.any(pc.equal(prefixes.column(PREFIX_WIDTH), 0)).as_py()),
        load=metadata.get(_LOAD_METADATA) == b"1",
        load_form=_load_form(metadata, schema, lambda: rows.column(_DELETED_COLUMN), prefixes.num_rows),
    )


def read_delta_file_facts(path: Path, *, state_column: str | None, table: str | None = None) -> DeltaKeyRows:
    """what :func:`read_delta_key_rows` answers of a delta file but its rows: every word a range's verdict reads
    (:func:`~threetears.core.collections.epoch_change.delta_range_keys`: confirmed, recreated, partial, the prefixes it
    clears and :attr:`DeltaKeyRows.clears_table`, a load's word and form) and its prefixes, typed as that read types
    them; :attr:`DeltaKeyRows.rows` holds no row (its columns as that read's) and :attr:`DeltaKeyRows.state_unknown`
    none. The same checks refuse the same files: the checksum over the whole file, the format, table and write, the
    key and state columns present. No key column is decoded; the delete flags alone, and only for a file whose form
    could be a load's (:func:`_load_form`). Blocking: a worker process.

    WHY (dev replay, 2026-12-12): after a data reset each report set's one read decoded every key of the range (15 to
    17 million key rows, about 45 s a pod a reset, for each of 21 sets), then answered every cut "a table was reset:
    the caller writes the cut whole" and threw the keys away. A range whose reset a caller writes whole needs each
    record's verdict and the reset's clear, never a key: this read gives those (``moved_keys``, ``whole_on_reset``).

    :param path: the file
    :ptype path: Path
    :param state_column: as :func:`read_delta_key_rows`'s
    :ptype state_column: str | None
    :param table: the table whose file it must be; None checks none
    :ptype table: str | None
    :return: its words and prefixes, no row
    :rtype: DeltaKeyRows
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: as :func:`read_delta_key_rows` raises it for the file's bytes, metadata or columns
    :raises OSError: when the volume cannot read it (an errno)
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    with _decoding(path):
        body = _checked_ipc(path)[0]
        schema = pa_ipc.open_file(pa.BufferReader(body)).schema
        metadata = schema.metadata or {}
        named, write = _checked_metadata(path, metadata, table)
        key = tuple(json.loads(metadata[_KEY_METADATA]))
        prefixes = file_prefixes(schema, state_column)
        keys_only = is_keys_only(metadata)
        stateless = keys_only and state_column is not None and state_column not in key
        wanted = [
            *key,
            *(() if state_column is None or state_column in key or stateless else (state_column,)),
            _DELETED_COLUMN,
        ]
        missing = [column for column in wanted if schema.get_field_index(column) < 0]
        if missing:
            raise KeyError(f"the file has no column {missing[0]!r}")
        fields = [schema.field(column) for column in wanted]
        if stateless:
            assert state_column is not None  # noqa: S101 -- stateless says so
            fields.insert(len(key), pa.field(state_column, pa.string()))
        flags = pa_ipc.IpcReadOptions(included_fields=[schema.get_field_index(_DELETED_COLUMN)])
        load_form = _load_form(
            metadata,
            schema,
            lambda: pa_ipc.open_file(pa.BufferReader(body), options=flags).read_all().column(_DELETED_COLUMN),
            prefixes.num_rows,
        )
    return DeltaKeyRows(
        table=named,
        write=write,
        key=key,
        state_column=state_column,
        rows=pa.schema(fields).empty_table(),
        prefixes=prefixes,
        confirmed=metadata.get(_CONFIRMED_METADATA) == _CONFIRMED_FROM_L3,
        recreated=_RECREATED_METADATA in metadata,
        recreated_partial=_RECREATED_PARTIAL_METADATA in metadata,
        state_unknown=None if state_column is None else pa.array([], pa.bool_()),
        keys_only=keys_only,
        clears_table=bool(prefixes.num_rows) and bool(pc.any(pc.equal(prefixes.column(PREFIX_WIDTH), 0)).as_py()),
        load=metadata.get(_LOAD_METADATA) == b"1",
        load_form=load_form,
    )


def _load_form(metadata: Mapping[bytes, bytes], schema: Any, deleted: Callable[[], Any], cleared: int) -> bool:
    """whether a file has the form only a load request's file takes (:attr:`DeltaKeyRows.load_form`): read off its
    metadata and the delete flags already read, no other column. Blocking, beside the read.

    Why each condition (reports dev round 1, 2026-12-09): a load's own file clears nothing before its rows and holds
    only its rows, all of one write set (none on a table that keeps no versions, every column on a versioned one,
    ``TableDelta.load``); a failed load request's file confirmed from L3 is the one confirmed file that is not keys-only
    and clears nothing. A recreated file is left out: a load's is rebuilt clearing its reach, so one that clears nothing
    rebuilt a record whose reach is not in it.

    :param metadata: the file's schema metadata
    :ptype metadata: Mapping[bytes, bytes]
    :param schema: the file's schema
    :ptype schema: pyarrow.Schema
    :param deleted: the file's delete flags as read, asked only for a file whose other words leave the load's form
        open (a facts read decodes that one column then, :func:`read_delta_file_facts`)
    :ptype deleted: Callable[[], pyarrow.ChunkedArray]
    :param cleared: how many prefixes it clears
    :ptype cleared: int
    :return: whether it has the form
    :rtype: bool
    """
    plain = not cleared and not is_keys_only(metadata) and _RECREATED_METADATA not in metadata
    confirmed = metadata.get(_CONFIRMED_METADATA) == _CONFIRMED_FROM_L3
    written = plain and not confirmed and metadata.get(_ORIGIN_METADATA) != _ORIGIN_L3
    if written:
        columns = [name for name in schema.names if name not in (_DELETED_COLUMN, _WRITTEN_COLUMN)]
        sets = json.loads(metadata[_WRITTEN_METADATA])
        written = (
            len(sets) <= 1
            and all(not named or list(named) == columns for named in sets)
            and not pc.any(pc.fill_null(deleted(), False)).as_py()
        )
    return (plain and confirmed) or written


def read_delta_file_key_scopes(path: Path, *, table: str | None, column: str) -> Any:
    """a delta file's key columns and one more column of each of its rows and delete markers, in the file's order: for
    a table keyed without its state, the state column (a delete marker carries its row's state there, decision 27), as
    the file holds it. Those columns alone are read, validated in full, as :func:`read_delta_file_keys` reads the keys.
    Blocking: run it in a worker.

    Why: a copy's pass bounds the keys it stages by whole states
    (:data:`~threetears.core.collections.copy_follower.PASS_STAGE_KEYS`), and the state of a key heard of a table keyed
    without it is only in its row (2026-12-06: such tables were left out of the bound, and one pass staged 1,824,868
    keys, seven times it).

    :param path: the file
    :ptype path: Path
    :param table: the table whose file it must be; None checks none
    :ptype table: str | None
    :param column: the column read beside the key
    :ptype column: str
    :return: the key columns as the file types them, and ``column``, one row a row of the file
    :rtype: pyarrow.Table
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is not a delta file of this format and of ``table``, holds no such
        column, or its columns do not decode
    :raises OSError: when the volume cannot read it (an errno)
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    with _decoding(path):
        body = _checked_ipc(path)[0]
        schema = pa_ipc.open_file(pa.BufferReader(body)).schema
        metadata = schema.metadata or {}
        _checked_metadata(path, metadata, table)
        key = tuple(json.loads(metadata[_KEY_METADATA]))
        names = [*key, column] if column not in key else list(key)
        at = [schema.get_field_index(name) for name in names]
        if -1 in at:
            raise KeyError(f"the file holds no column {column!r}")
        options = pa_ipc.IpcReadOptions(included_fields=at)
        read = pa_ipc.open_file(pa.BufferReader(body), options=options).read_all()
        read.validate(full=True)
    return read


def read_delta_file_states(path: Path, *, table: str | None, column: str) -> Any:
    """one column of a delta file, its state column, over every row and delete marker (a marker carries its row's
    state there, decision 27), as the file holds it: that column alone is read, validated in full, never a key column.
    Blocking: run it in a worker.

    Why: a copy's pass past its bound takes whole states across every table, and a change it holds by file name of a
    table keyed without its state names no state until its file is looked at. The states are all the copy keeps of the
    file, one set a change, never its keys (``copy_follower.CopyFollower._take_held_files``).

    :param path: the file
    :ptype path: Path
    :param table: the table whose file it must be; None checks none
    :ptype table: str | None
    :param column: the state column
    :ptype column: str
    :return: the column's values, one a row or delete marker of the file
    :rtype: pyarrow.ChunkedArray
    :raises FileNotFoundError: when it is not there
    :raises DeltaFileUnreadableError: when it is not a delta file of this format and of ``table``, holds no such
        column, or the column does not decode
    :raises OSError: when the volume cannot read it (an errno)
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    with _decoding(path):
        body = _checked_ipc(path)[0]
        schema = pa_ipc.open_file(pa.BufferReader(body)).schema
        _checked_metadata(path, schema.metadata or {}, table)
        at = schema.get_field_index(column)
        if at == -1:
            raise KeyError(f"the file holds no column {column!r}")
        options = pa_ipc.IpcReadOptions(included_fields=[at])
        read = pa_ipc.open_file(pa.BufferReader(body), options=options).read_all()
        read.validate(full=True)
    return read.column(0)


def key_text_table(rows: Any, key: Sequence[str], instants: Collection[str] = ()) -> Any:
    """the key columns of ``rows``, each as text in ``key_text``'s spelling (a change record's, a row message's), named
    as the key's columns, in key order: what a copy holds a key heard as.

    :param rows: rows holding the key columns
    :ptype rows: pyarrow.Table
    :param key: the key columns, in key order
    :ptype key: Sequence[str]
    :param instants: the key columns of a ``timestamptz`` column (``DATETIMETZ_TYPE``): each spelling of an instant
        named in its one canonical text (``key_text(..., instant=True)``), whichever text or type the rows hold it in
    :ptype instants: Collection[str]
    :return: one row a row of ``rows``
    :rtype: pyarrow.Table
    """
    return pa.table({column: _text_column(rows.column(column), instant=column in instants) for column in key})


def joined_key_texts(rows: Any, key: Sequence[str]) -> Any:
    """each row's key as one text, its key columns' texts joined by a control character no key value holds: what keys
    held as text (:func:`key_text_table`) are matched by.

    :param rows: rows holding the key columns as text
    :ptype rows: pyarrow.Table
    :param key: the key columns, in key order
    :ptype key: Sequence[str]
    :return: one text a row
    :rtype: pyarrow.Array
    """
    columns = [rows.column(column).combine_chunks() for column in key]
    joined = _key_texts(columns)
    return joined.combine_chunks() if isinstance(joined, pa.ChunkedArray) else joined


def keys_lacking(named: Any, held: Any, prefixes: Any, key: Sequence[str], instants: Collection[str] = ()) -> int:
    """how many of the keys a change record names its delta file holds no change of, nor clears a prefix of: matched
    in Arrow, never a key made Python. The one rule the writer answers a copy's request by and the copy judges a file
    by, so the two never disagree on a file (a copy that judged a file short the writer called whole would ask for
    ever).

    The file's cleared prefixes come in either of the two forms its readers hold, told apart by type: a typed Arrow
    table (:func:`file_prefixes`, the writer's ``DeltaTable.prefixes``; None for none) is matched by
    :func:`_under_prefix_table`, a hash lookup a width; a sequence of text dicts (the copy's) by :func:`_under_texts`.
    Both answer the same keys for the same prefixes, so either side counts alike.

    :param named: the record's keys, each key column as text in its canonical spelling (:func:`key_text_table` with
        ``instants``), named as the key's columns
    :ptype named: pyarrow.Table
    :param held: the file's keys, spelled the same way
    :ptype held: pyarrow.Table
    :param prefixes: the key prefixes the file clears: typed (:func:`file_prefixes`), or None for none; or as text
        dicts, as a delta file names them
    :ptype prefixes: pyarrow.Table | None | Sequence[Mapping[str, str]]
    :param key: the key columns, in key order
    :ptype key: Sequence[str]
    :param instants: the key columns of a ``timestamptz`` column
    :ptype instants: Collection[str]
    :return: how many keys it lacks
    :rtype: int
    """
    if not named.num_rows:
        return 0
    found = pc.is_in(joined_key_texts(named, key), value_set=joined_key_texts(held, key))
    lacking = np.asarray(pc.invert(found).to_numpy(zero_copy_only=False), dtype=bool)
    if not lacking.any():
        return 0
    columns = {column: named.column(column) for column in key}
    if prefixes is None or isinstance(prefixes, pa.Table):
        under = _under_prefix_table(columns, len(lacking), prefixes, instants)
    else:
        under = _under_texts(columns, len(lacking), prefixes, instants)
    return int((lacking & ~under).sum())


def text_key_batch(keys: Sequence[Sequence[str]]) -> Any:
    """keys given as text, one sequence a key (an epoch record's rows' ``ids``), as one Arrow batch: one row a key, its
    columns named by position (``k0``, ``k1``, ...), each as text. What the registry tells a cache that takes key
    batches (``on_keys``) in place of a row message a key.

    :param keys: the keys, each its values as text in key order
    :ptype keys: Sequence[Sequence[str]]
    :return: the batch
    :rtype: pyarrow.Table
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a key batch needs pyarrow: install 3tears[snapshot]")
    width = len(keys[0]) if keys else 0
    return pa.table({f"k{at}": pa.array([key[at] for key in keys], pa.string()) for at in range(width)})


def entity_key_batch(entity_ids: Sequence[Any]) -> Any:
    """a write's keys, as the writer names them (a pk value each, or a tuple of them in key order), as one Arrow batch
    of the shape :func:`text_key_batch` makes: columns named by position, each value in the spelling a row message
    names it in (:func:`~threetears.core.collections.epoch_change.key_text`). What the registry tells a cache that takes
    key batches of a local write (``CollectionRegistry.keys_told``) in place of a row message a key.

    Each key column is made Arrow once, from the writer's values: a text or integer column is spelled by Arrow's own
    cast (an integer's digits, as ``str``), any other (a time, a decimal, a column of mixed types) each value by
    ``key_text``, so every spelling is the row message's exactly.

    :param entity_ids: the keys, at least one
    :ptype entity_ids: Sequence[Any]
    :return: the batch
    :rtype: pyarrow.Table
    :raises ImportError: without pyarrow
    :raises ValueError: when the keys are not all of one width
    """
    if not _PYARROW:
        raise ImportError("a key batch needs pyarrow: install 3tears[snapshot]")
    columns = list(zip(*entity_ids, strict=True)) if isinstance(entity_ids[0], tuple) else [entity_ids]
    texts: dict[str, Any] = {}
    for at, values in enumerate(columns):
        try:
            column = pa.array(values)
        except pa.ArrowInvalid, pa.ArrowTypeError:
            column = None  # NOSILENT: values Arrow takes as no one type (mixed types): each spelled by key_text below
        kind = None if column is None else column.type
        if kind is not None and (
            pa.types.is_string(kind) or pa.types.is_large_string(kind) or pa.types.is_integer(kind)
        ):
            texts[f"k{at}"] = column.cast(pa.string())
        else:
            # rare in a key (a time, a decimal, a uuid): its spelling is key_text's, which Arrow's cast does not keep
            # (a decimal's scale, a time's zone)
            texts[f"k{at}"] = pa.array([key_text(value) for value in values], pa.string())
    return pa.table(texts)


#: the packed key batch's characters (:mod:`threetears.core.packed_keys`): around every key's text, between a key's
#: parts, and leading a key's escaped text. A key whose part holds any of them is packed a key at a time there
_PACKED_SEP: Final = "\x00"
_PACKED_PART: Final = "\x1f"
_PACKED_ESCAPED: Final = "\x1e"

#: the Python types whose values Arrow spells as ``key_text`` (``str``) does: text kept, an integer's digits. Exact
#: types, never subclasses: a ``bool`` is an ``int`` Arrow spells ``true``, a ``str`` enum's ``str`` is its name
_PLAIN_KEY_TYPES: Final = frozenset({str, int})


def _packed_text_keys(columns: Sequence[Any]) -> str | None:
    """keys given as Arrow text columns in key order (each value its ``key_text``), as the one packed batch the L1
    fence records (:func:`threetears.core.packed_keys.packed` of each key's :func:`threetears.core.packed_keys.key_text`),
    made in Arrow: the parts joined, then the keys joined, one Python string out, never a Python object a key.

    Why: a commit's eviction of 722,000 keys made a key's fence text a key in Python, twice a write (the save's
    eviction and the settle's): 1.44 M ``_fence_key`` calls, 11 s of the serving process's CPU in a 12-run LSF load
    (reports evidence-2026-12-01-lsf-load).

    :param columns: the key columns' texts, at least one, all of one length
    :ptype columns: Sequence[pyarrow.Array | pyarrow.ChunkedArray]
    :return: the batch; None without pyarrow, or when a value is null or holds a character the packed text escapes
        (the caller packs those keys a key at a time, exactly as before)
    :rtype: str | None
    """
    if not _PYARROW or not columns:
        return None
    texts = [column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column for column in columns]
    if not len(texts[0]):
        return _PACKED_SEP
    for column in texts:
        if column.null_count:
            return None
        for special in (_PACKED_SEP, _PACKED_PART, _PACKED_ESCAPED):
            if pc.any(pc.match_substring(column, special)).as_py():
                return None
    joined = texts[0] if len(texts) == 1 else pc.binary_join_element_wise(*texts, _PACKED_PART)
    whole = pa.ListArray.from_arrays(pa.array([0, len(joined)], pa.int32()), joined)
    text = pc.binary_join(whole, _PACKED_SEP)[0].as_py()
    return f"{_PACKED_SEP}{text}{_PACKED_SEP}"


def packed_entity_keys(entity_ids: Sequence[Any], width: int) -> str | None:
    """a write's keys, as the writer names them (a pk value each, or a tuple of them in key order), as the one packed
    batch the L1 fence records (:func:`_packed_text_keys`), every key column made Arrow once.

    Only a column of exact ``str`` or ``int`` values is spelled in Arrow (``key_text``'s ``str`` of them); a key of any
    other value (a time, a decimal, a ``bool``, a subclass) is left to the caller, a key at a time as before, so the
    batch names every key exactly as :meth:`BaseCollection._fence_key` would.

    :param entity_ids: the keys, at least one
    :ptype entity_ids: Sequence[Any]
    :param width: how many key columns the table has
    :ptype width: int
    :return: the batch; None when it is not made here (no pyarrow, keys not all of the table's width, a value of
        another type, a character the packed text escapes)
    :rtype: str | None
    """
    if not _PYARROW or not entity_ids:
        return None
    try:
        columns = list(zip(*entity_ids, strict=True)) if width > 1 or isinstance(entity_ids[0], tuple) else [entity_ids]
    except TypeError, ValueError:
        return None  # NOSILENT: keys of mixed shapes: the caller spells each through normalize_pk, which says why
    if len(columns) != width:
        return None
    texts = []
    for values in columns:
        # the values' types in C (map, set), never a Python call a key: anything but exact str or int is left
        if not set(map(type, values)) <= _PLAIN_KEY_TYPES:
            return None
        try:
            column = pa.array(values)
        except pa.ArrowInvalid, pa.ArrowTypeError, OverflowError, TypeError:
            return None  # NOSILENT: an integer past 64 bits, or str and int mixed: the caller spells each by key_text
        texts.append(column.cast(pa.string()))
    return _packed_text_keys(texts)


def _first_written(texts: Any, key: Sequence[str]) -> Any:
    """``texts`` with each key once, at its first row, in the order first written.

    :param texts: key columns as text
    :ptype texts: pyarrow.Table
    :param key: the key columns
    :ptype key: Sequence[str]
    :return: the keys
    :rtype: pyarrow.Table
    """
    if not texts.num_rows:
        return texts
    indices = np.asarray(pc.dictionary_encode(joined_key_texts(texts, key)).indices, dtype=np.int64)
    _unique, first = np.unique(indices, return_index=True)
    return texts.take(pa.array(np.sort(first)))


#: the separator between a key's parts in its one text (:func:`_key_texts`): a control character no key value holds
_KEY_SEPARATOR: Final = "\x1e"


def _text_column(column: Any, *, instant: bool = False) -> Any:
    """a key column's values as :func:`~threetears.core.collections.epoch_change.key_text` names each (a change
    record's, a row message's spelling): text kept, an integer's digits cast in Arrow, any other type one distinct value
    at a time. A ``timestamptz`` column's (``instant``) one distinct value at a time too, text included: the rail's
    ``...Z``, Postgres' ``... +00`` and the record's ``....000000+00:00`` are one instant, named in the record's text.

    :param column: the column
    :ptype column: pyarrow.Array | pyarrow.ChunkedArray
    :param instant: the column is a ``timestamptz`` column's
    :ptype instant: bool
    :return: its texts
    :rtype: pyarrow.Array
    """
    if isinstance(column, pa.ChunkedArray):
        column = column.combine_chunks()
    kind = column.type
    if not instant and (pa.types.is_string(kind) or pa.types.is_large_string(kind) or pa.types.is_integer(kind)):
        return column.cast(pa.string())
    encoded = pc.dictionary_encode(column)
    texts = pa.array(
        [None if value is None else key_text(value, instant=instant) for value in encoded.dictionary.to_pylist()],
        pa.string(),
    )
    return texts.take(encoded.indices)


def _key_texts(columns: Sequence[Any]) -> Any:
    """each row's key as one text, its columns' texts joined (:data:`_KEY_SEPARATOR`): what keys are matched by.

    :param columns: the key columns' texts, in key order
    :ptype columns: Sequence[pyarrow.Array]
    :return: one text a row
    :rtype: pyarrow.Array
    """
    return columns[0] if len(columns) == 1 else pc.binary_join_element_wise(*columns, _KEY_SEPARATOR)


#: a key no delete or clear of the pass has stamped (:class:`HeldDeltaRows`): the least int64, below every row epoch
_NO_FLOOR: Final = -(2**63)
#: :data:`_NO_FLOOR`, for the floors a copy seeds a pass with from its record (:meth:`HeldDeltaRows.seed`)
NO_FLOOR: Final = _NO_FLOOR

#: the columns :meth:`HeldDeltaRows.recorded` holds beside an entry's key and width: its stamp and whether it is a
#: writer's copy-only drop, named as the copy's record names them (``shared_copy``'s record table)
RECORD_STAMP: Final = "_3tears_stamp"
RECORD_COPY_ONLY: Final = "_3tears_copy_only"


class HeldDeltaRows:
    """some keys' rows as Arrow, each held or not, with delta files' changes applied in order exactly as
    :func:`~threetears.core.testing.delta_files.apply_delta_row` applies one, a column at a time over every key a file changes: never a Python row built.

    Why: a copy applied a file by turning it into Python rows (``to_pylist``, about ten times its Arrow: 291 MB for a
    200,000-row file of 15 text columns) and merging each key's row in a Python loop, every epoch's file held so through
    the pass (2026-11-23 audit, P0). Here a file stays the Arrow it was read as, and the copy holds one at a time.

    The rule, per change (decision 19 of ``docs/design-pod-delta-files.md``): a delete leaves no row; a key not held takes
    the file's row whole (a column the file lacks is null); a held key takes the file's value of each column its write
    set and keeps every other (its ``date_created`` among them). A key under a prefix the file clears is not held
    before the file's own changes of it. A key's several changes in one file apply in the order written.

    **Newer wins, for rows** (the owner's ruling of 2026-12-04): when the rows hold the row epoch (``epoch``), an
    upsert whose epoch is below the row the key held before the file is turned away, as L3 keeps the newest; an equal
    one applies; a null on either side, or a file lacking the column, applies as before. Every applied row's epoch is
    taken, whatever its write set.

    **Stamps of deletes and clears** (2026-12-05, build-order step 6), on rows holding the row epoch and a file that
    says it is stamped (:attr:`DeltaTable.stamped`), as L3 hides a version only under a marker strictly newer than it
    (``interfaces/keyed/keys.py``: a run marker hides rows with ``epoch < marker``; a reset passes rows with
    ``epoch >= marker``; a key's gone version is its newest version only when it is above the row's):

    - a delete marker at D removes the held row only when D is at or above its epoch (equal applies, by the files'
      order, as an equal upsert does; L3 cannot hold two versions of a key at one epoch);
    - a clear or reset at C removes the held rows under it strictly below C; a row at exactly C stays ("clears first,
      then rows");
    - a copy-only clear at C (its commit's highest row epoch) removes the held rows at or below C;
    - in one pass of this instance, a later file's upsert of a key is turned away below the newest such stamp the pass
      applied to the key: below a delete's D, below a clear's C, at or below a copy-only clear's C;
    - a marker or clear of a file that claims no stamps, or a held row with no row epoch, applies in the files' order
      as before, and an unstamped one is not remembered; within one file the written order holds (its clears, then its
      rows), so a file's own clears and deletes never turn its own rows away.

    **Across passes** (2026-12-05): a copy keeping a record of recent deletes seeds each key's floor from it before the
    pass (:meth:`seed`), so a late upsert of a key whose delete or clear an earlier pass applied is turned away the same
    way. A fold, and a copy keeping no record, remember the stamps for this instance alone.

    :ivar key: the table's key columns, in key order
    :ivar applied: how many changes were applied, each once
    :ivar compared: how many file rows and markers were compared by row epoch with a held row or the pass's stamps,
        and how many held rows a stamped clear compared with its stamp
    :ivar turned_away: how many of those were not applied: a file row or marker older than the held row or the pass's
        stamp, and a held row newer than a stamped clear
    """

    def __init__(
        self,
        key: Sequence[str],
        keys: Any,
        types: Mapping[str, Any],
        *,
        instants: Collection[str] = (),
        record: bool = False,
    ) -> None:
        """the keys, none held yet.

        :param key: the table's key columns, in key order
        :ptype key: Sequence[str]
        :param keys: the keys, each its values as text (``key_text``), unique; a key's position is its index here.
            A table of the key columns as text (:func:`key_text_table`), or one tuple a key
        :ptype keys: pyarrow.Table | Sequence[Sequence[str]]
        :param types: each column the rows hold, onto its Arrow type, in order
        :ptype types: Mapping[str, pyarrow.DataType]
        :param instants: the key columns of a ``timestamptz`` column: the keys and the rows' keys are matched by each
            instant's canonical text (:func:`key_text_table`), whichever spelling each holds
        :ptype instants: Collection[str]
        :param record: keep the stamped deletes and clears this pass applies (:meth:`recorded`), for the copy's record
            of recent deletes; False keeps nothing and does no more work than before
        :ptype record: bool
        """
        self.key = tuple(key)
        self._instants = frozenset(instants)
        self._types = dict(types)
        if isinstance(keys, pa.Table):
            self._count = keys.num_rows
            texts = [keys.column(column).combine_chunks().cast(pa.string()) for column in self.key]
        else:
            self._count = len(keys)
            texts = [pa.array([values[at] for values in keys], pa.string()) for at in range(len(self.key))]
        texts = [
            _text_column(text, instant=True) if column in self._instants else text
            for column, text in zip(self.key, texts, strict=True)
        ]
        self._key_columns = dict(zip(self.key, texts, strict=True))
        self._texts = _key_texts(texts)
        #: each column's values (Arrow), one value a key: an immutable value replaced whole on change
        self._columns: Mapping[str, Any] = frozen(
            {name: pa.nulls(self._count, kind) for name, kind in self._types.items()}
        )
        self._held = np.zeros(self._count, dtype=bool)
        #: per key, whether the last file that reached it left it not held by a copy-only clear
        #: (:attr:`DeltaTable.copy_prefixes`): set by that clear, unset by any later change or clear of the key
        self._dropped = np.zeros(self._count, dtype=bool)
        self.applied = 0
        #: the rows hold the row epoch: a file row is then compared with the held row by it (:meth:`_newer_or_unknown`)
        self._stamped = EPOCH_COLUMN in self._types
        self.compared = 0
        self.turned_away = 0
        #: per key, the stamp an upsert of a later file of this pass must reach (:data:`_NO_FLOOR` for none): the
        #: newest delete's or clear's this pass applied to it (a copy-only clear's plus one, as it removes rows at or
        #: below its stamp). Why one a key of this instance (2026-12-05): the instance already holds a value a column a
        #: key, so the memory grows with the keys the pass changes or clears, never with the part
        self._floor = np.full(self._count if self._stamped else 0, _NO_FLOOR, dtype=np.int64)
        #: whether the stamped deletes and clears this pass applies are kept (:meth:`recorded`): only on rows holding
        #: the row epoch, as only they are compared by stamp
        self._record = record and self._stamped
        #: the entries kept so far, one Arrow table a file's clears or a change's deletes (:meth:`recorded`): replaced
        #: whole, a few a file the pass reads
        self._entries: tuple[Any, ...] = ()
        #: the writes whose clears are kept already: a file read again in the same pass is kept once
        self._cleared_writes: frozenset[str] = frozenset()

    def seed(self, floors: Any) -> None:
        """raise each key's floor to ``floors`` before any file of the pass applies: the stamps of the deletes and
        clears an earlier pass applied, read from the copy's record of recent deletes (``copy_key_work._record_floors``).
        An upsert of a key below its floor is then turned away as one below a stamp this pass applied is
        (:meth:`_newer_or_unknown`). Nothing on rows not holding the row epoch, which are never compared by stamp.

        Why (2026-12-05): the floors were this pass's alone, so a late upsert of a key whose delete a copy applied in an
        earlier pass brought the key back; the record keeps those stamps across passes, and seeding the same floors
        keeps one rule for both.

        :param floors: one stamp a key, in key position order (:data:`_NO_FLOOR` for none)
        :ptype floors: numpy.ndarray
        :return: nothing
        :rtype: None
        """
        if self._stamped:
            np.maximum(self._floor, np.asarray(floors, dtype=np.int64), out=self._floor)

    def positions_of(self, rows: Any) -> Any:
        """each row's key's position among the keys; -1 for a key not among them (:meth:`_positions`)."""
        return self._positions(rows)

    def _positions(self, rows: Any) -> Any:
        """each row's key's position among the keys; -1 for a key not among them.

        :param rows: rows holding the key columns
        :ptype rows: pyarrow.Table
        :return: one position a row
        :rtype: numpy.ndarray
        """
        found = pc.index_in(
            _key_texts([_text_column(rows.column(name), instant=name in self._instants) for name in self.key]),
            value_set=self._texts,
        )
        return np.asarray(pc.fill_null(found, -1).to_numpy(zero_copy_only=False), dtype=np.int64)

    def _placed(self, column: Any, positions: Any, values: Any) -> Any:
        """``column`` with ``values`` at ``positions``, every other value kept.

        :param column: one value a key
        :ptype column: pyarrow.Array
        :param positions: the keys' positions, each once
        :ptype positions: numpy.ndarray
        :param values: one value a position, of the column's type
        :ptype values: pyarrow.Array
        :return: the column
        :rtype: pyarrow.Array
        """
        index = np.arange(self._count, dtype=np.int64)
        index[positions] = self._count + np.arange(len(positions), dtype=np.int64)
        return pa.concat_arrays([column, values]).take(pa.array(index))

    def _typed(self, column: Any, name: str) -> Any:
        """a column's values as its type here.

        :param column: the values
        :ptype column: pyarrow.Array | pyarrow.ChunkedArray
        :param name: the column
        :ptype name: str
        :return: the values, typed
        :rtype: pyarrow.Array
        """
        if isinstance(column, pa.ChunkedArray):
            column = column.combine_chunks()
        kind = self._types[name]
        return column if column.type == kind else column.cast(kind)

    def hold(self, rows: Any) -> None:
        """the rows held before any change (the copy's own), each at its key; a row of a key not among the keys is
        left out.

        :param rows: the rows, every column of ``types`` typed as it is
        :ptype rows: pyarrow.Table
        :return: nothing
        :rtype: None
        """
        if not rows.num_rows:
            return
        positions = self._positions(rows)
        taken = np.flatnonzero(positions >= 0)
        positions = positions[taken]
        index = pa.array(taken)
        self._columns = frozen(
            {
                name: self._placed(self._columns[name], positions, self._typed(rows.column(name).take(index), name))
                for name in self._types
            }
        )
        self._held[positions] = True

    def _under(self, prefixes: Any) -> Any:
        """which keys lie under one of ``prefixes`` (:func:`_under_prefix_table`).

        :param prefixes: the prefixes, typed (:func:`file_prefixes`)
        :ptype prefixes: pyarrow.Table
        :return: one flag a key
        :rtype: numpy.ndarray
        """
        return _under_prefix_table(self._key_columns, self._count, prefixes, self._instants)

    def apply(self, delta: DeltaTable, positions: Any) -> Any:
        """apply one file to the keys at ``positions`` (those that reach it at its epoch): each under a prefix it clears
        is no longer held, then its changes of them apply in the order written.

        :param delta: the file
        :ptype delta: DeltaTable
        :param positions: the keys' positions, each once
        :ptype positions: numpy.ndarray
        :return: the positions of those the file neither changes nor clears (the caller says what that means)
        :rtype: numpy.ndarray
        """
        reach = np.zeros(self._count, dtype=bool)
        reach[positions] = True
        cleared = np.zeros(self._count, dtype=bool)
        # stamps are read only when the rows hold the row epoch and the file says every marker and clear is stamped
        stamps = self._stamped and delta.stamped
        floors = None
        if delta.prefixes is not None and delta.prefixes.num_rows:
            if stamps:
                cleared, floors = self._stamped_clears(delta, reach)
            else:
                cleared = self._under(delta.prefixes) & reach
                self._held[cleared] = False
        # a copy-only clear applies after the file's rows (its rows under one are left out of them): a key under one
        # ends this file not held, by the drop. Every other key the file reaches is the file's own word now
        dropped = (
            self._under(delta.copy_prefixes) & reach
            if delta.copy_prefixes is not None and delta.copy_prefixes.num_rows
            else np.zeros(self._count, dtype=bool)
        )
        self._dropped[reach] = dropped[reach]
        at = self._positions(delta.rows.select(list(self.key)))
        rows = np.flatnonzero(at >= 0)
        rows = rows[reach[at[rows]]]
        keys = at[rows]
        changed = np.zeros(self._count, dtype=bool)
        changed[keys] = True
        # the keys holding a row from before this file (none under a prefix it clears): the rows a file row is compared
        # with by row epoch. A key's own earlier change in this file unsets it, so its later ones apply in file order
        before = self._held.copy() if self._stamped else None
        # each key's changes in the order written: every key's first change at once, then every second, ...
        order = np.lexsort((rows, keys))
        rows, keys = rows[order], keys[order]
        if len(keys):
            first = np.ones(len(keys), dtype=bool)
            first[1:] = keys[1:] != keys[:-1]
            starts = np.flatnonzero(first)
            rank = np.arange(len(keys)) - np.repeat(starts, np.diff(np.append(starts, len(keys))))
            for nth in range(int(rank.max()) + 1):
                this = rank == nth
                self._changes(delta, keys[this], rows[this], before)
        if stamps and self._record and floors is not None and delta.write not in self._cleared_writes:
            self._keep_clears(delta)
        if stamps:
            # remembered for the later files of this pass only after this file's own changes: within a file the
            # written order holds, so its own clears and deletes never turn its own rows away
            self._remember_markers(delta, keys, rows)
            if floors is not None:
                np.maximum(self._floor, floors, out=self._floor)
        return positions[~(changed[positions] | cleared[positions])]

    def _stamped_clears(self, delta: DeltaTable, reach: Any) -> tuple[Any, Any]:
        """a stamped file's clears of the keys in ``reach``: each held row under one is no longer held unless its row
        epoch is at or above the clear's stamp (a copy-only clear's: above it); a held row with no row epoch is
        cleared, as before. Counts the held rows compared and those a clear left (:attr:`compared`,
        :attr:`turned_away`).

        Why (2026-12-05, build-order step 6): a clear's stamp is its run or reset marker's in L3, which hides only rows
        strictly older than itself; a late record's clear applied in log order removed rows L3 still holds. The keys
        under a clear are those the clear already reached before (a hash lookup a prefix width, :meth:`_under`), one
        lookup a distinct stamp (a file's clears share one or two), and their held epochs are already in hand: one
        vectorised compare, no read.

        :param delta: the file, stamped
        :ptype delta: DeltaTable
        :param reach: per key, whether it reaches the file
        :ptype reach: numpy.ndarray
        :return: per key, whether a clear of the file reaches it; per key, the stamp a later file's upsert of it must
            reach (:data:`_NO_FLOOR` for a key no clear reaches)
        :rtype: tuple[numpy.ndarray, numpy.ndarray]
        """
        # a copy-only clear removes rows at or below its stamp: as integers, below its stamp plus one
        bars = np.asarray(delta.prefix_epochs.to_numpy(zero_copy_only=False), dtype=np.int64).copy()
        if delta.copy_only:
            bars[list(delta.copy_only)] += 1
        cleared = np.zeros(self._count, dtype=bool)
        floors = np.full(self._count, _NO_FLOOR, dtype=np.int64)
        for bar in np.unique(bars):
            under = self._under(delta.prefixes.filter(pa.array(bars == bar))) & reach
            cleared |= under
            floors[under] = np.maximum(floors[under], bar)
        at = np.flatnonzero(cleared & self._held)
        if len(at):
            held = self._columns[EPOCH_COLUMN].take(pa.array(at))
            older = pc.fill_null(pc.less(held, pa.array(floors[at], pa.int64())), True)
            gone = np.asarray(older.to_numpy(zero_copy_only=False), dtype=bool)
            self.compared += len(at)
            self.turned_away += int(len(at) - np.count_nonzero(gone))
            self._held[at[gone]] = False
        return cleared, floors

    def _remember_markers(self, delta: DeltaTable, keys: Any, rows: Any) -> None:
        """remember, for the later files of this pass, each stamped delete marker of the file among ``rows`` (the
        file's changes of the keys it reaches, each at its key's position in ``keys``): an upsert of its key below its
        epoch is then turned away (:meth:`_newer_or_unknown`), applied or not, as L3's gone version hides it.

        :param delta: the file, stamped
        :ptype delta: DeltaTable
        :param keys: the keys' positions, one a change
        :ptype keys: numpy.ndarray
        :param rows: each change, as the file's row index
        :ptype rows: numpy.ndarray
        :return: nothing
        :rtype: None
        """
        if not len(rows) or EPOCH_COLUMN not in delta.rows.column_names:
            return
        index = pa.array(rows)
        marked = np.asarray(delta.deleted.take(index).to_numpy(zero_copy_only=False), dtype=bool)
        if not marked.any():
            return
        epochs = self._typed(delta.rows.column(EPOCH_COLUMN).take(index), EPOCH_COLUMN)
        known = marked & np.asarray(pc.is_valid(epochs).to_numpy(zero_copy_only=False), dtype=bool)
        if known.any():
            values = np.asarray(pc.fill_null(epochs, _NO_FLOOR).to_numpy(zero_copy_only=False), dtype=np.int64)
            np.maximum.at(self._floor, keys[known], values[known])

    def _newer_or_unknown(self, delta: DeltaTable, keys: Any, rows: Any, deleted: Any, before: Any) -> Any:
        """which of one change a key apply by the row epoch rule: every one but an upsert whose row epoch is below the
        row the key held before the file or below the stamp this pass remembers for the key, and, of a stamped file, a
        delete marker below the held row. Counts the changes compared and those turned away (:attr:`compared`,
        :attr:`turned_away`).

        Why (the owner's ruling of 2026-12-04, built 2026-12-05): L3 keeps the newest row epoch of a key whatever the
        order its commits' records reach the epoch log, and a writer's ledger may append a lost record late, after a
        later commit's of the same key. Applying files in log order then left a copy holding a row L3 does not. Equal
        epochs apply (the same version, idempotent). A null on either side, or a file lacking the column, applies, as
        every file did before: rows of an older writer or a copy holding no epoch keep the log's order. Delete markers
        of a file that claims no stamps keep the file order. The compare is over the rows this pass already holds by
        key and the file already read: one vectorised compare, no read.

        :param delta: the file
        :ptype delta: DeltaTable
        :param keys: the keys' positions, each once
        :ptype keys: numpy.ndarray
        :param rows: each one's change, as the file's row index
        :ptype rows: numpy.ndarray
        :param deleted: per change, whether it is a delete marker
        :ptype deleted: numpy.ndarray
        :param before: per key, whether it holds a row from before this file and no earlier change of this file
        :ptype before: numpy.ndarray
        :return: one flag a change: it applies
        :rtype: numpy.ndarray
        """
        if EPOCH_COLUMN not in delta.rows.column_names:
            return np.ones(len(keys), dtype=bool)
        # with the held row: an upsert, and a stamped file's delete marker; with the pass's stamps: an upsert
        with_held = before[keys] & (~deleted | delta.stamped)
        floors = self._floor[keys]
        with_floor = ~deleted & (floors > _NO_FLOOR)
        met = with_held | with_floor
        if not met.any():
            return np.ones(len(keys), dtype=bool)
        at = np.flatnonzero(met)
        filed = self._typed(delta.rows.column(EPOCH_COLUMN).take(pa.array(rows[at])), EPOCH_COLUMN)
        older = np.zeros(len(at), dtype=bool)
        held_at = with_held[at]
        if held_at.any():
            held = self._columns[EPOCH_COLUMN].take(pa.array(keys[at[held_at]]))
            below = pc.fill_null(pc.less(filed.filter(pa.array(held_at)), held), False)
            older[held_at] = np.asarray(below.to_numpy(zero_copy_only=False), dtype=bool)
        floor_at = with_floor[at]
        if floor_at.any():
            bar = pa.array(floors[at[floor_at]], pa.int64())
            below = pc.fill_null(pc.less(filed.filter(pa.array(floor_at)), bar), False)
            older[floor_at] |= np.asarray(below.to_numpy(zero_copy_only=False), dtype=bool)
        self.compared += len(at)
        self.turned_away += int(np.count_nonzero(older))
        applies = np.ones(len(keys), dtype=bool)
        applies[at[older]] = False
        return applies

    def _changes(self, delta: DeltaTable, keys: Any, rows: Any, before: Any = None) -> None:
        """apply one change to each of ``keys``: the file's row at the same index of ``rows``; on a table holding the
        row epoch, an upsert older than the row the key held before the file is turned away (:meth:`_newer_or_unknown`).

        :param delta: the file
        :ptype delta: DeltaTable
        :param keys: the keys' positions, each once
        :ptype keys: numpy.ndarray
        :param rows: each one's change, as the file's row index
        :ptype rows: numpy.ndarray
        :param before: per key, whether it holds a row from before this file and no earlier change of this file; None
            on a table not holding the row epoch
        :ptype before: numpy.ndarray | None
        :return: nothing
        :rtype: None
        """
        index = pa.array(rows)
        deleted = np.asarray(delta.deleted.take(index).to_numpy(zero_copy_only=False), dtype=bool)
        if before is not None:
            applies = self._newer_or_unknown(delta, keys, rows, deleted, before)
            if not applies.all():
                keys, rows, deleted = keys[applies], rows[applies], deleted[applies]
                index = pa.array(rows)
            before[keys] = False
            if not len(keys):
                return
            if self._record and delta.stamped and deleted.any():
                self._keep_deletes(delta, rows[deleted])
        written = np.asarray(delta.written.take(index).to_numpy(zero_copy_only=False), dtype=np.int64)
        held = self._held[keys]
        named = set(delta.rows.column_names)
        for name, kind in self._types.items():
            sets = np.fromiter((name in columns for columns in delta.sets), dtype=bool, count=len(delta.sets))
            # a key not held takes the file's row whole; a held one the columns its write set
            from_file = ~held | sets[written]
            if name == EPOCH_COLUMN:
                # Why (2026-12-05): the row epoch is immutable on versioned tables, so no write's set names it, yet
                # every write leaves a new version at its own epoch in L3. A held key kept its first epoch when a later
                # file rewrote it, and a reader comparing epochs compared against a stale one. Every applied row's
                # epoch is taken, a null one too (a file of an older writer, or one lacking the column): the row is then
                # of an unknown version, and the next file's row wins it by order, never turned away by a stale epoch.
                # A versioned table's file names it in every set now (schema_sql.versioned_write_set); this still
                # covers a file written before
                from_file = np.ones(len(keys), dtype=bool)
            if not from_file.any():
                continue
            values = (
                self._typed(delta.rows.column(name).take(index), name) if name in named else pa.nulls(len(rows), kind)
            )
            if not from_file.all():
                values = pc.if_else(pa.array(from_file), values, self._columns[name].take(pa.array(keys)))
            self._columns = with_entry(self._columns, name, self._placed(self._columns[name], keys, values))
        self._held[keys] = ~deleted
        self.applied += len(keys)

    def _entry(self, keys: Any, width: Any, stamps: Any, copy_only: Any) -> Any:
        """one batch of record entries: the key columns typed as the rows hold them, the width, the stamps, the
        flags (:meth:`recorded`'s columns)."""
        columns = [self._typed(keys.column(name), name) for name in self.key]
        fields = [pa.field(name, self._types[name]) for name in self.key]
        schema = pa.schema(
            [*fields, pa.field(PREFIX_WIDTH, pa.int32()), (RECORD_STAMP, pa.int64()), (RECORD_COPY_ONLY, pa.bool_())]
        )
        return pa.Table.from_arrays([*columns, width, stamps, copy_only], schema=schema)

    def _keep_clears(self, delta: DeltaTable) -> None:
        """keep a stamped file's clears for :meth:`recorded`, each with its stamp and whether it is a copy-only drop:
        every prefix the file clears, once a write (a clear is applied whole, whichever keys reach it)."""
        prefixes = delta.prefixes.combine_chunks()
        stamps = pc.cast(delta.prefix_epochs, pa.int64())
        flags = np.zeros(prefixes.num_rows, dtype=bool)
        if delta.copy_only:
            flags[list(delta.copy_only)] = True
        known = pc.is_valid(stamps)
        entry = self._entry(
            prefixes.select(list(self.key)), prefixes.column(PREFIX_WIDTH), stamps, pa.array(flags, pa.bool_())
        ).filter(known)
        self._cleared_writes = self._cleared_writes | {delta.write}
        if entry.num_rows:
            self._entries = (*self._entries, entry)

    def _keep_deletes(self, delta: DeltaTable, rows: Any) -> None:
        """keep the delete markers of a stamped file this pass applied (``rows``: their row indexes in the file, none
        turned away) for :meth:`recorded`, each at its epoch; a marker with no epoch is not kept."""
        if EPOCH_COLUMN not in delta.rows.column_names:
            return
        index = pa.array(rows)
        epochs = pc.cast(delta.rows.column(EPOCH_COLUMN).take(index), pa.int64())
        known = pc.is_valid(epochs)
        count = len(rows)
        entry = self._entry(
            delta.rows.select(list(self.key)).take(index),
            pa.array(np.full(count, len(self.key), dtype=np.int32)),
            epochs,
            pa.array(np.zeros(count, dtype=bool)),
        ).filter(known)
        if entry.num_rows:
            self._entries = (*self._entries, entry)

    def recorded(self) -> Any:
        """the stamped key deletes and prefix clears (copy-only clears and resets among them) this pass applied, for
        the copy's record of recent deletes: one row an entry, the key's columns typed as the rows hold them (null
        past an entry's width), then ``arrow_keys.PREFIX_WIDTH`` (the key's width for a delete, 0 for a reset), then
        :data:`RECORD_STAMP` and :data:`RECORD_COPY_ONLY`. A delete turned away, and any of a file that claims no
        stamps, is not among them. Empty unless made with ``record``.

        **Why** (2026-12-05): a copy compares a late upsert with the deletes and clears it applied in this pass alone;
        the record of recent deletes keeps them across passes, so the merge hands them back as it applied them, in
        the worker where it runs, never a Python object an entry.

        :return: the entries, in the order applied
        :rtype: pyarrow.Table
        """
        if self._entries:
            return pa.concat_tables(self._entries)
        return self._entry(
            pa.table({name: pa.nulls(0, self._types[name]) for name in self.key}),
            pa.array([], pa.int32()),
            pa.array([], pa.int64()),
            pa.array([], pa.bool_()),
        )

    def dropped(self) -> Any:
        """per key, whether a writer's copy-only drop (:attr:`DeltaTable.copy_prefixes`) left it not held: the last file
        that reached it cleared it so, and no later file changed it. A key one of whose rows a later file writes again
        is not.

        :return: one flag a key, in key position order
        :rtype: numpy.ndarray
        """
        return self._dropped & ~self._held

    def rows(self) -> tuple[Any, Any]:
        """the rows held now, in key position order, and each one's position.

        :return: the rows, typed as ``types``; their keys' positions, ascending
        :rtype: tuple[pyarrow.Table, numpy.ndarray]
        """
        positions = np.flatnonzero(self._held)
        index = pa.array(positions)
        schema = pa.schema(list(self._types.items()))
        return pa.table([self._columns[name].take(index) for name in self._types], schema=schema), positions


def _under_texts(
    columns: Mapping[str, Any], count: int, prefixes: Sequence[Mapping[str, str]], instants: Collection[str] = ()
) -> Any:
    """which of ``count`` keys, their key columns as text, lie under one of ``prefixes`` (:func:`under_prefix`).

    :param columns: each key column's texts (``key_text``'s spelling; an instant column's in its canonical text,
        :func:`_text_column` with ``instant``)
    :ptype columns: Mapping[str, pyarrow.Array | pyarrow.ChunkedArray]
    :param count: the keys
    :ptype count: int
    :param prefixes: the prefixes, as a delta file names them
    :ptype prefixes: Sequence[Mapping[str, str]]
    :param instants: the key columns of a ``timestamptz`` column: a prefix's value of one is compared in its instant's
        canonical text (``key_text(..., instant=True)``), as the keys' texts are, whichever spelling the file kept
    :ptype instants: Collection[str]
    :return: one flag a key
    :rtype: numpy.ndarray
    """
    under = np.zeros(count, dtype=bool)
    for prefix in prefixes:
        within = np.ones(count, dtype=bool)
        for column, value in prefix.items():
            # a file's few prefixes, one value each: the one canonical text, never a second spelling of an instant
            named = key_text(value, instant=True) if column in instants else value
            equal = pc.equal(columns[column], pa.scalar(named, pa.string()))
            within &= np.asarray(pc.fill_null(equal, False).to_numpy(zero_copy_only=False), dtype=bool)
        under |= within
    return under


def _under_prefix_table(columns: Mapping[str, Any], count: int, prefixes: Any, instants: Collection[str] = ()) -> Any:
    """which of ``count`` keys, their key columns as text, lie under one of ``prefixes``, typed (:func:`file_prefixes`).

    A copy's apply and the fold hold a key as its columns' texts (``key_text``'s spelling, :func:`key_text_table`), the
    spelling every key of the file's own rows is matched in (:func:`_text_column`), so each width's prefixes are
    spelled by that same function (a few values, Arrow's cast for text and integers) and matched as one hash lookup a
    width (``is_in`` over the keys' first ``k`` columns joined): ``widths * keys``, never ``prefixes * keys``.

    :param columns: each key column's texts (``key_text``'s spelling; an instant column's in its canonical text,
        :func:`_text_column` with ``instant``)
    :ptype columns: Mapping[str, pyarrow.Array | pyarrow.ChunkedArray]
    :param count: the keys
    :ptype count: int
    :param prefixes: the prefixes, typed
    :ptype prefixes: pyarrow.Table
    :param instants: the key columns of a ``timestamptz`` column: a prefix's value of one is spelled in its instant's
        canonical text (``key_text(..., instant=True)``), as the keys' texts are, whichever form the file holds
    :ptype instants: Collection[str]
    :return: one flag a key
    :rtype: numpy.ndarray
    """
    under = np.zeros(count, dtype=bool)
    if not count or prefixes is None or not prefixes.num_rows:
        return under
    for named in prefix_widths(prefixes):
        width = named.column_names
        if not width:
            under[:] = True  # the empty prefix: every key
            continue
        spelled = _key_texts([_text_column(named.column(column), instant=column in instants) for column in width])
        held = _key_texts(
            [
                column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column
                for column in (columns[name] for name in width)
            ]
        )
        found = pc.fill_null(pc.is_in(held, value_set=spelled), False)
        under |= np.asarray(found.to_numpy(zero_copy_only=False), dtype=bool)
    return under


def fold_delta_tables(
    key: Sequence[str],
    held: Any,
    deltas: Sequence[DeltaTable],
    types: Mapping[str, Any],
    *,
    instants: Collection[str] = (),
) -> Any:
    """a part's rows with delta files' changes applied in order, exactly as :func:`~threetears.core.testing.delta_files.apply_delta_row` applies each (a
    prefix a file clears taking out every row under it before the file's own changes): in Arrow, a column at a time.
    The writer's fold of a state (:mod:`~threetears.core.collections.delta_fold`). CPU: run it in a worker process.

    Only the held rows a file changes or clears, and the keys the files add, are merged (:class:`HeldDeltaRows`); every
    other held row is kept as it was read, first, in its order. Why (0.95 audit): the fold turned each changed row into
    a Python dict (``to_pylist``) and merged them in a Python loop, in the worker, at every fold of every state.
    Measured 2026-11-23 (macOS arm64, Python 3.14): a 337,000-row state part and four deltas (95,000 changes, a
    cleared prefix) merged in 0.70 s, now 0.11 s; a 337,000-row, 15-column part and two 60,000-row deltas peaked at
    254 MB of Python, now 7.1 MB (``test_delta_fold_merge``).

    :param key: the table's key columns, in key order
    :ptype key: Sequence[str]
    :param held: the part's rows, typed as ``types``
    :ptype held: pyarrow.Table
    :param deltas: the files' changes of the part's state, in commit order
    :ptype deltas: Sequence[DeltaTable]
    :param types: each column the part holds, onto its Arrow type, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :param instants: the key columns of a ``timestamptz`` column: the part's and the files' keys are matched by each
        instant's one canonical text (:func:`key_text_table`), whichever spelling each holds (the rail's ``...Z``, a
        record's ``...+00:00``)
    :ptype instants: Collection[str]
    :return: the folded rows, typed as ``types``
    :rtype: pyarrow.Table
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a fold needs pyarrow: install 3tears[snapshot]")
    schema = pa.schema(list(types.items()))
    prefixes = [delta.prefixes for delta in deltas if delta.prefixes is not None and delta.prefixes.num_rows]
    changed = [key_text_table(delta.rows, key, instants) for delta in deltas if delta.rows.num_rows]
    if not changed and not prefixes:
        return held
    held_keys = key_text_table(held, key, instants)
    hit = np.zeros(held.num_rows, dtype=bool)
    if changed:
        touched = pc.unique(joined_key_texts(pa.concat_tables(changed), key))
        named = pc.is_in(joined_key_texts(held_keys, key), value_set=touched)
        hit |= np.asarray(named.to_numpy(zero_copy_only=False), dtype=bool)
    if prefixes and held.num_rows:
        columns = {column: held_keys.column(column) for column in key}
        for cleared in prefixes:
            hit |= _under_prefix_table(columns, held.num_rows, cleared, instants)
    if not hit.any() and not changed:
        return held
    kept = pa.array(~hit)
    merged = pa.array(hit)
    keys = _first_written(pa.concat_tables([held_keys.filter(merged), *changed]), key)
    rows = HeldDeltaRows(key, keys, types, instants=instants)
    rows.hold(held.filter(merged))
    everyone = np.arange(keys.num_rows, dtype=np.int64)
    for delta in deltas:
        rows.apply(delta, everyone)
    folded, _ = rows.rows()
    return pa.concat_tables([held.filter(kept).cast(schema), folded])


def _typed(rows: Any, types: Mapping[str, Any], defaults: Mapping[str, Any]) -> Any:
    """rows a write handed as Arrow, as the table's columns typed as the rail answers them: a column already of its
    type kept, one Arrow casts exactly (integers, instants, text) cast, any other made value by value as the rail's
    JSON carries it (a ``Decimal`` or UUID as text); a column the rows lack is its fixed database default (the write's
    ``INSERT`` left it out, so a new row took it), or null.

    :param rows: the rows
    :ptype rows: pyarrow.Table
    :param types: each column's Arrow type, in order
    :ptype types: Mapping[str, pyarrow.DataType]
    :param defaults: column -> its fixed default, as the rail answers it
    :ptype defaults: Mapping[str, Any]
    :return: the rows, typed
    :rtype: pyarrow.Table
    """
    columns = []
    for name, kind in types.items():
        if name not in rows.column_names:
            fill = defaults.get(name)
            columns.append(
                pa.nulls(rows.num_rows, kind) if fill is None else pa.repeat(pa.scalar(fill, kind), rows.num_rows)
            )
            continue
        column = rows.column(name)
        given = column.type
        if given == kind:
            columns.append(column)
        elif (
            (pa.types.is_integer(given) and pa.types.is_integer(kind))
            or (pa.types.is_timestamp(given) and pa.types.is_timestamp(kind))
            or (pa.types.is_boolean(given) and pa.types.is_boolean(kind))
            or (pa.types.is_large_string(given) and pa.types.is_string(kind))
        ):
            columns.append(pc.cast(column, kind))
        else:
            # the rail's text of each distinct value (a Decimal, a UUID), then taken a row at a time in Arrow: never a
            # Python object a row
            encoded = pc.dictionary_encode(column.combine_chunks() if isinstance(column, pa.ChunkedArray) else column)
            texts = pa.array([_rail_value(value, kind) for value in encoded.dictionary.to_pylist()], kind)
            columns.append(texts.take(encoded.indices))
    return pa.Table.from_arrays(columns, schema=pa.schema([pa.field(name, kind) for name, kind in types.items()]))


def _fsync_directory(directory: Path) -> None:
    """flush a directory's entries to disk, so a rename in it survives a crash.

    :param directory: the directory
    :ptype directory: Path
    :return: nothing
    :rtype: None
    """
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def write_delta_file(
    root: Path,
    delta: TableDelta,
    write_id: str,
    *,
    confirmed: bool = False,
    recreated_at: datetime | None = None,
    recreated_partial: bool = False,
) -> str:
    """save ``delta`` as its file under ``root``: written under a temporary name, flushed, renamed to its own name,
    the directory flushed. Blocking: where it runs is CPU (the rows typed, joined, compressed and hashed), so a serving
    process's write saves its files in a worker process (:func:`~threetears.core.collections.delta_save.save_in_worker`);
    this is the step itself, for a worker and a test.

    A reader opening the file's name sees the whole file or no file: a write that fails or a process that dies
    before the rename leaves only the temporary name, which no record holds (:func:`sweep_orphan_delta_files`).

    :param root: the delta files' directory (:func:`delta_files_root`)
    :ptype root: Path
    :param delta: what the transaction wrote to the table
    :ptype delta: TableDelta
    :param write_id: the write's unique id
    :ptype write_id: str
    :param confirmed: mark it written again from L3 for a failed load request's keys (:data:`_CONFIRMED_METADATA`)
    :ptype confirmed: bool
    :param recreated_at: mark it recreated from L3 for a lost or damaged file, at this time (:data:`_RECREATED_METADATA`)
    :ptype recreated_at: datetime | None
    :param recreated_partial: beside ``recreated_at``, mark it partial: it may lack records of its commit
        (:data:`_RECREATED_PARTIAL_METADATA`)
    :ptype recreated_partial: bool
    :return: the file's name under ``root`` (:func:`_delta_file_name`)
    :rtype: str
    :raises ValueError: when the table or write id cannot name a file, ``recreated_at`` is naive, or
        ``recreated_partial`` is given without it
    :raises OSError: when the file cannot be written
    """
    table = delta.table(write_id, confirmed=confirmed, recreated_at=recreated_at, recreated_partial=recreated_partial)
    return write_table_file(root, delta.name, write_id, table)


def write_table_file(root: Path, table_name: str, write_id: str, table: Any, *, racing: bool = False) -> str:
    """save a delta file's table (:func:`build_file_table`) under its name: a temporary name, flushed, renamed, the
    directory flushed. Blocking.

    :param root: the delta files' directory
    :ptype root: Path
    :param table_name: the table
    :ptype table_name: str
    :param write_id: the write's unique id
    :ptype write_id: str
    :param table: the file's table
    :ptype table: pyarrow.Table
    :param racing: another process may write the same name at once (an owed file, which two writers can race to
        confirm across a lease's hand-over): the temporary name is this write's own, so neither renames the other's
        half-written bytes. Not for a write's own save, whose temporary name the orphan sweep finds by name
        (:func:`_partial_name`)
    :ptype racing: bool
    :return: the file's name under ``root``
    :rtype: str
    :raises ValueError: when the table or write id cannot name a file
    :raises OSError: when the file cannot be written
    """
    name = _delta_file_name(table_name, write_id)
    final = root / name
    final.parent.mkdir(parents=True, exist_ok=True)
    # a uuid7, as every id in 3tears: unique per write (its random tail), and only this process ever opens the name
    own = f".{os.getpid()}.{uuid.uuid7().hex}" if racing else ""
    partial = final.parent / f".{write_id}{own}{_PARTIAL_SUFFIX}"
    renamed = False
    try:
        with partial.open("wb") as sink:
            write_volume_file(sink, table)
            sink.flush()
            os.fsync(sink.fileno())
        os.replace(partial, final)
        renamed = True
    finally:
        if not renamed:
            # a write that raised leaves nothing under its own name; a process that died leaves this temporary
            # name for the sweep
            partial.unlink(missing_ok=True)
    _fsync_directory(final.parent)
    log.debug(
        "delta file saved before its commit",
        extra={"extra_data": {"table": table_name, "file": name, "rows": table.num_rows}},
    )
    return name


@dataclass(frozen=True, slots=True)
class LoadDelta:
    """the rows a load from files writes, as the caller read them from the same files, and the key prefixes it replaces:
    what lets a table that opts in to delta files be loaded from files (decision 17).

    The store copies the files itself (on the rail the hub's broker fetches them), so no row passes through the
    writing process; the caller reads the same export files and hands their rows here, and the load saves them as the
    delta file each request's commit names, before the request is sent.

    :ivar rows: one entry a file, in the files' order: an Arrow table or record batch of the file's rows, or the path of
        a parquet file pyarrow reads (the export file itself, fetched); the load's constants are added to each
    :ivar replaces: the key prefixes the load replaces, each the leading key columns and their values: every row L3
        holds under them is deleted first, in a transaction of its own whose delta file names them (decision 23)
    :ivar copy_only_prefixes: key prefixes whose rows every copy and the fold drop while L3 keeps them (the owner's
        decision of 2026-12-03: the runs the load's rows make obsolete), each the leading key columns and their values.
        No statement is sent for them. They ride the load's LAST request: its delta file names them as clears applied
        after its rows (the load's own rows under them dropped too: a load holding two runs of one group drops the
        older), and its record names them (``EpochChange.copy_prefixes``) beside the load's reach, only once every
        request before it and its own transactions committed (``SchemaBackedCollection.load_files``)
    :ivar copy_only_scope: for a table keyed without its scope (``TableSchema.delta_scope``), the scope of every row
        under :attr:`copy_only_prefixes`, as ``CallerTransaction.record_copy_only_prefixes(scope=)`` takes it; None for
        none named
    """

    rows: Sequence[Any]
    replaces: Sequence[Mapping[str, Any]] = ()
    copy_only_prefixes: Sequence[Mapping[str, Any]] = ()
    copy_only_scope: Any = None

    @classmethod
    def from_read(
        cls,
        rows: Any,
        file_rows: Sequence[int | None],
        *,
        replaces: Sequence[Mapping[str, Any]] = (),
        copy_only_prefixes: Sequence[Mapping[str, Any]] = (),
        copy_only_scope: Any = None,
    ) -> LoadDelta:
        """the delta of a load whose files the caller read as one table: ``rows`` cut into one table a file by the
        rows each file's manifest counts, in the files' order (the order the load hands them over in).

        One read of a counted export is the common case (a state's files read together, or a part's divisions read in
        turn), and its files' rows are told apart only by their counts: every caller cutting it by hand was the same
        code twice. The cuts are zero-copy slices, so no row is copied until the load saves the delta file on a thread.

        :param rows: the files' rows, read in the files' order, each file's rows together
        :ptype rows: pyarrow.Table
        :param file_rows: the rows each file holds, as its manifest counts them (``LoadFile.rows``), in the same order;
            None for a file the manifest does not count
        :ptype file_rows: Sequence[int | None]
        :param replaces: the key prefixes the load replaces (:attr:`replaces`)
        :ptype replaces: Sequence[Mapping[str, Any]]
        :param copy_only_prefixes: the key prefixes the load drops from the copy only (:attr:`copy_only_prefixes`)
        :ptype copy_only_prefixes: Sequence[Mapping[str, Any]]
        :param copy_only_scope: their scope (:attr:`copy_only_scope`)
        :ptype copy_only_scope: Any
        :return: the delta, one table a file
        :rtype: LoadDelta
        :raises ValueError: when a file's count is unknown or negative, or the counts do not add up to the rows read:
            the cut would hand a file rows that are not its own, and the delta file would not be what L3 loaded
        """
        cut: list[Any] = []
        at = 0
        for index, count in enumerate(file_rows):
            if count is None or count < 0:
                raise ValueError(
                    f"a load's file {index} has no row count ({count!r}), so its rows cannot be told apart"
                )
            cut.append(rows.slice(at, count))
            at += count
        if at != rows.num_rows:
            raise ValueError(f"a load's files count {at} rows, where {rows.num_rows} were read")
        return cls(rows=cut, replaces=replaces, copy_only_prefixes=copy_only_prefixes, copy_only_scope=copy_only_scope)


def _load_delta_rows(given: Sequence[Any], counts: Sequence[int], constants: Mapping[str, Any]) -> Any:
    """one request's rows of a load, as one Arrow table: each file's rows the caller gave (:attr:`LoadDelta.rows`),
    each with the load's constants as columns, checked against the rows the file holds. Blocking: run it on a thread.

    :param given: the request's files' rows, one entry a file
    :ptype given: Sequence[Any]
    :param counts: the rows each file holds (``LoadFile.rows``), in the same order
    :ptype counts: Sequence[int]
    :param constants: column -> the value every row takes for it
    :ptype constants: Mapping[str, Any]
    :return: the rows
    :rtype: pyarrow.Table
    :raises ValueError: when a file's rows given are not as many as it holds: the file would not be what L3 loaded
    :raises ImportError: without pyarrow
    """
    if not _PYARROW:
        raise ImportError("a delta file needs pyarrow: install 3tears[snapshot]")
    tables = []
    for index, (rows, count) in enumerate(zip(given, counts, strict=True)):
        if isinstance(rows, pa.RecordBatch):
            table = pa.Table.from_batches([rows])
        elif isinstance(rows, pa.Table):
            table = rows
        else:
            table = pa_parquet.read_table(os.fspath(rows))
        if table.num_rows != count:
            raise ValueError(
                f"a load's file {index} holds {count} rows and the rows given for its delta file are {table.num_rows}"
            )
        for column, value in constants.items():
            if column not in table.column_names:
                table = table.append_column(column, pa.repeat(value, table.num_rows))
        tables.append(table)
    return pa.concat_tables(tables, promote_options="default") if tables else pa.table({})


#: the most orphans this process holds for a sweep: each is a commit that failed, and a writer's fold sweeps them at
#: its next round, so only a process that saves files and folds none ever reaches it
_OWN_ORPHANS_HELD: Final = 10_000

#: which of this process's capped holds a name was let go from (:class:`_OwnDeltaSaves`), oldest first past its bound,
#: and what that costs: ``orphans`` (no sweep removes the file: it stays on the volume), ``awaiting_record`` (the
#: record that would hand the file to the fold no longer finds it: it stays on the volume), ``landed_nothing`` (no fold
#: takes it to doom: it stays on the volume), ``records_landed_nothing`` (a fold holding the file waiting to be
#: confirmed no longer finds the record that lets it go: every full lists it open until the log's retention passes the
#: table's floor and a recovery runs)
_OwnHold = Literal["orphans", "awaiting_record", "records_landed_nothing", "landed_nothing"]

#: names let go from this process's capped holds past their bound, by hold (:data:`_OwnHold`): each is a file left on
#: the volume, or, for ``records_landed_nothing``, a file a restarted writer may hold open; every one logged
_OWN_LET_GO = counter(
    "delta_files_own_saves_let_go_total",
    description="names this process let go from a capped hold of its delta file saves, past the hold's bound, by "
    "hold: orphans, awaiting_record and landed_nothing leave the file on the volume; records_landed_nothing may leave "
    "a file a restarted writer holds waiting to be confirmed open in every full until a recovery",
    label_names=("held",),
)


def _let_go(held: _OwnHold, names: Sequence[str], bound: int) -> None:
    """log and count the names let go from one of :class:`_OwnDeltaSaves`' capped holds: one WARNING a let-go, its
    names counted, never silent.

    :param held: the hold
    :ptype held: str
    :param names: the names let go, oldest first
    :ptype names: Sequence[str]
    :param bound: the hold's bound
    :ptype bound: int
    :return: nothing
    :rtype: None
    """
    if not names:
        return
    _OWN_LET_GO.labels(held=held).inc(len(names))
    log.warning(
        {
            "orphans": "orphan delta files no sweep reached are let go; their files stay on the volume",
            "awaiting_record": "kept delta files of loads that landed nothing are let go before their records were "
            "heard; their files stay on the volume",
            "records_landed_nothing": "records saying a load landed nothing are let go before a fold read them: a "
            "restarted writer holding such a file waiting to be confirmed keeps it open until a recovery",
            "landed_nothing": "delta files of loads that landed nothing no fold took are let go; their files stay on "
            "the volume",
        }[held],
        extra={"extra_data": {"held": held, "files": list(names[:20]), "count": len(names), "bound": bound}},
    )


class _OwnDeltaSaves:
    """the delta files this process saved before a commit, from the save until the commit settles, and those whose
    commit did not land: the only files the orphan sweep removes (:func:`sweep_orphan_delta_files`).

    Why names, not times: the sweep once removed every file of a folded table's directory saved (by its modification
    time) between the fold's start and the writer's oldest work in flight. That compared the volume's clock (the time
    an NFS server stamps) with the writer's, so a skew between them could take a file of a commit still in flight; and
    it listed every folded table's directory every round. A process knows the names it saved and how each commit
    ended, so the sweep opens only those: no listing, no clock, and never another process's file.

    Called on the event loop only (each save and each commit's end), so no lock. Bounded: a name leaves when its
    commit lands, or once the sweep has removed it; an orphan the sweep never reaches (a process that folds nothing)
    is let go past :data:`_OWN_ORPHANS_HELD`, its file left as any file of a crash is. Every let-go of each capped hold
    is logged and counted (:data:`_OWN_LET_GO`, by hold), never silent.

    :param held: the bound of each capped hold (:data:`_OWN_ORPHANS_HELD`); a test hands in a small one
    :ptype held: int

    A file of a load that landed nothing, kept for its record or written empty as the writer's confirm, is never an
    orphan: it is held for the fold (:meth:`take_landed_nothing`), which deletes it by decision 54's rule, once every
    copy is past its record's epoch. Bounded the same way: taken by the fold at its next drain, the oldest past
    :data:`_OWN_ORPHANS_HELD` let go (its file left on the volume).
    """

    def __init__(self, *, held: int = _OWN_ORPHANS_HELD) -> None:
        #: the bound of each capped hold
        self._held = held
        #: read-only snapshots, each change a new one: never a set another call changes in place
        self._in_flight: frozenset[str] = frozenset()
        self._orphans: tuple[str, ...] = ()
        #: failed load requests' files kept only for a record that names them unconfirmed, whose broker answered that
        #: nothing of the request landed (:meth:`settled`'s ``nothing_landed``), oldest first: an orphan once that
        #: record says so too (:meth:`record_landed_nothing`)
        self._awaiting_record: tuple[str, ...] = ()
        #: files whose record said nothing landed while their request was still in flight here
        self._heard_nothing: frozenset[str] = frozenset()
        #: each (file, epoch) of a record heard here that names the file unconfirmed and says nothing of its load
        #: landed, oldest first, the newest :data:`_OWN_ORPHANS_HELD` kept: what this process's fold lets go of
        #: (:attr:`records_landed_nothing`), whoever saved the file
        self._records_landed_nothing: tuple[tuple[str, str], ...] = ()
        #: each (file, epoch) of a load that landed nothing whose file this process kept for its record or wrote empty
        #: as the writer's confirm, oldest first, the newest :data:`_OWN_ORPHANS_HELD` kept: never the orphan sweep's,
        #: its fold's to delete once every copy is past the epoch (:meth:`take_landed_nothing`, decision 54)
        self._landed_nothing: tuple[tuple[str, str], ...] = ()

    def saving(self, tables: Collection[str], write_id: str) -> list[str]:
        """note the files a write is about to save, one a table: in flight until its commit settles.

        :param tables: the tables
        :ptype tables: Collection[str]
        :param write_id: the write's unique id
        :ptype write_id: str
        :return: the files' names under the root
        :rtype: list[str]
        :raises ValueError: when a table or the write id cannot name a file
        """
        names = [_delta_file_name(table, write_id) for table in tables]
        self._in_flight = self._in_flight | frozenset(names)
        return names

    def settled(self, names: Collection[str], *, landed: bool, nothing_landed: bool = False) -> None:
        """the commit of ``names`` ended: landed, they are named by its records and leave; not, they are orphans.

        A commit whose outcome is unknown (its reply lost) is settled as not landed, as the sweep always took it: a
        record naming a file swept so is the lost-file path's (decision 29), which recreates it. A fold that keeps its
        delta files (:data:`DeltaRetention` ``"keep"``) sweeps only the temporary file, so such a record finds its file.

        A failed load request's file kept for its broker's record (``landed`` True) whose broker answered that nothing
        of it landed (``nothing_landed``: none committed, no COMMIT in doubt) is kept until that record says the same
        (:meth:`record_landed_nothing`), then is its fold's to delete once every copy is past the record's epoch; so
        too once settled when the record was heard first. Never an orphan: a copy older than 0.96.6 still waits for
        that file and reads it once the writer answers. Why (2026-12-03): kept for a record that
        may name it, such a file was never confirmed (a copy asks for such a record once, never waiting), never
        folded, so never deleted. A record that does not say it (a hub whose 3tears records no outcome) leaves the
        file kept, for the writer's confirm from it.

        :param names: the files
        :ptype names: Collection[str]
        :param landed: whether the commit landed (or, failed, whether a record names the file, so it is kept)
        :ptype landed: bool
        :param nothing_landed: whether its broker answered that nothing of it landed
        :ptype nothing_landed: bool
        :return: nothing
        :rtype: None
        """
        gone = frozenset(names)
        self._in_flight = self._in_flight - gone
        heard = self._heard_nothing & gone
        self._heard_nothing = self._heard_nothing - gone
        if landed and nothing_landed:
            awaiting = [name for name in names if name not in heard and name not in self._awaiting_record]
            held = (*self._awaiting_record, *awaiting)
            let_go = held[: max(0, len(held) - self._held)]
            self._awaiting_record = held[len(let_go) :]
            _let_go("awaiting_record", let_go, self._held)
            # heard first: the fold's already (record_landed_nothing), never the orphan sweep's
            return
        if landed:
            return
        # a file whose record said nothing landed while it was in flight is the fold's (record_landed_nothing): a copy
        # older than 0.96.6 may still wait for it, so the bare orphan sweep never takes it
        self.orphaned([name for name in names if name not in heard])

    def record_landed_nothing(self, name: str, *, epoch: str | None = None) -> bool:
        """a record naming ``name`` unconfirmed says nothing of its load landed (none committed, no COMMIT in doubt):
        a file this process kept for that record (:meth:`settled`'s ``nothing_landed``), or one still in flight, is
        its fold's now, to delete once every copy's position is past ``epoch`` (:meth:`take_landed_nothing`; decision
        54's rule, as for any covered file). Never the orphan sweep's: that deletes with no regard for copies, and a
        copy older than 0.96.6 still waits for this file, asks the writer, and reads it once answered; a file swept
        between the answer and its read left that copy holding the load's states until it restarted. No newer record
        needs its rows: a copy of 0.96.6 applies nothing for such a record, and the writer's confirm of it writes the
        file empty, reading nothing of it. Any other file (another process's, or one this process does not hold) is
        left alone. Called on the event loop.

        With ``epoch`` (the record's), the record is kept for this process's fold too
        (:attr:`records_landed_nothing`), whoever saved the file: a writer restarted while the load still ran left the
        file waiting to be confirmed (its walk read the load's intent record as the newest), and a copy only sends one
        ask for such a record, which may reach another writer, so nothing else would ever let it go. With none, a file
        held is let go and stays on the volume: no epoch says when every copy is past it (decision 54: when in doubt,
        keep).

        :param name: the file, under the root
        :ptype name: str
        :param epoch: the record's epoch; None keeps no record for the fold and hands it no file
        :ptype epoch: str | None
        :return: whether this process held the file for the record (kept, or in flight)
        :rtype: bool
        """
        if epoch is not None and (name, epoch) not in self._records_landed_nothing:
            heard = (*self._records_landed_nothing, (name, epoch))
            evicted = heard[: max(0, len(heard) - self._held)]
            self._records_landed_nothing = heard[len(evicted) :]
            _let_go("records_landed_nothing", [file for file, _ in evicted], self._held)
        held = name in self._awaiting_record or name in self._in_flight
        if not held:
            return False
        if name in self._awaiting_record:
            self._awaiting_record = tuple(kept for kept in self._awaiting_record if kept != name)
        else:
            self._heard_nothing = self._heard_nothing | {name}
        if epoch is not None:
            self.wrote_landed_nothing(name, epoch=epoch)
        return True

    def wrote_landed_nothing(self, name: str, *, epoch: str) -> None:
        """``name`` is a file of a load whose record at ``epoch`` says nothing of it landed, held or written here (the
        pod's kept file, :meth:`record_landed_nothing`; the writer's empty confirm, ``delta_recreate``): its fold's to
        delete once every copy is past ``epoch`` (:meth:`take_landed_nothing`), never the orphan sweep's. The oldest
        past :data:`_OWN_ORPHANS_HELD` let go, said: its file stays on the volume, as an orphan no sweep reached does.
        Called on the event loop.

        :param name: the file, under the root
        :ptype name: str
        :param epoch: the record's epoch
        :ptype epoch: str
        :return: nothing
        :rtype: None
        """
        if (name, epoch) in self._landed_nothing:
            return
        held = (*self._landed_nothing, (name, epoch))
        dropped = held[: max(0, len(held) - self._held)]
        self._landed_nothing = held[len(dropped) :]
        _let_go("landed_nothing", [file for file, _ in dropped], self._held)

    def take_landed_nothing(self, tables: Collection[str]) -> tuple[tuple[str, str], ...]:
        """hand a fold each (file, epoch) of :meth:`wrote_landed_nothing` of ``tables``, oldest first, and forget them
        here: the fold dooms each (decision 54), deleting it only once the current and the previous full both cover it
        by its name and every copy's beat, read right before the delete, is past the epoch. A fold that keeps its files
        (``"keep"``) deletes them the same way (Pace's ruling, 2026-12-03: no row of them landed, so they are no
        history; ``DeltaFolds._doom``), and every other file it keeps.

        :param tables: the tables the fold folds
        :ptype tables: Collection[str]
        :return: each file and its record's epoch
        :rtype: tuple[tuple[str, str], ...]
        """
        if not self._landed_nothing:
            return ()
        names = frozenset(tables)
        taken = tuple(item for item in self._landed_nothing if item[0].split("/", 1)[0] in names)
        if taken:
            self._landed_nothing = tuple(item for item in self._landed_nothing if item not in taken)
        return taken

    def orphaned(self, names: Collection[str]) -> None:
        """note ``names`` orphans, for the sweep (files no record needs: a commit that did not land, or a file the
        writer wrote that holds nothing, ``delta_recreate``); the oldest past :data:`_OWN_ORPHANS_HELD` let go, said.

        :param names: the files
        :ptype names: Collection[str]
        :return: nothing
        :rtype: None
        """
        orphans = (*self._orphans, *(name for name in names if name not in self._orphans))
        dropped = orphans[: max(0, len(orphans) - self._held)]
        self._orphans = orphans[len(dropped) :]
        _let_go("orphans", dropped, self._held)

    @property
    def in_flight(self) -> frozenset[str]:
        """the files saved whose commit has not ended: never deleted by anything.

        :return: their names
        :rtype: frozenset[str]
        """
        return self._in_flight

    @property
    def records_landed_nothing(self) -> tuple[tuple[str, str], ...]:
        """each (file, epoch) of a record heard here naming the file unconfirmed and saying nothing of its load landed
        (:meth:`record_landed_nothing`), oldest first: a fold lets go of such a file it holds waiting to be confirmed
        at an older record (``DeltaFolds``).

        :return: the records' files and epochs
        :rtype: tuple[tuple[str, str], ...]
        """
        return self._records_landed_nothing

    @property
    def landed_nothing(self) -> tuple[tuple[str, str], ...]:
        """each (file, epoch) of a load that landed nothing held for a fold (:meth:`wrote_landed_nothing`), oldest
        first.

        :return: the files and their records' epochs
        :rtype: tuple[tuple[str, str], ...]
        """
        return self._landed_nothing

    @property
    def orphans(self) -> tuple[str, ...]:
        """the files saved whose commit did not land, oldest first: the sweep's to remove.

        :return: their names
        :rtype: tuple[str, ...]
        """
        return self._orphans

    def swept(self, names: Collection[str]) -> None:
        """forget orphans the sweep removed (or found gone).

        :param names: the files
        :ptype names: Collection[str]
        :return: nothing
        :rtype: None
        """
        gone = frozenset(names)
        self._orphans = tuple(name for name in self._orphans if name not in gone)


#: this process's own saves (:class:`_OwnDeltaSaves`)
OWN_DELTA_SAVES: Final = _OwnDeltaSaves()


def _partial_name(name: str) -> str:
    """the temporary name a file is written under before its rename (:func:`write_delta_file`), under the root.

    :param name: the file's name under the root
    :ptype name: str
    :return: its temporary name
    :rtype: str
    """
    table, _, file = name.partition("/")
    return f"{table}/.{file.removesuffix(_SUFFIX)}{_PARTIAL_SUFFIX}"


def sweep_orphan_delta_files(
    root: Path, *, orphans: Collection[str], named: Collection[str], retention: DeltaRetention
) -> list[str]:
    """remove the temporary file of each of ``orphans`` (files this process saved whose commit did not land,
    :class:`_OwnDeltaSaves`), left when its write died before its rename; and, when ``retention`` is ``"delete"``, each
    orphan itself that ``named`` (every file a committed record or a full in use names) does not hold. Blocking.

    Kept (``"keep"``, decision 51), an orphan's delta file stays: a commit whose reply was lost is settled as not landed
    yet may have landed, and a record naming its file must find it. The temporary file goes in either mode: the commit
    has ended, so its save is over, and no record or manifest names a temporary name.

    Each is opened by its name: no directory is listed and no file's time read, so the sweep cannot take a file of
    work still in flight, this process's or another's.

    :param root: the delta files' directory
    :ptype root: Path
    :param orphans: the files to sweep, relative to ``root``
    :ptype orphans: Collection[str]
    :param named: every file name a committed record or a full in use names: never removed
    :ptype named: Collection[str]
    :param retention: ``"keep"``: only temporary files are removed; ``"delete"``: the orphans too
    :ptype retention: DeltaRetention
    :return: the orphans handled (removed, or already gone), relative to ``root``: forget them
    :rtype: list[str]
    """
    handled: list[str] = []
    removed = 0
    for name in orphans:
        if name in named:
            handled.append(name)  # named after all: no orphan
            continue
        paths = (root / name, root / _partial_name(name)) if retention == "delete" else (root / _partial_name(name),)
        for path in paths:
            try:
                path.unlink()
                removed += 1
            except FileNotFoundError:  # NOSILENT: gone already (never renamed, or removed before): nothing to do
                pass
        handled.append(name)
    if removed:
        log.info(
            "orphan delta files swept",
            extra={"extra_data": {"files": removed, "retention": retention, "first": handled[0] if handled else None}},
        )
    return handled
