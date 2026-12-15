"""What a failure may declare about the work it stopped: that a resource it waits for ran out.

A request handler that fails sends its caller one of two kinds of answer (``threetears.nats``): "busy" -- the
responder ran out of a resource it waits for, so the step that needed it did not run -- or "something broke". In
either case earlier steps of the same handler may have run; whether sending again is safe is the caller's to know.
The handler's side cannot tell the two apart from an arbitrary exception, so a failure that means the first says so
by type, here, where the data layer that
raises it (``threetears.core``'s pool wait, ``threetears.datasources``' drivers) and the message client that answers
it both read it without either paying for the other's dependencies: every one of them already depends on this
package, which depends on nothing, so the vocabulary costs no package a new dependency.
"""

from __future__ import annotations

__all__ = ["ResourceBusyError"]


class ResourceBusyError(Exception):
    """a resource the work waits for ran out, so the step that needed it did not run.

    Carried by a failure only when that is true of the step the failure ends: a used-up connection pool whose wait
    ran out before the statement was sent is the first. It promises nothing about earlier steps of the same work,
    which may have run. A request handler that fails with one answers its caller "busy"
    (``threetears.nats.RequestBusyError``); every other failure answers "something broke".
    """
