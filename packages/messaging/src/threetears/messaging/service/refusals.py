"""what a refused caller reads, whatever refused it.

Every refusal has a ``code`` for a program, a sentence for a person, who can grant what was missing where somebody can, and
whether the same call may be tried again and when. Nothing here repeats what the caller sent: a text, a code or a proof in an
error would end up in a log.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass
from types import MappingProxyType
from typing import Any, Final

import asyncpg
from pydantic import ValidationError

from threetears.conversations.requests import RequestRefused, StaleRequestError
from threetears.core.exceptions import (
    ConcurrentModificationError,
    DataLayerUnavailableError,
    GenerationUnavailableError,
)
from threetears.core.pagination import CursorError
from threetears.iam.tokens import TokenError
from threetears.iam.trusted_issuers import IssuerKeysUnavailableError
from threetears.interfaces.errors import PicklesWhole
from threetears.nats import NatsClientError

from threetears.messaging.identity import IdentityRefusal, IdentityRefused
from threetears.messaging.model import DirectoryRefused, Refusal, RightsUnknown

__all__ = ["CallRefused", "refusal_of"]

_IN_CHARGE: Final[str] = "whoever is in charge of the inbox"
_ABOVE: Final[str] = "whoever is in charge of the inbox or space it is about, or an administrator"

#: how long a caller waits before it tries again, in seconds
_SOON: Final[int] = 2


@dataclass(eq=False)
class CallRefused(PicklesWhole, Exception):
    """a call refused, as its caller reads it.

    :ivar code: why, for a program
    :ivar message: why, for a person
    :ivar status: the HTTP status
    :ivar who_can_grant: who can give what was missing, where somebody can
    :ivar retry_after: seconds after which the same call may work, or ``None`` when trying again is no use
    :ivar message_id: the message that is in the way, where one is
    :ivar request_id: what the call is found by in this service's log, where the service is at fault
    """

    code: str
    message: str
    status: int
    who_can_grant: str | None = None
    retry_after: int | None = None
    message_id: str | None = None
    request_id: str | None = None

    def body(self) -> dict[str, Any]:
        """what the caller is sent.

        :return: the JSON
        :rtype: dict[str, Any]
        """
        said: dict[str, Any] = {
            "code": self.code,
            "message": self.message,
            "who_can_grant": self.who_can_grant,
            "try_again": self.retry_after is not None,
            "retry_after_seconds": self.retry_after,
        }
        also = {"message_id": self.message_id, "request_id": self.request_id}
        return {"refusal": said | {name: value for name, value in also.items() if value is not None}}


#: the status of each refusal of a directory command, and who can grant it
_DIRECTORY: Final[Mapping[Refusal, tuple[int, str | None]]] = MappingProxyType(
    {
        Refusal.NOT_YOURS: (403, _ABOVE),
        Refusal.BEYOND_YOURS: (403, _ABOVE),
        Refusal.BAD_NAME: (422, None),
        Refusal.NAME_TAKEN: (409, None),
        Refusal.NOT_SET_UP: (409, "whoever runs this service"),
        Refusal.NOBODY: (422, None),
        Refusal.REMOVED: (409, "an administrator"),
        Refusal.NOT_REMOVED: (409, None),
        Refusal.WRONG_ROLE: (422, None),
        Refusal.OWN_SPACE: (422, None),
        Refusal.WHOLE_SPACE: (422, None),
        Refusal.UNDECIDED_GRANTS: (409, None),
        Refusal.LAST_ADMINISTRATOR: (409, None),
        Refusal.HAS_A_KEY: (409, "the person, from a machine that is signed in"),
        Refusal.KEY_MAY_NOT: (403, "the person, from a machine that may approve, or whoever runs this service"),
    }
)

#: who makes a code: for an agent, and for a machine of a person
_MAKES_CODES: Final[str] = (
    "whoever is in charge of the agent, by making a code for a new key; for a person's machine, the person from another one,"
    " or an administrator"
)

#: the status of each refusal of an agent's identity, or of a person's by their key
_IDENTITY: Final[Mapping[IdentityRefusal, tuple[int, str | None]]] = MappingProxyType(
    {
        IdentityRefusal.BAD_CODE: (401, _MAKES_CODES),
        IdentityRefusal.BAD_PROOF: (401, None),
        IdentityRefusal.BAD_KEY: (401, _MAKES_CODES),
        IdentityRefusal.BAD_TOKEN: (401, None),
        IdentityRefusal.CLAIMED: (409, None),
        IdentityRefusal.CLAIM_LOST: (409, None),
        IdentityRefusal.TRY_AGAIN: (503, None),
    }
)

#: the refusals of a message that are about a right, and those about what was sent. Any other is about how things stand: 409
_RIGHTS: Final[frozenset[str]] = frozenset(
    {
        "agent_cannot_approve",
        "asker_cannot_answer",
        "key_cannot_approve",
        "may_not_send",
        "not_a_party",
        "not_an_addressee",
        "not_your_inbox",
    }
)
_WRONG: Final[frozenset[str]] = frozenset(
    {
        "all_needs_countable_recipients",
        "already_expired",
        "answer_does_not_fit",
        "bad_address",
        "bad_answer_shape",
        "bad_policy_args",
        "dedupe_needs_answer",
        "edit_needs_single_approver",
        "handover_needed",
        "n_exceeds_recipients",
        "no_note",
        "timeout_cannot_approve",
        "unknown_policy",
    }
)

#: what a store that cannot be reached, or that lost a race every time, fails with
_NOT_NOW: Final = (
    ConcurrentModificationError,
    DataLayerUnavailableError,
    GenerationUnavailableError,
    IssuerKeysUnavailableError,
    NatsClientError,
    RightsUnknown,
    StaleRequestError,
    asyncpg.InterfaceError,
    asyncpg.PostgresConnectionError,
    asyncpg.InsufficientResourcesError,
    asyncpg.OperatorInterventionError,
    asyncpg.TransactionRollbackError,
    OSError,
    TimeoutError,
)


def refusal_of(exc: Exception) -> CallRefused | None:
    """a failed call's refusal.

    :param exc: what the call failed with
    :ptype exc: Exception
    :return: the refusal, or ``None`` for a failure nobody expected
    :rtype: CallRefused | None
    """
    match exc:
        case CallRefused():
            return exc
        case DirectoryRefused():
            status, who = _DIRECTORY[exc.refusal]
            return CallRefused(exc.refusal, f"{exc}", status, who)
        case IdentityRefused():
            status, who = _IDENTITY[exc.refusal]
            again = 60 if exc.refusal is IdentityRefusal.TRY_AGAIN else None
            return CallRefused(exc.refusal, f"{exc}", status, who, again)
        case RequestRefused():
            return _of_request(exc)
        case ValidationError():
            # where it is wrong and how, never what was sent
            wrong = "; ".join(
                f"{'.'.join(map(str, one['loc'])) or 'the body'}: {one['msg']}"
                for one in exc.errors(include_input=False, include_context=False, include_url=False)
            )
            return CallRefused("bad_request", f"the call is not one this service takes: {wrong}", 422)
        case CursorError():
            return CallRefused("bad_request", "the cursor is not one this service gave for this list", 422)
        case _ if isinstance(exc, _NOT_NOW):
            return CallRefused(
                "try_again",
                "this could not be finished just now: try again. A message sent again with the same message_id is sent once",
                503,
                retry_after=_SOON,
            )
        case TokenError():
            return CallRefused("bad_token", "the token was refused or ran out: sign in again", 401)
    return None


def _of_request(exc: RequestRefused) -> CallRefused:
    """the refusal of a message.

    :param exc: what refused it
    :ptype exc: RequestRefused
    :return: the refusal
    :rtype: CallRefused
    """
    status = 409
    if exc.code == "try_again":
        status = 503
    elif exc.code in {"not_found", "no_such_conversation"}:
        status = 404
    elif exc.code in _RIGHTS:
        status = 403
    elif exc.code in _WRONG:
        status = 422
    named = exc.code in {"not_your_inbox", "may_not_send", "not_found", "no_such_conversation"}
    # the exception's own text leads with its code, which has a field of its own here
    words = f"{exc}".removeprefix(f"{exc.code}: ")
    if exc.code == "answer_does_not_fit":
        words = "the answer is not one the question asks for: see its answer_shape"
    return CallRefused(
        exc.code,
        words,
        status,
        _IN_CHARGE if named else None,
        _SOON if exc.code == "try_again" else None,
        None if exc.existing_request_id is None else f"{exc.existing_request_id}",
    )
