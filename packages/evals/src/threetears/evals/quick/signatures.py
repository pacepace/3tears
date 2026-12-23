"""How a function an author handed an eval is called, read without running any of it: one reading for runners and graders.

**What an author's function is, is read from its declaration, never from its source.** Its arity is read here, off the
signature it is called through and none of its annotations; a function grader's kind is read off its return annotation
(:func:`~threetears.evals.quick.graders.declares_a_check`).

**One refusal reads source, on purpose.** A runner graded by field whose code returns no value anywhere is refused
before anything runs (``_refuse_a_runner_that_returns_nothing`` in :mod:`threetears.evals.quick.contract`): the
declaration that would say so (``-> None``) is the one a newcomer who forgot the ``return`` did not write, and without
the refusal every case is paid for and scored 0%. It refuses only where the source settles it, and decides nothing else.
"""

from __future__ import annotations

import functools
import inspect
import types
from collections.abc import Callable
from enum import Enum
from typing import Any


class CannotTell(Enum):
    """What reading an author's function finds when it cannot be read. Cannot tell means do not refuse: it is called."""

    NO_SIGNATURE = "no signature to read"
    NO_SOURCE = "no source to read"


def signature_as_called(called: Callable[..., Any]) -> inspect.Signature | CannotTell:
    """The signature ``called`` is called through, or :attr:`CannotTell.NO_SIGNATURE` when it has none to read.

    The outermost one: a decorator's wrapper is what is called, even one that copies the function's name with
    ``functools.wraps`` and takes other arguments than it.

    :param called: The runner or the grader.
    :return: Its parameters' names and defaults, what its author wrote to call it, with every annotation left out and
        none evaluated: a name imported only for type checking is no error, and one that runs code runs none here.
    """
    try:
        signature = inspect.signature(_unannotated(called), follow_wrapped=False)
    except TypeError, ValueError:
        # inspect.signature's own refusal: a builtin or a C wrapper (functools.cache) shows no signature to read.
        return CannotTell.NO_SIGNATURE
    return signature.replace(
        parameters=[
            parameter.replace(annotation=inspect.Parameter.empty) for parameter in signature.parameters.values()
        ],
        return_annotation=inspect.Signature.empty,
    )


def _unannotated(called: Any) -> Any:
    """``called`` with the function at its heart copied without its annotations, for its signature alone to be read:
    a function, a method, a partial of one, or an object whose ``__call__`` is one. Anything else, or anything that
    states its own ``__signature__``, as it is.

    A copy, because every annotation format ``inspect.signature`` takes evaluates them: ``STRING`` first calls a
    compiled function's ``__annotate__`` over its real names to learn whether it can
    (``annotationlib.call_annotate_function``, Python 3.14).
    """
    if isinstance(called, functools.partial):
        return functools.partial(_unannotated(called.func), *called.args, **called.keywords)
    if isinstance(called, types.MethodType):
        return types.MethodType(_unannotated(called.__func__), called.__self__)
    if isinstance(called, types.FunctionType):
        if "__signature__" in vars(called):
            return called
        bare = types.FunctionType(
            called.__code__, called.__globals__, called.__name__, called.__defaults__, called.__closure__
        )
        bare.__kwdefaults__ = called.__kwdefaults__
        return bare
    own = getattr(type(called), "__call__", None)
    if isinstance(own, types.FunctionType) and not isinstance(called, type) and not _states_its_signature(called):
        return types.MethodType(_unannotated(own), called)
    return called


def _states_its_signature(called: Any) -> bool:
    """Whether an object says itself what it is called with, asked without reading it: a property may raise."""
    return inspect.getattr_static(called, "__signature__", None) is not None


__all__ = ["CannotTell", "signature_as_called"]
