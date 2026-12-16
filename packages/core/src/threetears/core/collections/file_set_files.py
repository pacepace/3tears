"""a file set's files on the shared volume, and the merges that make them: the blocking half of
:mod:`~threetears.core.collections.file_sets`, run in its worker process.

**What a file set is.** The files a browser keeps one cut of one set current from (``design-frontend-full-and-delta-
loads.md``, "The files"; the reports pod passes a report as the set and a state's code, or ``whole``, as the cut): a
**full** (every row at one version), a **delta** at every version (that version's changes), and **bundles** (a group of
``fan_out`` deltas merged; with two levels, a group of ``fan_out`` bundles merged again). A browser at a version fetches
the bundles and deltas after it; one further behind than the newest full takes the full. A cut may also have a **first
view** at a version (``first``, ``from`` equal to ``to``): the rows of a page's default view, which the page paints from
while the full arrives. Its tables are the caller's own, not the set's declared ones, and nothing merges it; it is
written only for the live version, after that version's own files.

**The format is the browser's** (SDK ``web-report/src/localData``: ``catchUp.ts`` reads it, ``merge.ts`` merges it).
Plain Arrow IPC **streams**, uncompressed (the wire compresses), one stream per table laid end to end, each stream's
schema metadata naming its table under ``table``; tables in name order. A delta and a bundle carry a non-null boolean
:data:`DELETED_COLUMN` (true: the row's key is deleted, every other column null) and only the tables they change; a
full carries every table and never the column, and so does a first view (its tables the caller's, rows as given).
``most_recent_ind`` is the browser's to derive, never written. This is
not the pods' own delta-file format (:mod:`~threetears.core.collections.delta_files`: an IPC *file* closed by a
checksum trailer, with 3tears' own metadata): a browser reads neither the trailer nor a file footer, so these files
share the volume, its root and its write discipline, not its bytes.

**Each file's gzip is stored beside it, made once.** ``<from>-<to>.arrow.gz`` holds the plain file gzipped, written in
the same worker job, once, the same way (temporary name, flushed, linked). A server sends it as is with
``Content-Encoding: gzip`` and does no compression of its own: gzipping a 49 MB full when it is asked for took 9 s at
level 9 and 1.45 s at level 6, against a serving budget of 165 ms, and serving a file may cost the back end one file
read, nothing more. The plain file stays: merges read it. The gzip is deterministic (fixed level, header ``mtime`` 0,
no name), so two writers of one version make the same bytes and the edge holds one copy. :func:`file_set_gzip_path`
names it, so no server builds the path by hand. Every file written from this version of the module on has its gzip;
a cut written before gzips were stored has none beside its files (its records' entries carry no ``gzip_bytes``), and
this module never makes one after the fact. What a server does with a file that has no gzip is the server's choice.

**How rows merge** (``merge.ts``, which this matches row for row). Every table names its key columns, sequence ones too.
A newer file's row replaces the row with its key; a key the base lacks is added; a delete marker removes its key's row
when _applied to a full and stays a marker when two deltas combine, so a bundle still deletes. Of one key's rows in one
input, the last is the newest. A rewritten old row of sequence data (a race call rewriting ``winner`` on an earlier
snapshot) is a row whose key the base holds, so it replaces that row where it stands. The only difference between the
kinds is order: a sequence's rows are written in its order column's order, a newest-value table's in its key's.

**A cleared prefix: every key starting with these values is gone.** A version may say, per table, that every row whose
key starts with given values (the key's first ``k`` columns, ``k`` from one to the whole key; ``arrow_keys``'
``checked_prefixes`` form, one prefix a row) is deleted: a change that removed a key range whose keys are no longer in
the writer's copy, so it cannot list them as delete markers. It is written as one small stream per prefix width before
the table's rows stream, ``{table: <name>, clears: "true"}`` in its schema metadata, its columns the key's first ``k``
columns typed as declared, one prefix a row, sorted, each once (:data:`_CLEARS_METADATA`). The empty prefix (no
column: every row of the table, a reset whose rows written after it follow in the same version) is a stream of the
key's columns and no row, ``{table, clears: "all"}`` (:data:`_CLEARS_ALL`), and is then the table's only clear. The file's
rows stream is unchanged. **A file's clears apply before its rows**, whatever their order in the file: a reader first
drops every held row of the table under a prefix, then applies the rows and markers as ever (``merge.ts``'
``applyChange``). Within one version the order is clears, then deletes, then upserts: a key the version both deletes
and writes is written (its marker is not written, :func:`_delta_rows`). Folding two
files (a bundle, a rebuilt full) keeps that meaning: the newer file's clears remove the older's rows and markers under
them, the newer rows go over what is left, and the fold carries both files' clears (:func:`_folded`), so a bundle
applied over a copy that already holds part of it still lands on the same rows. A clear costs the reader one walk of
the table it names (each held row's leading key columns looked up once per prefix width); other tables are not read.

**A file with clears is listed under a marked kind, so a reader that does not know clears refuses it.** A delta,
bundle or second-level bundle carrying any clear is ``md``, ``mb1`` or ``mb2`` (:data:`_MARKED`), not ``d``, ``b1``,
``b2``. Why: a reader from before clears would read the clears stream as the table (or skip it) and show rows that are
gone. The SDK's ``files.ts`` refuses a listing with a kind it does not know, the whole cut (``reportFiles`` answers
null, and the page stays on the rows it is served), and a ``live.json`` or record naming a marked file is written as
format :data:`_MARKED_FORMAT`, which a 3tears writer from before clears refuses to read (``_read_json``), instead of
bundling past the marked file. A chain with no clear is written exactly as before (format 1, the same bytes), and once
a newer full is live the chain names no marked file and is format 1 again. A marked file is otherwise a delta of its
level: it bundles, covers and counts toward the next full as its unmarked kind does (:data:`_LEVELS`).

**Built by merging, never by re-querying.** A bundle is its deltas _combined; a new full is the previous full with the
deltas since _combined and _applied, all read off the volume and merged in memory here, in the worker process. No
database is read. :func:`read_live_merged` answers the rows a reader holds after loading a cut's live chain by the same
code path, for a check or a test (whole-cut work, in a worker process).

**Names, written once, every version kept.** Under the delta files' root (:func:`~threetears.core.collections.
delta_files.delta_files_root`), in ``.file-sets/<set>/<cut>/`` (a dot name, so no table's directory of the pods' delta
files is ever it; a set named by a path, ``<s1>/<s2>/<s3>``, nests each further segment under ``.sets``:
``.file-sets/<s1>/.sets/<s2>/.sets/<s3>/<cut>/``, :func:`file_set_dir`): ``<kind>/<from>-<to>.arrow`` for each file, ``versions/<version>.json`` for each version's record (the
files it wrote, and the live chain at it; its gzip ``versions/<version>.json.gz`` beside it, stored once as the record
is written, so a server sends a version's record as one file that never changes: the record as stored, without the
version's first view; a record written before its gzip was stored has none, and none is made for it after the fact),
``firsts/<version>.json`` for a version's first view (its entry, written once
after the version's record, which is never rewritten), ``times/<first>-<last>.json`` for each filled block of the time
index (below), and ``live.json`` (the newest record's live chain, and the time index). A record and
the live chain are answered with the version's first view folded in (:func:`read_version_record`,
:func:`read_live_record`): the record's ``written`` and live ``files`` end with it, and the live chain names it while
its version is live. A version that wrote none is answered with the first view its chain carries (below) at the end of
its live ``files``, and not in ``written``. A file or a record is
written under a temporary name, flushed, then hard-linked to its name, which fails when the name is taken: a second
writer of the same version finds every name taken and stops, leaving one copy. No writer deletes a file or a record:
a newer full is written beside the old one, and only ``live.json`` moves (renamed whole over the old, so a reader sees
one or the other: stale is fine, missing is never). Older files are the history a browser scrolls back through.

**A first view carried** (2026-12-08; the owner's rule: stale is fine, missing is not, and no path may publish less
than before). The live chain lists the newest first view written at or before its version, so a version that writes
none never leaves a page with nothing to paint. As a version's record is written, its live chain names, under
:data:`_CARRIED_FIRST` (not in ``files``), the first view of the version before: that version's own
(``firsts/<v>.json``, read by name), else the one its chain carried in turn, the same entry (``kind``, ``from``,
``to``, ``name``, ``bytes``, ``gzip_bytes``, ``reached``) as written. It is decided there, once, from the ``live.json``
the writer read already: no listing, no other record, no clock. A version's own first view, once written, replaces the
carried one in its answers, and the next version's record carries it on. A reset's full carries too (stale until the
caller writes the version's own). An answer folds the carried entry in last in the live ``files`` (its ``to`` older
than the chain's version; a reader paints it as the older view it is until the full replaces it) and never lists the
key itself. A first view written for a version already overtaken is named by its own record only, not carried: the next
version's writer found none there. **The name always points at a file there**: no writer deletes a file (below), so a
carried first view's file stays as long as any chain names it; the one deletion, :func:`remove_cut`, takes the cut's
whole directory, ``live.json`` with it, so the cut's next full starts with nothing to carry. Expand/contract: a chain
written before (no :data:`_CARRIED_FIRST`) reads as it did, with no first view unless its version wrote one; a writer
from before ignores the key and writes chains without it, which read the same way; a browser from before takes a first
view only at the chain's version, so it ignores a carried one.

**A cut brought from elsewhere, read, or removed.** :func:`import_file_set_part` brings a cut's files built elsewhere
onto the volume piece by piece under the writer's own names, each written once (staged by digest, checked, linked as
a writer links), a record or ``live.json`` only once every file it names is there, and never over a name taken.
:func:`read_file_set_full` reads one full by its name, :func:`read_file_set_first` one first view by its.
:func:`read_live_group` reads a cut's live group of a table each write holds whole, from the newest listed file that
holds it, one stream: what a step that updates a cut's derived group from the last one reads after a restart or on
another replica, where nothing it held is there. :func:`remove_cut` is the one deletion: an operator's step that
removes a cut whose listing records no source position, renamed aside whole and then deleted, and refuses one whose
listing records positions.

**Each version's time.** A full and a version are written with the time of their data (:func:`file_set_time`), which
their record and the live chain carry as an ISO-8601 UTC string under :data:`DATA_TIME_KEY`
(``2026-11-03T23:01:00.000000Z``: fixed width, so the strings sort as the times do). A record written before times
were recorded has no such key and is treated as having no time.

**Where a set stands, per source.** A caller whose rows come from sources that each move on their own (the reports
pod: a pipeline's tables, each at ``{incarnation}:{N}``) gives each version the positions it starts from and reaches
(:class:`FileSetPositions`, under :data:`_START_KEY` and :data:`_REACHED_KEY`): on the file's entry, the version's record
and its live chain, so ``live.json`` names the newest ``reached``. They are written in the same JSON, in the same
steps, as the files' listing (record written once, then ``live.json`` renamed whole), so a write that fails or is
cancelled before its record lists no positions, and a reader finds where a set stands from ``live.json`` alone
(:func:`read_live_positions`), opening no data file. 3tears never reads into a position. They change no data file's
bytes. A listing written without them reads as "not recorded".

**The time index: a chosen time's files with no back end work.** Each version, as ``live.json`` moves to it, is added
to the cut's time index, ``{version, data_time}``, oldest first. The index's entries go in blocks of
:data:`_TIMES_BLOCK` versions: while a block is open its entries ride in ``live.json`` under ``times.open``; when it
fills it is written once, ``times/<first>-<last>.json`` (``{format, versions: [{version, data_time}, ...]}``, its
gzip beside it as every served file's), never changed again, and named in ``live.json`` under ``times.blocks``
(``{kind: "times", from, to, name, bytes, gzip_bytes, earliest}``, ``earliest`` the least time in it). A reset's new
full is one more version in it, so the blocks carry on across it. :func:`read_live_record` gives the index with
``with_times``, and ``file_sets.live_files`` shapes it for a reader. A reader finds the version live at a time
``t`` (the newest whose time is at or before ``t``) as: the newest open entry at or before ``t``; else the newest
block whose ``earliest`` is at or before ``t``, fetched, and its newest entry at or before ``t``; else none. Then
that version's record, ``versions/<v>.json``, names the chain live at it. At most two fetches, both of files that
never change, and nothing listed or computed by a server. :func:`read_record_at` answers the same by reading the
records, for tooling. A cut whose ``live.json`` was written before the index was kept starts its index at its next
version; its earlier versions are not in it.

**A write answers the index it left.** Every write job's answer (a full's, a version's, a first view's) carries the
cut's time index under ``times`` exactly as ``live.json`` holds it once the job ends: the index the job wrote there, or,
when it moved nothing (a version already overtaken, a first view), the one it read there. It is made from what the job
already has in hand, never by reading ``live.json`` back or listing anything, so a caller that hands a cut's chain on
(the reports pod's index) has the index with it and never reads ``live.json`` after a write. Only the answer carries
it: no record holds it, and a record read back has none.

**A file's definition, recorded; a cut written under another is rebuilt whole, never patched** (the owner's ruling,
2026-12-10, after a dev pass where a consumer's table gained columns: every version kept appending deltas of the new
columns onto the old full, and each full rebuilt by merge read the whole old full and failed its cast, 252 cuts in
one pass, each leaving its saved delta unlisted). Each file's entry carries the definition it was written under,
:data:`_DEFINED_KEY`: per table it holds, a 16-hex digest of its declared columns' names and types
(:func:`_columns_digest`); a full lists every table the set declared. A version's write compares the declared
definition with the live chain's entries, in the ``live.json`` it read already (:func:`_fitted`): a table declared
with other columns than a file holds, or one the full does not hold, refuses the version before any file is saved
(:class:`FileSetRedefinedError`); the live files stay served, stale, until the caller writes the cut's full at a
version above the live one, which records the new definition. Nothing compares at a read, nothing is timed or polled,
and the cost for an unchanged definition is a compare of a few digests a listed file (no file opened). An entry
listed before the field (an older writer's) is read once from its own streams' schemas and the next chain carries
the answer. **Rolling upgrade**: the field is one more key in an entry, which a writer or reader from before it never
reads and a writer from before carries on unchanged in the chain it copies; such a writer's own new entries lack it
and are read once by the next writer that knows it (so the same definition across a code rollout rebuilds nothing,
while an older definition's delta in the chain makes the next new writer ask for the cut whole).

**A file's key is part of its definition** (the owner's ruling, 2026-12-11 06:06Z: a change to a file's key, reordered
or a key column gained, is a definition change, rebuilt whole like a column change; before it the cut was refused
loudly and stayed stale until a person acted). The digest an entry records holds the table's key columns, in key
order, with its columns (:func:`_definition_digest`), so a cut whose declared key changed is unfit as one whose
columns changed is, and takes the same road: refused before anything is saved, rebuilt whole by the caller, its old
files served until the new full lands. **Its form is versioned**: a keyed digest starts :data:`_KEYED_FORM`; a digest
without it is the columns-only form recorded before (16 hex characters) and is compared in that form
(:func:`_fits`), against the declared columns alone. Why: every entry listed before this carries the columns-only
form, and comparing it in the keyed one would rebuild every cut of every set at the first version after the roll for
no change of definition. Such an entry says nothing of its key, so a key changed in the same roll as this code is not
seen on a file written before it (its columns still are); every file written after records its key. An entry with no
definition recorded at all is read from its streams, which hold no key either, and is recorded in the columns-only
form likewise.

**A full at a version already listed is a full of it, or refused.** A full asked at a version whose record is listed
is answered with that record (found) only when the record is a full job's (it wrote that version's full alone) under the same definition (a
retried write, or another replica's full of the version, whose positions the answer says and a claim judges);
otherwise (a version's changes, its full rebuilt by merge or not, or a full of another definition) it is refused, :class:`VersionListedOtherwiseError`
(a :class:`VersionOvertakenError`), naming both positions, nothing written and nothing deleted.
"""

from __future__ import annotations

import contextlib
import dataclasses
import gzip
import hashlib
import json
import os
import re
import shutil
import uuid
from collections.abc import Callable, Iterable, Iterator, Mapping, Sequence
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from pathlib import Path
from typing import Any, Final, Literal

from threetears.core.collections.delta_files import DeltaFileUnreadableError
from threetears.core.shared_arrow import HandedTables, SegmentTables
from threetears.core.utils.atomic_write import atomic_write_sync
from threetears.interfaces.errors import PicklesWhole
from threetears.observe import get_logger

try:
    import numpy as np
    import pyarrow as pa
    import pyarrow.compute as pc
    import pyarrow.ipc as pa_ipc

    from threetears.core.arrow_keys import checked_prefixes, distinct_keys, last_rows, rows_named, rows_not_named

    _PYARROW = True
except ImportError:  # NOSILENT: the arrow extra is optional; a file set refuses without it, saying so
    _PYARROW = False

__all__ = [
    "ALREADY_EXISTED_KEY",
    "DATA_TIME_KEY",
    "DELETED_COLUMN",
    "FILE_SET_KINDS",
    "FileSetRedefinedError",
    "WRITTEN_BYTES_KEY",
    "WRITTEN_GZIP_BYTES_KEY",
    "FileSetGroups",
    "FileSetPositions",
    "FullSchemaUnfitError",
    "LentRows",
    "ListedDefinitions",
    "LiveGroup",
    "LiveGroupMissingError",
    "LiveGroupUnfitError",
    "MergeKind",
    "PositionPairs",
    "TablePlan",
    "VersionOvertakenError",
    "file_set_dir",
    "file_set_gzip_path",
    "file_set_time",
    "import_file_set_part",
    "listing_unfit",
    "read_file_set_first",
    "read_file_set_full",
    "read_file_set_groups",
    "read_live_positions",
    "read_live_full_schemas",
    "read_live_record",
    "read_live_group",
    "read_live_merged",
    "read_live_merged_listed",
    "read_record_at",
    "read_version_record",
    "remove_cut",
    "write_file_set_first_job",
    "write_file_set_full_job",
    "write_file_set_version_job",
    "written_totals",
]

log = get_logger(__name__)

#: the column a delta and a bundle mark a deleted key with (``merge.ts``' ``DELETE_MARKER``)
DELETED_COLUMN: Final = "_deleted"
#: the key a version's record and its live chain carry the time of its data under, an ISO-8601 UTC string
#: (:func:`file_set_time`); absent from a record written before times were recorded
DATA_TIME_KEY: Final = "data_time"
#: the key a write job's answer carries ``true`` under when the call found its version's record (or first view's
#: record) already written by another writer and wrote none itself; absent when the call wrote it. Why (owner's ruling
#: 2026-12-04): a replica that finished exactly the same version between a caller's read of the live record and its
#: own write was answered indistinguishably from a write, so the caller counted a file it did not write as written.
#: It describes the call, not the record: added to the answer only (:func:`_answer`), never to a stored record or
#: ``live.json``, whose bytes are the same either way.
ALREADY_EXISTED_KEY: Final = "already_existed"
#: the keys a write job's answer carries the total ``bytes`` and total ``gzip_bytes`` of its record's ``written``
#: under (:func:`written_totals`), summed once in the worker as the answer is made. Why (2026-12-06): a caller tallying
#: what a write wrote summed the entries' sizes itself, a Python walk of file records in the serving process. Like
#: :data:`ALREADY_EXISTED_KEY` they are the answer's only, never in a stored record or ``live.json``; an answer or
#: record without them (one read back, or a worker from before them) is summed when decoded.
WRITTEN_BYTES_KEY: Final = "written_bytes"
WRITTEN_GZIP_BYTES_KEY: Final = "written_gzip_bytes"
#: the key a file's entry, a version's record and its live chain carry the source positions the file (or version)
#: starts from under: source name -> the caller's opaque position (:class:`FileSetPositions`); a delta's and a
#: bundle's only, never a full's or a first view's; absent when the caller gave none or wrote before positions were
_START_KEY: Final = "start"
#: the key they carry the source positions the file (or version) reaches under, the same shape; absent likewise
_REACHED_KEY: Final = "reached"
#: the key a file's entry, a version's record and its live chain carry the caller's data version under: the version of
#: the data its rows were read at (an int), apart from the version number the files are listed at. Absent when the
#: caller gave none or wrote before it was recorded (:attr:`FileSetPositions.data_version` None).
#:
#: WHY apart from the positions (owner-approved, cobalt dev 2026-12-16): a position is a writer's resume place in its
#: log and can move with no data change, so a check holding a cut's files to a copy by positions judged three reports
#: rebuilt by hand overnight (51, 52 and 52 cuts, at fresh numbers 30186-30188, read from a copy holding data version
#: 30151) as "files ahead" for good: one table's mark had moved past what the files recorded with no commit. The data
#: version is the data's own identity, so files read at the copy's data version are its data whatever their number
_DATA_VERSION_KEY: Final = "data_version"
#: the key a file's entry carries the definition it was written under: table -> a digest of the table's declared
#: columns, names and types in order, and its key columns in key order (:func:`_definition_digest`; an entry from
#: before the key was recorded holds the columns-only form, :func:`_columns_digest`), for every table the file holds
#: (a full: every table the set declared; a delta or bundle: the tables it changes). The module's "A file's
#: definition, recorded" and "A file's key is part of its definition"
_DEFINED_KEY: Final = "defined"
#: what a digest holding the key starts with (:func:`_definition_digest`): its form, so a record from before the key
#: was recorded (no prefix, the columns-only form) is compared in its own form (:func:`_fits`). A later change of what
#: the digest holds takes the next form's prefix and compares this one's as this one
_KEYED_FORM: Final = "k1:"
#: hex characters of a table's columns digest kept: 64 bits. Why: it tells one definition from the next of the same
#: table, never from an adversary's, so a collision needs two declarations of one table 2**32 deploys apart; at about
#: 30 bytes a table an entry it keeps ``live.json`` (every reader's fetch) small: a 10-table full adds about 300 bytes
_DIGEST_HEX: Final = 16
#: the column the browser derives and a file never carries (``merge.ts``' ``MOST_RECENT``)
_MOST_RECENT: Final = "most_recent_ind"
#: the schema metadata key a stream names its table under (``catchUp.ts``' ``TABLE_METADATA``)
_TABLE_METADATA: Final = "table"
#: the directory under the delta files' root every file set lives in
_FILE_SETS_DIR: Final = ".file-sets"
#: a cut's name, and each segment of a set's, as it may become a directory: one plain path segment (``fullmatch``d, so
#: not even a trailing newline gets in)
_NAME: Final = re.compile(r"[A-Za-z0-9_-]+")
#: the most segments a set's name has (reports: a category, a report set within it, a report, and one to spare)
_SET_DEPTH: Final = 4
#: the directory between one segment of a set's name and the next. A dot name, which no segment or cut can be, so a
#: name's later segment is never read as a shorter name's cut, nor a cut as a segment (:func:`file_set_dir`)
_NESTED: Final = ".sets"
_SUFFIX: Final = ".arrow"
#: a file's stored gzip, beside it: ``<from>-<to>.arrow.gz``
_GZIP_SUFFIX: Final = ".gz"
#: the gzip level every stored gzip is made at. Fixed, so every writer of a version makes the same bytes; changing it
#: changes only files written after the change (each is written once and never rewritten).
#:
#: Measured 2026-12-02 on this machine (zlib 1.2.12, ``gzip.compress``, best of 3), on the speed tests' wide table
#: (``test_file_sets._wide``: random floats and 40-bit ints, the least compressible case) and on a results-like
#: table (vote counts under 50,000, 4-digit percentages, low-cardinality flags and names), each as one IPC stream:
#:
#: =====  ==================  ===================  ==================  ===================
#: level  wide 1.8 MB delta   wide 13 MB full      results 1.8 MB      results 13 MB
#: =====  ==================  ===================  ==================  ===================
#: 1      1.12 MB, 25 ms      8.02 MB, 165 ms      0.49 MB, 8 ms       3.39 MB, 58 ms
#: 3      1.13 MB, 29 ms      8.06 MB, 212 ms      0.47 MB, 14 ms      3.26 MB, 106 ms
#: 5      1.12 MB, 38 ms      8.00 MB, 274 ms      0.44 MB, 22 ms      3.07 MB, 172 ms
#: 6      1.12 MB, 56-61 ms   7.98 MB, 397-455 ms  0.44 MB, 48 ms      3.03 MB, 344 ms
#: 7      1.12 MB, 69 ms      7.96 MB, 500 ms      0.43 MB, 66 ms      3.01 MB, 476 ms
#: 8      1.12 MB, 137 ms     7.96 MB, 1001 ms     0.43 MB, 187 ms     2.98 MB, 1384 ms
#: 9      1.11 MB, 395 ms     7.96 MB, 2892 ms     0.43 MB, 511 ms     2.97 MB, 3657 ms
#: =====  ==================  ===================  ==================  ===================
#:
#: Why 7: the smallest output that fits the budgets every time. They are the speed tests': a 1.8 MB delta written in
#: 1 s, a 13 MB full rebuilt by merge in 2 s, gzips included (the rebuild's version gzips its delta and the full). The
#: gzip is nearly all of a job: on the speed tests' tables the whole job, hand-off to record, took 5-6 ms (delta) and
#: 29-30 ms (rebuild) with no gzip, 60 ms and 481-495 ms at level 6, 72-76 ms and 583-585 ms at 7. 9 alone breaks the
#: full's budget; 8 puts the rebuild at 1.2-1.6 s here, which the pool's slower runners (about 1.5x) take past 2 s; 7
#: leaves the rebuild under a third of its budget. Below 7 each level gives back 0.3-12% of size to save time the
#: budgets do not need. Size is what a browser waits on and the edge holds; the time is the worker's, off the serving
#: path. Scale: the 49 MB full measured in serving took 1.45 s to gzip at 6, so about 1.9 s at 7, in the worker.
_GZIP_LEVEL: Final = 7
#: the lead a delta's, bundle's or second-level bundle's kind takes when the file carries a cleared prefix: ``md``,
#: ``mb1``, ``mb2`` (the module's "A file with clears is listed under a marked kind")
_MARKED: Final = "m"
#: each delta kind's level: a single's 0, a bundle's 1, a second-level bundle's 2, marked or not
_LEVELS: Final = {"d": 0, "md": 0, "b1": 1, "mb1": 1, "b2": 2, "mb2": 2}
#: every kind a file set's file may be, each a directory of its cut: what a server of the files may serve, and the
#: SDK ``files.ts``' ``FileKind``
FILE_SET_KINDS: Final = frozenset({"full", "first", *_LEVELS})
#: a file's kind as it may become a directory, and a version as it may become a name
_KINDS: Final = FILE_SET_KINDS
#: the schema metadata key (and its value) a stream of a table's cleared key prefixes carries beside ``table``
_CLEARS_METADATA: Final = "clears"
_CLEARS_VALUE: Final = "true"
#: the value it carries on the empty prefix's stream (the key's columns, no row): every row of the table is cleared.
#: Its own word, so a reader never infers "every row" from a stream's shape
_CLEARS_ALL: Final = "all"
#: a time block's kind and directory: ``times/<first>-<last>.json`` (:func:`_saved_times`)
_TIMES: Final = "times"
_JSON_SUFFIX: Final = ".json"
#: the versions a time block holds. Fixed: every filled block holds exactly this many, so a block's name says where it
#: starts and ends, and changing it changes only blocks filled after the change (each is written once).
#:
#: Why 128: two costs pull against each other. Every block a cut has filled is named in ``live.json`` and so in every
#: index a server builds from it (about 170 bytes an entry in :func:`~threetears.core.collections.file_sets.
#: live_files`' shape, path included), and the open block's entries ride there too (about 60 bytes each, half a block
#: on average). For a night of V versions that is about ``170 * V / N + 60 * N / 2`` bytes per cut, least near
#: ``N = sqrt(170 * V / 30)``: 168 for V = 5,000, 130 for 3,000. At 128 a 5,000-version night names 39 blocks and
#: holds at most 127 open entries, about 6.6 + 3.8 KB per cut on average (7.6 KB open at worst), within 10% of the
#: least either way of V; one block is about 8 KB of JSON and about 1-2 KB as its gzip, a single small fetch. 64 would
#: double the names (13 KB a cut at 5,000), 256 double the open entries (up to 15 KB) for no fewer fetches: a time
#: is found in one block's fetch at any size.
_TIMES_BLOCK: Final = 128
_VERSION: Final = re.compile(r"^[0-9]+$")
_PARTIAL: Final = ".partial"
_VERSIONS: Final = "versions"
#: each version's first view's record: ``firsts/<version>.json``
_FIRSTS: Final = "firsts"
#: the key a stored live chain (a version's record's ``live``, and ``live.json``'s) names the first view it carries
#: under: the entry of the newest first view written before its version, as the version's writer found it (the
#: module's "A first view carried"). Kept out of ``files``, so a chain built from it never lists it as a file
_CARRIED_FIRST: Final = "carried_first"
#: a time as a record holds it: fixed width, so the strings sort as the times do
_TIME_FORMAT: Final = "%Y-%m-%dT%H:%M:%S.%fZ"
_LIVE: Final = "live.json"
#: a record's format, in each record and ``live.json``
_RECORD_FORMAT: Final = 1
#: the format of a record or ``live.json`` whose live chain names a marked file (a cleared prefix): a writer from
#: before clears refuses it, never bundling or covering past a file it cannot read. Every other is format 1, as ever
_MARKED_FORMAT: Final = 2
_READ_FORMATS: Final = frozenset({_RECORD_FORMAT, _MARKED_FORMAT})

#: how a table's files merge (``merge.ts``' ``MergeKind``)
MergeKind = Literal["newest", "sequence"]
#: a table as it crosses to the worker: name, key columns, merge kind, order column (None for newest), and its
#: declared schema as IPC bytes
TablePlan = tuple[str, tuple[str, ...], str, str | None, bytes]
#: rows lent from claimed worker results, as they cross to the worker: per result, its store's directory, its slot,
#: and each ``(name the job knows the rows by, the table's name in the result)``
#: (:class:`~threetears.core.shared_arrow.SegmentTables`; :class:`~threetears.core.collections.file_sets.SegmentRows`)
LentRows = tuple[tuple[str, str, tuple[tuple[str, str], ...]], ...]
#: source positions as they cross to the worker: ``(source, position)`` pairs, sorted by source
#: (:func:`~threetears.core.collections.file_sets.FileSetWriter.write_version`'s ``start`` and ``reached``)
PositionPairs = tuple[tuple[str, str], ...]
#: the definitions a live chain's entries record, as its listing lists them (:attr:`FileSetPositions.defined`): per
#: listed file, in chain order, its kind and its ``(table, digest)`` pairs (:data:`_DEFINED_KEY`), or None for an entry
#: that records none (an older writer's). Tuples, so a standing holding it stays hashable
ListedDefinitions = tuple[tuple[str, tuple[tuple[str, str], ...] | None], ...]


@dataclass(frozen=True, slots=True)
class FileSetPositions:
    """the source positions a file, a version or a live chain covers, as its listing records them: per source (the
    caller's name, e.g. a pipeline's table), the opaque position it starts from and the one it reaches. 3tears never
    reads into them: a position is the caller's text (reports: ``{incarnation}:{N}``), stored and answered as given.

    **Why per file, beside the version number.** A cut's version is one number, but the caller's sources each move on
    their own clock, so "where this set stands" is one position per source; recorded with the files, in the same
    atomic step that lists them, any pod reads where a set stands from its listing alone and carries on from there.
    Nothing about it is held in a pod's memory.

    :ivar start: source -> the position the file starts from (a delta's or bundle's; None for a full, a first view,
        or when not recorded)
    :ivar reached: source -> the position it reaches; None when not recorded (given no positions, or written before
        positions were recorded)
    :ivar version: the live version these positions were read at, set by :func:`read_live_positions` alone (None from
        a file's entry or a record). Not part of what the positions ARE, so not compared: two reads naming the same
        positions are equal whatever versions they were read at. It is carried so a claim that reads where a cut
        stands knows, from the same one read of ``live.json``, which version to announce as landed
        (``cut_claims.CutClaims(landed=)``)
    :ivar defined: the definitions the live chain's entries record (:data:`ListedDefinitions`), set by
        :func:`read_live_positions` alone, from the same one read; not compared, as :attr:`version`. It is carried so
        a pass tells a cut written under another definition before it reads that cut's keys (:func:`listing_unfit`)
    :ivar data_version: the caller's version of the data the rows were read at (:data:`_DATA_VERSION_KEY`), as the
        entry, record or chain lists it; None when not recorded (given none, or written before it was recorded). Not
        a position, so not compared, as :attr:`version`. It is carried so a check holds a cut's files to a copy by the
        data they hold, not by the number they are listed at (a rebuild's number names no data) nor by positions
        (which move with no data change)
    """

    start: Mapping[str, str] | None = None
    reached: Mapping[str, str] | None = None
    version: int | None = dataclasses.field(default=None, compare=False)
    defined: ListedDefinitions = dataclasses.field(default=(), compare=False)
    data_version: int | None = dataclasses.field(default=None, compare=False)

    @property
    def recorded(self) -> bool:
        """whether the listing records where it reaches (False for one written without positions)."""
        return self.reached is not None

    @classmethod
    def of(cls, held: Mapping[str, Any]) -> FileSetPositions:
        """the positions a file's entry, a version's record or a live chain carries, typed; a listing written before
        positions were recorded (or without them) gives both None, never an error; one written before the data version
        was recorded gives :attr:`data_version` None likewise. Reads nothing.

        :param held: the entry, record or chain (``read_live_record``'s answer, a record's ``written`` entry, ...)
        :ptype held: Mapping[str, Any]
        :return: the positions
        :rtype: FileSetPositions
        """
        start = held.get(_START_KEY)
        reached = held.get(_REACHED_KEY)
        data_version = held.get(_DATA_VERSION_KEY)
        return cls(
            start=None if start is None else {str(k): str(v) for k, v in start.items()},
            reached=None if reached is None else {str(k): str(v) for k, v in reached.items()},
            data_version=None if data_version is None else int(data_version),
        )


def _require_arrow() -> None:
    if not _PYARROW:
        raise RuntimeError("a file set needs pyarrow: install 3tears with the arrow extra")


def file_set_dir(root: Path, set_name: str, cut: str) -> Path:
    """the directory one cut of one set lives in: ``<root>/.file-sets/<set>/<cut>`` for a one-segment set, and for a
    longer one each further segment under a ``.sets`` directory, ``<root>/.file-sets/<s1>/.sets/<s2>/.sets/<s3>/<cut>``.

    **The name rule.** A set's name is one to four segments joined by ``/`` (reports: ``<category>/<report_set>/
    <report>``); each segment, and the cut, is one plain name of letters, digits, ``-`` and ``_``. So no segment is
    empty, ``.`` or ``..``, and there is no leading, trailing or doubled ``/``, no ``\\``, no space, nothing else.

    **Why the ``.sets`` directory.** With segments nested directly, set ``a/b`` cut ``TX`` (``a/b/TX``) would sit
    inside set ``a`` cut ``b`` (``a/b``), among its files, and set ``a/b`` cut ``d`` would be set ``a`` cut ``b``'s
    deltas' directory. Under a set's directory every entry is either a cut (a plain name) or ``.sets`` (a dot name,
    which no cut or segment can be), so every path under ``.file-sets/`` reads one way only and no set's or cut's
    directory is ever inside another's. It is decided from the name alone: nothing on the volume is listed or read,
    so two writers cannot race on it. A one-segment set's directory is where it always was.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set (reports: ``<category>/<report_set>/<report>``)
    :ptype set_name: str
    :param cut: the cut (a state's code, or ``whole``)
    :ptype cut: str
    :return: the directory
    :rtype: Path
    :raises ValueError: when the set is not one to four plain segments joined by ``/``, or the cut not one plain
        segment
    """
    segments = set_name.split("/") if isinstance(set_name, str) else [set_name]
    if len(segments) > _SET_DEPTH:
        raise ValueError(f"a file set's name has at most {_SET_DEPTH} segments, got {set_name!r}")
    for segment in segments:
        if not isinstance(segment, str) or not _NAME.fullmatch(segment):
            raise ValueError(
                f"a file set's name is segments of letters, digits, '-' or '_' joined by '/', got {set_name!r}"
            )
    if not isinstance(cut, str) or not _NAME.fullmatch(cut):
        raise ValueError(f"a file set's cut must be letters, digits, '-' or '_', got {cut!r}")
    directory = root / _FILE_SETS_DIR / segments[0]
    for segment in segments[1:]:
        directory = directory / _NESTED / segment
    return directory / cut


def file_set_gzip_path(root: Path, set_name: str, cut: str, kind: str, start: int | str, end: int | str) -> Path:
    """where a file's stored gzip is: ``<kind>/<from>-<to>.arrow.gz`` under the cut's directory (:func:`file_set_dir`:
    ``<root>/.file-sets/<set>/<cut>`` for a one-segment set, each further segment under ``.sets``), the plain file
    gzipped, to be sent as is (``Content-Encoding: gzip``). Every file written from this version of 3tears on has its
    gzip beside it, made when the file was; a file written before gzips were stored has none, and what a server does
    with such a file is its own choice. Nothing is read or checked on disk here.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param kind: one of :data:`FILE_SET_KINDS` (``full``, ``first``, ``d``, ``b1``, ``b2`` and the marked ``md``,
        ``mb1``, ``mb2``); or ``times``, a time block, whose gzip is
        ``times/<from>-<to>.json.gz`` (``from`` and ``to`` its first and last version); or ``versions``, a version's
        record, whose gzip is ``versions/<v>.json.gz`` (``from`` and ``to`` both the version, as a first view's): the
        record as stored, without the version's first view, so it never changes once written. A record written before
        its gzip was stored has none, and this module never makes one on a read
    :ptype kind: str
    :param start: the file's ``from`` version, a number or a record's digits
    :ptype start: int | str
    :param end: the file's ``to`` version, the same
    :ptype end: int | str
    :return: the path
    :rtype: Path
    :raises ValueError: when the set is not one to four plain segments or the cut not one (:func:`file_set_dir`), the
        kind is not a file's (:data:`FILE_SET_KINDS`), ``times`` or ``versions``, a version is not a non-negative
        whole number, or a ``versions`` span's ends differ
    """
    directory = file_set_dir(root, set_name, cut)
    if kind not in _KINDS and kind not in (_TIMES, _VERSIONS):
        raise ValueError(f"a file set file's kind is one of {sorted({*_KINDS, _TIMES, _VERSIONS})}, got {kind!r}")
    versions = []
    for what, version in (("from", start), ("to", end)):
        text = str(version)
        if isinstance(version, bool) or not _VERSION.match(text):
            raise ValueError(f"a file set file's {what} is a non-negative whole number, got {version!r}")
        versions.append(int(text))
    if kind == _TIMES:
        return directory / f"{_times_name(versions[0], versions[1])}{_GZIP_SUFFIX}"
    if kind == _VERSIONS:
        if versions[0] != versions[1]:
            raise ValueError(
                f"a version record's gzip is named by its one version, from equal to to, got {start!r}-{end!r}"
            )
        return directory / _VERSIONS / f"{versions[0]}{_JSON_SUFFIX}{_GZIP_SUFFIX}"
    return directory / f"{_file_name(kind, versions[0], versions[1])}{_GZIP_SUFFIX}"


def file_set_time(at: datetime) -> str:
    """a version's time as its record holds it (:data:`DATA_TIME_KEY`): ISO-8601 in UTC, to the microsecond, ``Z``.

    :param at: the time, aware (any zone; held as UTC)
    :ptype at: datetime
    :return: the text
    :rtype: str
    :raises TypeError: when it is not a datetime
    :raises ValueError: when it is naive
    """
    if not isinstance(at, datetime):
        raise TypeError(f"a file set version's time is a datetime, got {type(at).__name__}")
    if at.tzinfo is None or at.utcoffset() is None:
        raise ValueError(f"a file set version's time is aware (UTC), not naive: {at!r}")
    return at.astimezone(UTC).strftime(_TIME_FORMAT)


def _time_of(record: Mapping[str, Any]) -> datetime | None:
    text = record.get(DATA_TIME_KEY)
    return None if text is None else datetime.fromisoformat(text)


def _columns_digest(schema: Any) -> str:
    """a table's columns as a file's entry records them (:data:`_DEFINED_KEY`): a digest of each column's name and type
    in order, the delete marker left out (a delta's rows carry it, a full's never; the columns a row is merged by are
    the same). Nullability is left out too: a delta holds every non-key column nullable, and a cast across it never
    fails. Types as pyarrow spells them (``str(type)``); a pyarrow that spells one differently reads as a new definition
    once, and that cut is rebuilt whole once. Blocking, a few microseconds a table (a hash of its column names).

    :param schema: the table's columns (a declared schema, or a stream's)
    :ptype schema: pyarrow.Schema
    :return: the digest, :data:`_DIGEST_HEX` hex characters
    :rtype: str
    """
    columns = [[field.name, str(field.type)] for field in schema if field.name != DELETED_COLUMN]
    return hashlib.sha256(json.dumps(columns, separators=(",", ":")).encode()).hexdigest()[:_DIGEST_HEX]


def _definition_digest(schema: Any, key: Sequence[str]) -> str:
    """a table's definition as a file's entry records it now (:data:`_DEFINED_KEY`): :data:`_KEYED_FORM`, then a digest
    of its columns as :func:`_columns_digest` takes them and of its key columns in key order. A reordered key, or one
    that gained a column, is another definition (the module's "A file's key is part of its definition"). Blocking, a
    few microseconds a table.

    :param schema: the table's declared columns
    :ptype schema: pyarrow.Schema
    :param key: the table's key columns, in key order
    :ptype key: Sequence[str]
    :return: the digest, :data:`_KEYED_FORM` and :data:`_DIGEST_HEX` hex characters
    :rtype: str
    """
    columns = [[field.name, str(field.type)] for field in schema if field.name != DELETED_COLUMN]
    held = json.dumps({"columns": columns, "key": list(key)}, separators=(",", ":"), sort_keys=True)
    return _KEYED_FORM + hashlib.sha256(held.encode()).hexdigest()[:_DIGEST_HEX]


def _fits(recorded: str, rule: Any) -> bool:
    """whether a digest an entry records is the declared one, compared in the form it was recorded in: a keyed digest
    (:data:`_KEYED_FORM`) against the declared columns and key, a columns-only one (recorded before the key was, or read
    from a file's streams) against the declared columns alone (the module's "A file's key is part of its
    definition"). Memory only."""
    wanted = rule.digest if recorded.startswith(_KEYED_FORM) else rule.columns_digest
    return bool(recorded == wanted)


class _Rule:
    """one table's declaration, in the worker: its schemas, how it merges, its definition's digest as an entry records
    it now (:func:`_definition_digest`) and its columns' alone, which a record from before the key was recorded is
    compared with (:func:`_fits`)."""

    __slots__ = ("columns_digest", "delta_schema", "digest", "full_schema", "key", "kind", "name", "order")

    def __init__(self, plan: TablePlan) -> None:
        name, key, kind, order, schema_bytes = plan
        declared = pa_ipc.read_schema(pa.py_buffer(schema_bytes))
        self.name = name
        self.key = tuple(key)
        self.kind = kind
        self.order = order
        # the declared columns, none of the browser's own; metadata only the table's name
        self.full_schema = pa.schema(list(declared), metadata={_TABLE_METADATA: name})
        # a delete marker holds nulls in every column but the key's
        fields = [field if field.name in self.key else field.with_nullable(True) for field in declared]
        self.delta_schema = pa.schema(
            [*fields, pa.field(DELETED_COLUMN, pa.bool_(), nullable=False)], metadata={_TABLE_METADATA: name}
        )
        self.digest = _definition_digest(declared, self.key)
        self.columns_digest = _columns_digest(declared)


def _rules(plans: Sequence[TablePlan]) -> dict[str, _Rule]:
    return {plan[0]: _Rule(plan) for plan in plans}


def _deleted(rows: Any) -> Any:
    return rows.column(DELETED_COLUMN).combine_chunks()


def _delta_rows(rows: Any, deletes: Any, rule: Any) -> Any:
    """one version's changes to a table as a delta's rows: each key's last row given (unmarked), then a marker for each
    key deleted and not written, typed as the table's delta schema. A version's deletes apply before its upserts (after
    its clears), so a key both deleted and written is written: its marker is left out. Blocking.

    :param rows: the rows written, the table's declared columns
    :ptype rows: pyarrow.Table | None
    :param deletes: the keys deleted, the table's key columns
    :ptype deletes: pyarrow.Table | None
    :param rule: the table's rule (:class:`_Rule`)
    :ptype rule: _Rule
    :return: the rows, unordered (:func:`_ordered` before writing)
    :rtype: pyarrow.Table
    """
    schema = rule.delta_schema
    names = [field.name for field in rule.full_schema]
    parts = []
    written = None
    if rows is not None and rows.num_rows:
        written = rows.select(names).cast(pa.schema([schema.field(name) for name in names]))
        written = written.take(pa.array(last_rows(written, rule.key), pa.int64()))
        parts.append(written.append_column(schema.field(DELETED_COLUMN), pa.repeat(False, written.num_rows)))
    if deletes is not None and deletes.num_rows:
        keys = deletes.select(list(rule.key)).cast(pa.schema([schema.field(name) for name in rule.key]))
        keys = keys.take(pa.array(last_rows(keys, rule.key), pa.int64()))
        if written is not None:
            # deletes, then upserts: a key the version also writes ends written
            keys = keys.take(rows_not_named(keys, written, rule.key))
        columns = [
            keys.column(field.name) if field.name in rule.key else pa.nulls(keys.num_rows, field.type)
            for field in schema
            if field.name != DELETED_COLUMN
        ]
        parts.append(pa.Table.from_arrays([*columns, pa.repeat(True, keys.num_rows)], schema=schema))
    if not parts:
        return schema.empty_table()
    return pa.concat_tables(parts)


def _combined(older: Any, newer: Any, rule: Any) -> Any:
    """two deltas, older then newer, as one: newer rows win by key, delete markers kept (``merge.ts``'
    ``combineDeltas``). Blocking.

    :param older: the older delta's rows (delta schema)
    :ptype older: pyarrow.Table
    :param newer: the newer delta's rows (delta schema)
    :ptype newer: pyarrow.Table
    :param rule: the table's rule
    :ptype rule: _Rule
    :return: the rows, unordered
    :rtype: pyarrow.Table
    """
    newer = newer.take(pa.array(last_rows(newer, rule.key), pa.int64()))
    kept = older.take(rows_not_named(older, newer.select(list(rule.key)), rule.key))
    return pa.concat_tables([kept, newer])


class _Change:
    """one table's part of a delta or bundle: its rows and delete markers (the delta schema), and the key prefixes it
    clears before them, by width (the key's first ``width`` columns; :func:`_prefixes_of`). Width 0 is the empty
    prefix, every row cleared, and is then the only one (it holds every other). Worker-local, never shared.
    """

    __slots__ = ("clears", "rows")

    def __init__(self, rows: Any, clears: dict[int, Any] | None = None) -> None:
        self.rows = rows
        self.clears: dict[int, Any] = {} if clears is None else clears


def _prefix_schema(rule: Any, width: int) -> Any:
    """a stream of cleared prefixes' columns: the key's first ``width`` columns, typed as the table declares them."""
    return pa.schema([rule.delta_schema.field(name) for name in rule.key[:width]])


def _prefixes_of(prefixes: Any, rule: Any, width: int) -> Any:
    """prefixes of one width as a file holds them: each once, sorted by its columns in key order, one chunk a column,
    so equal prefixes write equal bytes. Width 0, the empty prefix, is the key's columns and no row (:data:`_CLEARS_ALL`).
    Blocking."""
    if width == 0:
        return _prefix_schema(rule, len(rule.key)).empty_table()
    columns = list(rule.key[:width])
    once = distinct_keys(prefixes.select(columns), columns)
    if once.num_rows > 1:
        once = once.take(pc.sort_indices(once, sort_keys=[(name, "ascending") for name in columns]))
    schema = _prefix_schema(rule, width)
    return pa.Table.from_arrays(
        [once.column(name).cast(schema.field(name).type).combine_chunks() for name in columns], schema=schema
    )


def _cleared(given: Sequence[Any], rule: Any) -> dict[int, Any]:
    """the key prefixes a version clears from a table, by width: each table given one width's prefixes, one a row
    (``arrow_keys.checked_prefixes``' form: the key's first ``k`` columns, in any column order, cast to the declared
    types). A table given with no column is the empty prefix: every row of the table cleared (a reset), which holds
    every other prefix, so it is then the only one. Blocking.

    :param given: the prefixes, each a ``pyarrow.Table``
    :ptype given: Sequence[pyarrow.Table]
    :param rule: the table's rule (:class:`_Rule`)
    :ptype rule: _Rule
    :return: width -> its prefixes, as a file holds them (:func:`_prefixes_of`); no entry for a width given none
    :rtype: dict[int, pyarrow.Table]
    :raises KeyPrefixError: when a table's columns are no leading slice of the key, or a value does not cast
    :raises ValueError: when a prefix holds a null (no key does)
    """
    by_width: dict[int, list[Any]] = {}
    for prefixes in given:
        if not prefixes.num_columns:
            return {0: _prefixes_of(prefixes, rule, 0)}
        if not prefixes.num_rows:
            continue
        typed = checked_prefixes(prefixes, rule.key, rule.full_schema)
        if any(column.null_count for column in typed.columns):
            raise ValueError(f"table {rule.name!r}: a cleared prefix holds a null, which no key does")
        by_width.setdefault(typed.num_columns, []).append(typed)
    return {width: _prefixes_of(pa.concat_tables(parts), rule, width) for width, parts in sorted(by_width.items())}


def _outside(rows: Any, clears: Mapping[int, Any], rule: Any) -> Any:
    """``rows`` without every row under one of ``clears`` (a prefix's columns all equal to the row's leading key
    columns). One lookup of the rows' leading key columns per width (``arrow_keys.rows_named``), no row a Python
    object; the empty prefix (width 0) leaves none. Blocking."""
    if not clears or not rows.num_rows:
        return rows
    if 0 in clears:
        return rows.slice(0, 0)
    kept = np.ones(rows.num_rows, dtype=bool)
    for width, prefixes in clears.items():
        kept[rows_named(rows, prefixes, rule.key[:width])] = False
    return rows if kept.all() else rows.filter(pa.array(kept))


def _folded(older: _Change, newer: _Change, rule: Any) -> _Change:
    """two files' changes to a table, older then newer, as one (a bundle's, or the steps a full is rebuilt over).

    The newer one's clears came after every row and marker of the older, so they remove those under them; then its
    rows go over what is left, newer winning by key (:func:`_combined`). The fold clears both files' prefixes before
    its rows: applied to what the older one started from, the older's clears still had to happen; applied over a copy
    that already holds part of the fold (the planner's bundle that starts before the held version), clearing again and
    putting back the fold's rows lands on the same rows. An empty prefix in either holds every other, so the fold's
    clears are then it alone. Blocking.
    """
    clears = dict(older.clears)
    for width, prefixes in newer.clears.items():
        held = clears.get(width)
        clears[width] = prefixes if held is None else _prefixes_of(pa.concat_tables([held, prefixes]), rule, width)
    if 0 in clears:
        clears = {0: clears[0]}
    return _Change(_combined(_outside(older.rows, newer.clears, rule), newer.rows, rule), clears)


def _applied(full: Any, change: _Change, rule: Any) -> Any:
    """a full with a delta applied: its clears remove every row under them first, then its rows replace or add by key
    and its markers remove their keys' rows (``merge.ts``' ``applyChange``). Blocking.

    :param full: the full's rows (full schema)
    :ptype full: pyarrow.Table
    :param change: the delta's change to the table (delta schema)
    :ptype change: _Change
    :param rule: the table's rule
    :ptype rule: _Rule
    :return: the full's rows, unordered, full schema
    :rtype: pyarrow.Table
    """
    delta = change.rows
    full = _outside(full, change.clears, rule)
    base = full.cast(pa.schema(list(rule.delta_schema)[:-1], metadata=rule.delta_schema.metadata))
    base = base.append_column(rule.delta_schema.field(DELETED_COLUMN), pa.repeat(False, base.num_rows))
    merged = _combined(base, delta, rule)
    kept = merged.filter(pc.invert(_deleted(merged))).drop_columns([DELETED_COLUMN])
    return kept.cast(rule.full_schema)


def _ordered(rows: Any, rule: Any) -> Any:
    """rows in the order a file holds them: a sequence's by its order column then key, a newest-value table's by key;
    one chunk a column, so equal rows write equal bytes. Blocking.

    :param rows: the rows
    :ptype rows: pyarrow.Table
    :param rule: the table's rule
    :ptype rule: _Rule
    :return: the rows, _ordered
    :rtype: pyarrow.Table
    """
    keys = [(name, "ascending") for name in rule.key]
    if rule.kind == "sequence" and rule.order is not None:
        keys = [(rule.order, "ascending"), *[entry for entry in keys if entry[0] != rule.order]]
    if rows.num_rows > 1:
        rows = rows.take(pc.sort_indices(rows, sort_keys=keys))
    return rows.combine_chunks()


def _encoded(tables: Mapping[str, Any]) -> Any:
    """a file's bytes: one plain IPC stream per table, in name order, each schema naming its table. Blocking.

    :param tables: table -> its rows, _ordered, with the schema to write (its metadata naming the table)
    :ptype tables: Mapping[str, pyarrow.Table]
    :return: the bytes
    :rtype: pyarrow.Buffer
    """
    return _encoded_streams([({_TABLE_METADATA: name}, tables[name]) for name in sorted(tables)])


def _encoded_streams(streams: Sequence[tuple[Mapping[str, str], Any]]) -> Any:
    """plain IPC streams laid end to end, each with its schema metadata exactly ``metadata``, each holding at least one
    record batch. Blocking.

    **Why a stream of no row still holds a batch** (found 2026-12-02 on the shared vectors). ``write_table`` of a table
    of no row writes no batch, only the schema and the end; Arrow JS (17) reading such a stream answers a placeholder
    batch and then reads on into the next stream's messages as if they were its own, so the browser took the next
    table's rows (an empty table of a full, a clear-only delta's empty rows stream, the empty prefix's stream) under
    the wrong stream. One batch of no row ends the stream where the browser looks for its end. Every stream written
    from this version on holds one; a file written before may not (the SDK's reader splits such streams itself).
    """
    sink = pa.BufferOutputStream()
    for metadata, rows in streams:
        schema = rows.schema.with_metadata(dict(metadata))
        with pa_ipc.new_stream(sink, schema, options=pa_ipc.IpcWriteOptions(compression=None)) as writer:
            if rows.num_rows:
                writer.write_table(rows.replace_schema_metadata(schema.metadata))
            else:
                writer.write_batch(
                    pa.RecordBatch.from_arrays([pa.array([], type=field.type) for field in schema], schema=schema)
                )
    return sink.getvalue()


def _encoded_changes(changes: Mapping[str, _Change]) -> Any:
    """a delta's or bundle's bytes: per table, in name order, a stream of its cleared prefixes for each width (narrowest
    first, ``{table, clears: "true"}``; the empty prefix ``{table, clears: "all"}``, no row), then its rows stream
    (``{table}``). A file with no clear is :func:`_encoded`'s bytes
    exactly, so a chain with none is written as it always was. Blocking.

    :param changes: table -> its change, rows ordered (:func:`_ordered`)
    :ptype changes: Mapping[str, _Change]
    :return: the bytes
    :rtype: pyarrow.Buffer
    """
    streams: list[tuple[Mapping[str, str], Any]] = []
    for name in sorted(changes):
        change = changes[name]
        for width in sorted(change.clears):
            word = _CLEARS_ALL if width == 0 else _CLEARS_VALUE
            streams.append(({_TABLE_METADATA: name, _CLEARS_METADATA: word}, change.clears[width]))
        streams.append(({_TABLE_METADATA: name}, change.rows))
    return _encoded_streams(streams)


def _streams_in(path: Path) -> Iterator[tuple[str, int | None, Any]]:
    """a file's streams in order: each one's table, the width of the prefixes it clears (None for a rows stream; 0 for
    the empty prefix), and its rows. Blocking.

    :raises FileNotFoundError: when the file is not there
    :raises DeltaFileUnreadableError: (a ``ValueError``) when its bytes are not IPC streams, a stream names no table,
        or one says it clears in a word this module does not write
    """
    _require_arrow()
    with pa.memory_map(str(path)) as source:
        whole = source.read_buffer()
    reader = pa.BufferReader(whole)
    while reader.tell() < whole.size:
        with _unreadable(path):
            rows = pa_ipc.open_stream(reader).read_all()
        named = _stream_table(path, rows.schema)
        yield named, _stream_width(path, named, rows), rows


@contextlib.contextmanager
def _unreadable(path: Path) -> Iterator[None]:
    """a stream's read, its failures typed: bytes that are not IPC streams, or a stream cut short, as
    :class:`DeltaFileUnreadableError`; the volume's own error (an ``errno``) as it is.

    Why typed (2026-12-05): a reader of the merged rows tells a file that is there but not this format apart from one
    that is missing (FileNotFoundError) and from a chain that does not connect (ValueError)."""
    try:
        yield
    except pa.ArrowInvalid as error:
        raise DeltaFileUnreadableError(f"{path}: not a file set file's IPC streams: {error}") from error
    except OSError as error:
        if error.errno is not None:
            raise  # the volume's own error, not the file's bytes: raised as it is
        raise DeltaFileUnreadableError(f"{path}: a stream cut short: {error}") from error


def _stream_table(path: Path, schema: Any) -> str:
    """the table a stream's schema names (:data:`_TABLE_METADATA`).

    :raises DeltaFileUnreadableError: when it names none
    """
    named = (schema.metadata or {}).get(_TABLE_METADATA.encode())
    if named is None:
        raise DeltaFileUnreadableError(f"{path}: a stream names no table ({_TABLE_METADATA!r} in its schema)")
    return str(named.decode())


def _stream_width(path: Path, named: str, rows: Any) -> int | None:
    """the width of the prefixes a stream clears: None for a rows stream, 0 for the empty prefix, else its columns.

    :raises DeltaFileUnreadableError: when it says it clears in a word this module does not write
    """
    word = (rows.schema.metadata or {}).get(_CLEARS_METADATA.encode())
    width: int | None = None
    if word is None:
        width = None
    elif word == _CLEARS_VALUE.encode() and rows.num_columns:
        width = rows.num_columns
    elif word == _CLEARS_ALL.encode() and not rows.num_rows:
        width = 0
    else:
        raise DeltaFileUnreadableError(f"{path}: a stream of {named!r} clears as {word!r}, which no writer writes")
    return width


def _read_file(path: Path) -> dict[str, Any]:
    """a full's (or a first view's) tables, by the name each stream's schema gives. Blocking.

    :param path: the file
    :ptype path: Path
    :return: table -> its rows, as written
    :rtype: dict[str, pyarrow.Table]
    :raises DeltaFileUnreadableError: (a ``ValueError``) when its bytes are not this format, a stream names no table,
        or one is of cleared prefixes (which no full or first view holds)
    """
    tables: dict[str, Any] = {}
    for name, clears, rows in _streams_in(path):
        if clears is not None:
            raise DeltaFileUnreadableError(
                f"{path}: a full or first view holds no cleared prefixes, and this one names some of {name!r}"
            )
        tables[name] = rows
    return tables


def _read_changes(path: Path, rules: Mapping[str, Any]) -> dict[str, _Change]:
    """a delta's or bundle's changes, by table: each table's rows stream, and its cleared prefixes by width (a
    stream's width is its column count). Blocking.

    :param path: the file
    :ptype path: Path
    :param rules: every table's rule
    :ptype rules: Mapping[str, _Rule]
    :return: table -> its change
    :rtype: dict[str, _Change]
    :raises ValueError: when a stream names no table, or one the set does not declare
    """
    changes: dict[str, _Change] = {}
    for name, clears, rows in _streams_in(path):
        rule = rules.get(name)
        if rule is None:
            raise ValueError(f"{path}: a table {name!r} the set does not declare")
        change = changes.setdefault(name, _Change(rule.delta_schema.empty_table()))
        if clears is None:
            change.rows = rows
            continue
        held = change.clears.get(clears)
        change.clears[clears] = _prefixes_of(rows if held is None else pa.concat_tables([held, rows]), rule, clears)
        if 0 in change.clears:
            change.clears = {0: change.clears[0]}
    return changes


def _fsync_directory(directory: Path) -> None:
    handle = os.open(directory, os.O_RDONLY)
    try:
        os.fsync(handle)
    finally:
        os.close(handle)


def _write_once(final: Path, data: Any) -> bool:
    """write ``data`` to ``final`` unless the name is taken: a temporary name beside it, flushed, hard-linked to the
    name (which fails when it exists), the temporary name removed, the directory flushed. A reader sees the whole file
    or none, and nothing is ever overwritten. Blocking.

    :param final: the file
    :ptype final: Path
    :param data: its bytes
    :ptype data: bytes-like
    :return: True when this call wrote it; False when the name was taken (another writer's, left as it is)
    :rtype: bool
    """
    final.parent.mkdir(parents=True, exist_ok=True)
    if final.exists():
        return False
    partial = final.parent / f".{final.name}.{uuid.uuid7().hex}{_PARTIAL}"
    try:
        with partial.open("wb") as sink:
            sink.write(memoryview(data))
            sink.flush()
            os.fsync(sink.fileno())
        try:
            os.link(partial, final)
        except FileExistsError:  # NOSILENT: another writer of the same version named it first; its copy stands
            return False
    finally:
        partial.unlink(missing_ok=True)
    _fsync_directory(final.parent)
    return True


def _file_name(kind: str, start: int, end: int) -> str:
    return f"{kind}/{start}-{end}{_SUFFIX}"


def _entry(kind: str, start: int, end: int, size: int, gzip_size: int) -> dict[str, Any]:
    """a file as a record names it: the browser's ``{kind, from, to}`` with its name under the set's directory, its
    bytes (which the full threshold counts) and its stored gzip's bytes (what a server sends)."""
    return {
        "kind": kind,
        "from": str(start),
        "to": str(end),
        "name": _file_name(kind, start, end),
        "bytes": size,
        "gzip_bytes": gzip_size,
    }


def _gzipped(data: Any) -> bytes:
    """a file's bytes gzipped, the same bytes for the same input wherever made: level :data:`_GZIP_LEVEL`, header
    ``mtime`` 0, no file name. Blocking, CPU: the worker job's only.

    :param data: the plain file's bytes
    :ptype data: bytes-like
    :return: the gzip
    :rtype: bytes
    """
    return gzip.compress(memoryview(data), compresslevel=_GZIP_LEVEL, mtime=0)


def _read_json(path: Path) -> dict[str, Any] | None:
    try:
        raw = path.read_bytes()
    except FileNotFoundError:  # NOSILENT: no such record yet; the caller says what that means
        return None
    body: dict[str, Any] = json.loads(raw)
    if body.get("format") not in _READ_FORMATS:
        raise ValueError(
            f"{path}: a file set record of format {body.get('format')!r}, not one of {sorted(_READ_FORMATS)}"
        )
    return body


def _format_of(files: Sequence[Mapping[str, Any]]) -> int:
    """the format a record or ``live.json`` is written in: :data:`_MARKED_FORMAT` when the files it names (a record's
    written and live, ``live.json``'s live chain) include a marked one, else :data:`_RECORD_FORMAT` (the module's "A
    file with clears is listed under a marked kind")."""
    return _MARKED_FORMAT if any(str(entry["kind"]).startswith(_MARKED) for entry in files) else _RECORD_FORMAT


def _times_name(start: int, end: int) -> str:
    return f"{_TIMES}/{start}-{end}{_JSON_SUFFIX}"


def _saved_times(directory: Path, entries: Sequence[Mapping[str, Any]]) -> dict[str, Any]:
    """write a filled time block once, then its gzip once beside it (as :func:`_saved` does a file), and name it as
    ``live.json`` does: ``{kind, from, to, name, bytes, gzip_bytes, earliest}``, ``earliest`` the least time its
    entries carry (None when none carries one). The bytes are the entries' alone, so every writer of the block makes
    the same ones; a block already there is named as it stands. Blocking.

    :param directory: the cut's directory
    :ptype directory: Path
    :param entries: the block's ``{version, data_time}`` entries, oldest first
    :ptype entries: Sequence[Mapping[str, Any]]
    :return: the block's entry
    :rtype: dict[str, Any]
    """
    start, end = int(entries[0]["version"]), int(entries[-1]["version"])
    path = directory / _times_name(start, end)
    data = json.dumps({"format": _RECORD_FORMAT, "versions": list(entries)}, sort_keys=True).encode()
    if not _write_once(path, data):
        data = path.read_bytes()
    packed = path.parent / f"{path.name}{_GZIP_SUFFIX}"
    if not packed.exists():
        _write_once(packed, _gzipped(data))
    times = [entry[DATA_TIME_KEY] for entry in entries if entry[DATA_TIME_KEY] is not None]
    return {
        "kind": _TIMES,
        "from": str(start),
        "to": str(end),
        "name": _times_name(start, end),
        "bytes": path.stat().st_size,
        "gzip_bytes": packed.stat().st_size,
        "earliest": min(times, default=None),
    }


def _advanced_times(directory: Path, held: Mapping[str, Any] | None, record: Mapping[str, Any]) -> dict[str, Any]:
    """the cut's time index with ``record``'s version added: its ``{version, data_time}`` appended to the open
    entries, and when they reach :data:`_TIMES_BLOCK`, the block written (:func:`_saved_times`) and named, the open
    entries emptied. A ``live.json`` from before the index was kept has none, so the index starts at this version.
    Blocking.

    :param directory: the cut's directory
    :ptype directory: Path
    :param held: ``live.json`` as it stands, or None before the cut's first version
    :ptype held: Mapping[str, Any] | None
    :param record: the version's record
    :ptype record: Mapping[str, Any]
    :return: ``{blocks, open}``
    :rtype: dict[str, Any]
    """
    index = None if held is None else held.get(_TIMES)
    blocks = [] if index is None else list(index["blocks"])
    entries = [] if index is None else list(index["open"])
    entries.append({"version": str(record["version"]), DATA_TIME_KEY: record.get(DATA_TIME_KEY)})
    if len(entries) >= _TIMES_BLOCK:
        blocks.append(_saved_times(directory, entries))
        entries = []
    return {"blocks": blocks, "open": entries}


def _times_of(body: Mapping[str, Any]) -> dict[str, Any]:
    """the time index a ``live.json`` holds; empty for one written before the index was kept."""
    return dict(body.get(_TIMES) or {"blocks": [], "open": []})


def _publish_live(directory: Path, record: Mapping[str, Any]) -> dict[str, Any]:
    """move ``live.json`` to ``record``'s live chain and its time index on by its version (:func:`_advanced_times`,
    which writes a block that fills), unless it already names that version or a newer one: renamed whole over the old
    (``atomic_write_sync``), so a reader sees one or the other. Blocking.

    :return: the time index ``live.json`` holds once this call ends, from what the call has in hand (the index it
        wrote, or the one it read and left): never read back, no listing (:func:`_answer` hands it on)
    :rtype: dict[str, Any]
    """
    held = _read_json(directory / _LIVE)
    if held is not None and int(held["live"]["version"]) >= int(record["version"]):
        return _times_of(held)
    times = _advanced_times(directory, held, record)
    body = {
        "format": _format_of(record["live"]["files"]),
        "version": record["version"],
        "live": record["live"],
        _TIMES: times,
    }
    atomic_write_sync(directory / _LIVE, json.dumps(body, sort_keys=True).encode(), mode=0o644)
    return times


def _answer(directory: Path, record: Mapping[str, Any], *, existed: bool, times: Mapping[str, Any]) -> str:
    """a version's record as a write answers it (:func:`_with_first`), JSON: with :data:`ALREADY_EXISTED_KEY` when the
    call found the record already written rather than writing it, and the cut's time index under ``times`` as
    ``live.json`` holds it once the call ends (``{blocks, open}``), so a caller never reads ``live.json`` back to name
    it. Only the answer carries either: ``_with_first`` makes a new mapping, so the record as stored is never touched.
    Blocking."""
    answered = _with_first(directory, record)
    if existed:
        answered[ALREADY_EXISTED_KEY] = True
    answered.update(written_totals(answered["written"]))
    answered[_TIMES] = dict(times)
    return json.dumps(answered, sort_keys=True)


def written_totals(written: Sequence[Mapping[str, Any]]) -> dict[str, int]:
    """the total ``bytes`` and ``gzip_bytes`` of a record's ``written`` entries, under :data:`WRITTEN_BYTES_KEY` and
    :data:`WRITTEN_GZIP_BYTES_KEY`: a write job's answer carries them (:func:`_answer`), and a record decoded without
    them is summed with this. An entry written before gzips were stored has no ``gzip_bytes`` and adds none.

    :param written: the record's ``written`` entries, each ``{kind, from, to, name, bytes, gzip_bytes}``
    :ptype written: Sequence[Mapping[str, Any]]
    :return: ``{written_bytes, written_gzip_bytes}``
    :rtype: dict[str, int]
    """
    total = gzipped = 0
    for entry in written:
        total += int(entry["bytes"])
        gzipped += int(entry.get("gzip_bytes", 0))
    return {WRITTEN_BYTES_KEY: total, WRITTEN_GZIP_BYTES_KEY: gzipped}


def _saved_record_gzip(path: Path, data: bytes | None) -> None:
    """store a version record's gzip once beside it (``versions/<v>.json.gz``), as :func:`_saved_data` does a file's:
    made from ``data`` when this call wrote the record, else from the bytes the name holds, read back only when no
    gzip is there yet, so a gzip never differs from its record. The record never holds the version's first view
    (that is ``firsts/<v>.json``), so neither does the gzip, and it never changes once written. A writer that died
    between the record and its gzip leaves the gzip for the next writer of the version (:func:`_already`). Blocking.
    """
    packed = path.parent / f"{path.name}{_GZIP_SUFFIX}"
    if packed.exists():
        return
    _write_once(packed, _gzipped(path.read_bytes() if data is None else data))


def _finish(directory: Path, record: dict[str, Any], fits: Callable[[Mapping[str, Any]], None] | None = None) -> str:
    """write the version's record once, then its gzip once beside it (:func:`_saved_record_gzip`), and move
    ``live.json`` to it; a record another writer wrote first is the answer, said to be found
    (:data:`ALREADY_EXISTED_KEY`), once ``fits`` (when given) has not refused it. Blocking."""
    path = directory / _VERSIONS / f"{record['version']}.json"
    data = json.dumps(record, sort_keys=True).encode()
    existed = not _write_once(path, data)
    if existed:
        found = _read_json(path)
        assert found is not None  # noqa: S101 -- the name was taken, and records are never removed
        if fits is not None:
            fits(found)
        record = found
    _saved_record_gzip(path, None if existed else data)
    times = _publish_live(directory, record)
    return _answer(directory, record, existed=existed, times=times)


def _already(directory: Path, version: int, fits: Callable[[Mapping[str, Any]], None] | None = None) -> str | None:
    """the version's record when a writer finished it already (its gzip stored and live moved to it too, should that
    writer have died before either), said to be found (:data:`ALREADY_EXISTED_KEY`), else None. ``fits``, when given,
    is asked of the record found first and raises when it is not this call's write (a full's, :func:`_same_full`),
    before anything is stored or moved. Blocking."""
    path = directory / _VERSIONS / f"{version}.json"
    found = _read_json(path)
    answer: str | None = None
    if found is not None:
        if fits is not None:
            fits(found)
        _saved_record_gzip(path, None)
        times = _publish_live(directory, found)
        answer = _answer(directory, found, existed=True, times=times)
    return answer


def _saved(directory: Path, kind: str, start: int, end: int, tables: Mapping[str, Any]) -> dict[str, Any]:
    """write one file once, then its gzip once beside it, and name it as a record does; a file or gzip another writer
    saved first is named as it stands. The gzip is made from the bytes the name holds: this call's when it wrote
    them, else the other writer's, read back (the same bytes, the encoding being deterministic, but read so a gzip
    never differs from its file). A writer that died between the two leaves the gzip for the next writer of the
    version, which finds no record and saves again."""
    return _saved_data(directory, kind, start, end, _encoded(tables))


def _saved_changes(
    directory: Path, kind: str, start: int, end: int, changes: Mapping[str, _Change], rules: Mapping[str, Any]
) -> dict[str, Any]:
    """write a delta or bundle once (:func:`_saved_data`) from its changes, rows put in order: under ``kind``, or its
    marked kind (``m`` + ``kind``) when any table's change clears a prefix (the module's "A file with clears is listed
    under a marked kind"). Blocking."""
    ordered = {name: _Change(_ordered(change.rows, rules[name]), change.clears) for name, change in changes.items()}
    marked = any(change.clears for change in ordered.values())
    return _saved_data(directory, f"{_MARKED}{kind}" if marked else kind, start, end, _encoded_changes(ordered))


def _saved_data(directory: Path, kind: str, start: int, end: int, data: Any) -> dict[str, Any]:
    """:func:`_saved` of a file's bytes as encoded."""
    path = directory / _file_name(kind, start, end)
    if not _write_once(path, data):
        data = path.read_bytes()
    packed = path.parent / f"{path.name}{_GZIP_SUFFIX}"
    if not packed.exists():
        _write_once(packed, _gzipped(data))
    return _entry(kind, start, end, path.stat().st_size, packed.stat().st_size)


@contextlib.contextmanager
def _given(handoff: tuple[str, str, tuple[str, ...], int] | None, lent: LentRows) -> Iterator[dict[str, Any]]:
    """the job's rows by the names it knows them by, mapped read-only where they are: the hand-off's, and each lent
    result's tables (:class:`~threetears.core.shared_arrow.SegmentTables`: the result's own files, under its shared
    lock, so rows a worker already wrote are never copied again to reach this one). Every mapping is closed as the
    block ends, whichever way. Blocking."""
    mappings: list[Any] = []
    try:
        given: dict[str, Any] = {}
        if handoff is not None:
            mappings.append(HandedTables(*handoff).mapped())
            given.update(mappings[-1].tables)
        for root, slot_id, names in lent:
            mappings.append(SegmentTables(root, slot_id, tuple(sorted({table for _, table in names}))).mapped())
            for job_name, table in names:
                given[job_name] = mappings[-1].tables[table]
        yield given
    finally:
        for mapped in mappings:
            mapped.close()


def _positioned(
    entry: dict[str, Any], start: PositionPairs | None, reached: PositionPairs | None, data_version: int | None = None
) -> dict[str, Any]:
    """``entry`` (a file's, a record's, a live chain's) with the positions it covers under :data:`_START_KEY` and
    :data:`_REACHED_KEY`, and the data version its rows were read at under :data:`_DATA_VERSION_KEY`, each only when
    given: a listing without them keeps the shape it always had, so an older reader sees nothing new and a newer one
    reads "not recorded" (:class:`FileSetPositions`). They go into the same JSON the entry is written in, so they are
    listed in the same atomic step as the file, never apart from it."""
    if start is not None:
        entry[_START_KEY] = dict(start)
    if reached is not None:
        entry[_REACHED_KEY] = dict(reached)
    if data_version is not None:
        entry[_DATA_VERSION_KEY] = int(data_version)
    return entry


def _pairs_of(held: Mapping[str, Any], key: str) -> PositionPairs | None:
    """the positions an entry or record lists under ``key``, as they cross (sorted pairs); None when it lists none."""
    listed = held.get(key)
    return None if listed is None else tuple(sorted(listed.items()))


def _record(
    version: int,
    previous: int | None,
    data_time: str,
    written: list[dict[str, Any]],
    live: list[dict[str, Any]],
    start: PositionPairs | None = None,
    reached: PositionPairs | None = None,
    carried: Mapping[str, Any] | None = None,
    data_version: int | None = None,
) -> dict[str, Any]:
    """a version's record; its positions and data version (when given) at its top and in its live chain, which
    ``live.json`` takes whole (:func:`_publish_live`), so ``live.json`` names the newest version's ``reached`` (and its
    delta's ``start``) and the data version its rows were read at with no data file opened to find them. ``carried``
    (:func:`_carried_first`), when given, rides in the live chain under :data:`_CARRIED_FIRST`, never in its
    ``files``."""
    chain = _positioned(
        {"version": str(version), DATA_TIME_KEY: data_time, "files": live}, start, reached, data_version
    )
    if carried is not None:
        chain[_CARRIED_FIRST] = dict(carried)
    return _positioned(
        {
            # a record naming a marked file anywhere (written or live) is one a reader from before clears refuses
            "format": _format_of([*written, *live]),
            "version": str(version),
            "previous": None if previous is None else str(previous),
            DATA_TIME_KEY: data_time,
            "written": written,
            "live": chain,
        },
        start,
        reached,
        data_version,
    )


def _first_entry(directory: Path, version: int | str) -> dict[str, Any] | None:
    """the version's own first view's entry (``firsts/<version>.json``, read by name), or None when none was written.
    Blocking."""
    found = _read_json(directory / _FIRSTS / f"{version}.json")
    return None if found is None else dict(found["first"])


def _carried_first(directory: Path, held: Mapping[str, Any] | None) -> dict[str, Any] | None:
    """the first view the version written after ``held`` carries (the module's "A first view carried"): the held
    version's own (``firsts/<v>.json``, one read by name), else the one the held chain carries itself, else None
    (none before the cut's first version, none ever written, or a chain written before first views were carried).
    Decided once, as the version's record is written, from ``live.json`` the writer read already: no listing, no
    other version's record. Blocking.

    :param held: ``live.json`` as the writer read it, or None before the cut's first version
    :ptype held: Mapping[str, Any] | None
    :return: the first view's entry as written (``{kind: "first", from, to, name, bytes, gzip_bytes}``, and
        ``reached`` when its version listed positions), or None
    :rtype: dict[str, Any] | None
    """
    if held is None:
        return None
    chain = held["live"]
    own = _first_entry(directory, chain["version"])
    if own is not None:
        return own
    carried = chain.get(_CARRIED_FIRST)
    return None if carried is None else dict(carried)


def _live_with_first(live: Mapping[str, Any], own: Mapping[str, Any] | None) -> dict[str, Any]:
    """a live chain as answered: its version's own first view (``own``) at the end of ``files`` when one was
    written, else the one the chain carries (:data:`_CARRIED_FIRST`), else none; the carried key itself is not in
    the answer, so a reader finds the first view in one place, last in ``files``."""
    answered = {key: value for key, value in live.items() if key != _CARRIED_FIRST}
    entry = own if own is not None else live.get(_CARRIED_FIRST)
    if entry is not None:
        answered["files"] = [*live["files"], dict(entry)]
    return answered


def _with_first(directory: Path, record: Mapping[str, Any]) -> dict[str, Any]:
    """a version's record as answered: its own first view, when one was written, at the end of ``written`` and of the
    live chain; else, when its chain carries one, that one at the end of the live chain only (the version did not
    write it). Never what is stored or published: ``live.json`` and the record hold the chain without its own first
    view, and a carried one under :data:`_CARRIED_FIRST`. Blocking: one read by name."""
    own = _first_entry(directory, record["version"])
    written = list(record["written"]) if own is None else [*record["written"], own]
    return {**record, "written": written, "live": _live_with_first(record["live"], own)}


def write_file_set_full_job(
    root: str,
    set_name: str,
    cut: str,
    version: int,
    data_time: str,
    plans: tuple[TablePlan, ...],
    tables: tuple[tuple[str, str], ...],
    handoff: tuple[str, str, tuple[str, ...], int] | None,
    lent: LentRows = (),
    reached: PositionPairs | None = None,
    data_version: int | None = None,
) -> str:
    """write a full from every row of the set's cut at ``version`` (a cold start, or a reset's clear), its record, and
    move the live chain to it: the full alone. In a worker process
    (:meth:`~threetears.core.collections.file_sets.FileSetWriter.write_full`). ``reached`` (the source positions the
    rows are at, or None) and ``data_version`` (the caller's version of the data the rows were read at, or None) are
    listed on the full's entry, the record and the live chain; a full has no ``start``.

    :param root: the delta files' root
    :ptype root: str
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param version: the version the rows are at
    :ptype version: int
    :param data_time: the time of the version's data (:func:`file_set_time`)
    :ptype data_time: str
    :param plans: every table's declaration
    :ptype plans: tuple[TablePlan, ...]
    :param tables: each table and its rows' name in the hand-off
    :ptype tables: tuple[tuple[str, str], ...]
    :param handoff: the shared-memory hand-off's ``(root, id, tables, bytes)``
    :ptype handoff: tuple | None
    :param lent: rows lent from claimed results, mapped where they are (:data:`LentRows`)
    :ptype lent: LentRows
    :param data_version: the caller's version of the data the rows were read at, listed with the files
        (:data:`_DATA_VERSION_KEY`); None lists none
    :ptype data_version: int | None
    :return: the version's record, JSON, with the cut's time index under ``times`` as ``live.json`` holds it after
        the job (the module's "A write answers the index it left")
    :rtype: str
    :raises VersionOvertakenError: (a ``ValueError``) when a newer version is live already
    :raises VersionListedOtherwiseError: (a :class:`VersionOvertakenError`) when the version is listed by a record
        written by a version's changes, or a full under another definition; nothing written
    """
    _require_arrow()
    directory = file_set_dir(Path(root), set_name, cut)
    rules = _rules(plans)

    def fits(found: Mapping[str, Any]) -> None:
        _same_full(directory, set_name, cut, version, found, reached, rules)

    done = _already(directory, version, fits)
    if done is not None:
        return done
    live = _read_json(directory / _LIVE)
    previous = None if live is None else int(live["live"]["version"])
    if previous is not None and version <= previous:
        raise VersionOvertakenError(set_name, cut, version, previous)
    with _given(handoff, lent) as given:
        named = dict(tables)
        rows = {}
        for name, rule in rules.items():
            held = given[named[name]] if name in named else rule.full_schema.empty_table()
            typed = held.select([field.name for field in rule.full_schema]).cast(rule.full_schema)
            typed = typed.take(pa.array(last_rows(typed, rule.key), pa.int64())) if typed.num_rows else typed
            rows[name] = _ordered(typed, rule)
        saved = _defined(_saved(directory, "full", version, version, rows), rules, rules)
        full = _positioned(saved, None, reached, data_version)
    # a reset's full carries the first view before it as any version does: stale until the caller writes this
    # version's own, never missing (the module's "A first view carried")
    carried = _carried_first(directory, live)
    record = _record(version, previous, data_time, [full], [full], None, reached, carried, data_version)
    return _finish(directory, record, fits)


def _same_full(
    directory: Path,
    set_name: str,
    cut: str,
    version: int,
    found: Mapping[str, Any],
    reached: PositionPairs | None,
    rules: Mapping[str, Any],
) -> None:
    """refuse a full whose version is listed by a record that is not a full of it: one written by a version's changes
    (a delta's version, its full rebuilt by merge or not), or listed its full under another definition (recorded on its entry; an entry from
    before the definition was recorded is taken as fitting, so a full retried across the upgrade is still answered
    found, and no file is read for it). Any full of the version under the same definition passes and is answered
    with its record, found: the same full retried, and another replica's full of the same version at other positions.
    Blocking: one read of ``live.json`` by name, on the refusing path alone.

    WHY (the owner's ruling, 2026-12-10): a reset's whole rewrite asked at the number its cut already listed was
    answered with the old record as "already there", wrote nothing, and its caller took the rewrite for landed while
    the cut kept serving the pre-reset files.

    WHY a full at other positions is still answered found (the owner's ruling of 2026-12-09, held by
    ``test_cut_claims``' ``test_a_second_replica_finding_its_version_listed_...``): two replicas building one cut's
    full at one version is the cut taken over when the listing is at or past the second's copy, and a failed advance
    (``cut_claims.AdvanceNotListedError``, naming both positions) when it stands behind; the claim decides from the
    record it is answered (``FileSetVersion.already_existed`` and its positions), so a refusal here would take that
    away from it. A caller that is not under a claim compares the answer's positions with its own.

    :raises VersionListedOtherwiseError: (a :class:`VersionOvertakenError`) when it is not this full, saying both
        positions
    """
    fulls = [entry for entry in found["written"] if entry["kind"] == "full" and int(entry["to"]) == version]
    listed = _pairs_of(found, _REACHED_KEY)
    why: str | None = None
    if not fulls or len(fulls) != len(found["written"]):
        # a version's changes always write their delta first, a full rebuilt by merge after it: a record with any
        # entry but its full is a version's, never this full job's, whatever full it carries
        why = "the version listed was written by a version's changes, not a full"
    elif _DEFINED_KEY in fulls[0] and any(
        not _fits(fulls[0][_DEFINED_KEY].get(name, ""), rule) for name, rule in rules.items()
    ):
        why = "the listed full was written under another definition"
    if why is not None:
        held = _read_json(directory / _LIVE)
        live = version if held is None else max(version, int(held["live"]["version"]))
        raise VersionListedOtherwiseError(
            set_name,
            cut,
            version,
            live,
            None if listed is None else dict(listed),
            None if reached is None else dict(reached),
            why,
        )


def _combine_files(
    directory: Path, entries: Sequence[Mapping[str, Any]], rules: Mapping[str, Any]
) -> dict[str, _Change]:
    """the deltas ``entries`` name, oldest first, folded per table (markers and clears kept, :func:`_folded`).
    Blocking."""
    merged: dict[str, _Change] = {}
    for entry in entries:
        for name, change in _read_changes(directory / entry["name"], rules).items():
            merged[name] = change if name not in merged else _folded(merged[name], change, rules[name])
    return merged


def _cover(entries: Sequence[Mapping[str, Any]], start: int, end: int) -> list[Mapping[str, Any]]:
    """the fewest delta files that take ``start`` to ``end``: at each version the one reaching furthest (a bundle over
    its singles), marked or not.

    :raises ValueError: when the files do not connect ``start`` to ``end``: no file leaves a version on the way, or
        one does not reach past where it leaves or reaches beyond ``end``
    """
    leaving: dict[int, Mapping[str, Any]] = {}
    for entry in entries:
        if entry["kind"] in _LEVELS:
            at = int(entry["from"])
            if at not in leaving or int(entry["to"]) > int(leaving[at]["to"]):
                leaving[at] = entry
    steps = []
    at = start
    while at != end:
        step = leaving.get(at)
        # Why a ValueError, not the bare KeyError (2026-12-05): the writer's own chain always connects, but a chain
        # read back for a check may not, and the reader of the merged rows says so as the chain's fault
        if step is None or not at < int(step["to"]) <= end:
            raise ValueError(f"the live chain does not connect version {start} to {end}: no file takes {at} on")
        steps.append(step)
        at = int(step["to"])
    return steps


def _checked_size(path: Path, entry: Mapping[str, Any]) -> None:
    """refuse a file whose size is not the one its listing names (``bytes``): cut short or written over, so its
    streams are not the ones listed. One ``stat``, no byte read. Blocking.

    :raises FileNotFoundError: when the file is not there
    :raises DeltaFileUnreadableError: when its size is not the listed one
    """
    size = path.stat().st_size
    if size != int(entry["bytes"]):
        raise DeltaFileUnreadableError(f"{path}: {size} bytes on the volume, {entry['bytes']} listed")


def _merged_full(
    directory: Path,
    full: Mapping[str, Any],
    steps: Sequence[Mapping[str, Any]],
    rules: Mapping[str, Any],
) -> dict[str, Any]:
    """every declared table's rows after ``full`` with ``steps`` (delta files, oldest first, connected) folded and
    applied: the full's rows, cast to the declared schema (a table the full lacks is empty), then the steps' folded
    change (:func:`_combine_files`, :func:`_applied`), each table in the order a file holds it (:func:`_ordered`).
    What a full rebuilt by merge holds, and what a reader holds after loading the full and its chain: one code path
    for both (2026-12-05), so the check of a chain can never disagree with the fold. Blocking, CPU.

    :raises FileNotFoundError: when a file is not there
    :raises DeltaFileUnreadableError: when a file's size is not its listed one, or its bytes are not this format
    :raises ValueError: when a delta names a table the set does not declare
    """
    for entry in (full, *steps):
        _checked_size(directory / entry["name"], entry)
    base = _read_file(directory / full["name"])
    changes = _combine_files(directory, steps, rules)
    rows = {}
    for name, rule in rules.items():
        held = base[name] if name in base else rule.full_schema.empty_table()
        held = held.cast(rule.full_schema)
        rows[name] = _ordered(_applied(held, changes[name], rule) if name in changes else held, rule)
    return rows


def _defined(entry: dict[str, Any], rules: Mapping[str, Any], tables: Iterable[str]) -> dict[str, Any]:
    """``entry`` (a file just saved) with the definition it was written under: each of ``tables``' declared columns'
    and key's digest (:data:`_DEFINED_KEY`, :func:`_definition_digest`), in the same JSON the entry is listed in."""
    entry[_DEFINED_KEY] = {name: rules[name].digest for name in sorted(tables)}
    return entry


def _streams_defined(path: Path) -> dict[str, str]:
    """the definition a file was written under, read from its own streams' schemas: each table's rows stream's columns
    digest (:func:`_columns_digest`; a cleared prefix's stream says nothing of the columns). For an entry listed before
    the definition was recorded alone (:func:`_fitted`). A stream says nothing of its table's key, so the answer is the
    columns-only form, compared as such (:func:`_fits`). Blocking: the file memory-mapped and its streams walked, no
    column decoded (uncompressed IPC reads zero-copy)."""
    return {name: _columns_digest(rows.schema) for name, clears, rows in _streams_in(path) if clears is None}


def listing_unfit(defined: ListedDefinitions, tables: Mapping[str, Any]) -> tuple[str, ...]:
    """every way a live chain, as its listing records its definitions (:attr:`FileSetPositions.defined`), does not
    fit ``tables``, as the writer of its next version would refuse it (:func:`_fitted`): a table an entry holds that
    is declared with other columns or another key (each record compared in its own form, :func:`_fits`); for the full,
    a table declared that it does not hold. Empty when it fits. An entry that records no definition says nothing here
    (the writer reads its streams once, at the write) and a first view is not of the chain's data. Memory only: a few
    digests a table, nothing read.

    WHY before the keys (the owner's ruling, 2026-12-11 06:06Z: a key change is a definition change, rebuilt whole):
    the pass reads a cut's moved keys before its write compares the definition, and a range of the copy's files keyed
    the old way refuses that read (``moved_keys.DeltaKeyMismatchError``) before the cut is ever answered
    ``Wrote.REDEFINED``, so a re-keyed cut stayed stale until a person acted. Decided from the listing the claim read
    already, a cut so named reads no key and no row.

    :param defined: the chain's recorded definitions
    :ptype defined: ListedDefinitions
    :param tables: each declared table (``FileSetSpec.tables``: its ``schema`` and ``key``)
    :ptype tables: Mapping[str, FileSetTable]
    :return: each misfit, ``<kind>: <table> ...``, in chain order
    :rtype: tuple[str, ...]
    """
    wanted = {
        name: (_definition_digest(table.schema, table.key), _columns_digest(table.schema))
        for name, table in tables.items()
    }
    unfit: list[str] = []
    for kind, pairs in defined:
        if pairs is None or kind == "first":
            continue
        held = dict(pairs)
        unfit += [
            f"{kind}: {name} was written with other columns or another key"
            for name, digest in sorted(held.items())
            if name in wanted and digest != (wanted[name][0] if digest.startswith(_KEYED_FORM) else wanted[name][1])
        ]
        if kind == "full":
            unfit += [f"{kind}: holds no {name}" for name in sorted(wanted) if name not in held]
    return tuple(unfit)


def _fitted(
    directory: Path, files: Sequence[Mapping[str, Any]], rules: Mapping[str, Any]
) -> tuple[list[dict[str, Any]], tuple[str, ...]]:
    """the live chain as the next version lists it, each file's definition recorded, and every way it does not fit
    the declared one (empty when it fits): a table the file holds that the set declares with other columns or another
    key (each record compared in its own form, :func:`_fits`); for the full, a table the set declares that it does not
    hold. A table the file holds and the set no longer declares does
    not unfit it (a caller's narrower spec writes deltas of the tables it declares, as ever).

    **Costs nothing for a chain written under this code** (the owner's ruling: by the cut's own listing, no whole-table
    read): the entries say their definition, so the check is a compare of a few digests a file of the ``live.json``
    the job already read; no file opened, nothing listed. **An entry listed before the definition was recorded**
    (no :data:`_DEFINED_KEY`; a writer from before it, or an older pod in a rollout) is read once, from its own
    streams' schemas (:func:`_streams_defined`), and the chain this version lists carries the answer, so no writer
    after reads it again. Why read and not "unknown means rebuild": at the upgrade every cut's chain is such, and a
    rebuild of each would be a full write of every cut of every set for no change of definition. Blocking.

    :return: the chain, each entry a new mapping, and the reasons it does not fit (``<name>: ...``)
    :rtype: tuple[list[dict[str, Any]], tuple[str, ...]]
    """
    chain: list[dict[str, Any]] = []
    unfit: list[str] = []
    for listed in files:
        entry = dict(listed)
        defined = entry.get(_DEFINED_KEY)
        if defined is None:
            defined = _streams_defined(directory / entry["name"])
            entry[_DEFINED_KEY] = defined
        unfit += [
            f"{entry['name']}: {name} was written with other columns or another key"
            for name, digest in sorted(defined.items())
            if name in rules and not _fits(digest, rules[name])
        ]
        if entry["kind"] == "full":
            unfit += [f"{entry['name']}: holds no {name}" for name in sorted(rules) if name not in defined]
        chain.append(entry)
    return chain, tuple(unfit)


def write_file_set_version_job(
    root: str,
    set_name: str,
    cut: str,
    version: int,
    data_time: str,
    plans: tuple[TablePlan, ...],
    changes: tuple[tuple[str, str | None, str | None], ...],
    fan_out: int,
    levels: int,
    full_share: float,
    handoff: tuple[str, str, tuple[str, ...], int] | None,
    lent: LentRows = (),
    start: PositionPairs | None = None,
    reached: PositionPairs | None = None,
    clears: tuple[tuple[str, tuple[str, ...]], ...] = (),
    data_version: int | None = None,
) -> str:
    """write one version's files: its delta; a bundle when its group fills (and a second-level one when that group
    does); a full when the deltas since the last full reach ``full_share`` of its bytes; then its record, and move the
    live chain to it. In a worker process (:meth:`~threetears.core.collections.file_sets.FileSetWriter.write_version`).

    A table whose change clears key prefixes (``clears``) has them written before its rows, and the delta is listed
    under its marked kind, ``md``; a bundle folding a marked file is marked too, and a full rebuilt over one applies
    its clears (the module's "A cleared prefix").

    The source positions, when given, are listed with the files: the delta's entry carries ``start`` and
    ``reached``; a bundle's, the ``start`` of the first delta it merges (when that delta's entry has one) and this
    version's ``reached``; a full rebuilt here, ``reached`` alone; the record and the live chain, ``start`` and
    ``reached``. No data file's bytes change with them. ``data_version``, when given (the caller's version of the data
    the rows were read at), is listed on every file this version writes (its delta, a bundle, a full rebuilt here: each
    holds the data through this version), the record and the live chain.

    A version already recorded is answered with its record and nothing written: a second writer stops.

    :param root: the delta files' root
    :ptype root: str
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param version: the version, after the live one
    :ptype version: int
    :param data_time: the time of the version's data (:func:`file_set_time`)
    :ptype data_time: str
    :param plans: every table's declaration
    :ptype plans: tuple[TablePlan, ...]
    :param changes: each changed table, its rows' and its deletes' names in the hand-off (None for none)
    :ptype changes: tuple[tuple[str, str | None, str | None], ...]
    :param fan_out: files a bundle merges
    :ptype fan_out: int
    :param levels: bundle levels, 1 or 2
    :ptype levels: int
    :param full_share: the share of the full's bytes the deltas since it reach before a new full
    :ptype full_share: float
    :param handoff: the shared-memory hand-off's ``(root, id, tables, bytes)``; None when nothing changed
    :ptype handoff: tuple | None
    :param lent: rows lent from claimed results, mapped where they are (:data:`LentRows`)
    :ptype lent: LentRows
    :param data_version: the caller's version of the data the rows were read at, listed with the files
        (:data:`_DATA_VERSION_KEY`); None lists none
    :ptype data_version: int | None
    :param clears: each table whose change clears key prefixes, and the names its prefixes go by among the given rows
        (each one width's prefixes, one a row: the key's first ``k`` columns; a table of no column the empty prefix,
        every row); every such table is in ``changes``
    :ptype clears: tuple[tuple[str, tuple[str, ...]], ...]
    :return: the version's record, JSON, with the cut's time index under ``times`` as ``live.json`` holds it after
        the job (the module's "A write answers the index it left")
    :rtype: str
    :raises LookupError: when the cut has no full yet (write one first)
    :raises VersionOvertakenError: (a ``ValueError``) when the version is not after the live one
    :raises FileSetRedefinedError: when the live files were written under another definition than ``plans``; nothing
        written (the module's "A file's definition, recorded")
    :raises ValueError: when a change does not fit its table (a prefix that is no leading slice of the key or holds a
        null included)
    """
    _require_arrow()
    directory = file_set_dir(Path(root), set_name, cut)
    done = _already(directory, version)
    if done is not None:
        return done
    live = _read_json(directory / _LIVE)
    if live is None:
        raise LookupError(f"file set {set_name}/{cut} has no full yet: write one before its deltas")
    previous = int(live["live"]["version"])
    if version <= previous:
        raise VersionOvertakenError(set_name, cut, version, previous)
    rules = _rules(plans)
    # decided before anything is saved, so a refused version leaves no file unlisted (the 2026-12-10 dev log: 252
    # cuts each saved a delta, read their whole full and failed its cast, the delta orphaned)
    chain, unfit = _fitted(directory, live["live"]["files"], rules)
    if unfit:
        raise FileSetRedefinedError(set_name, cut, version, unfit)
    cleared = dict(clears)
    unchanged = sorted(set(cleared) - {name for name, _, _ in changes})
    if unchanged:
        raise ValueError(f"file set {set_name}/{cut}: prefixes cleared from {unchanged}, which no change names")
    with _given(handoff, lent) as given:
        delta = {}
        for name, rows_name, deletes_name in changes:
            if name not in rules:
                raise ValueError(f"file set {set_name}/{cut}: a change to {name!r}, which it does not declare")
            rows = None if rows_name is None else given[rows_name]
            deletes = None if deletes_name is None else given[deletes_name]
            prefixes = _cleared([given[held] for held in cleared.get(name, ())], rules[name])
            delta[name] = _Change(_delta_rows(rows, deletes, rules[name]), prefixes)
        saved = _defined(_saved_changes(directory, "d", previous, version, delta, rules), rules, delta)
        written = [_positioned(saved, start, reached, data_version)]
    chain.append(written[0])
    full = chain[0]
    # a bundle for each level whose group the new file filled: singles since the last bundle, then bundles since the
    # last second-level one, marked or not (a bundle of a marked file is marked: _saved_changes)
    for level in (1, 2)[:levels]:
        kind = f"b{level}"
        since = max(
            (int(entry["to"]) for entry in chain if _LEVELS.get(entry["kind"]) == level), default=int(full["to"])
        )
        group = [entry for entry in chain if _LEVELS.get(entry["kind"]) == level - 1 and int(entry["from"]) >= since]
        if len(group) < fan_out:
            break
        bundle = _combine_files(directory, group, rules)
        begins = int(group[0]["from"])
        entry = _defined(_saved_changes(directory, kind, begins, version, bundle, rules), rules, bundle)
        # a bundle starts where its first delta did and reaches where this version does
        entry = _positioned(entry, None if reached is None else _pairs_of(group[0], _START_KEY), reached, data_version)
        written.append(entry)
        chain.append(entry)
    since_full = sum(int(entry["bytes"]) for entry in chain if _LEVELS.get(entry["kind"]) == 0)
    if since_full >= full_share * int(full["bytes"]):
        rows = _merged_full(directory, full, _cover(chain, int(full["to"]), version), rules)
        entry = _defined(_saved(directory, "full", version, version, rows), rules, rules)
        entry = _positioned(entry, None, reached, data_version)
        written.append(entry)
        chain = [entry]
        log.info(
            "file set full rebuilt by merge",
            extra={"extra_data": {"set": set_name, "cut": cut, "version": version, "bytes": entry["bytes"]}},
        )
    carried = _carried_first(directory, live)
    record = _record(version, previous, data_time, written, chain, start, reached, carried, data_version)
    return _finish(directory, record)


def write_file_set_first_job(
    root: str,
    set_name: str,
    cut: str,
    version: int,
    tables: tuple[tuple[str, str], ...],
    handoff: tuple[str, str, tuple[str, ...], int] | None,
    lent: LentRows = (),
) -> str:
    """write the live version's first view (``first/<v>-<v>.arrow``, its gzip beside it) and its record
    (``firsts/<v>.json``), each once: a first view already written for the version stands and is the answer. In a
    worker process (:meth:`~threetears.core.collections.file_sets.FileSetWriter.write_first`).

    Should a newer version go live while this runs, the first view is still written and its version's record names
    it; the live chain, at the newer version, does not, and carries what that version's writer found instead (the
    module's "A first view carried"). Once written, this version's own replaces any first view its chain carries,
    and the next version's record carries it on.

    :param root: the delta files' root
    :ptype root: str
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param version: the live version
    :ptype version: int
    :param tables: each table and its rows' name in the hand-off
    :ptype tables: tuple[tuple[str, str], ...]
    :param handoff: the shared-memory hand-off's ``(root, id, tables, bytes)``
    :ptype handoff: tuple | None
    :param lent: rows lent from claimed results, mapped where they are (:data:`LentRows`)
    :ptype lent: LentRows
    :return: the version's record with the first view in it, JSON, with the cut's time index under ``times`` as
        ``live.json`` holds it (the module's "A write answers the index it left")
    :rtype: str
    :raises LookupError: when the cut has no full yet
    :raises ValueError: when the version is not the live one
    """
    _require_arrow()
    directory = file_set_dir(Path(root), set_name, cut)
    live = _read_json(directory / _LIVE)
    if live is None:
        raise LookupError(f"file set {set_name}/{cut} has no full yet: a first view follows its version's files")
    held = int(live["live"]["version"])
    if version != held:
        raise ValueError(
            f"file set {set_name}/{cut}: version {version} is not the live {held}; a first view is the live one's"
        )
    record = _read_json(directory / _VERSIONS / f"{version}.json")
    assert record is not None  # noqa: S101 -- a version's record is written before live.json moves to it
    # a first view is a view of its version's rows, so it reaches where the version does; taken from the record,
    # never given, so the two cannot disagree
    reached = _pairs_of(record, _REACHED_KEY)
    # a first view moves no live.json: the index the answer carries is the one read above
    times = _times_of(live)
    side = directory / _FIRSTS / f"{version}.json"
    if side.exists():
        # the version's first view is written: it stands, and is the answer, said to be found
        return _answer(directory, record, existed=True, times=times)
    with _given(handoff, lent) as given:
        rows = {name: given[handed].combine_chunks() for name, handed in tables}
        entry = _positioned(_saved(directory, "first", version, version, rows), None, reached)
    body = {"format": _RECORD_FORMAT, "version": str(version), "first": entry}
    # another writer's first view record landing since the check above is the answer too, said to be found
    existed = not _write_once(side, json.dumps(body, sort_keys=True).encode())
    return _answer(directory, record, existed=existed, times=times)


def read_live_record(root: Path, set_name: str, cut: str, *, with_times: bool = False) -> dict[str, Any] | None:
    """the cut's live chain as ``live.json`` holds it, or None when it has none yet; with ``with_times``, its time
    index too, from the same read. Blocking: two file reads by name (``live.json``, then the live version's
    ``firsts/<v>.json``, there or not), no listing.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param with_times: add the time index under ``times``
    :ptype with_times: bool
    :return: ``{version, data_time, files}``, each file ``{kind, from, to, name, bytes, gzip_bytes}`` (no
        ``gzip_bytes`` in a record written before gzips were stored, no ``data_time`` before times were); the live
        version's own first view, when one was written, last; else the first view the chain carries (an older
        version's, ``to`` before the live ``version``: the module's "A first view carried"), last; else none. With
        ``with_times``, ``times``: ``{blocks, open}``, each
        block ``{kind: "times", from, to, name, bytes, gzip_bytes, earliest}``, each open entry ``{version,
        data_time}``, oldest first; both empty for a cut whose ``live.json`` predates the index. The chain and each
        file carry ``start`` and ``reached`` when their writer gave source positions (:func:`read_live_positions`
        types the chain's; :meth:`FileSetPositions.of` a file's), absent otherwise
    :rtype: dict[str, Any] | None
    """
    directory = file_set_dir(root, set_name, cut)
    body = _read_json(directory / _LIVE)
    if body is None:
        return None
    live = _live_with_first(body["live"], _first_entry(directory, body["live"]["version"]))
    if with_times:
        live[_TIMES] = _times_of(body)
    return live


def read_live_merged(root: Path, set_name: str, cut: str, plans: Sequence[TablePlan]) -> tuple[int, dict[str, Any]]:
    """the rows a reader holds after loading the cut's live full and applying its live chain: ``live.json`` read, then
    the full it names, then the fewest of its delta files that take the full to the live version (at each version
    the file reaching furthest, a bundle over its singles, as a browser holding nothing plans it), folded and applied
    as the module's "How rows merge" and "A cleared prefix" say. The same code path a full rebuilt by merge is
    made by, so the answer is what that full would hold. Blocking.

    **Whole-cut work, for an operator check or a test.** It reads the cut's full and decodes every row of it, then
    merges: run it in a worker process (a :class:`~threetears.core.process_workers.ProcessWorkers` job), never in a
    serving process, and never per change. It reads only what ``live.json`` names, by the set and cut (one JSON read,
    then one read per file taken, each checked against its listed size first); it lists no directory and opens no
    other version's record or file. The live version's first view is not read: it is a view's own tables, not the
    set's.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param plans: every table's declaration, as the writer is given them
        (:meth:`~threetears.core.collections.file_sets.FileSetSpec.plans`)
    :ptype plans: Sequence[TablePlan]
    :return: the live version, and table -> its rows: every declared table (empty when it holds none), its declared
        columns and schema (metadata naming the table), in the order a file holds it (a sequence's by its order column
        then key, a newest-value table's by key)
    :rtype: tuple[int, dict[str, pyarrow.Table]]
    :raises LookupError: when the cut has no ``live.json`` yet (no full written)
    :raises FileNotFoundError: when a file the chain names is not there
    :raises ~threetears.core.collections.delta_files.DeltaFileUnreadableError: when a file the chain names is there
        but is not its listed size, or its bytes are not this format's
    :raises ValueError: when the chain does not connect (it does not start with a full, or no file takes a version on
        to the live one), a file names a table ``plans`` does not declare, or the set's name or the cut is not well
        formed
    """
    body, rows = _read_merged(root, set_name, cut, plans)
    return int(body["live"]["version"]), rows


def read_live_merged_listed(
    root: Path, set_name: str, cut: str, plans: Sequence[TablePlan]
) -> tuple[FileSetPositions, dict[str, Any]]:
    """:func:`read_live_merged`, with where the live chain stands as :func:`read_live_positions` answers it, from the
    same one read of ``live.json``: its version (:attr:`FileSetPositions.version`), positions, recorded definitions
    and the data version its newest version's rows were read at (:attr:`FileSetPositions.data_version`, None when not
    recorded). Whole-cut work, as :func:`read_live_merged`: an operator check's, in a worker process.

    WHY one read (owner-approved, cobalt dev 2026-12-16): a check holding a cut's merged files to a copy judges them by
    the data version they record; read from a second ``live.json`` read, a version landing between the two would pair
    one version's rows with another's data version.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param plans: every table's declaration, as the writer is given them
    :ptype plans: Sequence[TablePlan]
    :return: where the chain stands (its ``version`` set), and table -> its rows, as :func:`read_live_merged`
    :rtype: tuple[FileSetPositions, dict[str, pyarrow.Table]]
    :raises LookupError: when the cut has no ``live.json`` yet (no full written)
    :raises FileNotFoundError: when a file the chain names is not there
    :raises ~threetears.core.collections.delta_files.DeltaFileUnreadableError: when a file the chain names is there
        but is not its listed size, or its bytes are not this format's
    :raises ValueError: as :func:`read_live_merged`
    """
    body, rows = _read_merged(root, set_name, cut, plans)
    return _live_positions(body), rows


def _read_merged(
    root: Path, set_name: str, cut: str, plans: Sequence[TablePlan]
) -> tuple[Mapping[str, Any], dict[str, Any]]:
    """``live.json`` as read once, and the rows its chain merges to (:func:`read_live_merged`). Blocking."""
    _require_arrow()
    directory = file_set_dir(root, set_name, cut)
    body = _read_json(directory / _LIVE)
    if body is None:
        raise LookupError(f"file set {set_name}/{cut} has no live chain: no full is written yet")
    live = body["live"]
    version = int(live["version"])
    files = list(live["files"])
    if not files or files[0]["kind"] != "full":
        raise ValueError(f"file set {set_name}/{cut}: the live chain does not start with a full")
    full = files[0]
    steps = _cover(files[1:], int(full["to"]), version)
    return body, _merged_full(directory, full, steps, _rules(plans))


def _stream_schemas(path: Path) -> Iterator[tuple[str, Any]]:
    """a file's rows streams' schemas, each with its table, in order: each stream's schema message read and its batch
    messages stepped over, never decoded or decompressed (``MessageReader`` hands each body as a slice of the mapped
    file). A cleared prefix's stream is left out (it says nothing of the columns). Blocking.

    :raises FileNotFoundError: when the file is not there
    :raises DeltaFileUnreadableError: when its bytes are not IPC streams, or a stream names no table
    """
    _require_arrow()
    with pa.memory_map(str(path)) as source:
        whole = source.read_buffer()
    reader = pa.BufferReader(whole)
    while reader.tell() < whole.size:
        with _unreadable(path):
            messages = pa_ipc.MessageReader.open_stream(reader)
            schema = pa_ipc.read_schema(messages.read_next_message())
            for _message in messages:
                pass
        named = _stream_table(path, schema)
        if (schema.metadata or {}).get(_CLEARS_METADATA.encode()) is None:
            yield named, schema


def read_live_full_schemas(
    root: Path, set_name: str, cut: str, keys: Mapping[str, Sequence[str]]
) -> tuple[int, dict[str, Any]]:
    """the columns of each of ``keys``' tables as the cut's live full holds them, each held to the definition its
    ``live.json`` entry records (:data:`_DEFINED_KEY`): what a reader that never wrote a table needs to declare it to
    :func:`read_live_merged`. ``live.json`` read by the set and cut, then the full it names: one ``stat`` against its
    listed size, the file memory-mapped and each stream's schema read, no row decoded (:func:`_stream_schemas`). No
    directory listed, no other file opened. Blocking, IO.

    Each schema is compared to the digest the full's entry records, in the form it was recorded in (:func:`_fits`: a
    keyed digest against the schema and the key given, a columns-only one against the schema alone), so a schema read
    is the one the writer declared, never a guess: a full whose entry records no definition, that holds none of a
    table asked, or whose stream's columns are not the recorded ones is refused.

    WHY (reports' file check after a pod roll, 2026-12-14 on dev: 969 of 1,075 cuts not checked): a replica learns a
    derived table's columns only when it recomputes it, and a finished set recomputes nothing, so its files could not
    be merged. The columns are in the files; read once a report, they declare every cut's merge.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param keys: each table asked, and its key columns in key order
    :ptype keys: Mapping[str, Sequence[str]]
    :return: the live version, and table -> its columns as the full's stream holds them (no metadata)
    :rtype: tuple[int, dict[str, pyarrow.Schema]]
    :raises LookupError: when the cut has no ``live.json`` yet (no full written)
    :raises FileNotFoundError: when the full is not there
    :raises ~threetears.core.collections.delta_files.DeltaFileUnreadableError: when the full is not its listed size,
        or its bytes are not this format's
    :raises FullSchemaUnfitError: when the full's entry records no definition, the full holds no stream of a table
        asked or its entry no digest of it, or a stream's columns are not the recorded ones
    :raises ValueError: when the chain does not start with a full, or the set's name or the cut is not well formed
    """
    _require_arrow()
    directory = file_set_dir(root, set_name, cut)
    body = _read_json(directory / _LIVE)
    if body is None:
        raise LookupError(f"file set {set_name}/{cut} has no live chain: no full is written yet")
    live = body["live"]
    files = list(live["files"])
    if not files or files[0]["kind"] != "full":
        raise ValueError(f"file set {set_name}/{cut}: the live chain does not start with a full")
    full = files[0]
    defined = full.get(_DEFINED_KEY)
    if not isinstance(defined, Mapping):
        raise FullSchemaUnfitError(set_name, cut, "its full's entry records no definition to hold its columns to")
    path = directory / full["name"]
    _checked_size(path, full)
    held = dict(_stream_schemas(path))
    found: dict[str, Any] = {}
    for name in sorted(keys):
        schema, recorded = held.get(name), defined.get(name)
        if schema is None or not isinstance(recorded, str):
            raise FullSchemaUnfitError(set_name, cut, f"its full holds no {name} with a recorded definition")
        wanted = _definition_digest(schema, keys[name]) if recorded.startswith(_KEYED_FORM) else _columns_digest(schema)
        if recorded != wanted:
            raise FullSchemaUnfitError(
                set_name, cut, f"its full's {name} stream is not the definition its entry records"
            )
        found[name] = schema.remove_metadata()
    return int(live["version"]), found


def _singles_back(files: Sequence[Mapping[str, Any]], version: int, where: str) -> list[Mapping[str, Any]]:
    """the live chain's singles (each one version's delta, marked or not), newest first, from ``version`` back to its
    full, then the full: the walk :func:`read_live_group` takes. Bundles are left out: each folds singles the chain
    lists too, and a single is the smaller read. Memory only (``live.json``'s entries).

    :raises ValueError: when the chain does not start with a full, or its singles do not connect the full to
        ``version``
    """
    if not files or files[0]["kind"] != "full":
        raise ValueError(f"file set {where}: the live chain does not start with a full")
    full = files[0]
    begins = int(full["to"])
    by_end = {int(entry["to"]): entry for entry in files[1:] if _LEVELS.get(entry["kind"]) == 0}
    walk: list[Mapping[str, Any]] = []
    at = version
    while at != begins:
        step = by_end.get(at)
        if step is None or not begins <= int(step["from"]) < at:
            raise ValueError(f"file set {where}: the live chain's deltas do not connect version {begins} to {version}")
        walk.append(step)
        at = int(step["from"])
    walk.append(full)
    return walk


def _table_streams(path: Path, table: str) -> tuple[list[tuple[int | None, Any]], int]:
    """one table's streams in a file, each its cleared width (:func:`_stream_width`) and rows, and the bytes they
    take (:func:`_tables_streams` asked for one table). Blocking.

    :raises DeltaFileUnreadableError: when the bytes are not this format, or a stream names no table
    """
    read = _tables_streams(path, frozenset({table}))
    return read.found.get(table, []), read.streamed_bytes


@dataclass(frozen=True, slots=True)
class _Streams:
    """what :func:`_tables_streams` found in a file and what that took.

    :ivar found: the named tables' streams, by table, each its cleared width and rows
    :ivar streamed_bytes: bytes of the named tables' streams decoded
    :ivar rows_decoded: rows of those streams (rows and cleared prefixes alike)
    :ivar streams_passed: other tables' streams passed by their messages' headers, never decoded
    """

    found: dict[str, list[tuple[int | None, Any]]]
    streamed_bytes: int
    rows_decoded: int
    streams_passed: int


def _tables_streams(path: Path, tables: frozenset[str]) -> _Streams:
    """the named tables' streams in a file, by table, each its cleared width (:func:`_stream_width`) and rows, and
    what the read took (:class:`_Streams`); every other table's stream passed by its messages' headers, its body
    never decoded. Blocking: the file memory-mapped (uncompressed IPC: a passed stream's pages are not read past its
    headers).

    :raises DeltaFileUnreadableError: when the bytes are not this format, or a stream names no table
    """
    with pa.memory_map(str(path)) as source:
        whole = source.read_buffer()
    reader = pa.BufferReader(whole)
    found: dict[str, list[tuple[int | None, Any]]] = {}
    streamed = 0
    decoded = 0
    passed = 0
    while reader.tell() < whole.size:
        begins = reader.tell()
        with _unreadable(path):
            messages = pa_ipc.MessageReader.open_stream(reader)
            named = _stream_table(path, pa_ipc.read_schema(messages.read_next_message()))
            if named in tables:
                reader.seek(begins)
                rows = pa_ipc.open_stream(reader).read_all()
                found.setdefault(named, []).append((_stream_width(path, named, rows), rows))
                streamed += reader.tell() - begins
                decoded += rows.num_rows
            else:
                for _message in messages:
                    pass  # another table's stream: its messages passed, to its end
                passed += 1
    return _Streams(found, streamed, decoded, passed)


def _group_of(
    entry: Mapping[str, Any], streams: Sequence[tuple[int | None, Any]], rule: Any, asked: tuple[str, str]
) -> Any:
    """the group a file holds of a table, from that table's streams in it: a full's rows, which hold at most one value
    of the key's first column; or a delta's rows after a clear of the whole group (the empty prefix, or one value of
    the key's first column with every row under it), its delete markers dropped (a key deleted after the clear holds
    no row). Cast to the declared schema, in the order a file holds it. Blocking, CPU: one group's rows.

    :param asked: the set and the cut, for a refusal's words
    :ptype asked: tuple[str, str]
    :raises LiveGroupUnfitError: when the file holds more than one group, or changed the table in part
    :raises DeltaFileUnreadableError: when the table has no single rows stream there, or a full holds a cleared prefix
    """
    set_name, cut = asked
    rows = [held for width, held in streams if width is None]
    clears = {width: held for width, held in streams if width is not None}
    if len(rows) != 1 or (entry["kind"] == "full" and clears):
        raise DeltaFileUnreadableError(
            f"file set {set_name}/{cut} {entry['name']}: {len(rows)} rows streams of {rule.name!r} and "
            f"{len(clears)} widths cleared, which no writer writes there"
        )
    group = rows[0]
    first = rule.key[:1]
    if entry["kind"] == "full":
        # a full holds every row of the cut: one group only when the rows hold one value of the group column
        whole = len(pc.unique(group.column(first[0]))) <= 1
    else:
        # a delta holds the whole group only when its change cleared it first, and wrote nothing outside it
        whole = 0 in clears or (
            set(clears) == {1}
            and clears[1].num_rows == 1
            and len(rows_named(group, clears[1], first)) == group.num_rows
        )
        group = group.filter(pc.invert(_deleted(group))).drop_columns([DELETED_COLUMN])
    if not whole:
        raise LiveGroupUnfitError(
            set_name, cut, rule.name, f"{entry['name']} holds more than one group of it, or changed it in part"
        )
    return _ordered(group.cast(rule.full_schema), rule)


def _holds(entry: Mapping[str, Any], rule: Any) -> bool | None:
    """whether a listed file holds a table, by its recorded definitions alone: True or False, or None when its entry
    records none (a file written before they were), which only its streams can answer. Memory only."""
    defined = entry.get(_DEFINED_KEY)
    return None if defined is None else rule.name in defined


def read_live_group(root: Path, set_name: str, cut: str, table: str, plans: Sequence[TablePlan]) -> LiveGroup:
    """a cut's live group of one table: the rows of the table the cut holds now, read from the newest file of the
    live chain that holds the table, its one stream (a delta's: with its cleared prefix). For a table each write
    holds as the cut's whole group: key the group's column first, every write replacing the group whole (a full; a
    delta clearing the empty prefix, or the group's one value of the key's first column, before its rows), as a by-scope
    derived table is in its scope's cut. Blocking, CPU: run it in a worker process (a
    :class:`~threetears.core.process_workers.ProcessWorkers` job, the caller's own compute job), never in a serving
    process. It holds no state, starts no thread and answers rows only, so it is safe to call there.

    **Key:** (set, cut, table). It reads ``live.json`` by the set and cut (one JSON read), then walks the live chain's
    singles newest first, back to its full, and opens the first that holds the table.

    **What it reads.** When the newest single (or, with none since it, the full) holds the table: ``live.json`` and
    that one file, one stream of it decoded (the group's rows, at most the group); every other table's stream in the
    file is passed by its message headers. When the newest N singles do not hold it: those N are passed by their
    entries in ``live.json`` alone (each records the tables it holds), and the N + 1th file is read as above. The walk
    is bounded by the listing since the last full: at most the singles the chain lists after it (a new full is written
    once the deltas since reach ``full_share`` of its bytes), then the full. A single whose entry records no
    definitions (written before they were) is opened and its streams' headers read to learn whether it holds the
    table; :attr:`LiveGroup.files_opened` counts it. Nothing else is opened: no other cut's file, no bundle, no record,
    no directory listed, no version above the live one. Nothing about it grows with the set's other cuts.

    **What it answers when there is none.** A cut with no live chain, or a live chain no file of which holds the
    table, is refused by name (:class:`LiveGroupMissingError`), never answered as a group of no rows. A group written
    empty (a full or whole-group delta holding the table with no row) is answered as that: no row.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param table: the table
    :ptype table: str
    :param plans: the set's declarations, as the writer is given them
        (:meth:`~threetears.core.collections.file_sets.FileSetSpec.plans`); ``table`` among them
    :ptype plans: Sequence[TablePlan]
    :return: the group, where it was read from and what the read took
    :rtype: LiveGroup
    :raises LiveGroupMissingError: (a ``LookupError``) when the cut has no live chain, or no listed file holds the table
    :raises LiveGroupUnfitError: when the table is a sequence, the file holding it holds more than one group or
        changed it in part, or was written under another definition than ``plans`` gives it
    :raises FileNotFoundError: when the file the chain names is not there
    :raises ~threetears.core.collections.delta_files.DeltaFileUnreadableError: when that file is not its listed size,
        or its bytes are not this format's
    :raises ValueError: when ``plans`` does not declare the table, the chain does not connect, or the set's name or
        the cut is not well formed
    """
    _require_arrow()
    directory = file_set_dir(root, set_name, cut)
    rule = _rules(plans).get(table)
    if rule is None:
        raise ValueError(f"file set {set_name}/{cut}: {table!r} is not among the tables declared")
    if rule.kind != "newest":
        raise LiveGroupUnfitError(set_name, cut, table, f"it merges as {rule.kind!r}, not replaced whole by its key")
    body = _read_json(directory / _LIVE)
    if body is None:
        raise LiveGroupMissingError(set_name, cut, table, "the cut has no live chain: no full is written yet")
    live = body["live"]
    version = int(live["version"])
    opened = 0
    found: LiveGroup | None = None
    for entry in _singles_back(live["files"], version, f"{set_name}/{cut}"):
        holds = _holds(entry, rule)
        if holds is False:
            continue
        path = directory / entry["name"]
        _checked_size(path, entry)
        streams, streamed = _table_streams(path, table)
        opened += 1
        if not streams:
            continue
        recorded = entry.get(_DEFINED_KEY, {}).get(table)
        # no rows stream: the declared columns stand in, and the group's read refuses the file as unreadable
        rows_schema = next((held.schema for width, held in streams if width is None), rule.full_schema)
        fits = _fits(recorded, rule) if recorded is not None else _columns_digest(rows_schema) == rule.columns_digest
        if not fits:
            raise LiveGroupUnfitError(set_name, cut, table, f"{entry['name']} was written under another definition")
        rows = _group_of(entry, streams, rule, (set_name, cut))
        found = LiveGroup(version, int(entry["to"]), str(entry["name"]), rows, opened, streamed)
        break
    if found is None:
        raise LiveGroupMissingError(set_name, cut, table, "no file of its live chain holds the table")
    return found


def read_live_positions(root: Path, set_name: str, cut: str) -> FileSetPositions | None:
    """where the cut's live chain stands, per source: the newest version's ``reached`` (and, for a delta version, its
    ``start``), as ``live.json`` lists them, that version (:attr:`FileSetPositions.version`) and the data version its
    rows were read at (:attr:`FileSetPositions.data_version`, None when not recorded), or None when the cut has no
    chain yet. A chain written without positions
    (or before they were recorded) answers both None (:attr:`FileSetPositions.recorded` False), never an error.

    **No whole read.** One read of ``live.json``, a few KB: no data file is opened, no first view's record read, no
    directory listed. This is what any pod reads to find where a set stands and carry on from it.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :return: the positions, or None before the cut's first full
    :rtype: FileSetPositions | None
    :raises ValueError: when the set's name or the cut is not well formed
    """
    body = _read_json(file_set_dir(root, set_name, cut) / _LIVE)
    return None if body is None else _live_positions(body)


def _live_positions(body: Mapping[str, Any]) -> FileSetPositions:
    """where a ``live.json`` (as read) says its chain stands: the newest version's positions and data version, that
    version, and each entry's recorded definition. Memory only."""
    defined = tuple(
        (str(entry["kind"]), None if entry.get(_DEFINED_KEY) is None else tuple(sorted(entry[_DEFINED_KEY].items())))
        for entry in body["live"]["files"]
    )
    return replace(FileSetPositions.of(body["live"]), version=int(body["live"]["version"]), defined=defined)


def read_version_record(root: Path, set_name: str, cut: str, version: int) -> dict[str, Any] | None:
    """a version's record: the files it wrote and the live chain at it, or None when it has none. Blocking.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param version: the version
    :ptype version: int
    :return: ``{format, version, previous, data_time, written, live}`` (no ``data_time`` in a record written before
        times were), the version's first view, when one was written, last in ``written`` and in the live chain
    :rtype: dict[str, Any] | None
    """
    directory = file_set_dir(root, set_name, cut)
    body = _read_json(directory / _VERSIONS / f"{version}.json")
    return None if body is None else _with_first(directory, body)


def read_record_at(root: Path, set_name: str, cut: str, at: datetime) -> dict[str, Any] | None:
    """the record of the version that was live at ``at``: the newest version whose data's time is at or before it, or
    None when there is none (no version yet, every one later, or none with a time). Blocking. For tooling and tests
    only, never a request path: a reader finds a time from the time index instead (the module's "Each version's
    time"), with no listing and at most two fetches of immutable files.

    **Cost.** One listing of the cut's ``versions/`` directory, then one record read per version from the newest back
    until one's time is at or before ``at``: a time near the live one reads one or two records, the night's first
    version reads them all (a few thousand small JSON files on the night). It reads the records themselves, not the
    time index; a record without a time (written before times were recorded) is passed over.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param at: the time, aware
    :ptype at: datetime
    :return: the record as :func:`read_version_record` answers it
    :rtype: dict[str, Any] | None
    :raises ValueError: when ``at`` is naive
    """
    wanted = datetime.fromisoformat(file_set_time(at))
    directory = file_set_dir(root, set_name, cut)
    try:
        names = os.listdir(directory / _VERSIONS)
    except FileNotFoundError:  # NOSILENT: no version written yet, so none was live at any time
        return None
    stems = (name.removesuffix(".json") for name in names if name.endswith(".json"))
    for version in sorted((int(stem) for stem in stems if _VERSION.match(stem)), reverse=True):
        body = _read_json(directory / _VERSIONS / f"{version}.json")
        if body is None:
            continue
        held = _time_of(body)
        if held is not None and held <= wanted:
            return _with_first(directory, body)
    return None


#: what became of one piece of an imported file (:class:`FileSetImport`): the file landed whole with this call; the
#: name held these very bytes already; the name holds other bytes (left as they are); the file is not whole yet
FileSetImportState = Literal["written", "same", "differs", "partial"]
#: a version as a name the writer writes holds it: digits, no leading zero (``str(int)``)
_IMPORT_VERSION: Final = r"(0|[1-9][0-9]*)"
#: a data file and its stored gzip: ``<kind>/<from>-<to>.arrow`` and ``.arrow.gz`` (:func:`_file_name`)
_IMPORT_DATA: Final = re.compile(
    rf"({'|'.join(sorted(_KINDS))})/{_IMPORT_VERSION}-{_IMPORT_VERSION}{re.escape(_SUFFIX)}({re.escape(_GZIP_SUFFIX)})?"
)
#: a filled time block and its gzip: ``times/<first>-<last>.json`` and ``.json.gz`` (:func:`_times_name`)
_IMPORT_TIMES: Final = re.compile(
    rf"{_TIMES}/{_IMPORT_VERSION}-{_IMPORT_VERSION}{re.escape(_JSON_SUFFIX)}({re.escape(_GZIP_SUFFIX)})?"
)
#: a version's record and its gzip: ``versions/<v>.json`` and ``.json.gz`` (:func:`_finish`)
_IMPORT_RECORD: Final = re.compile(
    rf"{_VERSIONS}/{_IMPORT_VERSION}{re.escape(_JSON_SUFFIX)}({re.escape(_GZIP_SUFFIX)})?"
)
#: a first view's record: ``firsts/<v>.json``, which has no gzip (:func:`write_file_set_first_job`)
_IMPORT_FIRST: Final = re.compile(rf"{_FIRSTS}/{_IMPORT_VERSION}{re.escape(_JSON_SUFFIX)}")
#: a full as :func:`read_file_set_full` takes its name: ``full/<v>-<v>.arrow``
_FULL_NAME: Final = re.compile(rf"full/{_IMPORT_VERSION}-{_IMPORT_VERSION}{re.escape(_SUFFIX)}")
#: a first view as :func:`read_file_set_first` takes its name: ``first/<v>-<v>.arrow``
_FIRST_NAME: Final = re.compile(rf"first/{_IMPORT_VERSION}-{_IMPORT_VERSION}{re.escape(_SUFFIX)}")
#: a single as :func:`read_file_set_groups` takes its name: ``d/<a>-<b>.arrow``, or ``md/<a>-<b>.arrow`` marked
_SINGLE_NAME: Final = re.compile(rf"{_MARKED}?d/{_IMPORT_VERSION}-{_IMPORT_VERSION}{re.escape(_SUFFIX)}")
#: a whole file's sha256 as an import names it: 64 lower-case hex digits. Checked before it becomes part of a name
_SHA256: Final = re.compile(r"[0-9a-f]{64}")
#: the suffix of an imported file's staging name beside it, ``.<name>.<sha256>.staged``: a dot name, which no reader
#: or writer of the set opens, and unlike the writer's own temporaries (:data:`_PARTIAL`) named by the digest, so an
#: import cut short carries on from the bytes staged under it
_STAGED: Final = ".staged"
#: the lead of the name a removed cut's directory is set aside under, beside it, before it is deleted
#: (:func:`remove_cut`): a dot name, which no cut or set segment can take (:func:`file_set_dir`), and not ``.sets``
_REMOVING: Final = ".removing-"
#: what :func:`remove_cut` did: renamed the cut's directory aside and deleted it; or found no directory there
CutRemovalState = Literal["removed", "absent"]


class VersionOvertakenError(PicklesWhole, ValueError):
    """a full's or a delta's write refused: the cut's live version is at or past the one offered, so another writer
    listed this version or a later one first. Nothing is written; the cut stands as that writer left it. A
    ``ValueError``, so a caller catching that still catches it; a caller telling "overtaken" from any other refusal
    catches this alone, never by the text. Crosses a worker whole (:class:`~threetears.interfaces.errors.PicklesWhole`).

    :ivar set_name: the set
    :ivar cut: the cut
    :ivar version: the version offered
    :ivar live: the version live when it was refused, at or past :attr:`version`
    """

    def __init__(self, set_name: str, cut: str, version: int, live: int) -> None:
        super().__init__(f"file set {set_name}/{cut}: version {version} is not after the live {live}")
        self.set_name = set_name
        self.cut = cut
        self.version = version
        self.live = live


class FileSetRedefinedError(PicklesWhole, RuntimeError):
    """a version's write refused because the cut's live files were written under another definition than the one
    offered: a table the set declares now with other columns or another key, or one its full does not hold (the
    module's "A file's definition, recorded" and "A file's key is part of its definition"). Nothing is written, no delta included, so nothing is left unlisted; the live files stay
    served as they are (stale, never missing) until the caller writes the cut whole, at a version above the live one
    (``cut_updates.Wrote.REDEFINED`` says so to a caller of the cut updates).

    WHY not a ``ValueError``: a consumer telling "overtaken" (:class:`VersionOvertakenError`, a ``ValueError``) from its
    cut's own failed write by catching any ``ValueError`` would read this as either, and it is neither: the cut's data
    is fine and wants a whole write. Crosses a worker whole (:class:`~threetears.interfaces.errors.PicklesWhole`).

    :ivar set_name: the set
    :ivar cut: the cut
    :ivar version: the version offered
    :ivar unfit: each file of the live chain that does not fit, and why (``<name>: <table> ...``), in chain order
    """

    def __init__(self, set_name: str, cut: str, version: int, unfit: tuple[str, ...]) -> None:
        super().__init__(
            f"file set {set_name}/{cut}: version {version} not written; the live files were written under another "
            f"definition ({'; '.join(unfit)}): the cut is written whole"
        )
        self.set_name = set_name
        self.cut = cut
        self.version = version
        self.unfit = unfit


class VersionListedOtherwiseError(VersionOvertakenError):
    """a full's write refused: its version is listed already, by a record written by a version's changes (a delta's version)
    or a full written under another definition. Answered with that record, the caller would take its own full for
    written while the cut serves the other files (the 2026-12-10 dev log: 128 ``AdvanceNotListedError`` after resets
    answered so). Nothing is written and nothing is deleted; the listed files stay served. A full of the version under
    the same definition is still answered with its record, found (:data:`ALREADY_EXISTED_KEY`), its positions the
    listed ones (the owner's ruling of 2026-12-09: a claim judges another replica's full by them).

    A :class:`VersionOvertakenError`: the live version is at or past the one offered, so a caller catching that (as
    "another writer listed this version or a later one") still does; one that must tell the two apart catches this.

    :ivar listed: the positions the listed record reaches (None when it records none)
    :ivar offered: the positions the refused full would have reached (None when given none)
    :ivar why: what differs, in words
    """

    def __init__(
        self,
        set_name: str,
        cut: str,
        version: int,
        live: int,
        listed: Mapping[str, str] | None,
        offered: Mapping[str, str] | None,
        why: str,
    ) -> None:
        super().__init__(set_name, cut, version, live)
        self.args = (
            f"file set {set_name}/{cut}: version {version} is listed already ({why}); listed reaching "
            f"{None if listed is None else dict(listed)}, this full reaching {None if offered is None else dict(offered)}: "
            "not written, the listed files stand",
        )
        self.listed = None if listed is None else dict(listed)
        self.offered = None if offered is None else dict(offered)
        self.why = why


class FullSchemaUnfitError(PicklesWhole, ValueError):
    """a cut's live full whose columns cannot be held to the definition its ``live.json`` entry records
    (:func:`read_live_full_schemas`): none recorded, a table asked not held, or a stream's columns other than recorded.

    :ivar set_name: the set
    :ivar cut: the cut
    :ivar why: what does not fit (names only)
    """

    def __init__(self, set_name: str, cut: str, why: str) -> None:
        super().__init__(f"file set {set_name}/{cut}: {why}")
        self.set_name = set_name
        self.cut = cut
        self.why = why


class LiveGroupMissingError(PicklesWhole, LookupError):
    """:func:`read_live_group` refused: the cut has no live group of the table to answer. Either the cut has no live
    chain (no full written yet), or no file the live chain lists holds the table (the cut was written under a set that
    did not declare it). Never answered as a table of no rows, which would read as "the group is empty": a caller
    handles it, as the group not there (late is survivable, wrong is not). Crosses a worker whole
    (:class:`~threetears.interfaces.errors.PicklesWhole`).

    :ivar set_name: the set
    :ivar cut: the cut
    :ivar table: the table asked
    :ivar why: what is missing, in words
    """

    def __init__(self, set_name: str, cut: str, table: str, why: str) -> None:
        super().__init__(f"file set {set_name}/{cut}: no live group of {table!r}: {why}")
        self.set_name = set_name
        self.cut = cut
        self.table = table
        self.why = why


class LiveGroupUnfitError(PicklesWhole, RuntimeError):
    """:func:`read_live_group` refused: the table is not one each write holds whole as the cut's one group, so no one
    file says what the cut holds of it. A sequence table; a full holding rows of more than one group (more than one
    value of the key's first column); the newest file holding the table changed it in part (rows or deletes with no
    cleared prefix, a prefix narrower than the group, or rows outside the prefix it cleared); or that file was written
    under another definition than the one given. Nothing is answered: an answer would be a part of the cut's rows
    shown as all of them.

    WHY not a ``ValueError``: as :class:`FileSetRedefinedError`, a caller catching ``ValueError`` for a malformed
    name must not take this for one; the files are fine, the read does not fit them. Crosses a worker whole.

    :ivar set_name: the set
    :ivar cut: the cut
    :ivar table: the table asked
    :ivar why: what does not fit, in words, naming the file
    """

    def __init__(self, set_name: str, cut: str, table: str, why: str) -> None:
        super().__init__(f"file set {set_name}/{cut}: {table!r} is not read as one live group: {why}")
        self.set_name = set_name
        self.cut = cut
        self.table = table
        self.why = why


@dataclass(frozen=True, slots=True)
class LiveGroup:
    """a cut's live group of one table (:func:`read_live_group`).

    :ivar live_version: the cut's live version, as ``live.json`` named it at the read
    :ivar version: the version of the file the group was read from (its ``to``), at or before :attr:`live_version`;
        no file after it in the live chain changes the table
    :ivar name: that file's name under the cut (``full/<v>-<v>.arrow`` or ``d/<a>-<b>.arrow``, ``md/...``)
    :ivar rows: the group's rows, the table's declared schema (metadata naming the table), in the order a file holds
        them (by key); no row when the group was written empty
    :ivar files_opened: files opened to find it: the file read, and each one the walk had to open because its entry
        records no definitions (a file whose entry records them and not the table is passed unopened)
    :ivar streamed_bytes: bytes of the table's own streams decoded (its rows stream, and its cleared prefixes'
        streams in a delta); the file's other tables' streams are passed by their message headers, never decoded
    """

    live_version: int
    version: int
    name: str
    rows: Any
    files_opened: int
    streamed_bytes: int


@dataclass(frozen=True, slots=True, eq=False)
class FileSetGroups(Mapping[str, tuple[Any, Any]]):
    """one single's whole-group changes (:func:`read_file_set_groups`): table -> (the groups it replaced, their rows
    after it), a mapping as a dict of them reads (equal to one with the same items), and what the read took.

    Why it says what it took: rows decoded against rows changed is the read's cost, and a caller or a proof run checks
    it from the answer (a five-row change decodes those rows and its clears, whatever the cut's size) rather than
    reaching into the read.

    :ivar changes: table -> (the groups replaced, their rows after it), each table asked that the single changes
    :ivar rows_decoded: rows decoded of the asked tables' streams (their rows and their cleared prefixes)
    :ivar streamed_bytes: bytes of the asked tables' streams decoded
    :ivar streams_passed: the single's other tables' streams, passed by their messages' headers, never decoded
    """

    changes: dict[str, tuple[Any, Any]]
    rows_decoded: int
    streamed_bytes: int
    streams_passed: int

    def __getitem__(self, table: str) -> tuple[Any, Any]:
        return self.changes[table]

    def __iter__(self) -> Iterator[str]:
        return iter(self.changes)

    def __len__(self) -> int:
        return len(self.changes)


class FileSetImportDigestError(ValueError):
    """an imported file's bytes, once whole, are not the ones its sha256 names: the staged bytes are discarded and
    nothing lands under the name."""


class FileSetImportMissingError(LookupError):
    """an imported record (``versions/<v>.json``, ``firsts/<v>.json``) or ``live.json`` names a file the volume does
    not hold yet: nothing lands under its name, so no reader sees a listing naming a file not there. Its staged bytes
    are kept, so the same call with no bytes lands it once the files it names are there."""


class CutRecordsPositionsError(ValueError):
    """a cut whose live listing records source positions, refused by :func:`remove_cut`: a writer carries such a cut
    on from its listing, so removing it is never this call's to do."""


@dataclass(frozen=True, slots=True)
class FileSetImport:
    """what one call of :func:`import_file_set_part` did.

    :ivar state: ``written`` (the file landed whole with this call), ``same`` (the name held these very bytes
        already; nothing written), ``differs`` (the name holds other bytes, left as they are), ``partial`` (not whole
        yet)
    :ivar held: the bytes held: the file's size on the volume for ``written``, ``same`` and ``differs``; the bytes
        staged so far for ``partial`` (where the next piece starts)
    """

    state: FileSetImportState
    held: int


@dataclass(frozen=True, slots=True)
class CutRemoval:
    """what one call of :func:`remove_cut` did.

    :ivar state: ``removed`` (the cut's directory renamed aside and deleted) or ``absent`` (no directory there;
        nothing done)
    :ivar directory: the cut's directory (:func:`file_set_dir`)
    """

    state: CutRemovalState
    directory: Path

    @property
    def removed(self) -> bool:
        """whether this call removed the cut's directory."""
        return self.state == "removed"


def _import_check(name: Any) -> str | None:
    """which listing an imported name is, so its files are checked before it lands: ``versions`` (a version's record),
    ``firsts`` (a first view's record), ``live`` (``live.json``), or None for a file that names no other (a data
    file, a time block, a gzip).

    :raises ValueError: when the name is not one the writer writes, as the writer writes it (a full or first view's
        ``from`` equal to its ``to``, a delta's or bundle's ``from`` before it, a time block's in order)
    """
    if not isinstance(name, str):
        raise ValueError(f"an imported file's name is text, got {type(name).__name__}")
    data = _IMPORT_DATA.fullmatch(name)
    times = _IMPORT_TIMES.fullmatch(name)
    check: str | None = None
    if data is not None:
        start, end = int(data[2]), int(data[3])
        if (start != end) if data[1] in ("full", "first") else not start < end:
            raise ValueError(f"{name!r} is no file the writer writes: a full's and a first view's span is one version")
    elif times is not None:
        if int(times[1]) > int(times[2]):
            raise ValueError(f"{name!r} is no time block the writer writes: its first version is after its last")
    elif (record := _IMPORT_RECORD.fullmatch(name)) is not None:
        check = None if record[2] else _VERSIONS
    elif _IMPORT_FIRST.fullmatch(name) is not None:
        check = _FIRSTS
    elif name == _LIVE:
        check = "live"
    else:
        raise ValueError(
            f"{name!r} is no name a file set's writer writes under a cut (<kind>/<from>-<to>.arrow[.gz], "
            f"times/<from>-<to>.json[.gz], versions/<v>.json[.gz], firsts/<v>.json, {_LIVE})"
        )
    return check


def _sha256_of(path: Path) -> str:
    """a file's sha256, hex. Blocking: one read of it."""
    with path.open("rb") as source:
        return hashlib.file_digest(source, "sha256").hexdigest()


def _taken(final: Path, sha256: str) -> FileSetImport:
    """the answer for a name already taken: ``same`` when it holds the bytes ``sha256`` names, else ``differs``.
    Reads the file; writes nothing. Blocking."""
    state: FileSetImportState = "same" if _sha256_of(final) == sha256 else "differs"
    return FileSetImport(state, final.stat().st_size)


def _listed_there(directory: Path, entry: Mapping[str, Any]) -> None:
    """refuse a listing's entry whose file (and its stored gzip, when the entry lists one) is not on the volume, or is
    not the size listed. Each by its name: one ``stat`` each, no byte read. Blocking.

    :raises FileSetImportMissingError: when a file is not there
    :raises ValueError: when the entry names no file the writer writes (never a path out of the cut), or a file there
        is not its listed size (:class:`~threetears.core.collections.delta_files.DeltaFileUnreadableError`)
    """
    name = entry.get("name")
    if not isinstance(name, str) or (_IMPORT_DATA.fullmatch(name) is None and _IMPORT_TIMES.fullmatch(name) is None):
        raise ValueError(f"a listing names {name!r}, which is no data file or time block the writer writes")
    listed = [(directory / name, entry.get("bytes"))]
    if "gzip_bytes" in entry:
        listed.append((directory / f"{name}{_GZIP_SUFFIX}", entry["gzip_bytes"]))
    for path, size in listed:
        try:
            held = path.stat().st_size
        except FileNotFoundError as error:
            raise FileSetImportMissingError(f"{path}: named by the listing, and not on the volume yet") from error
        if size is not None and held != int(size):
            raise DeltaFileUnreadableError(f"{path}: {held} bytes on the volume, {size} listed")


def _carried_of(live: Mapping[str, Any]) -> list[Any]:
    """the first view a live chain carries (:data:`_CARRIED_FIRST`), as a list of the one entry, or empty: a listing
    checked before it lands names it as it names its files."""
    carried = live.get(_CARRIED_FIRST)
    return [] if carried is None else [carried]


def _check_listing(directory: Path, name: str, check: str, staged: Path) -> None:
    """refuse a record or ``live.json`` before it lands: its body read from its staged bytes (a few KB), its version
    the one its name says, and every file it names there (:func:`_listed_there`): a version's record, each file it
    wrote and each of its live chain, the first view it carries included; a first view's record, its first view;
    ``live.json``, each file of its live chain and the first view it carries, each filled time block it names, and
    its version's record, which a writer always writes before ``live.json`` moves to it (``write_file_set_first_job``
    reads it). Blocking.

    :raises FileSetImportMissingError: when a file it names is not there
    :raises ValueError: when its body is not a record of a format this module reads, its version is not its name's,
        or a file there is not its listed size
    """
    body = json.loads(staged.read_bytes())
    if not isinstance(body, dict) or body.get("format") not in _READ_FORMATS:
        raise ValueError(f"{name}: not a file set record of a format in {sorted(_READ_FORMATS)}")
    try:
        if check == _VERSIONS:
            version = str(body["version"])
            entries = [*body["written"], *body["live"]["files"], *_carried_of(body["live"])]
        elif check == _FIRSTS:
            version = str(body["version"])
            entries = [body["first"]]
        else:
            version = str(body["live"]["version"])
            entries = [*body["live"]["files"], *_carried_of(body["live"]), *_times_of(body)["blocks"]]
    except (KeyError, TypeError) as error:
        raise ValueError(f"{name}: a file set record without its {error} as the writer writes it") from error
    if check != "live" and name != f"{check}/{version}{_JSON_SUFFIX}":
        raise ValueError(f"{name}: the record of version {version}, imported under another version's name")
    for entry in entries:
        if not isinstance(entry, Mapping):
            raise ValueError(f"{name}: a listed file that is not an entry: {entry!r}")
        _listed_there(directory, entry)
    if check == "live":
        record = directory / _VERSIONS / f"{version}{_JSON_SUFFIX}"
        if not record.is_file():
            raise FileSetImportMissingError(f"{name}: its version {version}'s record is not on the volume yet")


def _land(directory: Path, name: str, staging: Path, sha256: str, size: int, check: str | None) -> FileSetImport:
    """a whole staged file checked and linked to its name once: its digest (a mismatch discards the staging file),
    then, for a record or ``live.json``, every file it names (:func:`_check_listing`), then hard-linked to the name,
    which fails when the name is taken (:func:`_write_once`'s step, so nothing is ever overwritten), the staging name
    removed and the directory flushed. Blocking.

    :raises FileSetImportDigestError: when the bytes are not the ones ``sha256`` names
    :raises FileSetImportMissingError: when a record names a file not there yet (the staging file is kept)
    :raises ValueError: when a record's body is not one the writer writes (the staging file is discarded)
    """
    final = directory / name
    final.parent.mkdir(parents=True, exist_ok=True)
    if size == 0:
        # an empty file has no piece to stage it: its staging file is made here, empty
        with staging.open("ab") as sink:
            os.fsync(sink.fileno())
    if _sha256_of(staging) != sha256:
        staging.unlink(missing_ok=True)
        raise FileSetImportDigestError(f"{final}: the {size} bytes staged are not the ones sha256 {sha256} names")
    if check is not None:
        # a FileSetImportMissingError (a LookupError) passes with the staging file kept: the same call with no bytes
        # lands it once the files it names are there. A body the writer never writes is discarded
        try:
            _check_listing(directory, name, check, staging)
        except ValueError:
            staging.unlink(missing_ok=True)
            raise
    try:
        os.link(staging, final)
    except FileExistsError:  # NOSILENT: another importer or a writer named it first; its copy stands, compared
        return _taken(final, sha256)
    finally:
        staging.unlink(missing_ok=True)
    _fsync_directory(final.parent)
    return FileSetImport("written", size)


def import_file_set_part(
    root: Path, set_name: str, cut: str, name: str, *, sha256: str, size: int, offset: int, data: bytes
) -> FileSetImport:
    """bring one piece of one file of a set's cut onto the volume, written once: a set's files built elsewhere (a
    replay away from the pods) brought file by file under the names their writer gave them. Blocking, IO and the
    digest's CPU: run it in a worker thread or process, as the module's other calls.

    **Never over another's.** When the name is taken, the file there is read and compared: ``same`` (these very
    bytes) or ``differs``; nothing is written either way, so an import cut short is run again from the start and
    every file lands once.

    **In pieces, staged by digest.** Otherwise ``data`` is appended to a staging file beside the name,
    ``.<name>.<sha256>.staged`` (a dot name no reader opens), only when ``offset`` is exactly the bytes staged: any
    other offset answers ``partial`` with the bytes staged, and appends nothing. When the staged bytes reach ``size``
    (on this call, or on a later one with no bytes, which asks where the file stands), they are checked against
    ``sha256`` and linked to the name once, as :func:`_write_once` links a written file: a reader sees the whole file
    or none. Two importers of one file at once may interleave their pieces; the digest refuses what they make.

    **A listing never names a file not there.** A version's record, a first view's record and ``live.json`` land only
    when every file they name is on the volume at its listed size (``live.json``: its time blocks and its version's
    record too); otherwise :class:`FileSetImportMissingError`, its staged bytes kept. ``live.json`` lands only where
    the cut has none: an import never moves a live chain (one there is answered ``same`` or ``differs``).

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param name: the file's name under the cut, as the writer writes it: ``<kind>/<from>-<to>.arrow`` and its
        ``.gz``, ``times/<from>-<to>.json`` and its ``.gz``, ``versions/<v>.json`` and its ``.gz``,
        ``firsts/<v>.json``, or ``live.json``
    :ptype name: str
    :param sha256: the whole file's sha256, 64 lower-case hex digits
    :ptype sha256: str
    :param size: the whole file's bytes
    :ptype size: int
    :param offset: where ``data`` starts in the file
    :ptype offset: int
    :param data: the piece's bytes; empty to ask where the file stands (and land it, when its bytes are all staged)
    :ptype data: bytes
    :return: what became of the piece, and the bytes held
    :rtype: FileSetImport
    :raises ValueError: when the set's name, the cut or the file's name is not one the writer writes, the digest is
        not 64 lower-case hex digits, the size or offset is not a whole number, or the piece runs past ``size``
    :raises FileSetImportDigestError: (a ``ValueError``) when the whole file's bytes are not the ones ``sha256`` names
        (the staged bytes are discarded)
    :raises FileSetImportMissingError: (a ``LookupError``) when a record or ``live.json`` names a file not on the
        volume yet
    """
    directory = file_set_dir(root, set_name, cut)
    check = _import_check(name)
    if not isinstance(sha256, str) or _SHA256.fullmatch(sha256) is None:
        raise ValueError(f"{name}: sha256 is the whole file's digest, 64 lower-case hex digits, got {sha256!r}")
    for what, number in (("size", size), ("offset", offset)):
        if not isinstance(number, int) or isinstance(number, bool) or number < 0:
            raise ValueError(f"{name}: {what} is a non-negative whole number, got {number!r}")
    final = directory / name
    if final.exists():
        return _taken(final, sha256)
    staging = final.parent / f".{final.name}.{sha256}{_STAGED}"
    try:
        staged = staging.stat().st_size
    except FileNotFoundError:  # NOSILENT: nothing staged yet; the file starts at byte 0
        staged = 0
    piece = memoryview(data)
    if piece.nbytes:
        if offset != staged:
            return FileSetImport("partial", staged)
        if staged + piece.nbytes > size:
            raise ValueError(f"{name}: a piece of {piece.nbytes} bytes at {offset} runs past the file's {size}")
        final.parent.mkdir(parents=True, exist_ok=True)
        with staging.open("ab") as sink:
            sink.write(piece)
            sink.flush()
            os.fsync(sink.fileno())
        staged += piece.nbytes
    if staged != size:
        if staged > size:
            raise ValueError(f"{name}: {staged} bytes staged under its digest, more than the {size} it is said to be")
        return FileSetImport("partial", staged)
    return _land(directory, name, staging, sha256, size, check)


def read_file_set_full(root: Path, set_name: str, cut: str, name: str) -> dict[str, Any]:
    """a full's tables, read by its set, cut and name (as a listing names it, ``full/<v>-<v>.arrow``), each as
    written: the rows a writer made of the cut at that version. Blocking: one read of the one file, decoded; for a
    worker thread or process, never per change.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param name: the full's name under the cut, ``full/<v>-<v>.arrow`` (an entry's ``name``)
    :ptype name: str
    :return: table -> its rows, as written (the declared schema, metadata naming the table, in the order the file
        holds them)
    :rtype: dict[str, pyarrow.Table]
    :raises ValueError: when the name is not a full's, or the set's name or the cut is not well formed
    :raises FileNotFoundError: when the full is not there
    :raises ~threetears.core.collections.delta_files.DeltaFileUnreadableError: (a ``ValueError``) when its bytes are
        not this format, or it holds cleared prefixes (which no full holds)
    """
    _require_arrow()
    directory = file_set_dir(root, set_name, cut)
    found = _FULL_NAME.fullmatch(name) if isinstance(name, str) else None
    if found is None or found[1] != found[2]:
        raise ValueError(f"{name!r} is no full's name: a full is full/<v>-<v>{_SUFFIX}")
    return _read_file(directory / name)


def read_file_set_first(root: Path, set_name: str, cut: str, name: str) -> dict[str, Any]:
    """a first view's tables, read by its set, cut and name (as a listing names it, ``first/<v>-<v>.arrow``), each as
    written: the caller's own tables a writer was given for the view at that version
    (:meth:`~threetears.core.collections.file_sets.FileSetWriter.write_first`), not the set's declared ones. Blocking:
    one read of the one file, decoded; nothing listed, no other file or record opened. For a worker thread or process.

    Why (2026-12-08): a writer carrying a first view's rows forward from the cut's previous one (a page's computed rows
    whose group did not move) reads that view by the name the live chain gives it, rather than copying this module's
    file format into the product.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param name: the first view's name under the cut, ``first/<v>-<v>.arrow`` (its entry's ``name``)
    :ptype name: str
    :return: table -> its rows, as written (the caller's schema, metadata naming the table, rows as given)
    :rtype: dict[str, pyarrow.Table]
    :raises ValueError: when the name is not a first view's, or the set's name or the cut is not well formed
    :raises FileNotFoundError: when the first view is not there
    :raises ~threetears.core.collections.delta_files.DeltaFileUnreadableError: (a ``ValueError``) when its bytes are
        not this format, or it holds cleared prefixes (which no first view holds)
    """
    _require_arrow()
    directory = file_set_dir(root, set_name, cut)
    found = _FIRST_NAME.fullmatch(name) if isinstance(name, str) else None
    if found is None or found[1] != found[2]:
        raise ValueError(f"{name!r} is no first view's name: a first view is first/<v>-<v>{_SUFFIX}")
    return _read_file(directory / name)


def read_file_set_groups(root: Path, set_name: str, cut: str, name: str, plans: Sequence[TablePlan]) -> FileSetGroups:
    """one single's change to each table of ``plans`` it holds, read by its set, cut and name (as a listing names it,
    ``d/<a>-<b>.arrow`` or ``md/...``), for a table each write changes by whole groups (key the group's column first;
    each write clears its groups' one value of that column, then writes their rows, as a by-race or by-scope derived
    table is written): the groups it replaced, and their rows after it. Blocking, CPU: the named tables' streams alone
    decoded (every other table's passed by its headers, :func:`_tables_streams`); for a worker process, never per
    change in a serving process.

    Why (2026-12-12, cobalt dev replay 17): a writer carrying a first view's computed rows forward from an older first
    view, over versions another replica landed and gave no view (each listed past before its view was made), takes
    those versions' groups from their singles, as a reader of the chain takes them, rather than copying this module's
    file format into the product. Key: (set, cut, name); rows: the single's rows of the named tables, one version's
    change.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :param name: the single's name under the cut (its entry's ``name``)
    :ptype name: str
    :param plans: the tables asked, as the writer is given them (``FileSetSpec.plans``)
    :ptype plans: Sequence[TablePlan]
    :return: table -> (the groups replaced, the key's first column in its declared type; their rows after it, the
        declared schema, metadata naming the table, in the order a file holds them, no row for a group written empty),
        for each table asked that the single changes (a table it does not change is absent), and what the read
        decoded and passed
    :rtype: FileSetGroups
    :raises ValueError: when the name is not a single's, or the set's name or the cut is not well formed
    :raises FileNotFoundError: when the single is not there
    :raises LiveGroupUnfitError: when it changed a table asked other than by whole groups (no clear, a clear of
        another width, or rows outside the groups it cleared), or under another definition than ``plans`` gives it
    :raises ~threetears.core.collections.delta_files.DeltaFileUnreadableError: (a ``ValueError``) when its bytes are
        not this format, or a table asked has no single rows stream there
    """
    _require_arrow()
    directory = file_set_dir(root, set_name, cut)
    found = _SINGLE_NAME.fullmatch(name) if isinstance(name, str) else None
    if found is None or int(found[1]) >= int(found[2]):
        raise ValueError(f"{name!r} is no single's name: a single is d/<a>-<b>{_SUFFIX} or md/..., a before b")
    rules = _rules(plans)
    read = _tables_streams(directory / name, frozenset(rules))
    changes = {
        table: _groups_of(name, held, rules[table], (set_name, cut)) for table, held in sorted(read.found.items())
    }
    return FileSetGroups(changes, read.rows_decoded, read.streamed_bytes, read.streams_passed)


def _groups_of(
    name: str, streams: Sequence[tuple[int | None, Any]], rule: Any, asked: tuple[str, str]
) -> tuple[Any, Any]:
    """the groups a single replaced of a table and their rows after it (:func:`read_file_set_groups`), from that
    table's streams in it: its clears must be of the key's first column alone, and its rows under them. Blocking, CPU:
    one version's change to the table.

    :raises LiveGroupUnfitError: when the change is not by whole groups, or its columns are not the declared ones
    :raises DeltaFileUnreadableError: when the table has no single rows stream there
    """
    set_name, cut = asked
    rows = [held for width, held in streams if width is None]
    clears = {width: held for width, held in streams if width is not None}
    if len(rows) != 1:
        raise DeltaFileUnreadableError(
            f"file set {set_name}/{cut} {name}: {len(rows)} rows streams of {rule.name!r}, which no writer writes"
        )
    written = rows[0]
    first = rule.key[:1]
    whole = set(clears) == {1} and len(rows_named(written, clears[1], first)) == written.num_rows
    if not whole:
        raise LiveGroupUnfitError(
            set_name, cut, rule.name, f"{name} changed it other than by whole groups (cleared widths {sorted(clears)})"
        )
    if _columns_digest(written.schema) != rule.columns_digest:
        raise LiveGroupUnfitError(set_name, cut, rule.name, f"{name} was written under another definition")
    kept = written.filter(pc.invert(_deleted(written))).drop_columns([DELETED_COLUMN])
    groups = clears[1].column(0).combine_chunks().cast(rule.full_schema.field(first[0]).type)
    return groups, _ordered(kept.cast(rule.full_schema), rule)


def remove_cut(root: Path, set_name: str, cut: str) -> CutRemoval:
    """remove one cut of one set whose live listing records no source position: its directory renamed aside under a
    dot name beside it (``.removing-<cut>.<random>``) in one atomic rename, then deleted. A reader or writer finds the
    cut whole or not there, never half removed; a reader that opened a file before the rename reads it to the end; a
    writer that starts the cut afresh after the rename writes a new directory under the cut's name, which the deletion
    never touches. A cut that is not there is answered ``absent``, nothing done. The one call in this module that
    deletes: an operator's step, for a cut a writer cannot carry on (no position recorded).

    **What it reads.** The cut's ``live.json`` by name (:func:`read_live_positions`' read), then the one cut
    directory it deletes, whole; nothing else.

    **The caller's part.** The check and the rename are two steps: a writer that writes a positioned listing into
    the cut between them would lose it. A cut whose listing records no position is not one a writer carries on (the
    keyed writer refuses it), so the caller runs this where no writer is writing the cut afresh.

    :param root: the delta files' root
    :ptype root: Path
    :param set_name: the set
    :ptype set_name: str
    :param cut: the cut
    :ptype cut: str
    :return: what it did, and the cut's directory
    :rtype: CutRemoval
    :raises CutRecordsPositionsError: (a ``ValueError``) when the cut's live listing records positions; nothing changed
    :raises ValueError: when the set's name or the cut is not well formed, or the cut's ``live.json`` is of a format
        this module does not read (nothing changed)
    """
    directory = file_set_dir(root, set_name, cut)
    body = _read_json(directory / _LIVE)
    if body is not None and FileSetPositions.of(body["live"]).recorded:
        raise CutRecordsPositionsError(
            f"file set {set_name}/{cut}: its live listing records source positions, so it is never removed"
        )
    aside = directory.with_name(f"{_REMOVING}{cut}.{uuid.uuid7().hex}")
    try:
        os.rename(directory, aside)
    except FileNotFoundError:  # NOSILENT: no cut there; the answer says so
        return CutRemoval("absent", directory)
    _fsync_directory(directory.parent)
    # Why after the rename: the cut's name is free from here, and a deletion cut short leaves only a dot name that no
    # reader or writer opens
    shutil.rmtree(aside)
    log.info(
        "file set cut removed",
        extra={"extra_data": {"set": set_name, "cut": cut, "listing": body is not None}},
    )
    return CutRemoval("removed", directory)
