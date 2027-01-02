"""reading what a session's own record got since the last look: what landed in it, and whether a person pressed Esc.

Esc fires no hook. The record has a line for it, which is where the connector learns of it.
"""

from __future__ import annotations

import json
from collections.abc import Collection
from dataclasses import dataclass, field
from pathlib import Path
from typing import Any, Final

__all__ = ["Transcript"]

#: what the record says when a person stops a turn
_STOPPED: Final[bytes] = b"[Request interrupted by user"

#: the most that is read at one look. A record that got more is read on from its last part
_AT_ONCE: Final[int] = 4 * 1024 * 1024


@dataclass(frozen=True, slots=True)
class Seen:
    """what a look found.

    :ivar ids: which of the ids looked for are in what the model was given
    :ivar stopped: whether a person stopped a turn
    """

    ids: frozenset[str] = frozenset()
    stopped: bool = False


@dataclass
class Transcript:
    """a session's record, read as it grows.

    :ivar path: the file, or ``None`` before a hook has named it
    :ivar readable: whether the last look could read it
    """

    path: Path | None = None
    readable: bool = False
    _at: int = field(default=0, init=False, repr=False)

    def follow(self, path: str | None) -> None:
        """read this record from now on. What it holds already is passed over.

        :param path: the file, as a hook names it
        :ptype path: str | None
        :return: nothing
        :rtype: None
        """
        if not path or self.path == Path(path):
            return
        self.path = Path(path)
        try:
            self._at = self.path.stat().st_size
        except OSError:
            self._at = 0  # it is made with its first line

    def look(self, ids: Collection[str]) -> Seen:
        """read what came since the last look.

        :param ids: ids of messages that were shown
        :ptype ids: Collection[str]
        :return: what was found
        :rtype: Seen
        """
        if self.path is None:
            return Seen()
        try:
            with self.path.open("rb") as record:
                size = record.seek(0, 2)
                if size < self._at:  # another file under the same name
                    self._at = 0
                self._at = max(self._at, size - _AT_ONCE)
                record.seek(self._at)
                fresh = record.read(_AT_ONCE)
        except OSError:
            self.readable = False
            return Seen()
        self.readable = True
        whole = fresh.rfind(b"\n") + 1  # a line that is being written is read at the next look
        self._at += whole
        wanted = {each: each.encode() for each in ids}
        found: set[str] = set()
        stopped = False
        for line in fresh[:whole].splitlines():
            here = {each for each, raw in wanted.items() if raw in line}
            if not here and _STOPPED not in line:
                continue
            try:
                entry = json.loads(line)
            except ValueError:
                continue  # NOSILENT: the record is another program's, and a line that is not JSON says nothing to us
            stopped = stopped or _is_stop(entry)
            # in the queue it is not in front of the model yet
            if entry.get("type") in ("user", "attachment") and entry.get("isSidechain") is not True:
                found |= here
        return Seen(frozenset(found), stopped)


def _is_stop(entry: dict[str, Any]) -> bool:
    """whether a line of the record says that a person stopped the turn, and does not only quote it.

    :param entry: the line
    :ptype entry: dict[str, Any]
    :return: whether
    :rtype: bool
    """
    if entry.get("type") != "user" or entry.get("isSidechain") is True:
        return False
    content = (entry.get("message") or {}).get("content")
    texts = (
        [content] if isinstance(content, str) else [one.get("text") for one in content or () if isinstance(one, dict)]
    )
    return any(isinstance(text, str) and text.startswith(_STOPPED.decode()) for text in texts)
