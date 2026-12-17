"""the tool pod -> hub contract for the epoch change log's kept records: the hub removes those a pod's list holds.

A table whose writer keeps a durable list of delta files has its records appended kept (``Nats-TTL: never``) until
the list holds them, so no record leaves the log by age before the list heard it (plan 2 T7b; the owner's ruling).
Once the list holds them they must go, or the log fills its bound and stops every writer. No pod holds a purge
of the shared log (the owner's ruling: the pod asks, the hub removes exactly those records):

- **The pod** (its writer's fold, ``DeltaFolds.remove_listed_by``) asks for one table at a time, naming the log's
  incarnation and the sequence its list holds every record of the table through (:func:`ask_remove_listed_records`),
  forwarding its ``identity_token``. The fold asks once a table's list holds records the log has aged past, and again
  only when that point moved.
- **The hub** verifies the token and, for each key the VERIFIED pod reads the table under, calls
  ``EpochGenerationSource.remove_listed(key, incarnation, through)``: one purge of that key's subject, capped at how far
  the log has aged out, so a record younger than the log's age stays for every follower. A ``success`` means nothing of
  the table at or below the cap is left under those keys, whether this request removed it or an earlier one did: the
  ask is idempotent, and a retry is safe.

**Hub responder obligations:**

1. Subscribe :meth:`threetears.nats.Subjects.hub_listed_records_remove` in a queue group and decode each body with the
   tolerant reader, ``threetears.core.hub_readers.TolerantListedRecordsRemoveRequest``; a body that does not decode or
   breaks its bounds is answered ``INVALID_REQUEST``.
2. Verify ``identity_token`` as every forwarded-token subject does; a token that does not verify, or names anything
   but a tool pod, is answered ``IDENTITY_REFUSED``.
3. Take the keys from the VERIFIED pod alone, never from the request (it names none): the keys that pod reads
   ``table`` under in the log (its tenancy, as its reader's grant names them). A table the pod reads under no key is
   answered ``INVALID_REQUEST``. A failure after verification is ``REMOVE_FAILED``, and a retry is safe.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Final
from uuid import UUID, uuid7

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_serializer

from threetears.nats.hub_requests import ask_hub
from threetears.nats.subjects import Subjects

if TYPE_CHECKING:
    from threetears.nats.capabilities import RawRequester

__all__ = [
    "DEFAULT_LISTED_RECORDS_REQUEST_TIMEOUT_SECONDS",
    "LISTED_RECORDS_REQUEST_ERROR_CODES",
    "ListedRecordsRemoveReply",
    "ListedRecordsRemoveRequest",
    "ListedRecordsRequestError",
    "ListedRecordsRequestRefusedError",
    "ListedRecordsRequestUnavailableError",
    "ask_remove_listed_records",
]

#: seconds a pod waits for the hub. A record not removed stays kept, and the fold asks again on its next list round;
#: waiting longer buys nothing
DEFAULT_LISTED_RECORDS_REQUEST_TIMEOUT_SECONDS: Final[float] = 5.0

#: the codes that are a hub-side failure after verification: no usable answer, and a retry is safe
_RETRYABLE_ERROR_CODES: Final[frozenset[str]] = frozenset({"REMOVE_FAILED"})

#: every ``error_code`` a responder answers with
LISTED_RECORDS_REQUEST_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {"INVALID_REQUEST", "IDENTITY_REFUSED", "REMOVE_FAILED"}
)

#: a table's name as a record carries it: printable, bounded, no path separator
_Table = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\s/]+$")]

#: a log's incarnation as its stream metadata carries it: printable, bounded, no separator a token splits on
_Incarnation = Annotated[str, Field(min_length=1, max_length=128, pattern=r"^[^\s:]+$")]


class ListedRecordsRequestError(Exception):
    """base of every way an ask to remove listed records does not complete."""


class ListedRecordsRequestRefusedError(ListedRecordsRequestError):
    """the hub answered and refused.

    :ivar error_code: the hub's code
    :ivar error_message: the hub's description
    """

    def __init__(self, error_code: str, error_message: str) -> None:
        """
        :param error_code: the hub's refusal code
        :ptype error_code: str
        :param error_message: the hub's description
        :ptype error_message: str
        """
        super().__init__(f"{error_code}: {error_message}")
        self.error_code = error_code
        self.error_message = error_message


class ListedRecordsRequestUnavailableError(ListedRecordsRequestError):
    """no usable answer: a hub that does not know the request, a timeout, or a hub-side failure. The records stay
    kept; the fold asks again."""


class ListedRecordsRemoveRequest(BaseModel):
    """a tool pod's ask that the hub remove a table's records its durable list holds from the epoch change log.

    :param identity_token: the pod's CURRENT hub-minted identity token, redacted but on the wire
    :ptype identity_token: SecretStr
    :param correlation_id: echoed on the reply
    :ptype correlation_id: UUID
    :param table: the table, as its records name it
    :ptype table: str
    :param incarnation: the log the list holds the records of: the hub removes nothing from another
    :ptype incarnation: str
    :param through: the newest sequence of that log the list holds every record of the table through
    :ptype through: int
    """

    model_config = ConfigDict(extra="forbid")

    identity_token: SecretStr
    correlation_id: UUID
    table: _Table
    incarnation: _Incarnation
    through: Annotated[int, Field(gt=0, lt=1 << 63)]

    @field_serializer("identity_token", when_used="json")
    def _emit_token_on_the_wire(self, value: SecretStr) -> str:
        """the token in clear on the wire, where the hub verifies it; redacted everywhere else.

        :param value: the token
        :ptype value: SecretStr
        :return: the token's value
        :rtype: str
        """
        return value.get_secret_value()


class ListedRecordsRemoveReply(BaseModel):
    """the hub's answer to an ask to remove listed records.

    :param success: whether nothing of the table at or below ``removed_through`` is left under the pod's keys
    :ptype success: bool
    :param correlation_id: the request's correlation id
    :ptype correlation_id: UUID | None
    :param removed_through: on success, the sequence removed through (the ask's, capped at how far the log aged out);
        None when nothing could be removed yet (another incarnation, or nothing aged out at or below the ask)
    :ptype removed_through: int | None
    :param error_code: one of :data:`LISTED_RECORDS_REQUEST_ERROR_CODES` (on refusal)
    :ptype error_code: str | None
    :param error_message: a description for an operator (on refusal)
    :ptype error_message: str | None
    """

    success: bool
    correlation_id: UUID | None = None
    removed_through: int | None = None
    error_code: str | None = None
    error_message: str | None = None


async def ask_remove_listed_records(
    nats_client: RawRequester,
    *,
    identity_token: str,
    table: str,
    incarnation: str,
    through: int,
    timeout_seconds: float = DEFAULT_LISTED_RECORDS_REQUEST_TIMEOUT_SECONDS,
) -> ListedRecordsRemoveReply:
    """ask the hub to remove ``table``'s records of the log ``incarnation`` up to ``through`` (the list holds every one
    of them), under the keys this pod reads the table by, never past how far the log has aged out.

    :param nats_client: this pod's connected NATS client
    :ptype nats_client: RawRequester
    :param identity_token: this pod's CURRENT hub identity token
    :ptype identity_token: str
    :param table: the table
    :ptype table: str
    :param incarnation: the log's incarnation
    :ptype incarnation: str
    :param through: the newest sequence the list holds every record of the table through
    :ptype through: int
    :param timeout_seconds: seconds to wait for the answer
    :ptype timeout_seconds: float
    :return: the hub's reply, a success
    :rtype: ListedRecordsRemoveReply
    :raises ListedRecordsRequestRefusedError: when the hub refuses (``INVALID_REQUEST``, ``IDENTITY_REFUSED``)
    :raises ListedRecordsRequestUnavailableError: on no token, a hub that does not answer, a reply that does not
        decode or does not answer this request, or the hub's ``REMOVE_FAILED``
    :raises pydantic.ValidationError: for a table, incarnation or sequence no log names, before anything is sent
    """
    if not identity_token:
        raise ListedRecordsRequestUnavailableError("an ask to remove listed records has no identity token to present")
    request = ListedRecordsRemoveRequest(
        identity_token=SecretStr(identity_token),
        correlation_id=uuid7(),
        table=table,
        incarnation=incarnation,
        through=through,
    )
    return await ask_hub(
        nats_client,
        subject=Subjects.hub_listed_records_remove(),
        request=request,
        reply_type=ListedRecordsRemoveReply,
        what="ask to remove listed records",
        timeout_seconds=timeout_seconds,
        unavailable=ListedRecordsRequestUnavailableError,
        refused=lambda refusal: ListedRecordsRequestRefusedError(
            refusal.error_code or "UNKNOWN", refusal.error_message or "no details"
        ),
        retryable=_RETRYABLE_ERROR_CODES,
    )
