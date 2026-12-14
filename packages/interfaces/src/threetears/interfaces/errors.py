"""An error that crosses a process boundary as itself: what a worker process raises arrives as the same type and text.

**Why.** A worker pool (``threetears.core.shared_arrow.SharedArrowPool``, ``threetears.core.process_workers.
ProcessWorkers``) sends a job's error back pickled. Python pickles an exception as ``(type, args, attributes)`` and
rebuilds it by calling ``type(*args)``; an error whose ``__init__`` takes its facts (``MisshapenTableError(rule,
found)``) and hands ``super().__init__`` only the message it builds from them has ``args == (message,)``, so the rebuild
calls ``__init__`` with the wrong arguments and raises. Raised in the serving process's result thread, that ends the
whole pool (``BrokenProcessPool``): every job it held fails and the pool is replaced, for one job's typed refusal.

**The rule.** An error whose ``__init__`` does not take its own ``args`` back mixes in :class:`PicklesWhole`: it
pickles as its type, its ``args`` and its attributes, and is rebuilt from them without calling ``__init__`` again, so
its type, text and attributes all survive. :func:`sendable_error` is the pools' one check of what a worker sends: the
error itself when it survives a round trip, else its text with its type named. The workspace's enforcement test
(``tests/enforcement/test_errors_cross_a_process.py``) builds every error class of the packages that run pool jobs and
holds each to a round trip.

**Where it lives.** :class:`PicklesWhole` is defined in the package's ``__init__`` (stdlib only) and named here, so a
module on the search leaf's floor (``threetears.interfaces.media``, ``threetears.search.contracts``) mixes it in without
loading this module: the floor's import-cost test (``packages/search/tests/test_import_cost.py``, D24) permits the
package's ``__init__`` and the media tree, not ``threetears.interfaces.errors``.
"""

from __future__ import annotations

import pickle
from typing import Final

from threetears.interfaces import PicklesWhole

__all__ = ["PicklesWhole", "sendable_error"]

#: what a failed round trip raises: pickling refused (``PicklingError``; ``TypeError`` or ``AttributeError`` for an
#: attribute that will not pickle, a local class); or the rebuild's ``__init__`` called with the message alone
#: (``TypeError`` for a missing argument; ``AttributeError``, ``ValueError``, ``LookupError`` from one reading its
#: arguments' fields), a class not importable by name (``ImportError``, ``UnpicklingError``), or a graph too deep
#: (``RecursionError``, a ``RuntimeError``)
_NOT_ROUND_TRIPPED: Final = (
    pickle.PickleError,
    TypeError,
    AttributeError,
    ValueError,
    LookupError,
    ImportError,
    RuntimeError,
)


def sendable_error(error: BaseException) -> BaseException:
    """an error as a worker sends it back: itself when it survives a pickle round trip as its own type, else a
    ``RuntimeError`` holding its text with its type named, so the pool's result thread never fails to rebuild it.

    The round trip is proven, never only the pickling: an error that pickles but cannot be rebuilt (an ``__init__`` that
    does not take its ``args`` back) fails on the receiving side, where it ends the pool.

    :param error: the error
    :ptype error: BaseException
    :return: what is sent
    :rtype: BaseException
    """
    try:
        rebuilt = pickle.loads(pickle.dumps(error))
    except _NOT_ROUND_TRIPPED:
        # NOSILENT: an error that does not round trip goes back as its text, its type named in it
        return RuntimeError(f"{type(error).__name__}: {error}")
    if type(rebuilt) is not type(error):
        return RuntimeError(f"{type(error).__name__}: {error}")
    return error
