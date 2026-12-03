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
"""

from __future__ import annotations

import pickle
from typing import Any, Final, cast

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


def _rebuilt_error(kind: type[BaseException], args: tuple[Any, ...], state: dict[str, Any]) -> BaseException:
    """an error rebuilt from its type, ``args`` and attributes, never by its ``__init__``: the unpickling half of
    :class:`PicklesWhole`.

    :param kind: the error's type
    :ptype kind: type[BaseException]
    :param args: its ``args``, as it held them
    :ptype args: tuple[Any, ...]
    :param state: its attributes
    :ptype state: dict[str, Any]
    :return: the error
    :rtype: BaseException
    """
    error = kind.__new__(kind, *args)
    error.args = args
    error.__dict__.update(state)
    return error


class PicklesWhole:
    """mixed into an error whose ``__init__`` does not take its own ``args`` back (module docstring): it pickles as its
    type, ``args`` and attributes, rebuilt by :func:`_rebuilt_error`. Put it first among the bases."""

    __slots__ = ()

    def __reduce__(self) -> tuple[Any, ...]:
        """how the error pickles: :func:`_rebuilt_error` over its type, ``args`` and attributes.

        :return: the reduction
        :rtype: tuple
        """
        held = cast(BaseException, self)  # a mixin of errors only
        return _rebuilt_error, (type(held), held.args, dict(vars(held)))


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
