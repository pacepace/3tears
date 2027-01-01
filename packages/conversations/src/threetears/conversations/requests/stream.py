"""
the stream channel's HTTP door: an authenticated agent follows its own deliveries and notices as a
server-sent event stream, and marks one read.

``stream_app`` is a plain ASGI application (no web framework needed), mounted wherever the app keeps its API::

    app.mount("/api/v1/requests/stream", stream_app(channel=channel, sender=sender, broker=broker,
                                                    authenticate=my_key_check))

- ``GET <mount>`` opens the stream (``text/event-stream``) and sends the caller's waiting deliveries, in the order
  they were recorded and one at a time within a conversation. Each delivery is an ``event: delivery`` and each
  notice an ``event: notice`` (``data:`` the JSON body, ``delivery.delivery_body`` / ``notice_body``); an idle
  stream gets a ``: keep-alive`` comment every heartbeat. A caller that sends ``X-Confirm-Receipt: yes`` says when
  it has each delivery; one that does not has each marked ``sent`` as it is pushed.
- ``POST <mount>/received`` with ``{"delivery_id": "...", "handover": 1}``, both as the event gave them, says the
  caller has it: 200, and again 200 when it is said twice; 409 when it was handed over
  again since. A delivery not confirmed in 30 seconds is sent again, so a caller drops one it already has, and
  confirms it. Any process may take the confirmation.
- ``POST <mount>/read`` with ``{"request_id": "..."}`` marks that delivery read; for a stored notice, which
  names the request it is about, that is its ``delivery_id``.

``authenticate`` is the app's own check of the caller's headers: it returns the tenant and the caller's
address (``agent:<id>``), or ``None`` (401). The key never reaches this module's logs.
"""

from __future__ import annotations

import asyncio
import json
from collections.abc import Awaitable, Callable, Mapping
from typing import TYPE_CHECKING, Any, Final
from uuid import UUID

from threetears.conversations.requests.model import Address
from threetears.observe import cancel_and_wait, get_logger

if TYPE_CHECKING:
    from threetears.conversations.requests.broker import RequestBroker
    from threetears.conversations.requests.delivery import DeliverySender, StreamChannel

__all__ = ["Authenticate", "stream_app"]

log = get_logger(__name__)

#: the app's check of a caller's headers (lower-cased names): (tenant, the caller's address), or ``None``
Authenticate = Callable[[Mapping[str, str]], Awaitable[tuple[UUID, Address] | None]]

#: the header a caller opens the stream with when it confirms each delivery (``yes``)
CONFIRM_HEADER: Final = "x-confirm-receipt"

ASGIApp = Callable[
    [dict[str, Any], Callable[[], Awaitable[dict[str, Any]]], Callable[[dict[str, Any]], Awaitable[None]]],
    Awaitable[None],
]


def _sse_frame(event: str | None, data: Any) -> bytes:
    """
    one server-sent event: ``event: <name>`` and ``data:`` lines (the JSON body), or a keep-alive comment.

    :param event: the event name, or ``None`` for a keep-alive
    :ptype event: str | None
    :param data: the body
    :ptype data: Any
    :return: the frame
    :rtype: bytes
    """
    if event is None:
        return b": keep-alive\n\n"
    text = json.dumps(data, ensure_ascii=False, default=str)
    return (f"event: {event}\n" + "".join(f"data: {line}\n" for line in text.split("\n")) + "\n").encode()


async def _reply(send: Callable[[dict[str, Any]], Awaitable[None]], status: int, body: Any) -> None:
    data = json.dumps(body).encode()
    await send(
        {
            "type": "http.response.start",
            "status": status,
            "headers": [(b"content-type", b"application/json"), (b"content-length", str(len(data)).encode())],
        }
    )
    await send({"type": "http.response.body", "body": data})


async def _body(receive: Callable[[], Awaitable[dict[str, Any]]]) -> bytes:
    chunks = []
    while True:
        message = await receive()
        chunks.append(message.get("body", b""))
        if not message.get("more_body"):
            return b"".join(chunks)


def stream_app(
    *,
    channel: StreamChannel,
    sender: DeliverySender,
    broker: RequestBroker,
    authenticate: Authenticate,
) -> ASGIApp:
    """
    the stream channel's ASGI application (see the module docstring).

    :param channel: the stream channel the sender routes agents to
    :ptype channel: StreamChannel
    :param sender: the sender (an open stream has it hand over the caller's waiting deliveries)
    :ptype sender: DeliverySender
    :param broker: the broker (a read is recorded through it)
    :ptype broker: RequestBroker
    :param authenticate: the app's check of the caller
    :ptype authenticate: Authenticate
    :return: the application
    :rtype: ASGIApp
    """

    async def app(
        scope: dict[str, Any],
        receive: Callable[[], Awaitable[dict[str, Any]]],
        send: Callable[[dict[str, Any]], Awaitable[None]],
    ) -> None:
        if scope.get("type") != "http":
            return
        headers = {k.decode("latin-1").lower(): v.decode("latin-1") for k, v in scope.get("headers") or []}
        who = await authenticate(headers)
        if who is None:
            await _reply(send, 401, {"detail": "a key for an agent is needed"})
            return
        tenant, address = who
        tail = str(scope.get("path", "")).rstrip("/").rsplit("/", 1)[-1]
        method = scope.get("method", "GET")
        if method == "POST" and tail == "read":
            try:
                request_id = UUID(str(json.loads(await _body(receive) or b"{}").get("request_id")))
            except ValueError, AttributeError:
                await _reply(send, 422, {"detail": 'the body is {"request_id": "<uuid>"}'})
                return
            row = await broker.mark_read(tenant, request_id, address)
            await _reply(
                send,
                200 if row is not None else 404,
                {"status": row.status.value} if row is not None else {"detail": "no delivery sent to you"},
            )
            return
        if method == "POST" and tail == "received":
            try:
                said = json.loads(await _body(receive) or b"{}")
                delivery_id, handover = UUID(str(said.get("delivery_id"))), int(said.get("handover"))
            except ValueError, AttributeError, TypeError, OverflowError:
                await _reply(send, 422, {"detail": 'the body is {"delivery_id": "<uuid>", "handover": <number>}'})
                return
            row = await broker.confirm_delivery(tenant, delivery_id, address, handover=handover, channel=channel.name)
            if row is None:
                log.info(
                    "a confirmation named no hand-over now waiting for one",
                    extra={"request_id": str(delivery_id), "recipient": str(address), "handover": handover},
                )
            channel.wake(address)  # the next in its conversation may go
            await _reply(
                send,
                200 if row is not None else 409,
                {"status": row.status.value} if row is not None else {"detail": "not your hand-over, or not any more"},
            )
            return
        if method != "GET":
            await _reply(
                send, 405, {"detail": "GET follows the stream; POST .../received and .../read say how far one got"}
            )
            return
        await send(
            {
                "type": "http.response.start",
                "status": 200,
                "headers": [
                    (b"content-type", b"text/event-stream"),
                    (b"cache-control", b"no-cache"),
                    (b"x-accel-buffering", b"no"),
                ],
            }
        )
        await send({"type": "http.response.body", "body": b": open\n\n", "more_body": True})
        log.info("request stream opened", extra={"address": str(address)})

        async def pump() -> None:
            confirms = headers.get(CONFIRM_HEADER, "").strip().lower() == "yes"
            events = channel.follow(
                address, look=lambda: sender.sweep(recipient=address), confirms=confirms, customer_id=tenant
            )
            async for body in events:
                frame = _sse_frame(None if body is None else str(body.get("type", "message")), body)
                await send({"type": "http.response.body", "body": frame, "more_body": True})

        task = asyncio.create_task(pump())
        try:
            while not task.done():  # the stream runs until the client goes away
                message = await receive()
                if message.get("type") == "http.disconnect":
                    break
        finally:
            await cancel_and_wait(task)
            log.info("request stream closed", extra={"address": str(address)})

    return app
