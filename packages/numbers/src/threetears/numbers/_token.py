"""The caller token, taken by reference and read at the moment of each call.

The service takes its own tokens the same two ways (``-caller-token-ref``: ``env://NAME`` or ``file:///path``) and
trims the value the same way, so one reference works for both. The value is never kept past the call that sends it,
never logged and never put in an error.

core's ``threetears.core.security.secret_refs`` resolves ``env://`` but has no ``file://`` scheme, and it would bring
core's NATS client, Postgres driver and pydantic into a loader that only needs this client; the two schemes here are
exactly the service's.
"""

from __future__ import annotations

import os
import re
from pathlib import Path
from typing import Final

from threetears.numbers.errors import TokenReferenceError

__all__ = ["check_token_reference", "resolve_caller_token"]

#: the service refuses a shorter token at startup (services/numbers/config.go)
_MIN_TOKEN_CHARS: Final = 32

_ENV_REF: Final = re.compile(r"^env://([A-Za-z_][A-Za-z0-9_]*)$")
_FILE_REF: Final = re.compile(r"^file://(/.+)$")


def check_token_reference(reference: str) -> None:
    """Refuse a reference that is not ``env://NAME`` or ``file:///path``, without reading it.

    A string of another shape is never shown: it may be the token itself, given by mistake.

    :param reference: the reference
    :ptype reference: str
    :raises TokenReferenceError: when it is not one of the two shapes
    """
    if _ENV_REF.match(reference) is None and _FILE_REF.match(reference) is None:
        raise TokenReferenceError("", "give env://NAME or file:///path; never the token itself")


def resolve_caller_token(reference: str) -> str:
    """Read the token the reference names, now.

    :param reference: ``env://NAME`` or ``file:///path``
    :ptype reference: str
    :return: the token, trimmed of surrounding white space as the service trims it
    :rtype: str
    :raises TokenReferenceError: when the reference is malformed, names nothing, cannot be read, or gives a token
        shorter than the service accepts
    """
    check_token_reference(reference)
    env = _ENV_REF.match(reference)
    if env is not None:
        raw = os.environ.get(env.group(1))
        if raw is None:
            raise TokenReferenceError(reference, f"the environment variable {env.group(1)} is not set")
    else:
        path = reference.removeprefix("file://")
        try:
            raw = Path(path).read_bytes().decode("utf-8")
        except (OSError, UnicodeDecodeError) as exc:
            raise TokenReferenceError(reference, f"the file cannot be read ({type(exc).__name__})") from None
    value = raw.strip()
    if len(value) < _MIN_TOKEN_CHARS:
        raise TokenReferenceError(
            reference, f"it gives fewer than {_MIN_TOKEN_CHARS} characters, which the service never accepts"
        )
    return value
