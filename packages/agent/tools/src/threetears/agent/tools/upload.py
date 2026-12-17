"""Upload-side helper: sign a short-lived URL a client uploads one file to, straight into the object store.

A tool that needs a browser (or any client) to send a file too big for NATS -- a video, a CSV -- to the store
calls :func:`presign_upload` from inside its ``execute`` and returns the :class:`UploadTicket`. The bytes go from the
client to the store; they never touch the pod.

The object store and the VERIFIED caller identity both ride on the per-call
:class:`~threetears.agent.tools.call_scope.ToolCallScope`. This helper reads them through
:func:`~threetears.agent.tools.call_scope.current_scope` and builds the key itself, under the verified
``customer_id`` and :data:`~threetears.interfaces.media.PENDING_UPLOADS_CATEGORY`: a caller never supplies, and so never forges, a key.
The URL signs the size, the content type and (when given) the tags, so the store refuses an upload that differs.

:func:`require_own_upload` is the other half: given a key a client hands back ("I uploaded this"), it holds that
the key is one of THIS customer's pending uploads, not an export, not another customer's, not a crafted path.

**An upload is temporary until a tool accepts it.** It has no :class:`~threetears.interfaces.media.ObjectHandle` and is
in no catalog, and its URL can replace it until ``expires_at``. So the accepting tool calls
:func:`require_own_upload`, streams the object through :func:`~threetears.agent.tools.consume.open_object_stream`
into :func:`~threetears.agent.tools.produce.stream_result_to_object_store`, checking the content as it goes, returns
that handle, and deletes the upload. The copy is cataloged like any produced object and no URL can write to it. A tool
that keeps the uploaded key instead loses the file where an orphan sweep covers the bucket. What removes uploads no
tool accepted is the host's: an orphan sweep, or a bucket lifecycle rule on the tag ``tagging`` signs.

Fail-closed -- raising :class:`UploadError` -- when invoked outside a call scope, when the pod was wired with no
object store, when that store cannot sign an upload (an encrypted or filesystem store: an upload straight to the
backend would skip encryption, or there is nothing to sign), or when the context carries no verified customer.
The signed URL is never logged, and never put in an error.
"""

from __future__ import annotations

import re
from dataclasses import dataclass, field
from datetime import UTC, datetime, timedelta
from uuid import UUID, uuid7

from threetears.interfaces.media import PENDING_UPLOADS_CATEGORY, PresignedUploadStore, build_object_key
from threetears.observe import get_logger

from threetears.agent.tools.call_scope import current_scope, no_call_scope_message, owning_scope_label

__all__ = [
    "UploadError",
    "UploadTicket",
    "presign_upload",
    "require_own_upload",
]

_log = get_logger(__name__)

# the key layout (threetears.interfaces.media.keys.build_object_key):
# <customer_id>/<scope>/<category>/<YYYY>/<MM>/<DD>/<object_id>/<filename>
_KEY_PARTS = 8
_CATEGORY_INDEX = 2
_DATE_WIDTHS = (4, 2, 2)

# what build_object_key emits for a sanitized segment and filename; a key holding anything else was not built by it
_SEGMENT = re.compile(r"[a-z0-9-]+")
_FILENAME = re.compile(r"[a-z0-9-]+(\.[a-z0-9-]+)?")

# how much of a client-supplied segment a refusal logs
_CLAIMED_MAX = 64


class UploadError(RuntimeError):
    """A tool could not sign an upload, or was handed a key that is not one of its customer's uploads.

    Carries a structural reason only (no call scope / no object store / a store that cannot sign uploads / no
    verified customer / not an upload of this customer) -- never a URL or key material.
    """


@dataclass(frozen=True)
class UploadTicket:
    """What a client needs to upload one file: where, and exactly what to send.

    :param object_key: the key the upload will land at; the accepting tool passes it to :func:`require_own_upload`
    :ptype object_key: str
    :param url: the presigned PUT URL (a credential until it expires: do not log it; left out of the repr)
    :ptype url: str
    :param headers: the headers the client must send, exactly; the store refuses an upload that differs
        (a browser sets ``Content-Length`` itself from the body and lets no script set it, so it sends the others)
    :ptype headers: dict[str, str]
    :param expires_at: when the URL stops working (timezone-aware UTC); until then it can replace the object. A store
        signing with temporary credentials may stop honouring it sooner
    :ptype expires_at: datetime
    """

    object_key: str
    url: str = field(repr=False)
    headers: dict[str, str]
    expires_at: datetime


def _refusal_reason(key: str, customer_id: UUID) -> str | None:
    """Why ``key`` is not one of ``customer_id``'s pending uploads, or ``None`` when it is.

    Holds the whole layout, not a substring, and each segment to what :func:`build_object_key` can emit: the
    customer prefix, a sanitized scope, the reserved category in its own position, a date, a canonical UUID and a
    sanitized filename. An export's key, another customer's key and a crafted path all have a reason.

    :param key: object key to check (untrusted client text)
    :ptype key: str
    :param customer_id: verified customer
    :ptype customer_id: UUID
    :return: ``other_customer`` / ``not_an_upload`` / ``malformed``, or ``None``
    :rtype: str | None
    """
    parts = key.split("/")
    if parts[0] != str(customer_id):  # convert at border: the object key's customer segment
        return "other_customer"
    if len(parts) != _KEY_PARTS:
        return "malformed"
    if parts[_CATEGORY_INDEX] != PENDING_UPLOADS_CATEGORY:
        return "not_an_upload"
    if not _SEGMENT.fullmatch(parts[1]) or not _FILENAME.fullmatch(parts[7]) or not _is_canonical_uuid(parts[6]):
        return "malformed"
    if any(
        len(part) != width or not part.isascii() or not part.isdigit() for part, width in zip(parts[3:6], _DATE_WIDTHS)
    ):
        return "malformed"
    return None


def _is_canonical_uuid(text: str) -> bool:
    """Whether ``text`` is a UUID in the one spelling ``str(UUID)`` gives.

    :param text: candidate segment
    :ptype text: str
    :return: True for the canonical spelling; a braced, ``urn:`` or unhyphenated one is not
    :rtype: bool
    """
    try:
        return str(UUID(text)) == text
    except ValueError:
        return False


def _verified_customer() -> UUID:
    """The verified customer of the current call, or refuse.

    :return: the customer id
    :rtype: UUID
    :raises UploadError: no call scope, or no verified customer
    """
    scope = current_scope()
    if scope is None:
        raise UploadError(no_call_scope_message("upload helper"))
    if scope.context.customer_id is None:
        raise UploadError("the call context carries no verified customer_id; refusing to handle an untenanted upload")
    return scope.context.customer_id


def require_own_upload(key: str) -> None:
    """Refuse a key that is not one of the verified customer's uploads.

    :param key: object key a client handed back
    :ptype key: str
    :return: nothing
    :rtype: None
    :raises UploadError: no call scope / no verified customer, or the key is not one of this customer's uploads
    """
    customer_id = _verified_customer()
    reason = _refusal_reason(key, customer_id)
    if reason is not None:
        # the caller answers one refusal for every cause, so the cause is logged here, as consume does for a read.
        # never the whole key: it is untrusted text and may embed another customer's context.
        details = {"verified_customer_id": str(customer_id), "reason": reason}  # convert at border: security log
        if reason == "other_customer":
            details["claimed_prefix"] = key.split("/", 1)[0][:_CLAIMED_MAX]
        _log.warning("refusing a key that is not this customer's upload", extra={"extra_data": details})
        raise UploadError("the object key is not one of the verified customer's uploads")


async def presign_upload(
    *,
    filename: str,
    content_type: str,
    size_bytes: int,
    expires_in: int = 300,
    tagging: str | None = None,
) -> UploadTicket:
    """Sign a URL the client uploads a file to, under the verified customer.

    :param filename: the client's filename, kept (sanitized) as the key's last segment
    :ptype filename: str
    :param content_type: the one MIME type the upload may carry
    :ptype content_type: str
    :param size_bytes: the exact byte length the upload must have; at least 1, at most what the store takes in one PUT
    :ptype size_bytes: int
    :param expires_in: URL validity in seconds; at least 1, at most what the store signs for
    :ptype expires_in: int
    :param tagging: URL-encoded object tags the upload must send (``a=b&c=d``), or ``None``
    :ptype tagging: str | None
    :return: the key, URL, required headers and expiry
    :rtype: UploadTicket
    :raises UploadError: no call scope / no object store / a store that cannot sign uploads / no verified customer
    :raises ValueError: ``size_bytes`` or ``expires_in`` outside what the store accepts
    """
    scope = current_scope()
    if scope is None:
        raise UploadError(no_call_scope_message("presign_upload"))
    store = scope.object_store
    if store is None:
        raise UploadError(
            "the current call scope carries no object store; the tool pod was "
            "not wired with one (no object store configured)"
        )
    if not isinstance(store, PresignedUploadStore):
        raise UploadError("the pod's object store cannot sign uploads; refusing to hand out an upload")
    customer_id = scope.context.customer_id
    if customer_id is None:
        raise UploadError("the call context carries no verified customer_id; refusing to sign an untenanted upload")
    label = owning_scope_label(scope.context)
    if label is None:
        raise UploadError(
            "cannot scope an upload: the call context carries no engagement, conversation, or agent identifier"
        )
    now = datetime.now(UTC)
    object_id = uuid7()
    key = build_object_key(
        customer_id=customer_id,
        scope=label,
        category=PENDING_UPLOADS_CATEGORY,
        object_id=object_id,
        created=now,
        filename=filename,
    )
    url = await store.presigned_put_url(
        key, content_type=content_type, size_bytes=size_bytes, expires_in=expires_in, tagging=tagging
    )
    headers = {"Content-Type": content_type, "Content-Length": str(size_bytes)}
    if tagging is not None:
        headers["x-amz-tagging"] = tagging
    _log.info(
        "signed client upload",
        extra={
            "extra_data": {
                # object_id is the safe handle; neither the key nor the URL is logged.
                "object_id": str(object_id),  # convert at border: upload log extra_data field
                "content_type": content_type,
                "size_bytes": size_bytes,
            }
        },
    )
    return UploadTicket(object_key=key, url=url, headers=headers, expires_at=now + timedelta(seconds=expires_in))
