"""the shipped KV double can stand for a pod's grant on a shared bucket, so a key the code forgot to scope fails a test.

WHY (2026-12-09): 3tears' file-set code read a failed cut's record at a key with no owner scope. A pod's grant on the
shared leases bucket covers only ``<scope>.>`` (``subject_permissions.kv_owner_keys``), so on the real pod every such
read was refused and ran out the call's deadline, while every test passed it: the double checked no grant. Given
``granted_key_scope``, the double refuses what the broker refuses, at once, with the error the real call raises after
its deadline (a plain ``KvError``: a permissions violation is never answered).
"""

from __future__ import annotations

from collections.abc import Awaitable, Callable

import pytest

from threetears.core.testing.kv import FakeKvBucket
from threetears.nats import KvError

_SCOPE = "tp-pod-a"


def _every_keyed_operation(bucket: FakeKvBucket, key: str) -> dict[str, Callable[[], Awaitable[object]]]:
    """one call of each async bucket operation that names a key or prefix, by name."""
    return {
        "create": lambda: bucket.create(key=key, value=b"v"),
        "get": lambda: bucket.get(key=key),
        "get_entry": lambda: bucket.get_entry(key=key),
        "get_latest": lambda: bucket.get_latest(key=key),
        "get_latest_many": lambda: bucket.get_latest_many(keys=[key]),
        "update": lambda: bucket.update(key=key, value=b"v", revision=0),
        "delete": lambda: bucket.delete(key=key),
        "put": lambda: bucket.put(key=key, value=b"v"),
        "list_keys": lambda: bucket.list_keys(prefix=f"{key}."),
        "watch_key": lambda: anext(bucket.watch_key(key=key)),
        "watch_prefix": lambda: anext(bucket.watch_prefix(prefix=f"{key}.")),
    }


_OPERATIONS = (
    "create",
    "get",
    "get_entry",
    "get_latest",
    "get_latest_many",
    "update",
    "delete",
    "put",
    "list_keys",
    "watch_key",
    "watch_prefix",
)


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", _OPERATIONS)
async def test_every_operation_outside_the_scope_is_refused_as_the_broker_refuses_it(operation: str) -> None:
    """Flips if any keyed operation reaches a key outside the grant: the real pod's call is refused there."""
    bucket = FakeKvBucket("leases", granted_key_scope=_SCOPE)
    await bucket.put(key=f"{_SCOPE}.file_set_failed.s.VA", value=b"kept")

    with pytest.raises(KvError) as raised:
        await _every_keyed_operation(bucket, "file_set_failed.s.VA")[operation]()

    assert type(raised.value) is KvError, "the real call raises a plain KvError once its deadline passes"
    assert raised.value.server_error_code is None, "a refused request is never answered: no server code"
    assert f"{_SCOPE}.>" in str(raised.value)
    assert bucket.refused_keys[-1].startswith("file_set_failed.s.VA")
    assert bucket.keys() == (f"{_SCOPE}.file_set_failed.s.VA",), "a refused operation touched the bucket"


@pytest.mark.asyncio
async def test_a_key_that_only_starts_with_the_scopes_letters_is_refused() -> None:
    """Flips if the grant is matched as a bare string prefix: ``<scope>.>`` covers ``<scope>.`` keys only."""
    bucket = FakeKvBucket("leases", granted_key_scope=_SCOPE)

    with pytest.raises(KvError):
        await bucket.get(key=f"{_SCOPE}x.k")
    with pytest.raises(KvError):
        await bucket.get(key=_SCOPE)
    with pytest.raises(KvError):
        await bucket.list_keys()


@pytest.mark.asyncio
@pytest.mark.parametrize("operation", _OPERATIONS)
async def test_every_operation_inside_the_scope_runs_as_on_an_ungranted_bucket(operation: str) -> None:
    """Flips if the grant refuses a key the pod's grant covers."""
    bucket = FakeKvBucket("leases", granted_key_scope=_SCOPE)
    await bucket.put(key=f"{_SCOPE}.k.a", value=b"v")

    await _every_keyed_operation(bucket, f"{_SCOPE}.k.a")[operation]()

    assert bucket.refused_keys == ()


@pytest.mark.asyncio
async def test_the_default_grants_every_key() -> None:
    """Flips if a bucket made without a scope refuses anything: existing users are unchanged."""
    bucket = FakeKvBucket("leases")

    assert await bucket.create(key="file_set_failed.s.VA", value=b"v") == 1
    assert await bucket.get(key="file_set_failed.s.VA") == b"v"
    assert await bucket.list_keys() == ["file_set_failed.s.VA"]
    assert bucket.granted_key_scope is None and bucket.refused_keys == ()


@pytest.mark.parametrize("scope", ["", "a.b", "a*", "a>", "a b"])
def test_a_scope_that_is_not_one_literal_token_is_refused(scope: str) -> None:
    """Flips if a scope no grant can name is taken: the grant is ``<one token>.>``."""
    with pytest.raises(ValueError, match="one literal subject token"):
        FakeKvBucket("leases", granted_key_scope=scope)
