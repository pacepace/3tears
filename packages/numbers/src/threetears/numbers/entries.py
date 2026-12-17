"""What an entry holds, what each call answers, and the size rule the service applies to an entry.

An entry points to a file. It never holds data: the service refuses one over 4 KiB once stored. The client checks the
same rule before it sends, by writing the entry exactly as the service stores it (Go's ``encoding/json`` of the
service's ``Entry``, fields in the same order, the same escapes). Only the time is not known before the service stamps
it, so the client counts it at its longest. It therefore refuses at most 10 bytes earlier than the service would, and
never later.
"""

from __future__ import annotations

import json
from dataclasses import dataclass
from datetime import datetime
from typing import Final

__all__ = [
    "MAX_ENTRY_BYTES",
    "Committed",
    "Entry",
    "EntryContent",
    "KeyRange",
    "ReadPage",
    "WriterPass",
    "stored_entry_json",
]

#: the most bytes an entry may take once stored (``maxEntryBytes`` in services/numbers/store.go)
MAX_ENTRY_BYTES: Final = 4096

#: the longest time Go writes for a UTC ``time.Time``: RFC 3339 with nine digits of nanoseconds. A time whose
#: nanoseconds are zero is 10 bytes shorter (``2026-01-02T03:04:05Z``).
_LONGEST_TIME: Final = "0000-00-00T00:00:00.000000000Z"

#: what Go's ``encoding/json`` escapes and Python's ``json`` does not: the HTML characters and the two JavaScript
#: line breaks. Both escape quotes, backslashes, ``\b \f \n \r \t`` and other control characters alike (Go 1.22 on).
_GO_ONLY_ESCAPES: Final = (
    ("<", "\\u003c"),
    (">", "\\u003e"),
    ("&", "\\u0026"),
    ("\u2028", "\\u2028"),
    ("\u2029", "\\u2029"),
)


@dataclass(frozen=True, slots=True)
class KeyRange:
    """The first and last key a change touched in one table. The full keys stay in the file.

    :ivar table: the table
    :ivar first: the first key
    :ivar last: the last key
    """

    table: str
    first: str
    last: str


@dataclass(frozen=True, slots=True)
class EntryContent:
    """What a writer puts in an entry. The service adds the number, log, token, request id and time.

    :ivar tables: the tables the change touched (at least one)
    :ivar file: the file holding the change
    :ivar sha256: the file's SHA-256, 64 lowercase hex digits
    :ivar ranges: the key range touched in each table
    """

    tables: tuple[str, ...]
    file: str
    sha256: str
    ranges: tuple[KeyRange, ...] = ()


@dataclass(frozen=True, slots=True)
class Entry:
    """One committed entry, as a read returns it.

    :ivar number: its number in the log
    :ivar log: the log
    :ivar tables: the tables the change touched
    :ivar file: the file holding the change
    :ivar sha256: the file's SHA-256
    :ivar ranges: the key range touched in each table
    :ivar token: the token of the writer that committed it
    :ivar request_id: the request id it was committed under
    :ivar time: when the service committed it (UTC)
    """

    number: int
    log: str
    tables: tuple[str, ...]
    file: str
    sha256: str
    ranges: tuple[KeyRange, ...]
    token: int
    request_id: str
    time: datetime


@dataclass(frozen=True, slots=True)
class WriterPass:
    """A log's writer pass, as a claim gives it.

    :ivar log: the log
    :ivar writer_id: who holds it
    :ivar token: the pass's token; every append, renew and release carries it, and a later claim always gets a larger
        one, so an old token is never accepted again
    :ivar head: the log's head when the pass was taken
    """

    log: str
    writer_id: str
    token: int
    head: int


@dataclass(frozen=True, slots=True)
class Committed:
    """A committed append.

    :ivar log: the log
    :ivar number: the entry's number
    :ivar head: the log's head as last seen
    :ivar revision: the store revision of the commit; ``None`` when the commit was confirmed by reading it back
    :ivar read_back: whether the commit was confirmed by reading the entry back after an unknown answer
    """

    log: str
    number: int
    head: int
    revision: int | None
    read_back: bool


@dataclass(frozen=True, slots=True)
class ReadPage:
    """What a read answers: the first entries after a number, in order, and the log's head from the same snapshot.

    :ivar entries: the entries, in order. A floor or a prune leaves numbers with no entry, so the numbers may skip
    :ivar head: the log's head
    :ivar pruned_through: entries at or below this number were pruned; a reader behind it catches up from the files
    """

    entries: tuple[Entry, ...]
    head: int
    pruned_through: int


def stored_entry_json(
    log: str,
    number: int,
    token: int,
    request_id: str,
    content: EntryContent,
    time_text: str = _LONGEST_TIME,
) -> str:
    """The entry as the service stores it: Go's ``encoding/json`` of its ``Entry``, byte for byte.

    :param log: the log
    :ptype log: str
    :param number: the entry's number (the expected head plus one)
    :ptype number: int
    :param token: the writer's token
    :ptype token: int
    :param request_id: the request id
    :ptype request_id: str
    :param content: what the writer puts in the entry
    :ptype content: EntryContent
    :param time_text: the time as Go writes it; by default the longest it can write, since the service stamps it
    :ptype time_text: str
    :return: the stored JSON text; its UTF-8 length is what the service holds to :data:`MAX_ENTRY_BYTES`
    :rtype: str
    """
    stored = {
        "number": number,
        "log": log,
        "tables": list(content.tables),
        "file": content.file,
        "sha256": content.sha256,
        "ranges": [{"table": r.table, "first": r.first, "last": r.last} for r in content.ranges],
        "token": token,
        "request_id": request_id,
        "time": time_text,
    }
    text = json.dumps(stored, ensure_ascii=False, separators=(",", ":"))
    for plain, escaped in _GO_ONLY_ESCAPES:
        text = text.replace(plain, escaped)
    return text
