"""a change too large to forward says so, whether its own bytes or its headers take it past the broker's limit.

The client measures the request and refuses it unsent, as a ``RequestError`` caused by a ``PayloadTooLargeError``. Left
so, it would read as the writer being unreachable, and a caller would retry what is refused every time. A change set
over the limit through a real broker is ``test_git_writer_live``'s.
"""

from __future__ import annotations

from datetime import timedelta
from unittest.mock import create_autospec

import pytest

from threetears.core.backends.git import ForwardTooLargeError
from threetears.core.backends.git.envelope import ForwardEnvelope
from threetears.core.backends.git.writer import COMMIT_HANDLER, WriterRole
from threetears.nats import NatsClient
from threetears.nats.errors import PayloadTooLargeError, RequestError

_LIMIT = 1000


async def _nothing() -> None:
    return None


def _role(failure: RequestError) -> WriterRole:
    """a role that is not the writer, whose client fails every request with ``failure``.

    :param failure: what the client raises
    :ptype failure: RequestError
    :return: the role
    :rtype: WriterRole
    """
    nats = create_autospec(NatsClient, instance=True)
    nats.request_raw.side_effect = failure
    envelope = create_autospec(ForwardEnvelope, instance=True)
    envelope.seal.side_effect = lambda _name, payload: payload
    return WriterRole(
        nats,
        lease_key="recipes.main",
        bucket="leases",
        ttl=timedelta(seconds=10),
        renew_every=timedelta(seconds=3),
        takeover=_nothing,
        forward_timeout=timedelta(seconds=5),
        envelope=envelope,
    )


@pytest.mark.parametrize(
    ("size", "says"),
    [
        (_LIMIT - 10, "is 990 bytes, which with the request's headers is over the broker's max_payload of 1000"),
        (_LIMIT + 10, "is 1010 bytes, over the broker's max_payload of 1000"),
    ],
)
async def test_a_request_refused_for_its_size_is_a_forward_too_large(size: int, says: str) -> None:
    failure = RequestError("request failed")
    failure.__cause__ = PayloadTooLargeError(subject="s", size_bytes=size, max_payload=_LIMIT)
    with pytest.raises(ForwardTooLargeError, match=says) as raised:
        await _role(failure).forward(COMMIT_HANDLER, bytes(size))
    assert (raised.value.size, raised.value.limit) == (size, _LIMIT)


async def test_any_other_failed_request_is_left_as_it_was() -> None:
    failure = RequestError("NATS connection closed during request")
    with pytest.raises(RequestError) as raised:
        await _role(failure).forward(COMMIT_HANDLER, b"a small change")
    assert raised.value is failure
