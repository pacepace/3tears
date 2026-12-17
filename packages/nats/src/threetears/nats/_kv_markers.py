"""what a KV bucket's message says about its key: a value, or a marker that the key was removed.

A key's latest message is a removal in two shapes, and every read that looks at headers asks here:

- a marker a CLIENT wrote: ``KV-Operation: DEL`` or ``PURGE`` (ADR-8);
- a marker the SERVER wrote (NATS 2.11+, ADR-43 "Limit Markers"): ``Nats-Marker-Reason`` with no
  ``KV-Operation``, placed when age removed the key's last message (``MaxAge`` -- a per-entry ``Nats-TTL``
  running out or the stream's ``MaxAge``) and, from a later server, when the purge or delete API removed it
  (``Purge``, ``Remove``). It is only placed on a stream that sets ``subject_delete_marker_ttl``.

ADR-48 "Retrieving Values" says how a client reads the second: ``MaxAge`` and ``Purge`` as a purge, ``Remove`` as
a delete; nats-py 2.16's ``KeyValue.watch`` maps them so (``nats/js/kv.py``). A read that knew only the first shape
took a server marker -- no body -- for a live key holding an empty value. nats-py's own ``KeyValue.get`` still does
(it reads ``KV-Operation`` alone), which is why the reads that go through it check again here.

**An unknown reason is a removal too.** nats-py's watcher skips one, so a caller cannot tell it from a value; here
it is never a value either, since the server writes ``Nats-Marker-Reason`` on nothing but a marker, and a watch that
skipped it would never finish counting a replacement consumer's catch-up (the prefix watch counts each key's latest
message down to "caught up").
"""

from __future__ import annotations

from collections.abc import Mapping
from typing import Final

__all__ = ["KV_OPERATION_HEADER", "KV_REMOVAL_OPERATIONS", "MARKER_REASON_HEADER", "is_kv_removal"]

#: the header a client's delete or purge marker carries (ADR-8)
KV_OPERATION_HEADER: Final = "KV-Operation"

#: the ``KV-Operation`` values that mark a removed key
KV_REMOVAL_OPERATIONS: Final[frozenset[str]] = frozenset({"DEL", "PURGE"})

#: the header a marker the SERVER placed carries, naming why (ADR-43)
MARKER_REASON_HEADER: Final = "Nats-Marker-Reason"


def is_kv_removal(headers: Mapping[str, str] | None) -> bool:
    """whether a KV message with these headers is a removal marker rather than a value.

    :param headers: the message's headers, or ``None`` for a message with none
    :ptype headers: Mapping[str, str] | None
    :return: ``True`` for a client's ``DEL``/``PURGE`` marker and for any marker the server placed
    :rtype: bool
    """
    if not headers:
        return False
    if headers.get(KV_OPERATION_HEADER) in KV_REMOVAL_OPERATIONS:
        return True
    return MARKER_REASON_HEADER in headers
