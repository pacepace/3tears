"""3tears-numbers: the async client for the number service (``services/numbers``).

The service gives out the number and order of each change, one log per name. :class:`NumbersClient` claims, renews
and releases a log's writer pass, appends an entry and reads entries. An append whose outcome is unknown is repeated
under the same request id and read back, never assumed to have failed (``threetears.numbers.client``).
"""

from __future__ import annotations

from importlib.metadata import PackageNotFoundError as _PackageNotFoundError
from importlib.metadata import version as _version

try:
    __version__ = _version("3tears-numbers")
except _PackageNotFoundError:  # pragma: no cover - dev fallback
    __version__ = "unknown"

from threetears.numbers.client import NumbersClient
from threetears.numbers.entries import (
    MAX_ENTRY_BYTES,
    Committed,
    Entry,
    EntryContent,
    KeyRange,
    ReadPage,
    WriterPass,
)
from threetears.numbers.errors import (
    AppendOutcomeUnknownError,
    BadRequestError,
    EntryTooLargeError,
    FloorNotSetError,
    HeadMovedError,
    NotReadyError,
    NotWriterError,
    NumbersError,
    NumbersUnavailableError,
    OutcomeUnknownError,
    TokenReferenceError,
    UnauthorizedError,
    UnexpectedAnswerError,
    WriterHeldError,
)

__all__ = [
    "MAX_ENTRY_BYTES",
    "AppendOutcomeUnknownError",
    "BadRequestError",
    "Committed",
    "Entry",
    "EntryContent",
    "EntryTooLargeError",
    "FloorNotSetError",
    "HeadMovedError",
    "KeyRange",
    "NotReadyError",
    "NotWriterError",
    "NumbersClient",
    "NumbersError",
    "NumbersUnavailableError",
    "OutcomeUnknownError",
    "ReadPage",
    "TokenReferenceError",
    "UnauthorizedError",
    "UnexpectedAnswerError",
    "WriterHeldError",
    "WriterPass",
]
