"""query a hub-served datasource over NATS, on the caller's own identity.

**Why this exists.** A process that holds no warehouse credential -- a tool pod
above all -- reaches a datasource the way it reaches L3: it publishes a request
on a subject the hub answers, carrying the hub-minted identity token it obtained
at handshake, and the hub decides. The hub verifies the token at the door, pins
the principal from the SIGNED ``sub``, evaluates that principal's grant on the
datasource's namespace, runs the query on the driver it already holds, and
replies with rows or a typed refusal. Nothing on this wire names a principal, so
a caller can be authorized only as whoever the hub minted the token for.

**Identity is a PROVIDER, never a value.** The token is short-lived and re-minted
in place by the holder's refresh loop, so a string captured at construction is
expired within the hour and every query after that is refused by a client that
looks correctly wired. The provider is read on EVERY call, exactly as
:class:`threetears.core.backends.nats_proxy.NatsProxyL3Backend` reads its own.
An empty or missing token is refused HERE, before the bus sees the request,
because the hub refuses it identically and a refusal that names the wiring gap
beats one that reads as a permission problem.

**One wire model, both ends.** The hub's responder imports these same classes,
so the two sides cannot drift apart the way a hand-copied mirror does. The
request forbids unknown fields for the reason the L3 request models do: a
stale client sending ``agent_id`` beside a valid token must be refused at the
border, not silently authorized as the token's principal.

**Errors carry the hub's code.** A caller branches on
:attr:`DatasourceQueryError.error_code` and never on the message, which is for
a human and may be reworded at any time. ``ACCESS_DENIED`` is the one a consumer
most needs to tell apart from a transport fault: the first is a grant to fix,
the second is a bus to look at.

**No markdown, no honesty imperatives.** The datasource TOOL renders rows for a
model and annotates what is missing so the model cannot invent it. This client
serves a program, which gets the rows and the one fact about them it cannot
recover on its own: whether the hub CUT the result at its row cap. A program
that wants the model-facing rendering calls the tool.

**Truncation is returned, never swallowed.** The hub caps a result and says so
on the wire; a client that handed back the rows alone would turn a cap into a
silent prefix, and a consumer that derives state from a full read -- prune what
the upstream no longer has, say -- would rewrite its state from a lie. So
:meth:`DatasourceQueryClient.query` returns a :class:`DatasourceQueryResult`
carrying ``truncated`` beside ``rows``, and the caller decides: a preview takes
the prefix, a derivation refuses it.
"""

from __future__ import annotations

import asyncio
import random
import re
from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime, timedelta
from typing import TYPE_CHECKING, Any, ClassVar, Final, Literal
from uuid import UUID, uuid7

import pydantic_core
from pydantic import (
    BaseModel,
    ConfigDict,
    Field,
    SecretStr,
    SerializerFunctionWrapHandler,
    field_serializer,
    field_validator,
    model_serializer,
    model_validator,
)
from threetears.core.security.delegated_token import DATASOURCE_DOOR
from threetears.core.security.door_request import (
    DoorCredential,
    ProvenDoorRequest,
    datasource_query_op,
    omit_absent_proof,
)
from threetears.core.backends.arrow_reply import ReplyNotArrowError, arrow_schema_text, read_reply, reply_rows
from threetears.core.declared import whole_read
from threetears.core.frozen_state import EMPTY, with_entry, without_entry
from threetears.core.keyed import Fragment, Selected, renumbered, selected_column
from threetears.core.sql_fragments import FilterValue, as_written, filter_conditions
from threetears.core.wire import TolerantWireModel
from threetears.datasources.arrow_rows import joined_arrow
from threetears.datasources.bounded_rows import json_with_rows
from threetears.datasources.export import ExportResult, check_destination
from threetears.nats.errors import RequestError
from threetears.nats.subjects import Subject, Subjects
from threetears.observe import FrozenWeakKeys, get_logger, traced

if TYPE_CHECKING:
    from threetears.core.security.door_request import PopKey
    from threetears.nats import NatsClient

__all__ = [
    "HUB_ROW_CAP",
    "BUSY_BACKOFF_SECONDS",
    "BUSY_RETRIES",
    "DATASOURCE_BUSY",
    "DEFAULT_QUERY_TIMEOUT_SECONDS",
    "RESULT_TOO_LARGE",
    "REPLY_NOT_ARROW",
    "QUERY_STATEMENT_TIMEOUT_SECONDS",
    "EXPORT_LIST_MAX_PAGES",
    "EXPORT_LIST_UNSUPPORTED",
    "EXPORT_NOT_GRANTED",
    "EXPORT_REFUSED",
    "EXPORT_UNSUPPORTED",
    "FINGERPRINT_GROUPS_UNSUPPORTED",
    "RelationFingerprintGroup",
    "DatasourceExportDeleteRequest",
    "DatasourceExportListRequest",
    "DatasourceExportListResult",
    "DatasourceExportListUnsupportedError",
    "DatasourceExportRecord",
    "DatasourceArrowResult",
    "DatasourceExportRequest",
    "DatasourceExportResult",
    "DatasourceQueryClient",
    "DatasourceQueryError",
    "DatasourceQueryRequest",
    "DatasourceQueryResponse",
    "DatasourceQueryResult",
    "CHANGED_READ_ATTEMPTS",
    "CHANGED_READ_BACKOFF_SECONDS",
    "IncompleteReadError",
    "RelationFingerprintRequest",
    "RelationFingerprintResult",
    "read_all",
    "read_all_arrow",
    "read_scope_pages",
    "read_counted",
    "read_counted_arrow",
]

log = get_logger(__name__)


#: how long one query may take, end to end, before the client gives up.
#:
#: a plain request/reply on the caller's own connection, and that connection is
#: rebuilt on every NATS re-authentication: a reply that lands after the
#: connection that asked is gone lands nowhere. the platform's re-auth cadence
#: is tuned so a request of this length completes on one connection; a longer
#: budget would need the durable result rail the tool path uses, which this
#: wire deliberately does not carry.
DEFAULT_QUERY_TIMEOUT_SECONDS: float = 120.0

#: how long the hub lets one statement run on the warehouse before it cancels.
#:
#: BELOW the client deadline by a margin, and that ordering is the whole point:
#: a stuck warehouse comes back as the hub's ``QUERY_TIMEOUT`` refusal, which
#: names the cause, rather than as the client's ``REQUEST_FAILED``, which cannot
#: tell a slow warehouse from a dead bus and steers a retry that stacks a second
#: statement on the first. the margin is what the cancel, the refusal envelope
#: and the reply need to travel while the caller is still listening. lives here
#: beside the client deadline so the two cannot drift apart; the hub's responder
#: imports it rather than choosing its own.
QUERY_STATEMENT_TIMEOUT_SECONDS: int = 100

#: how long the hub lets one export (a warehouse ``UNLOAD``) run before it cancels, by default.
#:
#: an export is granted far longer than a read: the warehouse counts its queue time inside the
#: statement deadline, and a busy one can hold a short export in its queue for most of a read's
#: deadline. the hub owns and configures it (``FOURTEENAIBOTS_HUB_EXPORT_STATEMENT_TIMEOUT_SECONDS``);
#: this is its default, here only to set the client's below. a client of a hub set longer passes
#: ``export_timeout`` to match.
_HUB_EXPORT_STATEMENT_TIMEOUT_SECONDS: Final = 600

#: how long one export may take, end to end, before the client gives up.
#:
#: ABOVE the hub's export deadline, for the reason a read's deadline sits above its statement
#: deadline: a stuck export must come back as the hub's ``QUERY_TIMEOUT`` refusal, not as the
#: client's ``REQUEST_FAILED``, which steers a retry that stacks a second export on the first.
#: before the statement starts the hub may hold the ask for a turn at the datasource (5 s) and a
#: lent pool's connection (5 s); after it, the cancel, the refusal and the reply need their 10 s.
#: that is 620 s against the 600 s deadline; the further 40 s covers a hub that is slow to start
#: the statement (an unload's credentials, a cold connection) without letting a dead bus hold a
#: caller much past the export it was waiting on.
#:
#: like a read, an export is a plain request/reply on the caller's connection: its reply survives a
#: credential renewal only while the replaced connection is still held, which is the owner's
#: ``longest_request_seconds`` (:meth:`threetears.nats.NatsClient.renew_credential`).
_DEFAULT_EXPORT_TIMEOUT_SECONDS: Final = float(_HUB_EXPORT_STATEMENT_TIMEOUT_SECONDS) + 60.0

#: how many pages ``list_own_exports`` follows before it refuses: 200 000 exports at the hub's
#: page of 200, far past any pod's
EXPORT_LIST_MAX_PAGES: Final = 1000

#: one unquoted SQL identifier, the shape every admitted engine accepts unquoted.
#:
#: Deliberately NOT permitting a quoted identifier. A quoted name may contain the quote
#: character doubled, so admitting them means implementing the escaping too -- and getting
#: that wrong reopens exactly the hole this closes, in a form that reads as handled. A
#: relation needing quoting is a relation this ask does not serve.
_IDENTIFIER_GRAMMAR: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*$")

#: a relation: one identifier, or two joined by a single dot (``schema.table``).
#:
#: Two parts at most. A three-part ``catalog.schema.table`` is admitted by some engines and
#: not others, and the value is interpolated verbatim, so widening this is a per-engine
#: decision rather than a regex change.
_RELATION_GRAMMAR: Final[re.Pattern[str]] = re.compile(r"^[A-Za-z_][A-Za-z0-9_$]*(\.[A-Za-z_][A-Za-z0-9_$]*)?$")


class RelationFingerprintRequest(TolerantWireModel):
    """ask the hub to count and fingerprint a relation, instead of running SQL.

    Declarative rather than a statement, because the statement is dialect-specific
    and the caller does not know which engine answers. Turning a hash into a
    summable number is spelled three different ways across the admitted engines, so
    the caller names WHAT it wants fingerprinted and the driver writes the SQL.

    :param relation: schema-qualified relation name
    :ptype relation: str
    :param key_columns: the ordering columns the digest is computed over -- the same
        key the caller pages by, so the digest describes exactly the rows it is reading.
        Spelled ``key_columns`` rather than ``key`` because the secrets gate cannot tell a
        database key from a credential by name, and states the database meaning in the name
        rather than asking a reader to trust a pattern
    :ptype key_columns: list[str]
    :raises ValueError: if ``relation`` or any ``key_columns`` entry is not a plain SQL
        identifier, or if ``key_columns`` is empty
    """

    relation: str
    key_columns: list[str]
    #: equality filters, column -> value: the fingerprint describes only the matching rows.
    #: columns are identifiers (interpolated); values are bound as parameters, never as text. A value
    #: is text or an integer, bound as the type it is; a hub that predates integers refuses one (its
    #: model takes text only), so a typed filter fails closed against it rather than being coerced
    where: dict[str, FilterValue] = Field(default_factory=dict)
    #: set filters, column -> the values it may hold, bound as parameters as ``where``'s are
    where_in: dict[str, list[FilterValue]] = Field(default_factory=dict)
    #: fingerprint every value of this column apart, in one ask (answered as ``fingerprint_groups``).
    #: A hub that predates it refuses the field as unknown (``MALFORMED_REQUEST``), so it is left off
    #: the wire when not asked for, with ``where_in``
    group_by: str | None = None

    @field_validator("where_in")
    @classmethod
    def _where_in_columns_are_identifiers(cls, value: dict[str, list[FilterValue]]) -> dict[str, list[FilterValue]]:
        """refuse a set-filter column that is not a plain identifier; values are parameters.

        :param value: the filters
        :ptype value: dict[str, list[FilterValue]]
        :return: the value unchanged
        :rtype: dict[str, list[FilterValue]]
        :raises ValueError: if any column is not a plain identifier
        """
        bad = [c for c in value if not _IDENTIFIER_GRAMMAR.match(c)]
        if bad:
            raise ValueError(f"where_in columns {bad!r} are not plain SQL identifiers")
        return value

    @field_validator("group_by")
    @classmethod
    def _group_by_is_an_identifier(cls, value: str | None) -> str | None:
        """refuse a grouping column that is not a plain identifier: it is interpolated.

        :param value: the column
        :ptype value: str | None
        :return: the value unchanged
        :rtype: str | None
        :raises ValueError: if it is not a plain identifier
        """
        if value is not None and not _IDENTIFIER_GRAMMAR.match(value):
            raise ValueError(f"group_by {value!r} is not a plain SQL identifier")
        return value

    @model_validator(mode="after")
    def _set_filters_only_with_groups(self) -> "RelationFingerprintRequest":
        """refuse set filters on an ungrouped ask: a hub answers ``where_in`` only beside ``group_by``.

        :return: the request
        :rtype: RelationFingerprintRequest
        :raises ValueError: when ``where_in`` is set and ``group_by`` is not
        """
        if self.where_in and self.group_by is None:
            raise ValueError("where_in is answered only by a grouped fingerprint; name group_by too")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent_grouping(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """leave ``group_by`` and ``where_in`` off the wire when they are not asked for.

        A hub that predates them forbids unknown fields; omitted, a plain fingerprint is what that
        hub knows, and the two upgrade in either order.

        :param handler: pydantic's serializer for the fields
        :ptype handler: SerializerFunctionWrapHandler
        :return: the serialized request
        :rtype: dict[str, Any]
        """
        data: dict[str, Any] = handler(self)
        if self.group_by is None:
            data.pop("group_by", None)
        if not self.where_in:
            data.pop("where_in", None)
        return data

    @field_validator("where")
    @classmethod
    def _where_columns_are_identifiers(cls, value: dict[str, FilterValue]) -> dict[str, FilterValue]:
        """refuse a filter column that is not a plain identifier; values are parameters.

        :param value: the filters
        :ptype value: dict[str, FilterValue]
        :return: the value unchanged
        :rtype: dict[str, FilterValue]
        :raises ValueError: if any column is not a plain identifier
        """
        bad = [c for c in value if not _IDENTIFIER_GRAMMAR.match(c)]
        if bad:
            raise ValueError(
                f"where columns {bad!r} are not plain SQL identifiers; they are interpolated "
                f"into a statement, so each must match {_IDENTIFIER_GRAMMAR.pattern}"
            )
        return value

    @field_validator("relation")
    @classmethod
    def _relation_is_an_identifier(cls, value: str) -> str:
        """refuse anything that is not one or two plain identifiers joined by a dot.

        **THIS IS THE INJECTION BOUNDARY, and it is the only one.** Every driver
        implementing ``relation_fingerprint`` interpolates this value straight into a
        statement -- it has to, because a relation name cannot be a bind parameter in any
        admitted engine -- and each documents it as a TRUSTED identifier. Nothing made it
        trusted: these fields arrive off the wire, and the broker's fingerprint branch
        deliberately skips ``validate_read_sql`` because the ask is declarative rather than
        a statement. So the trust the drivers assume is established HERE or nowhere, and
        ``fingerprint.relation = 'x; DROP TABLE y --'`` reaches the warehouse.

        Validated at the MODEL rather than at each broker, because there is one model and
        several brokers, and a check per caller is a check somebody adds a caller without.

        :param value: the proposed relation name
        :ptype value: str
        :return: the value unchanged
        :rtype: str
        :raises ValueError: if it is not ``name`` or ``schema.name``, each a plain
            identifier
        """
        if not _RELATION_GRAMMAR.match(value):
            raise ValueError(
                f"relation {value!r} is not a plain SQL identifier or schema-qualified pair; "
                f"it is interpolated into a statement, so it must match "
                f"{_RELATION_GRAMMAR.pattern}"
            )
        return value

    @field_validator("key_columns")
    @classmethod
    def _key_columns_are_identifiers(cls, value: list[str]) -> list[str]:
        """refuse an empty key, and any entry that is not a plain identifier.

        Empty is refused here rather than at the driver because every driver already
        raises on it separately -- surfacing as a warehouse error the caller cannot tell
        from a connection fault, rather than as the malformed request it is.

        :param value: the proposed ordering columns
        :ptype value: list[str]
        :return: the value unchanged
        :rtype: list[str]
        :raises ValueError: if empty, or if any entry is not a plain identifier
        """
        if not value:
            raise ValueError("key_columns must name at least one column; the digest has no order without it")
        bad = [c for c in value if not _IDENTIFIER_GRAMMAR.match(c)]
        if bad:
            raise ValueError(
                f"key_columns {bad!r} are not plain SQL identifiers; they are interpolated "
                f"into a statement, so each must match {_IDENTIFIER_GRAMMAR.pattern}"
            )
        return value


class RelationFingerprintResult(TolerantWireModel):
    """a relation's row count and key digest at one instant.

    Compared for equality against a later reading of the same relation. The digest
    is OPAQUE: never parsed, never compared across engines, never carried across a
    driver upgrade.

    :param row_count: rows in the relation at the moment of the read
    :ptype row_count: int
    :param digest: opaque value identifying the ordering-key values present
    :ptype digest: str
    """

    model_config = ConfigDict(frozen=True)

    row_count: int
    digest: str


class RelationFingerprintGroup(BaseModel):
    """one group's fingerprint, in answer to a fingerprint asked ``group_by``.

    :param value: the group's value, as text; ``None`` for NULL
    :ptype value: str | None
    :param row_count: rows in the group
    :ptype row_count: int
    :param digest: the group's digest, as :class:`RelationFingerprintResult` holds one
    :ptype digest: str
    """

    model_config = ConfigDict(extra="forbid", frozen=True)

    value: str | None
    row_count: int
    digest: str


#: fields that would name the pod an export ask is about; the hub answers only for the verified caller
_POD_NAMING_FIELDS: Final[frozenset[str]] = frozenset({"tool_pod_id", "pod_id", "principal_id", "agent_id"})


class DatasourceExportRequest(TolerantWireModel):
    """ask the hub to have the warehouse write a ``SELECT``'s rows to the datasource's export bucket.

    A separate ask from a query, granted on its own: the hub runs it only for a caller it would let
    run the ``SELECT`` on the read rail AND that an operator recorded may export from this
    datasource. The caller never sends the ``UNLOAD``, a bucket or a role; the hub builds the
    statement around the ``SELECT`` from an allow-list and the datasource's own export
    configuration (:mod:`threetears.datasources.export`).

    :param select: a plain ``SELECT``; it binds no parameters (the warehouse's export cannot), so a
        value it filters by is written in as a literal
        (:func:`~threetears.datasources.export.sql_string_literal`)
    :ptype select: str
    :param destination: where under the datasource's export prefix, a short relative path; files
        already there are never replaced, so each export names a fresh one
    :ptype destination: str
    :raises ValueError: when the destination is not a plain relative path
    """

    select: str
    destination: str
    #: divide the files by this column, one directory per value (``column=value/``). A hub that
    #: predates it refuses the field as unknown (the request was strict there), so it is left off the
    #: wire when not asked for
    partition_by: str | None = None

    @field_validator("partition_by")
    @classmethod
    def _partition_by_is_an_identifier(cls, value: str | None) -> str | None:
        """refuse a partition column that is not a plain identifier.

        :param value: the column
        :ptype value: str | None
        :return: the value unchanged
        :rtype: str | None
        :raises ValueError: if it is not a plain identifier
        """
        if value is not None and not _IDENTIFIER_GRAMMAR.match(value):
            raise ValueError(f"partition_by {value!r} is not a plain SQL identifier")
        return value

    @model_serializer(mode="wrap")
    def _omit_absent_partition(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """leave ``partition_by`` off the wire when it is not asked for, for a hub that predates it.

        :param handler: pydantic's serializer for the fields
        :ptype handler: SerializerFunctionWrapHandler
        :return: the serialized request
        :rtype: dict[str, Any]
        """
        data: dict[str, Any] = handler(self)
        if self.partition_by is None:
            data.pop("partition_by", None)
        return data

    @field_validator("destination")
    @classmethod
    def _destination_is_relative(cls, value: str) -> str:
        """refuse a destination that could leave the configured prefix.

        :param value: the destination
        :ptype value: str
        :return: the value unchanged
        :rtype: str
        :raises ValueError: when it does not match the destination grammar
        """
        check_destination(value)
        return value


#: where an export's files are and how many rows the warehouse wrote: the one model the driver returns
#: and the wire carries (:class:`threetears.datasources.export.ExportResult`). The reader checks every
#: field (:mod:`threetears.datasources.export_read`).
DatasourceExportResult = ExportResult


class DatasourceExportDeleteRequest(TolerantWireModel):
    """ask the hub to delete an export the caller has read and proven: every version under its destination.

    Admitted on the export's record, not on a grant: the hub deletes only an export it recorded
    running for this very tool pod, at exactly this destination, and asks neither
    ``datasource.read`` nor the export grant, so a pod can delete what it was let write after its
    grant is withdrawn. Only under the datasource's export prefix. The hub deletes with a
    delete-only grant of its own, so the reader's keys stay read-only.

    :param destination: the destination the export was written to
    :ptype destination: str
    :raises ValueError: when the destination is not a plain relative path
    """

    #: the pod is the verified caller: a field naming one is refused, never ignored and answered for
    #: whoever the token names
    refused_fields: ClassVar[frozenset[str]] = _POD_NAMING_FIELDS

    destination: str

    @field_validator("destination")
    @classmethod
    def _destination_is_relative(cls, value: str) -> str:
        """refuse a destination that could leave the configured prefix.

        :param value: the destination
        :ptype value: str
        :return: the value unchanged
        :rtype: str
        :raises ValueError: when it does not match the destination grammar
        """
        check_destination(value)
        return value


class DatasourceExportListRequest(TolerantWireModel):
    """ask the hub which exports it holds a record of for the caller, on this datasource: one page.

    It names no pod. The hub answers for the pod its verified identity token names and for no
    other, so there is nothing here by which a caller could ask about another pod's exports. What
    comes back is what :class:`DatasourceExportDeleteRequest` needs: each export's destination.

    :param cursor: where the page starts: the ``next_cursor`` of the page before, as the hub gave
        it, or ``None`` for the first page
    :ptype cursor: str | None
    """

    #: the pod is the verified caller: a field naming one is refused, never ignored and answered for
    #: whoever the token names
    refused_fields: ClassVar[frozenset[str]] = _POD_NAMING_FIELDS

    cursor: str | None = None


class DatasourceExportRecord(BaseModel):
    """one export the hub ran for the caller and has not deleted, as the hub recorded it.

    :param destination: the destination the caller chose for it, which names it to
        :meth:`DatasourceQueryClient.delete_export`
    :ptype destination: str
    :param object_prefix: the key prefix its files sit under in the datasource's export bucket
    :ptype object_prefix: str
    :param date_created: when the hub recorded it, before the warehouse wrote a file
    :ptype date_created: datetime
    """

    model_config = ConfigDict(frozen=True)

    destination: str
    object_prefix: str
    date_created: datetime


class DatasourceExportListResult(BaseModel):
    """one page of the caller's recorded exports, in destination order.

    :param exports: the page's exports
    :ptype exports: list[DatasourceExportRecord]
    :param next_cursor: the cursor that asks for the page after this one; ``None`` on the last
    :ptype next_cursor: str | None
    """

    model_config = ConfigDict(frozen=True)

    exports: list[DatasourceExportRecord]
    next_cursor: str | None = None


class DatasourceQueryRequest(ProvenDoorRequest, TolerantWireModel):
    """one datasource query, carrying the caller's identity as a forwarded token.

    ``agent_id`` and ``user_id`` are RETIRED, and refusing them is a security
    property rather than a style choice: a request that carried them would be one
    whose ACL check a caller could steer. Ignoring them would let a stale client
    send one, have it dropped, and be authorized as the token's principal with no
    error anywhere -- broader authority than it asked for, silently. Any other
    unknown field is ignored (a tolerant reader), so a newer caller's addition does
    not refuse the query at an older hub.

    :param correlation_id: trace id echoed back on the reply and bound into the
        hub's logs, so one query can be followed from the caller to the driver
    :ptype correlation_id: UUID
    identity is carried as :class:`~pydantic.SecretStr`, not plain ``str``. the
    two fields are bearer tokens: a plain-``str`` field would surface the token
    in a ``repr``, a log line, or a pydantic ``ValidationError`` (which echoes
    the offending input), which is the leak the platform's "log the expiry,
    never the token" rule exists to prevent. ``SecretStr`` redacts all of those
    to ``'**********'``. The wire is unaffected: a JSON field serializer emits
    the real token, because :meth:`threetears.nats.NatsClient.request` sends the
    request via ``model_dump_json()`` and the hub reads the token off the
    signed claims, so the value MUST cross verbatim.

    :param correlation_id: trace id echoed back on the reply and bound into the
        hub's logs, so one query can be followed from the caller to the driver
    :ptype correlation_id: UUID
    :param identity_token: the caller's hub-minted identity token, forwarded
        verbatim; the hub verifies it and takes the principal off the signed
        claims
    :ptype identity_token: SecretStr
    :param identity_proof: the presenter's proof of possession of the token's key over this request
        (:mod:`threetears.core.security.door_request`); ``None`` from a caller that holds no key
    :ptype identity_proof: str | None
    :param user_identity_token: the per-turn hub-minted user assertion when a
        human is in the loop; ``None`` for a call with nobody's behalf to act
        on, in which case the hub evaluates the principal's own grants alone
    :ptype user_identity_token: SecretStr | None
    :param query: the sql to run; the hub admits SELECT and nothing else
    :ptype query: str
    :param params: positional query parameters, JSON-native values only
    :ptype params: list[Any]
    """

    refused_fields: ClassVar[frozenset[str]] = frozenset({"agent_id", "user_id"})

    correlation_id: UUID
    identity_token: SecretStr
    user_identity_token: SecretStr | None = None
    query: str | None = None
    params: list[Any] = Field(default_factory=list)
    fingerprint: RelationFingerprintRequest | None = None
    #: an export instead of a query. A hub that predates exports refuses the field as unknown
    #: (``MALFORMED_REQUEST``) rather than running anything
    export: DatasourceExportRequest | None = None
    #: the deletion of an export the caller read and proved, in place of a query
    export_delete: DatasourceExportDeleteRequest | None = None
    #: a page of the exports recorded for the caller, in place of a query. A hub that predates the
    #: ask refuses the field as unknown (``MALFORMED_REQUEST``), which the client reports as
    #: :class:`DatasourceExportListUnsupportedError`
    export_list: DatasourceExportListRequest | None = None
    #: ``"arrow"`` asks a query's rows as one Arrow IPC stream behind the reply's envelope (``L3ARROW1``,
    #: the ``l3.query`` rail's framing), typed by :attr:`arrow_schema`; a hub that answers so does it for a read
    #: alone, building the table from the warehouse's values (:mod:`threetears.datasources.reply_arrow`) and refusing
    #: values not of those types (:data:`REPLY_NOT_ARROW`). Off the wire when absent, so a JSON ask is byte for byte
    #: what it was; an older hub ignores both fields (a tolerant reader) and answers JSON, which the client reads as
    #: Arrow itself
    reply_format: Literal["json", "arrow"] | None = None
    #: the rows' Arrow schema, its IPC serialization base64 (:func:`~threetears.core.backends.arrow_reply.arrow_schema_text`)
    arrow_schema: str | None = None

    @model_validator(mode="after")
    def _arrow_names_its_schema(self) -> "DatasourceQueryRequest":
        """require an Arrow ask to be a query naming its schema.

        :return: the validated request
        :rtype: DatasourceQueryRequest
        :raises ValueError: when ``reply_format`` is ``arrow`` without ``arrow_schema``, or on an ask that is no query
        """
        if self.reply_format == "arrow" and (self.arrow_schema is None or self.query is None):
            raise ValueError("an arrow reply_format is a query's, and names its arrow_schema")
        return self

    @model_validator(mode="after")
    def _exactly_one_operation(self) -> "DatasourceQueryRequest":
        """require exactly one of ``query``, ``fingerprint``, ``export``, ``export_delete`` and ``export_list``.

        The two are alternative asks on one subject, and the alternative to this
        check is a model that can represent a request meaning nothing (neither
        set) or two things at once (both set). Refused at the border, so no
        handler below has to decide which one wins.

        Reusing the subject rather than minting a second one is deliberate: a new
        subject is a new NATS grant on a security surface, and it would buy
        nothing -- the hub verifies the forwarded identity on every ask. A query, a
        fingerprint and an export are then authorized on ``datasource.read`` on the
        datasource's namespace (an export on its own grant besides); an export delete
        and an export list are not, being admitted on the verified tool pod and its own
        export records alone.

        :return: the validated request
        :rtype: DatasourceQueryRequest
        :raises ValueError: when neither or both are set
        """
        asked = [
            name
            for name, value in (
                ("query", self.query),
                ("fingerprint", self.fingerprint),
                ("export", self.export),
                ("export_delete", self.export_delete),
                ("export_list", self.export_list),
            )
            if value is not None
        ]
        if len(asked) != 1:
            raise ValueError(
                "a datasource request carries exactly one of query, fingerprint, export, export_delete or "
                f"export_list, got {asked or 'none'}"
            )
        if (self.export is not None or self.export_delete is not None) and self.params:
            raise ValueError("an export binds no parameters; write the values into its SELECT as literals")
        if self.export_list is not None and self.params:
            raise ValueError("an export list binds no parameters")
        return self

    @model_serializer(mode="wrap")
    def _omit_absent_export(self, handler: SerializerFunctionWrapHandler) -> dict[str, Any]:
        """leave ``export``, ``export_delete``, ``export_list`` and an absent proof off the wire.

        A hub that predates exports forbids unknown fields, so a query or fingerprint carrying
        ``"export": null`` would be refused there as malformed: every read of a newer caller would
        fail against an older hub. Omitted, the request is byte-for-byte what that hub knows, and
        the two upgrade in either order. An absent ``identity_proof`` likewise
        (:func:`~threetears.core.security.door_request.omit_absent_proof`).

        :param handler: pydantic's serializer for the fields
        :ptype handler: SerializerFunctionWrapHandler
        :return: the serialized request
        :rtype: dict[str, Any]
        """
        data: dict[str, Any] = handler(self)
        for name in ("export", "export_delete", "export_list", "reply_format", "arrow_schema"):
            if getattr(self, name) is None:
                data.pop(name, None)
        return omit_absent_proof(data)

    @field_serializer("identity_token", "user_identity_token", when_used="json")
    def _emit_token_on_the_wire(self, value: SecretStr | None) -> str | None:
        """emit the real token for JSON, so the hub receives it verbatim.

        ``SecretStr`` would otherwise serialize to ``'**********'``, which would
        travel the bus and fail every authorization as if the grant were wrong.
        this runs ONLY for JSON (``when_used="json"``), so ``repr`` and a python
        ``model_dump`` keep redacting; only the wire sees the secret.

        :param value: the held token, or ``None`` for an absent user assertion
        :ptype value: SecretStr | None
        :return: the plaintext token, or ``None``
        :rtype: str | None
        """
        return value.get_secret_value() if value is not None else None


class DatasourceQueryResponse(BaseModel):
    """the hub's answer: rows, or a refusal with a code a caller branches on.

    :param success: whether the query ran
    :ptype success: bool
    :param rows: result rows, one dict per row, empty on refusal. a ``bytes``
        column arrives hex-encoded, the hub's convention for every JSON wire
        it serves rows on; decode with ``bytes.fromhex``
    :ptype rows: list[dict[str, Any]]
    :param row_count: how many rows ``rows`` carries
    :ptype row_count: int
    :param truncated: whether the hub cut the result (at its row cap, or at
        ``max_reply_bytes``), so ``rows`` is a prefix of what the query produced
    :ptype truncated: bool
    :param max_reply_bytes: the bytes the hub cut this reply's rows at; ``None``
        while it cuts at its row cap (and from a hub that predates the byte cap),
        so a caller reading by rows sees no change
    :ptype max_reply_bytes: int | None
    :param error_code: the machine-readable refusal code, ``None`` on success
    :ptype error_code: str | None
    :param error_message: the human-readable refusal, never parsed
    :ptype error_message: str | None
    :param correlation_id: the request's id, echoed; ``None`` when the hub
        could not parse the request and so never saw one
    :ptype correlation_id: UUID | None
    """

    success: bool
    rows: list[dict[str, Any]] = Field(default_factory=list)
    row_count: int = 0
    truncated: bool = False
    max_reply_bytes: int | None = None
    error_code: str | None = None
    error_message: str | None = None
    correlation_id: UUID | None = None
    #: set only in answer to a ``fingerprint`` request; ``None`` for a query, whose
    #: answer is ``rows``. A separate field rather than a row, because a caller
    #: comparing two readings must not have to know which column the digest landed in
    #: or what the driver called it.
    fingerprint: RelationFingerprintResult | None = None
    #: set only in answer to a ``fingerprint`` request asked ``group_by``: every group's fingerprint
    fingerprint_groups: list[RelationFingerprintGroup] | None = None
    #: set only in answer to an ``export`` request
    export: DatasourceExportResult | None = None
    #: set only in answer to an ``export_delete`` request: the versions and delete markers deleted
    export_deleted: int | None = None
    #: set only in answer to an ``export_list`` request: one page of the caller's recorded exports
    export_list: DatasourceExportListResult | None = None

    def json_with_rows(self, rows_json: bytes) -> bytes:
        """this reply's JSON with ``rows_json`` as its ``rows``, spliced in, never re-encoded.

        For a hub that encoded the rows once while it read them (``Driver.fetch_within``'s
        :meth:`~threetears.datasources.bounded_rows.BoundedRows.json_array`); see
        :func:`~threetears.datasources.bounded_rows.json_with_rows`.

        :param rows_json: the rows as one JSON array
        :ptype rows_json: bytes
        :return: the reply's JSON
        :rtype: bytes
        """
        return json_with_rows(self, rows_json)


class DatasourceQueryResult(BaseModel):
    """what a successful query hands the caller: the rows, and whether they are all of them.

    Distinct from :class:`DatasourceQueryResponse`, which is the WIRE envelope
    and carries the refusal fields too; by the time a caller holds this, a
    refusal has already become :class:`DatasourceQueryError`, so the fields
    left are the ones a program acts on.

    :param rows: result rows, one dict per row, in the hub's order. a ``bytes``
        column arrives hex-encoded; decode with ``bytes.fromhex``
    :ptype rows: list[dict[str, Any]]
    :param row_count: how many rows ``rows`` carries
    :ptype row_count: int
    :param truncated: whether the hub cut the result (at its row cap, or at
        ``max_reply_bytes``), so ``rows`` is a prefix of what the query
        produced. a caller deriving state from a full read must refuse a
        truncated one, or read on past its last whole key group, rather than
        treat the missing rows as absent upstream
    :ptype truncated: bool
    :param correlation_id: the request's id, echoed by the hub
    :ptype correlation_id: UUID
    :param max_reply_bytes: the bytes the hub cut this reply's rows at; ``None``
        while it cuts at its row cap
    :ptype max_reply_bytes: int | None
    """

    model_config = ConfigDict(frozen=True)

    rows: list[dict[str, Any]]
    row_count: int
    truncated: bool
    correlation_id: UUID
    max_reply_bytes: int | None = None


@dataclass(frozen=True, slots=True)
class DatasourceArrowResult:
    """what a successful :meth:`DatasourceQueryClient.query_arrow` hands the caller: the rows as one Arrow table.

    :ivar rows: the rows, one column a type asked for, in that order: ``rows.to_pylist()`` equals the rows
        :meth:`DatasourceQueryClient.query` answers for the same statement
    :ivar truncated: whether the hub cut the result, as :attr:`DatasourceQueryResult.truncated`
    :ivar max_reply_bytes: the bytes the hub cut this reply's rows at; None while it cuts at its row cap
    :ivar rows_bytes: the bytes the hub's cap measured these rows by (their JSON's), for sizing a next page
    :ivar correlation_id: the request's id
    """

    rows: Any
    truncated: bool
    max_reply_bytes: int | None
    rows_bytes: int
    correlation_id: UUID


class DatasourceQueryError(RuntimeError):
    """a query did not return rows, and this is why.

    one exception type for every non-row outcome -- the hub's refusal, a
    missing identity, a transport fault -- so a caller writes one ``except`` and
    branches on :attr:`error_code`. the hub's own codes ride through unchanged;
    the two the client mints itself are ``NO_IDENTITY_TOKEN`` (refused before
    any publish) and ``REQUEST_FAILED`` (the bus, not the hub, said no).

    :param error_code: the machine-readable code
    :ptype error_code: str
    :param message: the human-readable explanation
    :ptype message: str
    """

    def __init__(self, error_code: str, message: str) -> None:
        """bind the code beside the message.

        :param error_code: the machine-readable code
        :ptype error_code: str
        :param message: the human-readable explanation
        :ptype message: str
        """
        super().__init__(f"{error_code}: {message}")
        self.error_code = error_code


class DatasourceExportListUnsupportedError(DatasourceQueryError):
    """the hub does not know the ask for a caller's own recorded exports.

    It answered the ask ``MALFORMED_REQUEST``: a hub on a release before the ask cannot parse it,
    and one on the ask's release with no handler for it parses it and finds nothing to run. A hub
    that serves the ask never answers it with that code. Its own type because it is neither an answer nor a fault. The hub named no export, so it is
    not an empty list; and the bus, the grant and the request are all sound, so it is not a
    failure to retry or to page anyone about. A caller that lists its exports to delete the ones a
    killed run left catches this, logs it and carries on with nothing to clear: against such a hub
    those exports stay for the operator's surface, as they did before the ask existed.
    :attr:`error_code` is :data:`EXPORT_LIST_UNSUPPORTED`.

    :param datasource_name: the datasource asked about
    :ptype datasource_name: str
    """

    def __init__(self, datasource_name: str) -> None:
        """name the datasource whose hub could not answer.

        :param datasource_name: the datasource asked about
        :ptype datasource_name: str
        """
        super().__init__(
            EXPORT_LIST_UNSUPPORTED,
            f"the hub serving {datasource_name!r} does not know the export list ask (it answered MALFORMED_REQUEST, as "
            "a hub that predates the ask, or has its models and no handler for it, does); it named no export, so "
            "none can be cleared through it",
        )
        self.datasource_name = datasource_name


class DatasourceQueryClient:
    """publishes datasource queries on the hub's subject and returns the rows.

    built once per process over the connected canonical NATS client and the
    process's identity token PROVIDER, then called per query. the subject is
    built through :meth:`threetears.nats.Subjects.datasource_query`, which reads
    the namespace the NATS client bound at connect, so the client and the hub's
    responder derive the identical subject from the identical source.

    :param nats_client: the connected canonical NATS wrapper client
    :ptype nats_client: NatsClient
    :param identity_token: zero-arg provider returning this process's CURRENT
        hub-minted identity token, read on every call; the holder's bound
        ``get``, never a captured string
    :ptype identity_token: Callable[[], str | None]
    :param timeout: how long one query may take before the client gives up; every ask but an export
    :ptype timeout: timedelta | float
    :param export_timeout: how long one export may take before the client gives up; the default,
        660 s, outlasts the hub's default 600 s export deadline with room for its turn, its
        connection and the reply
    :ptype export_timeout: timedelta | float
    :param pop_key: zero-arg provider of the key the identity token binds; with it each request
        carries a proof of possession over its body. ``None`` sends the token alone
    :ptype pop_key: Callable[[], PopKey | None] | None
    :param max_concurrent_asks: how many asks this client has out at once, each of the rest waiting
        its turn; ``None`` sends every ask as it is made. The hub runs at most a datasource's cap at
        once and refuses the rest ``DATASOURCE_BUSY``, so a caller that reads side by side (a bulk
        read's pages, several tables at once) sets this to that cap and keeps under it as a whole.
        Every ask of every operation takes the one turn, and holds it while a busy hub is asked again
    :ptype max_concurrent_asks: int | None
    :raises ValueError: when ``max_concurrent_asks`` is less than one
    """

    def __init__(
        self,
        nats_client: NatsClient,
        *,
        identity_token: Callable[[], str | None],
        timeout: timedelta | float = DEFAULT_QUERY_TIMEOUT_SECONDS,
        export_timeout: timedelta | float = _DEFAULT_EXPORT_TIMEOUT_SECONDS,
        pop_key: Callable[[], PopKey | None] | None = None,
        max_concurrent_asks: int | None = None,
    ) -> None:
        """bind the transport, the identity provider, the deadline and the limit on asks at once.

        :param nats_client: the connected canonical NATS wrapper client
        :ptype nats_client: NatsClient
        :param identity_token: zero-arg provider returning the current token
        :ptype identity_token: Callable[[], str | None]
        :param timeout: per-ask deadline for every ask but an export; a number is seconds
        :ptype timeout: timedelta | float
        :param export_timeout: per-export deadline; a number is seconds. Apart from ``timeout``
            because the hub gives an export far longer on the warehouse than a read
        :ptype export_timeout: timedelta | float
        :param pop_key: zero-arg provider of the key the identity token binds, read on every
            send; with it each request carries a proof of possession over its body
            (:mod:`threetears.core.security.door_request`). ``None`` sends the token alone
        :ptype pop_key: Callable[[], PopKey | None] | None
        :param max_concurrent_asks: how many asks are out at once; ``None`` for no limit
        :ptype max_concurrent_asks: int | None
        :raises ValueError: when ``max_concurrent_asks`` is less than one
        """
        if max_concurrent_asks is not None and max_concurrent_asks < 1:
            raise ValueError(f"max_concurrent_asks must be at least 1, got {max_concurrent_asks}")
        self._nats_client = nats_client
        self._identity_token = identity_token
        self._pop_key = pop_key
        self._unproven_logged = False
        self._timeout = timeout if isinstance(timeout, timedelta) else timedelta(seconds=float(timeout))
        self._export_timeout = (
            export_timeout if isinstance(export_timeout, timedelta) else timedelta(seconds=float(export_timeout))
        )
        # the one way to the bus (_ask) takes its turn here, so no operation can go round the limit
        self._turns = None if max_concurrent_asks is None else asyncio.Semaphore(max_concurrent_asks)

    @property
    def bus_max_payload(self) -> int | None:
        """the largest message the bus carries, in bytes, as its server announced it; None while unknown.

        What a reply cannot exceed whatever the hub's own cap: a pager that met ``RESULT_TOO_LARGE`` sizes its pages
        from it (:func:`_pages`).

        :return: the bytes, or None
        :rtype: int | None
        """
        return self._nats_client.max_payload

    def forwarded_identity_token(self) -> str:
        """the CURRENT hub-minted identity token to forward on a query.

        read through the provider on every call, never cached: the token is
        short-lived and re-minted by the refresh loop, so a value captured once
        is expired within the hour.

        :return: the caller's current identity token
        :rtype: str
        :raises DatasourceQueryError: with code ``NO_IDENTITY_TOKEN`` when the
            provider returns nothing; the hub refuses an empty token exactly as
            a missing one, so failing here names the wiring gap instead of
            sending a request that cannot be authorized
        """
        token = self._identity_token()
        if not token:
            raise DatasourceQueryError(
                "NO_IDENTITY_TOKEN",
                "the identity_token provider returned no token. The handshake has not "
                "completed or its result was not threaded through; the hub refuses an "
                "empty token exactly as a missing one, so the request is not sent.",
            )
        return token

    async def _ask(
        self, subject: Subject, request: DatasourceQueryRequest, *, timeout: timedelta | None = None
    ) -> DatasourceQueryResponse:
        """send the request at this client's turn, when it limits its asks at once.

        The turn is held until the answer is in hand, the waits on a busy hub included: an ask
        that let its turn go while it waited would let another out to be refused busy too.

        :param subject: the datasource's query subject
        :ptype subject: Subject
        :param request: the request
        :ptype request: DatasourceQueryRequest
        :param timeout: how long each send waits for its answer; ``None`` for the client's general deadline
        :ptype timeout: timedelta | None
        :return: the hub's answer
        :rtype: DatasourceQueryResponse
        :raises RequestError: when the bus fails to deliver or answer
        """
        deadline = self._timeout if timeout is None else timeout
        response: DatasourceQueryResponse
        if self._turns is None:
            response = await self._send(subject, request, deadline)
        else:
            async with self._turns:
                response = await self._send(subject, request, deadline)
        return response

    async def _send(
        self, subject: Subject, request: DatasourceQueryRequest, timeout: timedelta
    ) -> DatasourceQueryResponse:
        """send the request, and ask again while the hub answers ``DATASOURCE_BUSY``, a bounded number of times.

        A busy refusal means nothing ran, so asking again is safe; the waits grow and are jittered so
        callers refused together do not come back together. The last answer is returned as it is.

        :param subject: the datasource's query subject
        :ptype subject: Subject
        :param request: the request
        :ptype request: DatasourceQueryRequest
        :param timeout: how long each send waits for its answer
        :ptype timeout: timedelta
        :return: the hub's answer
        :rtype: DatasourceQueryResponse
        :raises RequestError: when the bus fails to deliver or answer
        """
        wait = BUSY_BACKOFF_SECONDS
        attempts = 0
        response: DatasourceQueryResponse = await self._nats_client.request(
            subject=subject,
            message=self._proven(request, subject),
            response_type=DatasourceQueryResponse,
            timeout=timeout,
        )
        while response.error_code == DATASOURCE_BUSY and attempts < BUSY_RETRIES:
            attempts += 1
            await asyncio.sleep(wait * random.uniform(0.5, 1.5))  # noqa: S311 - backoff jitter, not a secret
            wait *= 2
            log.info(
                "datasource busy; asking again",
                extra={"extra_data": {"subject": subject.path, "attempt": attempts, "retries": BUSY_RETRIES}},
            )
            response = await self._nats_client.request(
                subject=subject,
                message=self._proven(request, subject),
                response_type=DatasourceQueryResponse,
                timeout=timeout,
            )
        return response

    def _proven(self, request: DatasourceQueryRequest, subject: Subject) -> DatasourceQueryRequest:
        """``request`` with a fresh proof of possession, when this client holds the token's key.

        Fresh per send: a proof is single-use at the door, so a request asked again carries a new one.

        :param request: the request, carrying the identity token
        :ptype request: DatasourceQueryRequest
        :param subject: the datasource query subject it is sent on, whose datasource the proof binds
        :ptype subject: Subject
        :return: the request to send
        :rtype: DatasourceQueryRequest
        """
        key = self._pop_key() if self._pop_key is not None else None
        credential = DoorCredential.own(request.identity_token.get_secret_value(), key)
        if not credential.proves and not self._unproven_logged:
            self._unproven_logged = True
            log.warning(
                "datasource queries go without the token's proof of possession: this client holds no key the "
                "token binds; the hub accepts that only until the datasource door's dated window closes"
            )
        return credential.presented(request, door=DATASOURCE_DOOR, op=datasource_query_op(subject))

    @traced
    async def query_arrow(
        self,
        datasource_name: str,
        query: str,
        params: list[Any] | None = None,
        *,
        types: Mapping[str, Any],
        user_identity_token: str | None = None,
        correlation_id: UUID | None = None,
    ) -> DatasourceArrowResult:
        """:meth:`query`, its rows one Arrow table: the same rows, never one Python object a row.

        The request asks the hub for the rows as Arrow (``reply_format``, ``arrow_schema``). A hub that answers so
        sends them as one IPC stream behind the reply's envelope (the ``l3.query`` rail's ``L3ARROW1`` framing), read
        in place; an older hub, or one that answers this read as JSON, sends JSON, which Arrow's own JSON reader
        parses straight into the same table. Either is read on a thread, the JSON parse off the interpreter lock
        (:func:`~threetears.core.backends.arrow_reply.read_reply`, the one parser of both rails), so the event loop
        never decodes a row: :meth:`query` decodes its whole reply into Python rows on the loop (about 45 ms for 10,000
        rows of 78 columns, measured 2026-11-15, AR1). Needs ``pyarrow``.

        ``types`` names each column the statement selects and its Arrow type, in order, as the reply's JSON carries it
        (:func:`~threetears.datasources.arrow_rows.datasource_arrow_types`): text for text, a decimal, a date or a
        time; ``int64`` for an integer; ``float64`` for a float; ``bool`` for a boolean.

        :param datasource_name: the datasource's name as the hub holds it
        :ptype datasource_name: str
        :param query: the SELECT
        :ptype query: str
        :param params: positional query parameters, JSON-native values only
        :ptype params: list[Any] | None
        :param types: column name -> its Arrow type, every column selected, in order
        :ptype types: Mapping[str, pyarrow.DataType]
        :param user_identity_token: the per-turn user assertion when a human is in the loop
        :ptype user_identity_token: str | None
        :param correlation_id: trace id for this query; minted when omitted
        :ptype correlation_id: UUID | None
        :return: the rows, with ``truncated`` set when the hub cut them
        :rtype: DatasourceArrowResult
        :raises ReplyNotArrowError: when a value is not of its column's type
        :raises DatasourceQueryError: as :meth:`query` raises it
        """
        if not datasource_name:
            raise DatasourceQueryError(
                "INVALID_DATASOURCE_NAME",
                "a datasource query needs the datasource's name; an empty name composes no subject",
            )
        request = DatasourceQueryRequest(
            correlation_id=correlation_id if correlation_id is not None else uuid7(),
            identity_token=SecretStr(self.forwarded_identity_token()),
            user_identity_token=SecretStr(user_identity_token) if user_identity_token is not None else None,
            query=query,
            params=list(params) if params is not None else [],
            reply_format="arrow",
            arrow_schema=arrow_schema_text(types),
        )
        subject = Subjects.datasource_query(datasource_name)
        try:
            if self._turns is None:
                reply, parsed = await self._send_arrow(subject, request, types)
            else:
                async with self._turns:
                    reply, parsed = await self._send_arrow(subject, request, types)
        except RequestError as exc:
            log.warning(
                "datasource query did not complete",
                extra={
                    "extra_data": {
                        "datasource": datasource_name,
                        "correlation_id": f"{request.correlation_id}",
                        "error": str(exc),
                    }
                },
            )
            raise DatasourceQueryError("REQUEST_FAILED", f"datasource query on {datasource_name!r}: {exc}") from exc
        if not parsed.success:
            refusal = _refusal(reply, parsed)
            error_code = refusal.error_code or "UNKNOWN"
            log.info(
                "datasource query refused",
                extra={
                    "extra_data": {
                        "datasource": datasource_name,
                        "correlation_id": f"{request.correlation_id}",
                        "error_code": error_code,
                    }
                },
            )
            if error_code == REPLY_NOT_ARROW:
                # the hub's own build of the rows refused a value's type, as this client's parse of the JSON did
                raise ReplyNotArrowError(
                    refusal.error_message or f"datasource query on {datasource_name!r}: {error_code}"
                )
            raise DatasourceQueryError(
                error_code, refusal.error_message or f"datasource query on {datasource_name!r} refused"
            )
        if parsed.truncated:
            log.warning(
                "datasource query result was cut by the hub (its row cap or its reply's bytes); rows is a prefix",
                extra={
                    "extra_data": {
                        "datasource": datasource_name,
                        "correlation_id": f"{request.correlation_id}",
                        "row_count": parsed.rows.num_rows,
                        "max_reply_bytes": parsed.reply_cap,
                    }
                },
            )
        # the bytes the cap measured the rows by: an Arrow reply says them (json_bytes counts its envelope too, as the
        # JSON reply's length does); a JSON reply is its own length
        measured = len(reply) if parsed.json_bytes is None else parsed.json_bytes
        return DatasourceArrowResult(
            rows=parsed.rows,
            truncated=parsed.truncated,
            max_reply_bytes=parsed.reply_cap,
            rows_bytes=measured,
            correlation_id=request.correlation_id,
        )

    async def _send_arrow(
        self, subject: Subject, request: DatasourceQueryRequest, types: Mapping[str, Any]
    ) -> tuple[bytes, Any]:
        """send an Arrow ask and read its reply on a thread; ask again while the hub answers ``DATASOURCE_BUSY``, as
        :meth:`_send` does.

        :param subject: the datasource's query subject
        :ptype subject: Subject
        :param request: the request
        :ptype request: DatasourceQueryRequest
        :param types: column name -> its Arrow type, in order
        :ptype types: Mapping[str, pyarrow.DataType]
        :return: the last reply's bytes, and its parse
        :rtype: tuple[bytes, Any]
        :raises RequestError: when the bus fails to deliver or answer
        """
        wait = BUSY_BACKOFF_SECONDS
        attempts = 0
        while True:
            payload = self._proven(request, subject).model_dump_json().encode("utf-8")
            reply = await self._nats_client.request_raw(subject=subject, payload=payload, timeout=self._timeout)
            parsed = await asyncio.to_thread(read_reply, reply, types, _datasource_json_rows)
            busy = not parsed.success and _refusal(reply, parsed).error_code == DATASOURCE_BUSY
            if not busy or attempts >= BUSY_RETRIES:
                return reply, parsed
            attempts += 1
            await asyncio.sleep(wait * random.uniform(0.5, 1.5))  # noqa: S311 - backoff jitter, not a secret
            wait *= 2
            log.info(
                "datasource busy; asking again",
                extra={"extra_data": {"subject": subject.path, "attempt": attempts, "retries": BUSY_RETRIES}},
            )

    async def relation_fingerprint(
        self,
        datasource_name: str,
        *,
        relation: str,
        key: Sequence[str],
        where: Mapping[str, FilterValue] | None = None,
        user_identity_token: str | None = None,
        correlation_id: UUID | None = None,
    ) -> RelationFingerprintResult:
        """count and fingerprint a relation, for a caller proving a read was complete.

        The caller names WHAT to fingerprint rather than sending SQL, because the
        statement is dialect-specific: the hash-to-number step is spelled three
        different ways across the admitted engines, and a client reaching a
        datasource through the hub does not know which one answers.

        Compare two readings for equality. An unchanged pair means the relation
        held still between them; ``row_count`` separately answers whether a paged
        read returned all of it.

        :param datasource_name: the datasource's name as the hub's ``datasources``
            table holds it
        :ptype datasource_name: str
        :param relation: schema-qualified relation name
        :ptype relation: str
        :param key: the ordering columns the digest is computed over
        :ptype key: Sequence[str]
        :param where: equality filters naming the rows to fingerprint; all of them when omitted
        :ptype where: Mapping[str, FilterValue] | None
        :param user_identity_token: the per-turn user assertion when a human is
            in the loop; ``None`` evaluates the principal's own grants alone
        :ptype user_identity_token: str | None
        :param correlation_id: trace id to carry; generated when omitted
        :ptype correlation_id: UUID | None
        :return: the relation's current row count and key digest
        :rtype: RelationFingerprintResult
        :raises DatasourceQueryError: on a refusal, a transport failure, or a
            success carrying no fingerprint -- which would otherwise read as a
            relation that had not changed
        """
        request = DatasourceQueryRequest(
            correlation_id=correlation_id if correlation_id is not None else uuid7(),
            identity_token=SecretStr(self.forwarded_identity_token()),
            user_identity_token=SecretStr(user_identity_token) if user_identity_token is not None else None,
            fingerprint=RelationFingerprintRequest(relation=relation, key_columns=list(key), where=dict(where or {})),
        )
        subject = Subjects.datasource_query(datasource_name)
        try:
            response = await self._ask(subject, request)
        except RequestError as exc:
            raise DatasourceQueryError("REQUEST_FAILED", f"relation fingerprint on {datasource_name!r}: {exc}") from exc

        if not response.success:
            raise DatasourceQueryError(
                response.error_code or "UNKNOWN",
                response.error_message or f"relation fingerprint on {datasource_name!r} was refused",
            )
        if response.fingerprint is None:
            # A success with no fingerprint is a hub that did not understand the ask.
            # Refusing beats returning a sentinel: a caller comparing two of those
            # would find them equal and conclude the relation had not changed.
            raise DatasourceQueryError(
                "MALFORMED_RESPONSE",
                f"relation fingerprint on {datasource_name!r} returned success with no fingerprint",
            )
        return response.fingerprint

    async def relation_fingerprint_groups(
        self,
        datasource_name: str,
        *,
        relation: str,
        key: Sequence[str],
        group_by: str,
        where: Mapping[str, FilterValue] | None = None,
        where_in: Mapping[str, Sequence[FilterValue]] | None = None,
        correlation_id: UUID | None = None,
    ) -> dict[str | None, RelationFingerprintResult]:
        """count and fingerprint every value of ``group_by`` in a relation, in one ask.

        Each group's fingerprint is the one :meth:`relation_fingerprint` answers for the rows
        ``group_by = value`` (with the same filters), so the two compare equal. A value with no rows
        is not named.

        :param datasource_name: the datasource
        :ptype datasource_name: str
        :param relation: schema-qualified relation name
        :ptype relation: str
        :param key: the columns the digest covers
        :ptype key: Sequence[str]
        :param group_by: the column whose values are the groups
        :ptype group_by: str
        :param where: equality filters
        :ptype where: Mapping[str, FilterValue] | None
        :param where_in: set filters, column -> the values it may hold
        :ptype where_in: Mapping[str, Sequence[FilterValue]] | None
        :param correlation_id: trace id to carry; generated when omitted
        :ptype correlation_id: UUID | None
        :return: each group's value (``None`` for NULL) -> its fingerprint
        :rtype: dict[str | None, RelationFingerprintResult]
        :raises DatasourceQueryError: on a refusal (``FINGERPRINT_GROUPS_UNSUPPORTED`` from an engine
            that cannot, ``MALFORMED_REQUEST`` from a hub that predates grouping), a transport failure,
            or a success carrying no groups
        """
        request = DatasourceQueryRequest(
            correlation_id=correlation_id if correlation_id is not None else uuid7(),
            identity_token=SecretStr(self.forwarded_identity_token()),
            fingerprint=RelationFingerprintRequest(
                relation=relation,
                key_columns=list(key),
                where=dict(where or {}),
                where_in={column: list(values) for column, values in (where_in or {}).items()},
                group_by=group_by,
            ),
        )
        subject = Subjects.datasource_query(datasource_name)
        try:
            response = await self._ask(subject, request)
        except RequestError as exc:
            raise DatasourceQueryError("REQUEST_FAILED", f"grouped fingerprint on {datasource_name!r}: {exc}") from exc
        if not response.success:
            raise DatasourceQueryError(
                response.error_code or "UNKNOWN",
                response.error_message or f"grouped fingerprint on {datasource_name!r} was refused",
            )
        if response.fingerprint_groups is None:
            # a hub that answered a grouped ask without groups did not group: taking none as every
            # group's answer would read as a relation with no rows
            raise DatasourceQueryError(
                "MALFORMED_RESPONSE", f"grouped fingerprint on {datasource_name!r} returned success with no groups"
            )
        return {
            group.value: RelationFingerprintResult(row_count=group.row_count, digest=group.digest)
            for group in response.fingerprint_groups
        }

    @traced
    async def export(
        self,
        datasource_name: str,
        select: str,
        *,
        destination: str,
        partition_by: str | None = None,
        correlation_id: UUID | None = None,
    ) -> DatasourceExportResult:
        """have the warehouse write ``select``'s rows to the datasource's export bucket, as parquet.

        Granted apart from reads: the hub runs it only for a caller that may run ``select`` on the
        read rail AND that an operator recorded may export from this datasource. A tool pod asks on
        its own identity; there is no user side to an export.

        Waits the client's ``export_timeout``, not its general deadline: the hub gives an export far
        longer on the warehouse than a read (600 s by default, against a read's 100 s).

        :param datasource_name: the datasource's name as the hub holds it
        :ptype datasource_name: str
        :param select: a plain ``SELECT`` with no bind parameters (values written in as literals)
        :ptype select: str
        :param destination: where under the datasource's export prefix; a fresh path per export,
            because files already there are never replaced
        :ptype destination: str
        :param partition_by: divide the files by this column, one directory per value; a hub that
            predates it refuses the ask (``MALFORMED_REQUEST``)
        :ptype partition_by: str | None
        :param correlation_id: trace id to carry; generated when omitted
        :ptype correlation_id: UUID | None
        :return: how many rows the warehouse wrote and where the files are
        :rtype: DatasourceExportResult
        :raises DatasourceQueryError: on a refusal (``EXPORT_NOT_GRANTED``, ``EXPORT_UNSUPPORTED``,
            ``SQL_SAFETY_VIOLATION``, ``EXPORT_REFUSED``, ...), a transport failure, or a success
            carrying no result
        """
        if not datasource_name:
            raise DatasourceQueryError(
                "INVALID_DATASOURCE_NAME",
                "an export needs the datasource's name; an empty name composes no subject",
            )
        request = DatasourceQueryRequest(
            correlation_id=correlation_id if correlation_id is not None else uuid7(),
            identity_token=SecretStr(self.forwarded_identity_token()),
            export=DatasourceExportRequest(select=select, destination=destination, partition_by=partition_by),
        )
        subject = Subjects.datasource_query(datasource_name)
        try:
            response = await self._ask(subject, request, timeout=self._export_timeout)
        except RequestError as exc:
            raise DatasourceQueryError("REQUEST_FAILED", f"export on {datasource_name!r}: {exc}") from exc
        if not response.success:
            raise DatasourceQueryError(
                response.error_code or "UNKNOWN",
                response.error_message or f"export on {datasource_name!r} was refused",
            )
        if response.export is None:
            # a hub that answered success without an export did not run one; taking it as an export
            # of nothing would read as a relation with no rows
            raise DatasourceQueryError(
                "MALFORMED_RESPONSE", f"export on {datasource_name!r} returned success with no export"
            )
        log.info(
            "datasource export written",
            extra={
                "extra_data": {
                    "datasource": datasource_name,
                    "correlation_id": f"{request.correlation_id}",
                    "row_count": response.export.row_count,
                    "object_prefix": response.export.object_prefix,
                }
            },
        )
        return response.export

    @traced
    async def delete_export(self, datasource_name: str, *, destination: str) -> int:
        """have the hub delete an export this caller read and proved: every version under its destination.

        :param datasource_name: the datasource the export was taken from
        :ptype datasource_name: str
        :param destination: the destination it was written to
        :ptype destination: str
        :return: the versions and delete markers deleted
        :rtype: int
        :raises DatasourceQueryError: on a refusal or a transport failure, or a success saying nothing
            was deleted (a hub that does not know the ask)
        """
        request = DatasourceQueryRequest(
            correlation_id=uuid7(),
            identity_token=SecretStr(self.forwarded_identity_token()),
            export_delete=DatasourceExportDeleteRequest(destination=destination),
        )
        try:
            response = await self._ask(Subjects.datasource_query(datasource_name), request)
        except RequestError as exc:
            raise DatasourceQueryError("REQUEST_FAILED", f"export delete on {datasource_name!r}: {exc}") from exc
        if not response.success:
            raise DatasourceQueryError(
                response.error_code or "UNKNOWN",
                response.error_message or f"export delete on {datasource_name!r} was refused",
            )
        if response.export_deleted is None:
            raise DatasourceQueryError(
                "MALFORMED_RESPONSE", f"export delete on {datasource_name!r} returned success with no count"
            )
        return response.export_deleted

    @traced
    async def list_own_exports(
        self,
        datasource_name: str,
        *,
        correlation_id: UUID | None = None,
        max_pages: int = EXPORT_LIST_MAX_PAGES,
    ) -> list[DatasourceExportRecord]:
        """every export the hub holds a record of for this caller on a datasource, read to the last page.

        For a pod that deletes each export once its load has proven it: a run that was killed left
        its exports recorded at the hub and nowhere else, and the next run finds them here and
        deletes each through :meth:`delete_export` by its ``destination``. The hub answers for the
        pod its verified identity token names, so the ask names no pod and returns no other pod's.

        :param datasource_name: the datasource's name as the hub holds it
        :ptype datasource_name: str
        :param correlation_id: trace id every page carries; generated when omitted
        :ptype correlation_id: UUID | None
        :param max_pages: refuse rather than follow cursors past this many pages
        :ptype max_pages: int
        :return: the caller's recorded exports, in destination order; empty when it has none
        :rtype: list[DatasourceExportRecord]
        :raises DatasourceExportListUnsupportedError: when the hub cannot place the ask (it answers
            ``MALFORMED_REQUEST``); nothing was listed, which is not the same as nothing recorded
        :raises DatasourceQueryError: on a refusal, a transport failure, a success carrying no page,
            a cursor the hub has already given, or more than ``max_pages`` pages (the list cannot
            be shown to end). ``ACCESS_DENIED`` comes only from a hub that has these models but no
            handler for the ask and read it as a read on a pod with no ``datasource.read``: a hub
            that serves the ask never asks that grant (see the package README)
        :raises ValueError: when ``max_pages`` is less than one
        """
        if max_pages < 1:
            raise ValueError(f"max_pages must be at least 1, got {max_pages}")
        if not datasource_name:
            raise DatasourceQueryError(
                "INVALID_DATASOURCE_NAME",
                "an export list needs the datasource's name; an empty name composes no subject",
            )
        trace = correlation_id if correlation_id is not None else uuid7()
        subject = Subjects.datasource_query(datasource_name)
        exports: list[DatasourceExportRecord] = []
        given: set[str] = set()
        cursor: str | None = None
        more = True
        pages = 0
        while more:
            if pages == max_pages:
                # a hub minting cursor after new cursor would be followed forever; stopping here would
                # pass off a prefix as the whole list
                raise DatasourceQueryError(
                    "MALFORMED_RESPONSE",
                    f"export list on {datasource_name!r} still had a next page after {max_pages} pages "
                    f"({len(exports)} exports)",
                )
            pages += 1
            page = await self._own_exports_page(subject, datasource_name, cursor, trace)
            exports.extend(page.exports)
            cursor = page.next_cursor
            more = cursor is not None
            if cursor is not None:
                if cursor in given:
                    # the hub is handing back a page it already gave: following it would never end,
                    # and stopping here would pass off a prefix as the whole list
                    raise DatasourceQueryError(
                        "MALFORMED_RESPONSE",
                        f"export list on {datasource_name!r} repeated a cursor after {len(exports)} exports",
                    )
                given.add(cursor)
        log.info(
            "datasource exports listed for the caller",
            extra={
                "extra_data": {
                    "datasource": datasource_name,
                    "correlation_id": f"{trace}",
                    "exports": len(exports),
                }
            },
        )
        return exports

    async def _own_exports_page(
        self, subject: Subject, datasource_name: str, cursor: str | None, correlation_id: UUID
    ) -> DatasourceExportListResult:
        """ask the hub for one page of the caller's recorded exports.

        :param subject: the datasource's query subject
        :ptype subject: Subject
        :param datasource_name: the datasource, for the messages
        :ptype datasource_name: str
        :param cursor: the page's cursor, or ``None`` for the first page
        :ptype cursor: str | None
        :param correlation_id: the listing's trace id
        :ptype correlation_id: UUID
        :return: the page
        :rtype: DatasourceExportListResult
        :raises DatasourceExportListUnsupportedError: when the hub refuses the request as malformed
        :raises DatasourceQueryError: on any other refusal, a transport failure, or a success
            carrying no page
        """
        request = DatasourceQueryRequest(
            correlation_id=correlation_id,
            identity_token=SecretStr(self.forwarded_identity_token()),
            export_list=DatasourceExportListRequest(cursor=cursor),
        )
        try:
            response = await self._ask(subject, request)
        except RequestError as exc:
            raise DatasourceQueryError("REQUEST_FAILED", f"export list on {datasource_name!r}: {exc}") from exc
        if not response.success:
            if response.error_code == _MALFORMED_REQUEST:
                # what a hub answers when it cannot read the ask: one that predates it forbids the
                # unknown field. This client builds the request from its own validated models, so
                # nothing else in it is unreadable, and a hub that knows the ask never answers it
                # with this code
                log.warning(
                    "the hub does not know the export list ask; no export was listed",
                    extra={"extra_data": {"datasource": datasource_name, "correlation_id": f"{correlation_id}"}},
                )
                raise DatasourceExportListUnsupportedError(datasource_name)
            if response.error_code == _ACCESS_DENIED:
                # a hub that serves the ask admits it on the verified pod alone; one that refuses it on
                # the read grant has these models and no handler, and took the ask for a read
                log.warning(
                    "the hub refused the export list on the read grant; no export was listed",
                    extra={"extra_data": {"datasource": datasource_name, "correlation_id": f"{correlation_id}"}},
                )
                raise DatasourceQueryError(
                    _ACCESS_DENIED,
                    f"the hub serving {datasource_name!r} refused the export list on datasource.read, which a hub "
                    "that serves the ask never asks: it has no handler for the ask, and this pod holds no read "
                    "grant there. Nothing was listed. Restoring the grant lets that hub answer the ask as one it "
                    "cannot place (EXPORT_LIST_UNSUPPORTED); a hub with the handler answers it",
                )
            raise DatasourceQueryError(
                response.error_code or "UNKNOWN",
                response.error_message or f"export list on {datasource_name!r} was refused",
            )
        if response.export_list is None:
            # a hub that answered success without a page listed nothing; taking it as a caller
            # with no exports would leave them in the bucket unlooked for
            raise DatasourceQueryError(
                "MALFORMED_RESPONSE", f"export list on {datasource_name!r} returned success with no page"
            )
        return response.export_list

    async def query(
        self,
        datasource_name: str,
        query: str,
        params: list[Any] | None = None,
        *,
        user_identity_token: str | None = None,
        correlation_id: UUID | None = None,
    ) -> DatasourceQueryResult:
        """run one read query against a datasource and return its rows, flagged if cut.

        :param datasource_name: the datasource's name as the hub's ``datasources``
            table holds it
        :ptype datasource_name: str
        :param query: the sql to run; the hub admits SELECT and nothing else
        :ptype query: str
        :param params: positional query parameters, JSON-native values only
        :ptype params: list[Any] | None
        :param user_identity_token: the per-turn user assertion when a human is
            in the loop; ``None`` evaluates the principal's own grants alone
        :ptype user_identity_token: str | None
        :param correlation_id: trace id for this query; minted when omitted
        :ptype correlation_id: UUID | None
        :return: the rows, with ``truncated`` set when the hub cut them at its
            row cap; a caller that needs every row must check it
        :rtype: DatasourceQueryResult
        :raises DatasourceQueryError: when the datasource name is empty, when
            no identity token is available, when the hub refuses (its code
            rides on the exception), or when the bus fails to deliver a
            decodable reply
        """
        if not datasource_name:
            raise DatasourceQueryError(
                "INVALID_DATASOURCE_NAME",
                "a datasource query needs the datasource's name; an empty name composes no subject",
            )
        request = DatasourceQueryRequest(
            correlation_id=correlation_id if correlation_id is not None else uuid7(),
            # wrap at the border: the field is SecretStr so the token cannot leak through a repr or
            # a validation error; the JSON serializer re-emits the real value for the wire.
            identity_token=SecretStr(self.forwarded_identity_token()),
            user_identity_token=SecretStr(user_identity_token) if user_identity_token is not None else None,
            query=query,
            params=list(params) if params is not None else [],
        )
        subject = Subjects.datasource_query(datasource_name)
        log.info(
            "datasource query sent",
            extra={
                "extra_data": {
                    "datasource": datasource_name,
                    "correlation_id": f"{request.correlation_id}",
                    "user_in_loop": user_identity_token is not None,
                }
            },
        )
        try:
            response = await self._ask(subject, request)
        except RequestError as exc:
            log.warning(
                "datasource query did not complete",
                extra={
                    "extra_data": {
                        "datasource": datasource_name,
                        "correlation_id": f"{request.correlation_id}",
                        "error": str(exc),
                    }
                },
            )
            raise DatasourceQueryError("REQUEST_FAILED", f"datasource query on {datasource_name!r}: {exc}") from exc

        result: DatasourceQueryResult
        if response.success:
            if response.truncated:
                # said here as well as carried, because a program that ignores
                # the flag is the failure this warns about, and the hub's own
                # line is on the other side of the bus.
                log.warning(
                    "datasource query result was cut by the hub (its row cap or its reply's bytes); rows is a prefix",
                    extra={
                        "extra_data": {
                            "datasource": datasource_name,
                            "correlation_id": f"{request.correlation_id}",
                            "row_count": response.row_count,
                            "max_reply_bytes": response.max_reply_bytes,
                        }
                    },
                )
            result = DatasourceQueryResult(
                rows=response.rows,
                row_count=response.row_count,
                truncated=response.truncated,
                correlation_id=response.correlation_id
                if response.correlation_id is not None
                else request.correlation_id,
                max_reply_bytes=response.max_reply_bytes,
            )
        else:
            error_code = response.error_code or "UNKNOWN"
            log.info(
                "datasource query refused",
                extra={
                    "extra_data": {
                        "datasource": datasource_name,
                        "correlation_id": f"{request.correlation_id}",
                        "error_code": error_code,
                    }
                },
            )
            raise DatasourceQueryError(
                error_code,
                response.error_message or f"datasource query on {datasource_name!r} refused",
            )
        return result


#: The hub's per-call row cap, MIRRORED rather than imported.
#:
#: It lives in `aibots.hub.datasources.sql_safety.MAX_RESULT_ROWS`, in the hub
#: repo, which this package cannot import -- the dependency runs the other way.
#: So this is a copy, and a copy of someone else's constant is a thing that goes
#: stale.
#:
#: What makes the staleness safe rather than silent: being WRONG-LOW only costs a
#: smaller page, while being wrong-high is refused at the door by `read_all`. The
#: failure mode of a hub that LOWERS its cap is therefore a caller passing a size
#: between the new cap and this value and losing the guard -- so if the hub's
#: value ever changes, this one moves in the same release.
HUB_ROW_CAP: Final[int] = 1000

#: Comfortably under the cap, because ON the cap disarms the guard.
#:
#: The first shipped default was 1000, exactly the cap, which made
#: `previous_truncated` permanently False and the empty-page-after-truncated
#: check unreachable. The docstring said "must stay under the hub's row cap"
#: while the default sat on it, and the default is what a caller gets by not
#: thinking about it -- which is precisely the caller the guard protects. Found
#: by a consumer reading both sides rather than trusting either.
#: the hub's refusal code for a result too large for one reply on the bus. ``read_all``
#: answers it by halving its page; another caller asks for fewer rows
RESULT_TOO_LARGE: Final = "RESULT_TOO_LARGE"

#: the hub's refusal code for a query it would not queue: the datasource already has as many queries
#: running and waiting as it bears, or this one waited too long for its turn. nothing ran; ask again
#: later (a refresh that meets it fails, and the next one runs)
DATASOURCE_BUSY: Final = "DATASOURCE_BUSY"

#: the hub's refusal of a read asked as Arrow whose values are not of the types asked for (the hub builds the rows'
#: table from the warehouse's values, :mod:`threetears.datasources.reply_arrow`, and refuses rather than answer them
#: otherwise). :meth:`DatasourceQueryClient.query_arrow` raises it as
#: :class:`~threetears.core.backends.arrow_reply.ReplyNotArrowError`, as it raised the JSON reply's parse of such rows
REPLY_NOT_ARROW: Final = "REPLY_NOT_ARROW"

#: the hub's refusal of an export from a caller no operator granted one to (``aibots datasource
#: export-grant``); its reads are unaffected
EXPORT_NOT_GRANTED: Final = "EXPORT_NOT_GRANTED"

#: the hub's refusal of an export from a datasource that cannot export: no ``export`` on its connection
#: config, or an engine with none. A reader that treats the export as optional falls back to the rail
EXPORT_UNSUPPORTED: Final = "EXPORT_UNSUPPORTED"

#: the hub's refusal of a fingerprint asked ``group_by`` that the datasource's engine cannot answer in
#: one statement; the caller asks group by group. A hub that predates grouping answers
#: ``MALFORMED_REQUEST`` instead (the field is unknown to it)
FINGERPRINT_GROUPS_UNSUPPORTED: Final = "FINGERPRINT_GROUPS_UNSUPPORTED"

#: the hub's refusal of an export whose ``SELECT`` cannot sit in a quoted literal, or whose destination
#: would leave the configured prefix
EXPORT_REFUSED: Final = "EXPORT_REFUSED"

#: the client's own code for a hub that predates the export list ask, carried by
#: :class:`DatasourceExportListUnsupportedError`. No hub sends it
EXPORT_LIST_UNSUPPORTED: Final = "EXPORT_LIST_UNSUPPORTED"

#: the hub's refusal of a request it could not read or place: a body that did not parse, a field its
#: model forbids, or an ask it reads and has no handler for -- how a hub answers an ask newer than it
_MALFORMED_REQUEST: Final = "MALFORMED_REQUEST"

#: the hub's refusal of a caller with no ``datasource.read`` on the datasource's namespace
_ACCESS_DENIED: Final = "ACCESS_DENIED"

#: how many times the client asks again after a ``DATASOURCE_BUSY`` refusal before raising it
BUSY_RETRIES: Final = 3

#: the first wait before asking again after ``DATASOURCE_BUSY``; each later wait doubles, and every
#: wait is jittered between half and one and a half of it, so replicas refused together do not return
#: together
BUSY_BACKOFF_SECONDS: Final = 0.5

_DEFAULT_PAGE_SIZE: Final[int] = 500

#: the most times a bulk read is made when its relation changed while it was read (:func:`read_all`; a part of a
#: relation in ``partitioned_read.read_partitions``): the first read and two re-reads. A source rewrites a relation in
#: one upload, so the re-read after an upload lands on a settled relation; one still moving on the third read is being
#: written continuously, and the read fails as it always has
CHANGED_READ_ATTEMPTS: Final = 3

#: the wait before the first re-read of a relation (or part) that changed while it was read; each later wait doubles
#: (1 s, then 2 s). WHY: the re-read used to follow at once, so a read crossing an upload still in flight met the same
#: upload again and spent its attempts inside it (sweep R26); a short, growing wait lets the upload land first
CHANGED_READ_BACKOFF_SECONDS: float = 1.0


async def _before_reading_again(attempt: int) -> None:
    """wait before re-reading what changed while read ``attempt`` (from 1) ran: :data:`CHANGED_READ_BACKOFF_SECONDS`,
    doubled for each read after the first.

    :param attempt: the read that found the change, from 1
    :ptype attempt: int
    :return: nothing
    :rtype: None
    """
    await asyncio.sleep(CHANGED_READ_BACKOFF_SECONDS * 2 ** (attempt - 1))


def _datasource_json_rows(reply: bytes, types: Mapping[str, Any]) -> Any:
    """a JSON reply's rows as Arrow: :func:`~threetears.core.backends.arrow_reply.reply_rows` with no bytes mark (this
    rail writes a bytes value as bare hex)."""
    return reply_rows(reply, types, bytes_mark=False)


def _refusal(reply: bytes, parsed: Any) -> DatasourceQueryResponse:
    """a failed reply's code and message: from an Arrow reply's envelope, or the JSON (a refusal carries no rows, so
    decoding it is small).

    :param reply: the reply's bytes
    :ptype reply: bytes
    :param parsed: its parse (:func:`~threetears.core.backends.arrow_reply.read_reply`)
    :ptype parsed: Any
    :return: the reply, as its model
    :rtype: DatasourceQueryResponse
    """
    if parsed.envelope is not None:
        return DatasourceQueryResponse.model_validate(parsed.envelope)
    return DatasourceQueryResponse.model_validate_json(reply)


class IncompleteReadError(RuntimeError):
    """a paged read could not be shown to have returned every row.

    Raised rather than returned, because the failure this guards is a caller
    deriving state from a PREFIX it believes is the whole relation. A short list
    of published files, treated as complete, prunes the entries it never saw.
    """


class _UnreachableRowsError(IncompleteReadError):
    """a read came back short of its count on a relation whose fingerprint did not move: rows the ordering key
    cannot page past (a NULL in it), which every read loses alike, so :func:`read_all` never reads it again."""


async def read_all(
    client: DatasourceQueryClient,
    datasource_name: str,
    *,
    columns: Sequence[str | Selected],
    relation: str,
    key: Sequence[str],
    where: Mapping[str, FilterValue] | None = None,
    where_in: Mapping[str, Sequence[FilterValue]] | None = None,
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_pages: int = 10_000,
    prove: bool = False,
) -> list[dict[str, Any]]:
    """read an entire relation (or the part the filters name) by keyset pages, or raise; never return a prefix
    (:func:`_read_all` says how).

    :return: every row, as dicts
    :rtype: list[dict[str, Any]]
    :raises IncompleteReadError: when the read cannot be shown whole
    """
    rows: list[dict[str, Any]] = await _read_all(
        client,
        datasource_name,
        columns=columns,
        relation=relation,
        key=key,
        where=where,
        where_in=where_in,
        page_size=page_size,
        max_pages=max_pages,
        prove=prove,
    )
    return rows


async def read_all_arrow(
    client: DatasourceQueryClient,
    datasource_name: str,
    *,
    columns: Sequence[str | Selected],
    relation: str,
    key: Sequence[str],
    types: Mapping[str, Any],
    where: Mapping[str, FilterValue] | None = None,
    where_in: Mapping[str, Sequence[FilterValue]] | None = None,
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_pages: int = 10_000,
    prove: bool = False,
) -> Any:
    """:func:`read_all`, its rows one Arrow table: the same pages, each read by
    :meth:`DatasourceQueryClient.query_arrow`, so no row is ever a Python object; ``to_pylist()`` equals
    :func:`read_all`'s rows. Needs ``pyarrow``.

    :param types: column name -> its Arrow type as the reply's JSON carries it, every column selected, in order
        (:func:`~threetears.datasources.arrow_rows.warehouse_arrow_types`)
    :ptype types: Mapping[str, pyarrow.DataType]
    :return: every row
    :rtype: pyarrow.Table
    :raises IncompleteReadError: when the read cannot be shown whole
    :raises ReplyNotArrowError: when a value is not of its column's type
    """
    return await _read_all(
        client,
        datasource_name,
        columns=columns,
        relation=relation,
        key=key,
        where=where,
        where_in=where_in,
        page_size=page_size,
        max_pages=max_pages,
        prove=prove,
        types=types,
    )


async def _read_all(
    client: DatasourceQueryClient,
    datasource_name: str,
    *,
    columns: Sequence[str | Selected],
    relation: str,
    key: Sequence[str],
    where: Mapping[str, FilterValue] | None = None,
    where_in: Mapping[str, Sequence[FilterValue]] | None = None,
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_pages: int = 10_000,
    prove: bool = False,
    types: Mapping[str, Any] | None = None,
) -> Any:
    """read an entire relation (or the part the filters name) by keyset pages, or raise. never return a prefix.

    **By default nothing is fingerprinted.** The pages are keyset pages with a sentinel row (below),
    which never split a run of equal keys and never step past an unread row; what changed in the
    source is the source's own change record's to say, so a read that crosses a write is picked up by
    the next load, which that record names. A caller holding a count of the part (the rows its change
    statement reported) reads it with :func:`read_counted` instead, which proves the count.

    **The old proof is an explicit opt-in** (``prove=True``): the relation counted and fingerprinted
    before the pages and again after them, and the read raised or read again when they differed, as
    described below. It costs two warehouse fingerprints per read, so it is for a caller with no change
    record and no count, never a load's default. Without it, a row whose key holds a NULL is skipped by
    every keyset predicate and nothing sees it: the key must be NOT NULL in the source, or the caller
    reads with :func:`read_counted`, whose count does see it.

    **The trap.** Keyset paging steps past the last key it saw. When the key is
    unique only BY PROMISE -- and a warehouse enforces nothing, including a
    declared primary key -- a run of duplicate keys straddling a page boundary
    is stepped OVER: the next page asks for rows strictly greater than the
    cursor, and the rest of that run is not greater. A hand-written helper
    returned 3 of 8 rows and reported success.

    **What made the read complete, with ``prove=True``.** The relation is COUNTED AND FINGERPRINTED
    before paging begins and again after the last page. A read that does not
    return as many rows as the count raises, and so does one where the two
    readings differ. That is the contract, and it is deliberately not a statement
    about any mechanism: it holds for the ways to lose a row described below, and
    for the ones nobody has thought of. Four releases of this function each
    shipped a guard that was correct about the failure it named and blind to the
    next one, which is the evidence that enumerating mechanisms does not converge.

    **Why a count alone was not enough.** A count proves only THAT the right
    number of rows arrived. A delete and an insert landing during the read leave
    it unchanged, so a list half from before the change and half from after --
    a state of the relation that never existed at any instant -- passed as
    complete. The digest over the ordering key is what sees that.

    The readings and the pages are not one transaction, and no portable way to
    ask for that exists across the admitted engines. So a relation written during
    the read is never returned: it is READ AGAIN, counted and fingerprinted afresh,
    up to :data:`CHANGED_READ_ATTEMPTS` reads in all (each re-read logged at
    warning), and a relation still moving on the last read is REPORTED rather than
    serialised around (logged at error, raised): on a changing relation there is
    no whole relation to return, and this function promises the whole relation.
    A source that rewrites a table in one upload (the LSF ``ok`` runs a reports
    pod reads, 2026-11-01) settles before the re-read. Only the closing proof's
    failures are read again; every guard the pages raise from is final, and so is
    a read short of its count on a relation whose fingerprint did not move (rows
    the key cannot page past, such as a NULL in it, which every read loses alike).

    Everything below is still here because the readings say only THAT rows are
    missing or changed. These say WHICH mechanism lost them, which is what an
    operator needs at three in the morning.

    **The sentinel.** Each page asks for ``page_size + 1`` rows.
    The extra row is a SENTINEL, not data: getting it back proves more rows
    exist. When it comes back, every row sharing ITS key is dropped from this
    page and re-read at the head of the next one, so a run of equal keys is
    never split by a boundary and the cursor never steps over an unread row.
    Re-reading at most one key group per page is the cost of that guarantee.

    **What cannot be made complete.** A single key value filling an entire page
    leaves paging nowhere to step, so it raises rather than advancing. So does
    an empty page arriving after one that returned its sentinel, which means
    rows that existed a moment ago are gone -- a concurrent delete, and an
    incomplete read either way.

    ``DatasourceQueryResult.truncated`` is NOT the has-more signal: under its row cap the hub computes it
    as ``total > cap`` over what a query returned, so under any ``LIMIT n <= cap`` it is false, and the
    sentinel decides. But a hub that cuts replies by their bytes (``max_reply_bytes``) cuts a page short
    of its sentinel, and then ``truncated`` is the only word that more rows follow: such a page is never
    the end. Its rows up to its last whole key group are kept, and the next page reads on from there,
    asking for about as many rows as the cut reply carried.

    ``OFFSET`` is not offered. It looks correct in testing and silently drops a
    row when anything is deleted between pages, which is the failure mode this
    function exists to make impossible rather than merely discouraged.

    The predicate is nested-OR rather than the row-constructor form
    ``(a,b) > (?,?)``. This runs against every datasource type the platform
    admits -- redshift, snowflake, bigquery, postgres, yugabyte -- and
    row-constructor comparison is not portable across them.

    :param client: the connected query client
    :ptype client: DatasourceQueryClient
    :param datasource_name: the datasource to read, as the hub names it
    :ptype datasource_name: str
    :param columns: columns to select, TRUSTED identifiers, never caller input; or
        :class:`~threetears.core.keyed.Selected` expressions under their names (a row's hash beside the columns:
        :func:`~threetears.core.keyed.row_hash_selected` with ``alias=None``)
    :ptype columns: Sequence[str | Selected]
    :param relation: the table or view to read, TRUSTED, never caller input
    :ptype relation: str
    :param key: the ordering key. Must be unique for the read to be complete;
        non-uniqueness is detected rather than assumed
    :ptype key: Sequence[str]
    :param where: equality filters, column -> value, naming the part of the relation to read
        (the rows of one level of a table that holds several); the count, the fingerprint
        and every page apply them alike, so "the whole relation" means the whole of that part.
        Columns are TRUSTED identifiers; values are text or integers, bound as parameters as the
        type they are (an integer column compared with text is refused by a strictly typed engine)
    :ptype where: Mapping[str, FilterValue] | None
    :param where_in: set filters, column -> the values it may hold, bound as ``where``'s are;
        the part read is the rows matching every filter. The hub fingerprints a set-filtered part
        only grouped, so such a read is proven by the GROUPED fingerprint, grouped by the first
        set-filtered column: every group's count and digest taken before the first page must match
        the ones taken after the last, and the counts summed are the rows the read must return. An
        empty set reads no rows and asks nothing
    :ptype where_in: Mapping[str, Sequence[FilterValue]] | None
    :param page_size: rows per page. Must be UNDER the hub's row cap and is
        REFUSED at or above it, because the query asks for ``page_size + 1`` and
        the sentinel must fit under the cap; at the cap the hub would cut the
        result and the sentinel would be the row it dropped, reporting a short
        read as a complete one. Must also exceed the largest run of equal keys,
        or the read raises rather than losing rows. The cap bounds what crosses
        the bus and NOT what the warehouse returns: the hub materializes the
        whole result and slices, so the ``LIMIT`` here is what keeps a page cheap
    :ptype page_size: int
    :param max_pages: refuse rather than loop forever
    :ptype max_pages: int
    :param prove: count and fingerprint the part before and after the pages, and read it again or raise
        when they differ (the proof described above); off by default
    :ptype prove: bool
    :return: every row of the relation
    :rtype: list[dict[str, Any]]
    :raises IncompleteReadError: when completeness cannot be demonstrated
    :raises ValueError: when the arguments cannot describe a complete read
    """
    _check_read(columns, key, page_size)
    if not prove:
        filters = _Filters.of(where, where_in)
        if filters.reads_nothing:
            return _joined([], types)
        return await _pages(
            client,
            datasource_name,
            columns=columns,
            relation=relation,
            key=key,
            filters=filters,
            page_size=page_size,
            max_pages=max_pages,
            types=types,
        )

    # THE TOTAL IS THE PROOF. Everything below this line guards a specific way to
    # lose a row, and four releases of this function shipped a guard that was
    # correct about the mechanism it named and blind to the next one. Counting
    # first and comparing at the end asks a different question -- not "did I think
    # of every way to skip a row" but "are they all here" -- and that question has
    # one answer that does not depend on enumerating anything.
    #
    # It is what catches a NULL in the key, which no keyset predicate can reach:
    # `column > value` is NULL rather than true for such a row, so it is skipped
    # and so is everything ordered after it, and the page that excluded it comes
    # back short, which is indistinguishable from reaching the end.
    #
    # The count and the pages are not one transaction, so a relation being written
    # during the read will not match. That is reported rather than hidden: on a
    # relation that is changing there is no "whole relation" to return, and this
    # function's promise is the whole relation or a raise.
    filters = _Filters.of(where, where_in)
    if filters.reads_nothing:
        return _joined([], types)
    for attempt in range(1, CHANGED_READ_ATTEMPTS + 1):
        before = await _fingerprint(client, datasource_name, relation, key, filters)
        rows = await _pages(
            client,
            datasource_name,
            columns=columns,
            relation=relation,
            key=key,
            filters=filters,
            page_size=page_size,
            max_pages=max_pages,
            types=types,
        )
        try:
            return await _proven(client, datasource_name, relation, key, rows, before, filters)
        except _UnreachableRowsError:
            # NOSILENT: raised to the caller; nothing moved, so a read again would lose the same rows
            raise
        except IncompleteReadError as exc:
            # the closing proof failed: the relation was counted or fingerprinted otherwise than it was read
            if attempt == CHANGED_READ_ATTEMPTS:
                log.error(
                    "a relation changed during every read of it",
                    extra={"extra_data": {"relation": relation, "attempts": CHANGED_READ_ATTEMPTS, "error": str(exc)}},
                )
                raise
            log.warning(
                "a relation changed while it was read; reading it again",
                extra={
                    "extra_data": {
                        "relation": relation,
                        "attempt": attempt,
                        "attempts": CHANGED_READ_ATTEMPTS,
                        "error": str(exc),
                    }
                },
            )
            # the part this proof names is the whole of what the fingerprint covers, so it is what is read again; after
            # a wait, so an upload in flight lands first
            await _before_reading_again(attempt)
    raise AssertionError("unreachable: the last attempt returns or raises")  # pragma: no cover


async def read_scope_pages(
    client: DatasourceQueryClient,
    datasource_name: str,
    *,
    columns: Sequence[str | Selected],
    relation: str,
    key: Sequence[str],
    conditions: Sequence[Fragment] = (),
    user_identity_token: str | None = None,
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_pages: int = 10_000,
) -> list[dict[str, Any]]:
    """every row the trusted ``conditions`` name, in ``key``'s order, by :func:`read_all`'s pages: sized from the reply
    cap the hub announces, reading on past a reply it cut, the sentinel row and the key group held back alike. For a
    keyed helper's scope (``t."col" = $1`` fragments; the relation is read as ``t``), where :func:`read_all` takes
    equality and set filters.

    :param client: the query client
    :ptype client: DatasourceQueryClient
    :param datasource_name: the datasource
    :ptype datasource_name: str
    :param columns: the columns as written, or :class:`~threetears.core.keyed.Selected` expressions under their names
    :ptype columns: Sequence[str | Selected]
    :param relation: the relation, TRUSTED; read as ``t``
    :ptype relation: str
    :param key: the ordering columns, TRUSTED identifiers among ``columns``
    :ptype key: Sequence[str]
    :param conditions: the scope, each fragment written from ``$1`` with its own parameters
    :ptype conditions: Sequence[Fragment]
    :param user_identity_token: the user's assertion when a human is in the loop
    :ptype user_identity_token: str | None
    :param page_size: the rows a page asks for before the hub's cap is known
    :ptype page_size: int
    :param max_pages: the pages read before refusing to go on
    :ptype max_pages: int
    :return: the rows
    :rtype: list[dict[str, Any]]
    :raises IncompleteReadError: when paging cannot step past every row
    """
    _check_read(columns, key, page_size)
    rows: list[dict[str, Any]] = await _pages(
        client,
        datasource_name,
        columns=columns,
        relation=f"{relation} AS t",
        key=key,
        filters=_Filters(where={}, where_in={}, fragments=tuple(conditions)),
        page_size=page_size,
        max_pages=max_pages,
        user_identity_token=user_identity_token,
    )
    return rows


async def read_counted(
    client: DatasourceQueryClient,
    datasource_name: str,
    *,
    columns: Sequence[str],
    relation: str,
    key: Sequence[str],
    rows: int,
    where: Mapping[str, FilterValue] | None = None,
    where_in: Mapping[str, Sequence[FilterValue]] | None = None,
    not_null: Sequence[str] = (),
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_pages: int = 10_000,
) -> list[dict[str, Any]]:
    """read the part of a relation the filters name, and prove it holds exactly ``rows`` rows.

    For a caller that counted the part itself, in one statement over many parts (a ``GROUP BY``
    count of each state's rows, say), and reads each part after: the pages are :func:`read_all`'s,
    with the same sentinel row and the same refusal to split a run of equal keys over a page
    boundary, and the read raises unless it returned exactly the rows counted.

    **What the count proves, and what it does not.** That as many rows arrived as the part held
    when it was counted. No fingerprint is taken, so a delete and an insert during the read that
    leave the count unchanged are not seen: this is for rows that never change once written (a run
    of a model's projections, committed with its run row), where the count taken before the pages
    is the count the pages must reach. A part that may change under the read is read with
    :func:`read_all`, which fingerprints it.

    Because nothing here asks the hub to describe the part, every filter is in this function's own
    statements, which is why ``not_null`` is offered here and not on :func:`read_all`: a fingerprint
    ask ignores fields it does not know, so a null filter sent to a hub that predates one would be
    dropped there and the proof would describe other rows.

    :param client: the connected query client
    :ptype client: DatasourceQueryClient
    :param datasource_name: the datasource to read, as the hub names it
    :ptype datasource_name: str
    :param columns: columns to select, TRUSTED identifiers
    :ptype columns: Sequence[str]
    :param relation: the table or view to read, TRUSTED
    :ptype relation: str
    :param key: the ordering key, unique within the part and never null in it
    :ptype key: Sequence[str]
    :param rows: how many rows the part holds, as the caller counted them with the same filters
    :ptype rows: int
    :param where: equality filters, as :func:`read_all`'s
    :ptype where: Mapping[str, FilterValue] | None
    :param where_in: set filters, as :func:`read_all`'s; an empty set reads no rows
    :ptype where_in: Mapping[str, Sequence[FilterValue]] | None
    :param not_null: columns that must hold a value (``column IS NOT NULL``), TRUSTED identifiers;
        the rows the caller's count left out because they cannot be keyed or placed
    :ptype not_null: Sequence[str]
    :param page_size: rows per page, as :func:`read_all`'s
    :ptype page_size: int
    :param max_pages: refuse rather than loop forever
    :ptype max_pages: int
    :return: the part's rows, in key order
    :rtype: list[dict[str, Any]]
    :raises IncompleteReadError: when the pages do not hold exactly ``rows`` rows, or cannot be shown
        to have stepped past every row
    :raises ValueError: when the arguments cannot describe a complete read, or ``rows`` is negative
    """
    read: list[dict[str, Any]] = await _read_counted(
        client,
        datasource_name,
        columns=columns,
        relation=relation,
        key=key,
        rows=rows,
        where=where,
        where_in=where_in,
        not_null=not_null,
        page_size=page_size,
        max_pages=max_pages,
    )
    return read


async def read_counted_arrow(
    client: DatasourceQueryClient,
    datasource_name: str,
    *,
    columns: Sequence[str],
    relation: str,
    key: Sequence[str],
    rows: int,
    types: Mapping[str, Any],
    where: Mapping[str, FilterValue] | None = None,
    where_in: Mapping[str, Sequence[FilterValue]] | None = None,
    not_null: Sequence[str] = (),
    page_size: int = _DEFAULT_PAGE_SIZE,
    max_pages: int = 10_000,
) -> Any:
    """:func:`read_counted`, its rows one Arrow table: the same pages, the same count check and the same
    ``not_null``, each page read by :meth:`DatasourceQueryClient.query_arrow` as :func:`read_all_arrow`'s are, so no
    row is ever a Python object; ``to_pylist()`` equals :func:`read_counted`'s rows. Needs ``pyarrow``.

    :param types: column name -> its Arrow type as the reply's JSON carries it, every column selected, in order
        (:func:`~threetears.datasources.arrow_rows.warehouse_arrow_types`)
    :ptype types: Mapping[str, pyarrow.DataType]
    :return: the part's rows, in key order (an empty table of ``types`` when the part holds none)
    :rtype: pyarrow.Table
    :raises IncompleteReadError: when the pages do not hold exactly ``rows`` rows, or cannot be shown
        to have stepped past every row
    :raises ReplyNotArrowError: when a value is not of its column's type
    :raises ValueError: when the arguments cannot describe a complete read, or ``rows`` is negative
    """
    return await _read_counted(
        client,
        datasource_name,
        columns=columns,
        relation=relation,
        key=key,
        rows=rows,
        where=where,
        where_in=where_in,
        not_null=not_null,
        page_size=page_size,
        max_pages=max_pages,
        types=types,
    )


async def _read_counted(
    client: DatasourceQueryClient,
    datasource_name: str,
    *,
    columns: Sequence[str],
    relation: str,
    key: Sequence[str],
    rows: int,
    where: Mapping[str, FilterValue] | None,
    where_in: Mapping[str, Sequence[FilterValue]] | None,
    not_null: Sequence[str],
    page_size: int,
    max_pages: int,
    types: Mapping[str, Any] | None = None,
) -> Any:
    """the one counted read :func:`read_counted` and :func:`read_counted_arrow` both are (the former's docstring says
    what it proves): the filtered part's pages, as dicts or (``types`` given) one Arrow table, checked against
    ``rows``.

    :return: the rows
    :rtype: list[dict[str, Any]] | pyarrow.Table
    :raises IncompleteReadError: when the pages do not hold exactly ``rows`` rows
    :raises ValueError: when the arguments cannot describe a complete read, or ``rows`` is negative
    """
    _check_read(columns, key, page_size)
    if rows < 0:
        raise ValueError(f"rows must not be negative, got {rows}")
    filters = _Filters.of(where, where_in, not_null)
    if filters.reads_nothing:
        read = _joined([], types)
    else:
        read = await _pages(
            client,
            datasource_name,
            columns=columns,
            relation=relation,
            key=key,
            filters=filters,
            page_size=page_size,
            max_pages=max_pages,
            types=types,
        )
    # len() is a table's num_rows: the count check reads no row
    if len(read) != rows:
        raise IncompleteReadError(
            f"{datasource_name}: {relation}: read {len(read)} rows of the {rows} counted"
            + (
                "; rows are missing (a key column NULL in some row is skipped by every keyset predicate)"
                if len(read) < rows
                else f"; more rows than counted, so {relation} was written after the count"
            )
        )
    return read


def _check_read(columns: Sequence[str | Selected], key: Sequence[str], page_size: int) -> None:
    """refuse arguments that cannot describe a complete paged read.

    :param columns: the columns selected, as written or as expressions under their names
    :ptype columns: Sequence[str | Selected]
    :param key: the ordering key
    :ptype key: Sequence[str]
    :param page_size: rows per page
    :ptype page_size: int
    :return: nothing
    :rtype: None
    :raises ValueError: naming what is wrong
    """
    if not columns:
        raise ValueError("columns must not be empty: a read of no columns cannot be checked for completeness")
    if not key:
        raise ValueError("key must not be empty: keyset paging has no cursor without one")
    if page_size < 1:
        raise ValueError(f"page_size must be positive, got {page_size}")


def _row_cap_refusal(page_size: int) -> ValueError:
    """the refusal of a page at or over the hub's row cap, from a hub that cuts its replies by rows.

    The query asks for page_size + 1, so page_size must leave room for the sentinel under the hub's cap. At
    page_size == cap the hub would cut the result at the cap and the sentinel would be the row it dropped, turning
    "there are more rows" into "this was the last page" -- the exact silent short read the pagers exist to prevent.
    A hub that cuts its replies by their bytes (its replies announce ``max_reply_bytes``) applies no row cap, so a
    larger page is refused only by a hub that answers with none.

    :param page_size: the page asked for
    :ptype page_size: int
    :return: the refusal
    :rtype: ValueError
    """
    return ValueError(
        f"page_size must be UNDER the hub's row cap of {HUB_ROW_CAP}, got {page_size}. "
        f"this function reads page_size + 1 rows and uses the extra one as a has-more "
        f"sentinel, so the sentinel must fit under the cap; at or above it the cap would "
        f"eat the sentinel and a short read would be returned as a complete one. "
        f"the default is {_DEFAULT_PAGE_SIZE}. (a hub with a reply byte cap, max_reply_bytes, takes larger pages.)"
    )


#: the share of a hub's announced reply byte cap a page is sized to fill: room for the reply's envelope and for rows
#: a little wider than those measured
_CAP_FILL: Final[float] = 0.95

#: per client, the rows one reply of a byte-capping hub carried for a (datasource, relation, columns) read, so the
#: next read of it sizes its FIRST page from the announced cap too. A hint only: a page it oversizes comes back cut
#: and is read on from its last whole key group, as any cut page is.
#: Keyed weakly (a client's hints go with it) and replaced whole.
_REPLY_ROWS: FrozenWeakKeys[Any, Mapping[tuple[str, str, str], int]] = FrozenWeakKeys()


def _remembered_reply_rows(client: Any, read: tuple[str, str, str]) -> int | None:
    """the rows one reply carried the last time ``client`` read ``read`` under a byte cap, if it did.

    :param client: the query client
    :ptype client: Any
    :param read: the datasource, relation and selected columns
    :ptype read: tuple[str, str, str]
    :return: the rows, or None
    :rtype: int | None
    """
    try:
        return _REPLY_ROWS.get(client, EMPTY).get(read)
    except TypeError:  # NOSILENT: a client that cannot be weakly referenced or hashed keeps no memory; a hint only
        return None


def _remember_reply_rows(client: Any, read: tuple[str, str, str], rows: int | None) -> None:
    """remember (or, with None, forget) the rows one reply carries for ``read`` on ``client``.

    :param client: the query client
    :ptype client: Any
    :param read: the datasource, relation and selected columns
    :ptype read: tuple[str, str, str]
    :param rows: the rows, or None to forget
    :ptype rows: int | None
    """
    # the client's hints replaced whole, and the holder too, never filled in place; on the loop, with no await between
    # the read and the write
    global _REPLY_ROWS
    try:
        held = _REPLY_ROWS.get(client, EMPTY)
        held = without_entry(held, read) if rows is None else with_entry(held, read, rows)
        _REPLY_ROWS = _REPLY_ROWS.with_entry(client, held)
    except TypeError:  # NOSILENT: a client that cannot be weakly referenced or hashed keeps no memory; a hint only
        return


def _rows_a_reply_carries(page: DatasourceQueryResult | DatasourceArrowResult, max_reply_bytes: int) -> int:
    """about how many rows like a page's one reply cut at ``max_reply_bytes`` carries, with a margin.

    Measured as the hub measures its cut: pydantic's compact JSON, in UTF-8 bytes (the broker's ``reply_rows``); an
    Arrow page by the bytes its reply says the cap measured its rows by.

    :param page: a page, as the hub sent it, holding at least one row
    :ptype page: DatasourceQueryResult | DatasourceArrowResult
    :param max_reply_bytes: the hub's announced reply byte cap
    :ptype max_reply_bytes: int
    :return: the rows, at least 1
    :rtype: int
    """
    if isinstance(page, DatasourceArrowResult):
        per_row = max(1, page.rows_bytes) / page.rows.num_rows
    else:
        per_row = len(pydantic_core.to_json(page.rows, serialize_unknown=True)) / len(page.rows)
    return max(1, int(_CAP_FILL * max_reply_bytes / per_row))


async def _ask(
    client: DatasourceQueryClient,
    datasource_name: str,
    sql: str,
    params: list[Any],
    types: Mapping[str, Any] | None,
    asserted: Mapping[str, Any],
) -> DatasourceQueryResult | DatasourceArrowResult:
    """one page's statement: its rows as dicts (:meth:`DatasourceQueryClient.query`), or as one Arrow table when
    ``types`` names them (:meth:`DatasourceQueryClient.query_arrow`).

    :return: the page
    :rtype: DatasourceQueryResult | DatasourceArrowResult
    """
    if types is None:
        return await client.query(datasource_name, sql, params=params, **asserted)
    return await client.query_arrow(datasource_name, sql, params=params, types=types, **asserted)


def _key_at(rows: Any, index: int, key: Sequence[str]) -> tuple[Any, ...]:
    """one row's key values, of a page's dicts or its Arrow table (the row's key values alone made Python values).

    :param rows: the page's rows
    :ptype rows: list[dict[str, Any]] | pyarrow.Table
    :param index: the row, from 0
    :ptype index: int
    :param key: the key's columns
    :ptype key: Sequence[str]
    :return: the values
    :rtype: tuple[Any, ...]
    """
    if isinstance(rows, list):
        return tuple(rows[index][column] for column in key)
    return tuple(rows.column(column)[index].as_py() for column in key)


def _group_start(rows: Any, end: int, group: tuple[Any, ...], key: Sequence[str]) -> int:
    """how many of a page's first ``end`` rows are kept when the rows at their end sharing the key ``group`` are
    dropped (re-read at the head of the next page, so a key group never straddles two).

    :param rows: the page's rows
    :ptype rows: list[dict[str, Any]] | pyarrow.Table
    :param end: the rows considered
    :ptype end: int
    :param group: the key whose trailing rows are dropped
    :ptype group: tuple[Any, ...]
    :param key: the key's columns
    :ptype key: Sequence[str]
    :return: the rows kept, from the first
    :rtype: int
    """
    kept = end
    while kept and _key_at(rows, kept - 1, key) == group:
        kept -= 1
    return kept


def _head(rows: Any, count: int) -> Any:
    """a page's first ``count`` rows: a list's, or an Arrow table's slice (no copy).

    :param rows: the page's rows
    :ptype rows: list[dict[str, Any]] | pyarrow.Table
    :param count: the rows
    :ptype count: int
    :return: the rows
    :rtype: list[dict[str, Any]] | pyarrow.Table
    """
    return rows[:count] if isinstance(rows, list) else rows.slice(0, count)


def _count(pieces: Sequence[Any]) -> int:
    """the rows a read's kept pages hold.

    :param pieces: each page's kept rows
    :ptype pieces: Sequence[list[dict[str, Any]] | pyarrow.Table]
    :return: their rows
    :rtype: int
    """
    return sum(len(piece) for piece in pieces)


def _joined(pieces: Sequence[Any], types: Mapping[str, Any] | None) -> Any:
    """a read's kept pages as one answer: the dicts in order, or (``types`` given) one Arrow table of the pages'
    tables, joined without a copy (an empty one of ``types`` when none was kept).

    :param pieces: each page's kept rows, in order
    :ptype pieces: Sequence[list[dict[str, Any]] | pyarrow.Table]
    :param types: column name -> its Arrow type; None for dict rows
    :ptype types: Mapping[str, pyarrow.DataType] | None
    :return: the rows
    :rtype: list[dict[str, Any]] | pyarrow.Table
    """
    if types is None:
        return [row for piece in pieces for row in piece]
    return joined_arrow(pieces, types)


def select_list(columns: Sequence[str | Selected]) -> str:
    """the select list: each column as written (unquoted, as the relation and key are), each
    :class:`~threetears.core.keyed.Selected` expression under its quoted name (a row's hash beside the columns).

    :param columns: the columns as written, or expressions under their names
    :ptype columns: Sequence[str | Selected]
    :return: the select list, TRUSTED SQL
    :rtype: str
    """
    return ", ".join(column if isinstance(column, str) else selected_column(column) for column in columns)


def column_names(columns: Sequence[str | Selected]) -> list[str]:
    """the names a read's rows carry: each column as written, each :class:`~threetears.core.keyed.Selected` under
    its alias.

    :param columns: the columns as written, or expressions under their names
    :ptype columns: Sequence[str | Selected]
    :return: the names, in order
    :rtype: list[str]
    """
    return [column if isinstance(column, str) else column.alias for column in columns]


def plain_columns(columns: Sequence[str | Selected]) -> list[str]:
    """the columns a fingerprint covers: those read as written. A :class:`~threetears.core.keyed.Selected`
    expression (a row's hash) is computed from them, so the digest over them already moves when it would.

    :param columns: the columns as written, or expressions under their names
    :ptype columns: Sequence[str | Selected]
    :return: the plain columns, in order
    :rtype: list[str]
    :raises ValueError: when every column is an expression: a fingerprint needs a column as written
    """
    plain = [column for column in columns if isinstance(column, str)]
    if columns and not plain:
        raise ValueError("a fingerprinted read names at least one column as written, not only expressions")
    return plain


async def _pages(
    client: DatasourceQueryClient,
    datasource_name: str,
    *,
    columns: Sequence[str | Selected],
    relation: str,
    key: Sequence[str],
    filters: _Filters,
    page_size: int,
    max_pages: int,
    user_identity_token: str | None = None,
    types: Mapping[str, Any] | None = None,
) -> Any:
    """every row of the filtered part, page after page in key order: the one paging loop.

    The sentinel row, the key group held back from a page's end, the halving of a page too large
    for one reply: each described where :func:`read_all` describes them. The rows returned are
    proven by the caller (:func:`_proven`, or :func:`read_counted`'s count), never here.

    :return: the rows read
    :rtype: list[dict[str, Any]]
    :raises IncompleteReadError: when paging cannot step past every row
    """
    selected = select_list(columns)
    ordering = ", ".join(key)
    # the user's assertion when a human is in the loop; the principal's own grants (nothing passed) otherwise
    asserted: dict[str, Any] = {} if user_identity_token is None else {"user_identity_token": user_identity_token}

    # the pages' kept rows, a page's at a time: dicts, or (``types`` given) Arrow tables joined at the end
    rows: list[Any] = []
    cursor: tuple[Any, ...] | None = None
    previous_had_more = False

    size = page_size
    # the most rows a page grows back to: the asked-for size, or, under a hub that cuts its replies by their bytes,
    # about the rows one reply carries (so the cap's larger replies are reached through this pager)
    ceiling = page_size
    # a byte-capped hub read here before: the first page asks what one of its replies carried then
    read = (datasource_name, relation, selected)
    remembered = _remembered_reply_rows(client, read)
    if remembered is not None and remembered != page_size:
        # above the asked size: what one reply of a byte-capping hub carried. Below it: the size an earlier read of it
        # came down to after a refusal, so this read starts there and never meets that refusal again
        size = ceiling = remembered
    # the first whole page under a byte cap is measured, and the pages after it ask what one reply carries
    measured = False
    # whether a page has been measured against the reply budget since the last refusal (RESULT_TOO_LARGE). WHY (sweep
    # R27): after halving, the pager grew back to its asked size and, over rows that are all wide, was refused again,
    # the warehouse work of every refused page discarded. Now the first whole page after a refusal sizes the rest from
    # its bytes per row and the reply budget, and the next read of the relation starts there
    fitted = True

    def fit(page: DatasourceQueryResult | DatasourceArrowResult) -> int:
        """the pages' ceiling after a refusal: at most the rows like ``page``'s one reply of the budget carries (the
        hub's announced cap or the bus's, the smaller); unchanged when no budget is known."""
        # a stand-in client may not know its bus: then the hub's cap alone, or nothing to size from
        budgets = [b for b in (page.max_reply_bytes, getattr(client, "bus_max_payload", None)) if b is not None]
        if not budgets or not len(page.rows):
            return ceiling
        return max(1, min(ceiling, _rows_a_reply_carries(page, min(budgets)) - 1))

    for _ in range(max_pages):
        predicate, params = _filtered(filters, key, cursor)
        # LIMIT size + 1: the extra row is a SENTINEL, not data. Getting it
        # back proves more rows exist; not getting it proves they do not. That is
        # the has-more signal, and it is computed HERE from a row count we asked
        # for, independent of anything the hub decides.
        #
        # It replaces `DatasourceQueryResult.truncated`, which this function used
        # until 0.41.2 and which CANNOT serve paging. The hub computes
        # `truncated = total > MAX_RESULT_ROWS` over what the query returned, so
        # under any `LIMIT n <= cap` the comparison is unsatisfiable and truncated
        # is permanently false. `truncated` answers "did the hub cut an UNBOUNDED
        # result"; it was read here as "are there more rows", which is a different
        # question the hub is not being asked.
        sql = f"SELECT {selected} FROM {relation}{predicate} ORDER BY {ordering} LIMIT {int(size) + 1}"
        try:
            page = await _ask(client, datasource_name, sql, params, types, asserted)
        except DatasourceQueryError as exc:
            # more bytes than one reply may carry: the same rows in smaller pages. Row counts
            # cannot bound bytes when one row can be a thousand times another (a polygon)
            if exc.error_code != RESULT_TOO_LARGE or size == 1:
                raise
            size = max(1, size // 2)
            fitted = False
            log.info(
                "read_all page too large for one reply; halving it",
                extra={"extra_data": {"datasource": datasource_name, "relation": relation, "page_size": size}},
            )
            continue

        if page.max_reply_bytes is None and size >= HUB_ROW_CAP:
            if remembered is None or size <= page_size:
                raise _row_cap_refusal(size)
            # the hub cut by bytes before and cuts by rows now: its row cap may have eaten the sentinel, so the page
            # is read again at the asked-for size, and nothing is remembered
            _remember_reply_rows(client, read, None)
            remembered = None
            size = ceiling = page_size
            continue

        answered = len(page.rows)
        if not answered:
            if previous_had_more:
                raise IncompleteReadError(
                    f"{datasource_name}: empty page after a page that had more. the previous page returned "
                    f"its sentinel row, so more rows existed a moment ago and this cannot be the end of the "
                    f"relation. either the ordering key {tuple(key)} is not unique and the cursor stepped "
                    f"over duplicates, or rows were deleted mid-read. {_count(rows)} rows were read and they "
                    f"are NOT the whole relation."
                )
            return _joined(rows, types)

        if page.truncated and answered <= size:
            # THE HUB CUT THE REPLY (its bytes, or its row cap): the rows are a prefix of the page, so more rows
            # follow and this is never the end. The last row's key group may be cut short too, so it is dropped
            # and re-read at the head of the next page, as the sentinel's group is; the next page asks for about
            # as many rows as this reply could carry.
            cut_key = _key_at(page.rows, answered - 1, key)
            kept = _group_start(page.rows, answered, cut_key, key)
            if not kept:
                # every row of the reply shares one key (one row a reply, when rows are wide): it is whole when the
                # part holds no more rows of that key, which one keyed count says
                conditions, values = filters.conditions()
                same = " AND ".join(f"{column} = ${len(values) + index}" for index, column in enumerate(key, 1))
                where_sql = f"({conditions}) AND {same}" if conditions else same
                # a bounded count of the cut key's rows: one row past the reply's at most, in the key's order, so the
                # warehouse stops one row past the answer (a count of the whole group read every row of a wide group
                # only to say "more"). The relation is the datasource's, named at run time, so the gate reads its key
                # nowhere and the read is declared as a warehouse relation's
                counted = await whole_read(
                    client.query(
                        datasource_name,
                        f"SELECT count(*) AS n FROM (SELECT 1 AS one FROM {relation} WHERE {where_sql}"  # noqa: S608 - trusted identifiers
                        f" ORDER BY {ordering} LIMIT {answered + 1}) AS held",
                        params=[*values, *cut_key],
                        **asserted,
                    ),
                    kind="unbounded_by_warehouse",
                    reason="whether a reply the hub cut inside one key value holds that value's every row: a count of the datasource relation's rows of that key under the read's filters, bounded one row past the reply",
                    ruling="Pace 2026-11-12: unbounded_by_warehouse; coordinator 2026-11-15 (D8 brief): a read over a client warehouse relation may declare it, with the why at the code",
                    proof="packages/datasources/tests/unit/test_pagers_under_a_byte_cap.py::test_a_reply_cut_inside_one_key_reads_on_when_a_bounded_count_finds_the_key_whole",
                )
                if not counted.rows or int(counted.rows[0]["n"]) != answered:
                    raise IncompleteReadError(
                        f"{datasource_name}: the hub cut a page of {relation} at {page.max_reply_bytes or 'its'} "
                        f"reply bytes within one value of {tuple(key)}, so paging cannot step past it without "
                        f"dropping rows: one key group is wider than one reply. {_count(rows)} rows were read and they "
                        "are NOT the whole relation."
                    )
                kept = answered
            rows.append(_head(page.rows, kept))
            cursor = _key_at(page.rows, kept - 1, key)
            previous_had_more = True
            size = max(1, answered - 1)
            ceiling = max(page_size, size)
            if page.max_reply_bytes is not None:
                _remember_reply_rows(client, read, ceiling)
            log.info(
                "read_all page cut by the hub's reply cap; reading on from its last whole key group",
                extra={
                    "extra_data": {
                        "datasource": datasource_name,
                        "relation": relation,
                        "page_size": size,
                        "max_reply_bytes": page.max_reply_bytes,
                    }
                },
            )
            continue

        had_more = answered > size
        if not had_more:
            # No sentinel: the warehouse had nothing past this page, so every row
            # is safe to keep and there is no boundary to worry about.
            rows.append(page.rows)
            return _joined(rows, types)

        # A KEY GROUP MUST NOT STRADDLE THE BOUNDARY. The next page asks for rows
        # strictly greater than the cursor, so any row sharing the cursor's key is
        # unreachable once we move past it. Trimming blindly at size splits a
        # run of equal keys and silently drops its tail -- a 7-row relation with a
        # 3-run in the middle returned 6 rows and reported success.
        #
        # So the trailing group is dropped from this page and re-read at the head
        # of the next one. It costs re-reading at most one group per page and it
        # is what makes the promise hold for a key that is unique only by promise.
        sentinel_key = _key_at(page.rows, size, key)
        kept = _group_start(page.rows, size, sentinel_key, key)

        if not kept:
            # Every row in the page shares the sentinel's key, so the group is
            # larger than the page and no page size below it can advance. Raising
            # names the cause; a bigger size is the fix when the group is
            # genuinely smaller than the cap.
            raise IncompleteReadError(
                f"{datasource_name}: a single value of {tuple(key)} fills an entire page of "
                f"{size} rows in {relation}, so paging cannot step past it without dropping "
                f"rows. {tuple(key)} is not unique. read with a larger size, or use a key "
                f"that is."
            )

        advanced = _key_at(page.rows, kept - 1, key)
        if cursor is not None and advanced == cursor:
            # Defensive: every row here should already satisfy `> cursor`, so this
            # can only fire if the warehouse returned rows the predicate excluded.
            raise IncompleteReadError(
                f"{datasource_name}: the cursor did not advance past {advanced!r}, though the "
                f"predicate asked for rows strictly greater than it. the result did not honour "
                f"the keyset predicate, so completeness cannot be established."
            )

        rows.append(_head(page.rows, kept))
        cursor = advanced
        previous_had_more = had_more
        if not fitted:
            # the first whole page since a refusal: the rest are sized from its bytes, and so is the next read of it
            fitted = True
            ceiling = fit(page)
            if ceiling < page_size:
                _remember_reply_rows(client, read, ceiling)
        elif page.max_reply_bytes is not None and not measured:
            # the hub cuts by bytes, and a whole page fitted: the next pages ask about what one reply carries
            measured = True
            ceiling = max(page_size, _rows_a_reply_carries(page, page.max_reply_bytes) - 1)
            _remember_reply_rows(client, read, ceiling)
        # back toward the ceiling (one oversized stretch should not slow the rest); a byte-capped hub's ceiling at once
        size = ceiling if ceiling > page_size else min(ceiling, size * 2)

    raise IncompleteReadError(
        f"{datasource_name}: still reading after {max_pages} pages ({_count(rows)} rows). raising rather than "
        f"continuing, because an unbounded read against a growing relation never terminates."
    )


async def _proven(
    client: DatasourceQueryClient,
    datasource_name: str,
    relation: str,
    key: Sequence[str],
    rows: list[dict[str, Any]],
    before: _Reading,
    filters: _Filters,
) -> list[dict[str, Any]]:
    """return ``rows`` only if it provably holds the whole relation, unchanged.

    The completeness check of last resort, and the only one that does not depend
    on naming the mechanism that lost a row. Guards elsewhere in this module each
    catch one skip and say something useful about it; this catches any skip at
    all, including the ones nobody has thought of yet.

    **Two questions, and a count answers only the first.** The row count says
    whether the read returned as many rows as the relation held. The digest says
    whether they were the same rows: a delete and an insert during the read leave
    the count identical, so a list half old and half new passes a count check
    while being a state of the relation that never existed at any instant.

    The second fingerprint is taken AFTER the last page, so the pair brackets the
    whole read. Neither reading shares a transaction with the pages -- there is no
    cross-engine way to ask for that through this wire -- so a relation written
    during the read is REPORTED rather than serialised around. On a changing
    relation there is no whole relation to return, and this function's promise is
    the whole relation or a raise.

    :param client: the client the second fingerprint is taken through
    :ptype client: DatasourceQueryClient
    :param datasource_name: the datasource read, as the hub names it
    :ptype datasource_name: str
    :param relation: the table or view read
    :ptype relation: str
    :param key: the ordering key, named in the message because it is the usual cause
    :ptype key: Sequence[str]
    :param rows: every row collected by the paging loop
    :ptype rows: list[dict[str, Any]]
    :param before: the fingerprint taken before paging began
    :ptype before: _Reading
    :param filters: the part read, fingerprinted again the way it was before
    :ptype filters: _Filters
    :return: ``rows`` unchanged, when it is provably complete
    :rtype: list[dict[str, Any]]
    :raises IncompleteReadError: when the row count disagrees, or the relation
        changed under the read
    """
    if len(rows) != before.row_count:
        short = before.row_count - len(rows)
        counted = f"{datasource_name}: {relation} counted {before.row_count} rows and the read returned {len(rows)}."
        if short < 0:
            raise IncompleteReadError(
                f"{counted} {-short} row(s) MORE than the count arrived, so {relation} was written during the read."
            )
        if await _fingerprint(client, datasource_name, relation, key, filters) == before:
            raise _UnreachableRowsError(
                f"{counted} {short} row(s) were never returned. the usual cause is a value the ordering key cannot "
                f"page past: a NULL in {tuple(key)} is skipped by every keyset predicate, because "
                f"`column > $1` is NULL rather than true for such a row, and so is every row ordered after "
                f"it. read with a key whose columns are NOT NULL."
            )
        raise IncompleteReadError(
            f"{counted} {short} row(s) fewer than the count arrived and its fingerprint moved, so {relation} was "
            f"written during the read."
        )

    after = await _fingerprint(client, datasource_name, relation, key, filters)
    if after != before:
        raise IncompleteReadError(
            f"{datasource_name}: {relation} changed while it was being read. the row count and the "
            f"ordering-key digest taken before the first page do not match the pair taken after the "
            f"last, so these {len(rows)} rows are not any one state of the relation -- they may hold "
            f"rows that no longer exist beside rows that did not exist when the read began. re-read "
            f"once the relation is settled."
        )

    return rows


@dataclass(frozen=True)
class _Filters:
    """the part of a relation a read names: equality, set and not-null filters, values checked.

    :ivar where: column -> the value it equals
    :ivar where_in: column -> the values it may hold
    :ivar not_null: columns that must hold a value
    """

    where: Mapping[str, FilterValue]
    where_in: Mapping[str, tuple[FilterValue, ...]]
    not_null: tuple[str, ...] = ()
    #: trusted conditions written from ``$1`` with their own parameters (a keyed helper's scope: its ``by`` and
    #: ``where``), after the filters
    fragments: tuple[Fragment, ...] = ()

    @classmethod
    def of(
        cls,
        where: Mapping[str, FilterValue] | None,
        where_in: Mapping[str, Sequence[FilterValue]] | None,
        not_null: Sequence[str] = (),
    ) -> _Filters:
        """the filters, each value refused unless it is text or an integer.

        :param where: equality filters
        :ptype where: Mapping[str, FilterValue] | None
        :param where_in: set filters
        :ptype where_in: Mapping[str, Sequence[FilterValue]] | None
        :param not_null: not-null filters
        :ptype not_null: Sequence[str]
        :return: the filters
        :rtype: _Filters
        :raises ValueError: for a value that is neither text nor an integer (a bool included: it
            would bind as 1 or 0, which no caller means); or a set given as one string
        """
        sets = dict(where_in or {})
        for column, members in sets.items():
            if isinstance(members, str):
                raise ValueError(f"where_in[{column!r}] is one string, not a set of values; give a list")
        filters = cls(
            where=dict(where or {}),
            where_in={column: tuple(members) for column, members in sets.items()},
            not_null=tuple(not_null),
        )
        values = [*filters.where.values(), *(v for members in filters.where_in.values() for v in members)]
        bad = [v for v in values if isinstance(v, bool) or not isinstance(v, str | int)]
        if bad:
            raise ValueError(f"filter values are text or integers, bound as the type they are; got {bad!r}")
        return filters

    @property
    def reads_nothing(self) -> bool:
        """whether a set filter names no value, so no row can match.

        :return: True when some set is empty
        :rtype: bool
        """
        return any(not members for members in self.where_in.values())

    def conditions(self, *, first: int = 1) -> tuple[str, list[FilterValue]]:
        """the filters as conditions, placeholders from ``first``, unquoted as the statement's names are.

        :param first: the first placeholder's number
        :ptype first: int
        :return: the conditions (empty without filters) and their values in order
        :rtype: tuple[str, list[FilterValue]]
        """
        conditions, values = filter_conditions(self.where, self.where_in, self.not_null, first=first, quote=as_written)
        if not self.fragments:
            return conditions, values
        parts = [conditions] if conditions else []
        bound: list[Any] = list(values)
        for fragment in self.fragments:
            parts.append(f"({renumbered(fragment, first - 1 + len(bound))})")
            bound += list(fragment.params)
        return " AND ".join(parts), bound


@dataclass(frozen=True)
class _Reading:
    """one fingerprint of the part a read names: how many rows it holds, and what to compare.

    :ivar row_count: the rows the part holds
    :ivar compared: the fingerprint, or every group's, equal across two readings only when the part
        held still between them
    """

    row_count: int
    compared: object


async def _fingerprint(
    client: DatasourceQueryClient, datasource_name: str, relation: str, key: Sequence[str], filters: _Filters
) -> _Reading:
    """fingerprint the part a read names, the one way the hub answers for its filters.

    A part named by set filters is fingerprinted GROUPED, by its first set-filtered column, since a
    hub answers ``where_in`` only beside ``group_by``: the groups together are exactly the part, so
    their counts summed are its rows and the groups compared are its digest. Any other part is one
    ungrouped fingerprint.

    :return: the reading
    :rtype: _Reading
    :raises DatasourceQueryError: when the hub refuses (an engine that cannot group answers
        ``FINGERPRINT_GROUPS_UNSUPPORTED``; a hub that predates integer values, ``MALFORMED_REQUEST``)
    """
    if filters.where_in:
        groups = await client.relation_fingerprint_groups(
            datasource_name,
            relation=relation,
            key=key,
            group_by=next(iter(filters.where_in)),
            where=filters.where,
            where_in=filters.where_in,
        )
        return _Reading(row_count=sum(g.row_count for g in groups.values()), compared=groups)
    fingerprint = await client.relation_fingerprint(datasource_name, relation=relation, key=key, where=filters.where)
    return _Reading(row_count=fingerprint.row_count, compared=fingerprint)


def _filtered(filters: _Filters, key: Sequence[str], cursor: tuple[Any, ...] | None) -> tuple[str, list[Any]]:
    """the ``WHERE`` fragment that keeps only the filters' rows, and of them those after ``cursor``.

    The filters' values are bound first, as ``$1..$n``, and the keyset condition is numbered from
    ``$n+1`` as it is built, so each placeholder names its own parameter.

    :param filters: the part read; columns are TRUSTED identifiers
    :ptype filters: _Filters
    :param key: the ordering columns, TRUSTED identifiers
    :ptype key: Sequence[str]
    :param cursor: the last key read, or ``None`` for the first page
    :ptype cursor: tuple[Any, ...] | None
    :return: the fragment (empty when there is nothing to keep out) and its parameters
    :rtype: tuple[str, list[Any]]
    """
    # unquoted, as the relation and key columns in the same statement are (sql_fragments.as_written)
    conditions, values = filters.conditions()
    keyset, params = _keyset_predicate(key, cursor, first=len(values) + 1)
    if conditions and keyset:
        return f" WHERE ({conditions}) AND ({keyset})", [*values, *params]
    if conditions or keyset:
        return f" WHERE {conditions or keyset}", [*values, *params]
    return "", []


def keyset_condition(
    key: Sequence[str], values: Sequence[Any], *, earlier: str, last: str, first: int = 1
) -> tuple[str, list[Any]]:
    """the condition comparing a row's key with ``values`` column by column: the one keyset builder.

    Nested OR rather than a row constructor, for portability across every datasource type the
    platform admits. For key ``(a, b)``, ``earlier=">"`` and ``last=">="`` the shape is::

        (a > $1) OR (a = $2 AND b >= $3)

    Values bind as parameters, so a key value never reaches the SQL as text. Every page read --
    :func:`read_all`'s next page, a partitioned read's page bounds -- builds its keyset here, so a
    rule about the shape reaches all of them at once.

    **``$N``, not ``?``, and the distinction is the whole reason page two executes.** Every driver
    normalises placeholders through
    :func:`threetears.datasources.drivers.sql_fragments.translate_placeholders`, which recognises
    ``$N`` alone -- rewriting it to ``%s``, ``:N`` or ``@pN`` for the engine in front of it. A ``?``
    is not a placeholder to any of them, so it travels to the engine verbatim and the bound values
    arrive with nothing to bind to.

    :param key: the ordering columns, TRUSTED identifiers
    :ptype key: Sequence[str]
    :param values: the key values compared against, one per column
    :ptype values: Sequence[Any]
    :param earlier: the comparison for every column but the last (``>`` after, ``<`` before)
    :ptype earlier: str
    :param last: the comparison for the last column (``>``, ``>=``, ``<``)
    :ptype last: str
    :param first: the first placeholder's number, after any parameters bound before it
    :ptype first: int
    :return: the condition (no ``WHERE``, no outer parentheses) and its parameters, in placeholder order
    :rtype: tuple[str, list[Any]]
    """
    clauses: list[str] = []
    params: list[Any] = []
    for index, column in enumerate(key):
        operator = last if index == len(key) - 1 else earlier
        # numbered in emission order, so the Nth placeholder names the Nth parameter appended
        # just below and the two cannot drift apart
        terms = [f"{prior} = ${first + len(params) + offset}" for offset, prior in enumerate(key[:index])]
        params.extend(values[:index])
        terms.append(f"{column} {operator} ${first + len(params)}")
        params.append(values[index])
        clauses.append(f"({' AND '.join(terms)})")
    return " OR ".join(clauses), params


def _keyset_predicate(key: Sequence[str], cursor: tuple[Any, ...] | None, *, first: int = 1) -> tuple[str, list[Any]]:
    """the condition selecting rows strictly after ``cursor``: :func:`keyset_condition`, every column ``>``.

    Page one hid the placeholder-style failure (see :func:`keyset_condition`) for as long as it
    existed: with no cursor this returns no condition and no parameters, so single-page reads and
    every relation smaller than one page succeed. The failure arms on the day a relation outgrows a
    page.

    :param key: the ordering columns, TRUSTED identifiers
    :ptype key: Sequence[str]
    :param cursor: the last key read, or ``None`` for the first page
    :ptype cursor: tuple[Any, ...] | None
    :param first: the first placeholder's number
    :ptype first: int
    :return: the condition (empty for page one) and its parameters
    :rtype: tuple[str, list[Any]]
    """
    if cursor is None:
        return "", []
    return keyset_condition(key, cursor, earlier=">", last=">", first=first)
