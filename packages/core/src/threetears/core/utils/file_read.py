"""a whole file's bytes, read from the event loop: :func:`aread_bytes`, the awaitable twin of ``Path.read_bytes``.

WHY here (2026-12-11, the owner's ruling): a consumer's serving process may await IO but may not hand work to a thread
itself (reports' rule; its enforcement counts each ``asyncio.to_thread`` as a breach): a stored file's read (a stored
gzip, a kept spec) is IO, and its hand-off to a thread is 3tears', as :func:`~threetears.core.utils.atomic_write.
atomic_write` hands off the write.
"""

from __future__ import annotations

import asyncio
from pathlib import Path

__all__ = [
    "aread_bytes",
]


async def aread_bytes(path: Path | str) -> bytes:
    """``Path(path).read_bytes()`` on a thread, the event loop running meanwhile: the same bytes, the same error.

    A caller cancelled while it reads leaves the read to finish on its thread (a thread cannot be stopped), its bytes
    then dropped: a read makes nothing to let go.

    :param path: the file
    :ptype path: Path | str
    :return: its bytes
    :rtype: bytes
    :raises FileNotFoundError: when there is no such file
    :raises OSError: when it cannot be read
    """
    return await asyncio.to_thread(Path(path).read_bytes)
