"""What a failure may declare about the work it stopped: that none of it ran.

A request handler that fails sends its caller one of two kinds of answer (``threetears.nats``): "busy, nothing
ran", on which the caller may send the same request again later, or "something broke", on which part of the work
may have run and only the caller knows whether sending again is safe. The handler's side cannot tell the two apart
from an arbitrary exception, so a failure that means the first says so by type, here, where the data layer that
raises it (``threetears.core``'s pool wait, ``threetears.datasources``' drivers) and the message client that answers
it both read it without either paying for the other's dependencies: every one of them already depends on this
package, which depends on nothing, so the vocabulary costs no package a new dependency.
"""

from __future__ import annotations

__all__ = ["BusyNothingRanError"]


class BusyNothingRanError(Exception):
    """the one asked was too busy to start, so nothing ran; the same ask may be sent again later.

    Carried by a failure only when it is true of the whole ask the failure ends: a used-up connection pool whose
    wait ran out before any statement was sent is the first. A request handler that fails with one answers its
    caller "busy" (``threetears.nats.RequestBusyError``); every other failure answers "something broke".
    """
