"""a refusal of Google's API, built for a test.

Google's exception classes are not annotated, so a test that builds one calls an untyped function. This builds one
through an annotated call, which is all it does.
"""

from __future__ import annotations

from collections.abc import Callable
from typing import TypeVar, cast

_E = TypeVar("_E", bound=Exception)


def google_refusal(kind: type[_E], message: str) -> _E:
    """the exception ``kind`` saying ``message``.

    :param kind: one of ``google.api_core.exceptions``' classes
    :ptype kind: type[_E]
    :param message: what the service said
    :ptype message: str
    :return: the exception
    :rtype: _E
    """
    return cast("Callable[[str], _E]", kind)(message)
