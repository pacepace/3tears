"""test vectors for the formats 3tears defines and other code bases implement again: one file each, owned here.

3tears defines behaviour that a consumer re-implements in another language (the edge Worker's item check, the
browser's apply of a file set's cleared prefixes). Each such contract is one JSON file in this package, shipped in
the ``3tears`` wheel, and 3tears' own tests run every case in it through 3tears' own code, so the file cannot drift
from 3tears. A consumer reads the file from the installed package (:func:`load_vectors`, :func:`vectors_bytes`),
never from a copy it edits; a consumer that cannot import Python (a TypeScript test) gets the file written out by
``python -m threetears.core.testing.shared_vectors DIR`` and holds any copy it commits byte-equal to
:func:`vectors_bytes` in a test of its own.

The files (:data:`VectorsName`):

``item_access_cases``
    A cache route granted per item and the every-scope part (:mod:`threetears.core.http_cache`). Checked by
    ``packages/core/tests/unit/test_item_access.py``.

``file_set_clears_vectors``
    File set versions that clear key prefixes (:meth:`FileSetWriter.write_version`'s ``cleared``, kinds ``md``,
    ``mb1``, ``mb2``, listing format 2). Written and checked by
    ``packages/core/tests/unit/collections/test_file_set_clears.py`` (run as a script with ``--write-vectors`` to
    write it again after a deliberate change of format).

The shape every file keeps:

- a JSON object, UTF-8, ending in a newline;
- ``format``: an integer, this file's shape version (:data:`VECTORS_FORMATS`). It rises when a key's meaning
  changes or a key a reader needs goes; adding a case, a group or a key a reader may ignore keeps it. A reader
  refuses a format it does not know;
- ``about``: what the file holds and who runs it, in words;
- the groups of cases, each a list of objects; a case's ``about`` (or ``name``) says what it shows.

``item_access_cases`` (format 1): ``items_claim``, ``item_scopes_claim`` and ``every_scope_part`` are the names as
spelled;
``old_matcher_cases`` ``{about, template, path, matches, bound}``; ``item_cases`` ``{about, template, path, claim?,
admitted}`` (no ``claim`` key: a token without the claim); ``claim_cases`` ``{granted, claim}``; ``claim_refusals`` a
list of ids the claim refuses; ``grant_cases`` ``{about, scopes, every, granted}``; ``scope_cases`` ``{about, scopes,
scope, admitted}``; ``item_scope_cases`` ``{about, template, scopes?, item_scopes?, scope, admitted}``: a route
granted per item reads ``item_scopes`` alone and every other route ``scopes`` alone (no key: a token without that
list).

``file_set_clears_vectors`` (format 1): ``cases``, each ``{name, tables, fan_out, levels, full_share, full,
versions, expected, full_path, listing, singles, files}``. ``tables`` maps a table to ``{columns: [[name, "int64" |
"string", nullable]], key, kind}``; ``full`` and each version's ``rows``, ``deletes`` and ``cleared`` (a table to a
list of prefix widths, each a list of prefixes as rows) are the writer's inputs; ``listing`` is the live chain as
served (:func:`~threetears.core.collections.file_sets.live_files`, paths under ``set/``); ``singles`` each
version's own file; ``files`` maps every path either names to that file's bytes, base64; ``expected`` is every
table's rows after the last version, sorted by key. Within one version a file applies its cleared prefixes, then
its deletes, then its upserts, so a key both deleted and written ends written.
"""

from __future__ import annotations

import json
from importlib.resources import files
from types import MappingProxyType
from typing import Any, Final, Literal, get_args

__all__ = ["VECTORS_FORMATS", "VectorsName", "load_vectors", "vectors_bytes"]

#: the shared vectors files, by name (each ``<name>.json`` in this package)
VectorsName = Literal["item_access_cases", "file_set_clears_vectors"]

#: each file's ``format``, the shape this version of 3tears writes and reads
VECTORS_FORMATS: Final[MappingProxyType[str, int]] = MappingProxyType(
    {"item_access_cases": 1, "file_set_clears_vectors": 1}
)

_NAMES: Final[tuple[str, ...]] = get_args(VectorsName)


def vectors_bytes(name: VectorsName) -> bytes:
    """the file ``name`` exactly as this package ships it: what a consumer's committed copy must equal byte for byte.

    :raises ValueError: ``name`` names no shared vectors file
    """
    if name not in _NAMES:
        raise ValueError(f"no shared vectors file is named {name!r}; the files: {', '.join(_NAMES)}")
    return files(__name__).joinpath(f"{name}.json").read_bytes()


def load_vectors(name: VectorsName) -> dict[str, Any]:
    """the file ``name`` parsed, after checking it is the format this version of 3tears knows.

    :raises ValueError: ``name`` names no shared vectors file, or the file's ``format`` is not
        :data:`VECTORS_FORMATS`' for it
    """
    loaded: dict[str, Any] = json.loads(vectors_bytes(name).decode("utf-8"))
    if loaded.get("format") != VECTORS_FORMATS[name]:
        raise ValueError(
            f"shared vectors {name!r} are format {loaded.get('format')!r}; this 3tears reads {VECTORS_FORMATS[name]}"
        )
    return loaded
