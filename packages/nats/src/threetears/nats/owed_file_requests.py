"""the tool pod -> hub contract for an owed delta file the pod wrote: the hub removes the file's cleanup hold.

A lost-write window too large for one record names an owed ``keys`` file of its bracket ``[s_min, s_max]``, which the
table's owning pod writes later by reading the bracket through the table's restore index. Until it does, a row in the
pod's own schema (``threetears_owed_files``, ``threetears.core.collections.owed_holds``) holds the table's quiet-time
cleanup at the bracket's floor, so the versions the pod will read stay. The hub wrote that row, right after the log
append naming the file; the pod, which may not write it, tells the hub when the file is written.

- **The pod** reports the table, the file and the record's ``s_min``, exactly as the record named them
  (:func:`report_owed_file_written`), forwarding its ``identity_token``, once it has written the file marked confirmed.
  Only for a file whose record named a bracket (``s_min`` and ``s_max`` both set): no other owed file is held.
- **The hub** verifies the token and removes the hold from the VERIFIED pod's own schema, one delete by the hold's
  key (``threetears.core.collections.owed_holds.confirm_owed_file``). A ``success`` means the hold is gone, whether
  this request removed it or an earlier one did (``removed`` says which): the report is idempotent, and a retry is
  safe.

**Hub responder obligations:**

1. Subscribe :meth:`threetears.nats.Subjects.hub_owed_file_written` in a queue group and decode each body with the
   tolerant reader, ``threetears.core.hub_readers.TolerantOwedFileWrittenRequest`` (a newer pod's added field is
   ignored); a body that does not decode or breaks its bounds is answered ``INVALID_REQUEST``.
2. Verify ``identity_token`` as every forwarded-token subject does; a token that does not verify, or names anything
   but a tool pod, is answered ``IDENTITY_REFUSED``.
3. Take the schema from the VERIFIED pod alone, never from the request (it names none), and call
   ``confirm_owed_file(pool, <the pod's schema>, table, file=file, s_min=s_min)``. A failure after verification is
   ``CONFIRM_FAILED``, and a retry is safe.
"""

from __future__ import annotations

from typing import TYPE_CHECKING, Annotated, Final, Self
from uuid import UUID, uuid7

from pydantic import BaseModel, ConfigDict, Field, SecretStr, field_serializer, model_validator

from threetears.nats.hub_requests import ask_hub
from threetears.nats.subjects import Subjects

if TYPE_CHECKING:
    from threetears.nats.capabilities import RawRequester

__all__ = [
    "DEFAULT_OWED_FILE_REQUEST_TIMEOUT_SECONDS",
    "OWED_FILE_REQUEST_ERROR_CODES",
    "OwedFileRequestError",
    "OwedFileRequestRefusedError",
    "OwedFileRequestUnavailableError",
    "OwedFileWrittenReply",
    "OwedFileWrittenRequest",
    "report_owed_file_written",
]

#: seconds a pod waits for the hub. The hold stays until a report lands, so a pod that hears nothing reports again
#: (on its next pass); waiting longer buys nothing
DEFAULT_OWED_FILE_REQUEST_TIMEOUT_SECONDS: Final[float] = 5.0

#: the codes that are a hub-side failure after verification: no usable answer, and a retry is safe
_RETRYABLE_ERROR_CODES: Final[frozenset[str]] = frozenset({"CONFIRM_FAILED"})

#: every ``error_code`` a responder answers with
OWED_FILE_REQUEST_ERROR_CODES: Final[frozenset[str]] = frozenset(
    {"INVALID_REQUEST", "IDENTITY_REFUSED", "CONFIRM_FAILED"}
)

#: a table's name as a record carries it: printable, bounded, no path separator
_Table = Annotated[str, Field(min_length=1, max_length=256, pattern=r"^[^\s/]+$")]

#: an owed file's name as ``owed_delta_file_name`` mints it: ``<table>/owed-<32 hex>.arrow``
_File = Annotated[str, Field(min_length=1, max_length=320, pattern=r"^[^\s/]+/owed-[0-9a-f]{32}\.arrow$")]


class OwedFileRequestError(Exception):
    """base of every way an owed-file-written report to the hub does not complete."""


class OwedFileRequestRefusedError(OwedFileRequestError):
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
        self.error_code = error_code
        self.error_message = error_message
        super().__init__(f"owed file written refused: {error_code}: {error_message}")


class OwedFileRequestUnavailableError(OwedFileRequestError):
    """no usable answer: a hub that does not know the request, a timeout, or a hub-side failure. The hold stays; the
    pod reports again."""


class OwedFileWrittenRequest(BaseModel):
    """a tool pod's word that it wrote an owed file of a bracket, so the hub removes the file's cleanup hold.

    :param identity_token: the pod's CURRENT hub-minted identity token, redacted but on the wire
    :ptype identity_token: SecretStr
    :param correlation_id: echoed on the reply
    :ptype correlation_id: UUID
    :param table: the table the file is of, as the record named it
    :ptype table: str
    :param file: the owed file's name, as the record named it (``<table>/owed-<hex>.arrow``)
    :ptype file: str
    :param s_min: the record's ``s_min``, the bracket's lowest row epoch: part of the hold's key
    :ptype s_min: int
    """

    model_config = ConfigDict(extra="forbid")

    identity_token: SecretStr
    correlation_id: UUID
    table: _Table
    file: _File
    s_min: Annotated[int, Field(gt=0, lt=1 << 63)]

    @model_validator(mode="after")
    def _file_is_the_tables(self) -> Self:
        """refuse a file named under another table: the hold is keyed by the table its record named.

        :return: the request
        :rtype: Self
        :raises ValueError: when the file is not under ``table``
        """
        if not self.file.startswith(f"{self.table}/"):
            raise ValueError(
                f"an owed file of {self.table!r} is named {self.table}/owed-<hex>.arrow, not {self.file!r}"
            )
        return self

    @field_serializer("identity_token", when_used="json")
    def _emit_token_on_the_wire(self, value: SecretStr) -> str:
        """the token in clear on the wire, where the hub verifies it; redacted everywhere else.

        :param value: the token
        :ptype value: SecretStr
        :return: the token's value
        :rtype: str
        """
        return value.get_secret_value()


class OwedFileWrittenReply(BaseModel):
    """the hub's answer to an owed-file-written report.

    :param success: whether the file's hold is gone
    :ptype success: bool
    :param correlation_id: the request's correlation id
    :ptype correlation_id: UUID | None
    :param removed: on success, whether this request removed the hold (False: it was gone already)
    :ptype removed: bool
    :param error_code: one of :data:`OWED_FILE_REQUEST_ERROR_CODES` (on refusal)
    :ptype error_code: str | None
    :param error_message: a description for an operator (on refusal)
    :ptype error_message: str | None
    """

    success: bool
    correlation_id: UUID | None = None
    removed: bool = False
    error_code: str | None = None
    error_message: str | None = None


async def report_owed_file_written(
    nats_client: RawRequester,
    *,
    identity_token: str,
    table: str,
    file: str,
    s_min: int,
    timeout_seconds: float = DEFAULT_OWED_FILE_REQUEST_TIMEOUT_SECONDS,
) -> OwedFileWrittenReply:
    """tell the hub that this pod wrote the owed file ``file`` of ``table``, whose record named the bracket from
    ``s_min``: the hub removes its cleanup hold from this pod's own schema.

    :param nats_client: this pod's connected NATS client
    :ptype nats_client: RawRequester
    :param identity_token: this pod's CURRENT hub identity token
    :ptype identity_token: str
    :param table: the table, as the record named it
    :ptype table: str
    :param file: the owed file, as the record named it
    :ptype file: str
    :param s_min: the record's ``s_min``
    :ptype s_min: int
    :param timeout_seconds: seconds to wait for the answer
    :ptype timeout_seconds: float
    :return: the hub's reply, a success: the hold is gone
    :rtype: OwedFileWrittenReply
    :raises OwedFileRequestRefusedError: when the hub refuses (``INVALID_REQUEST``, ``IDENTITY_REFUSED``)
    :raises OwedFileRequestUnavailableError: on no token, a hub that does not answer, a reply that does not decode or
        does not answer this request, or the hub's ``CONFIRM_FAILED``
    :raises pydantic.ValidationError: for a table, file or ``s_min`` no record names, before anything is sent
    """
    if not identity_token:
        raise OwedFileRequestUnavailableError("an owed file written report has no identity token to present")
    request = OwedFileWrittenRequest(
        identity_token=SecretStr(identity_token),
        correlation_id=uuid7(),
        table=table,
        file=file,
        s_min=s_min,
    )
    return await ask_hub(
        nats_client,
        subject=Subjects.hub_owed_file_written(),
        request=request,
        reply_type=OwedFileWrittenReply,
        what="owed file written report",
        timeout_seconds=timeout_seconds,
        unavailable=OwedFileRequestUnavailableError,
        refused=lambda refusal: OwedFileRequestRefusedError(
            refusal.error_code or "UNKNOWN", refusal.error_message or "no details"
        ),
        retryable=_RETRYABLE_ERROR_CODES,
    )
