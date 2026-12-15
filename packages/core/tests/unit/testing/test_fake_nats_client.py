"""the shipped NATS double's pub/sub surface, which consumers write their listener tests against.

A double that cannot express one listener stopping while another keeps running makes those tests
pass or fail for reasons unrelated to the code under test -- and the platform depends on exactly
that shape: two L2-live registries in one process subscribe and stop independently, while two
listeners on ONE registry is the thing that is forbidden.
"""

from __future__ import annotations

import inspect
from datetime import UTC, datetime, timedelta

import pytest
from pydantic import BaseModel

from threetears.core.testing.kv import FakeKvBucket, FakeNatsClient
from threetears.nats.errors import KvBucketNotFoundError, KvConfigMismatch, KvError
from threetears.nats.kv import KvDeclaring


class _Message(BaseModel):
    """a typed envelope, as every subject on this bus carries."""

    value: str


class _Subject:
    """a subject object, which the real client takes rather than a bare string."""

    def __init__(self, path: str) -> None:
        self.path = path

    def __str__(self) -> str:
        return self.path


@pytest.mark.asyncio
async def test_a_published_message_reaches_every_subscriber_on_its_subject() -> None:
    client = FakeNatsClient()
    seen: list[str] = []
    await client.subscribe_typed(subject=_Subject("a"), cb=lambda m: _record(seen, m), message_type=_Message)
    await client.publish(subject=_Subject("a"), message=_Message(value="one"))
    assert seen == ["one"]
    assert [m.value for m in client.published] == ["one"]


@pytest.mark.asyncio
async def test_a_message_does_not_reach_another_subject() -> None:
    client = FakeNatsClient()
    seen: list[str] = []
    await client.subscribe_typed(subject=_Subject("a"), cb=lambda m: _record(seen, m), message_type=_Message)
    await client.publish(subject=_Subject("b"), message=_Message(value="one"))
    assert seen == []


@pytest.mark.asyncio
async def test_unsubscribing_one_listener_leaves_the_other_running() -> None:
    # the property the fake exists to express. Clearing every subscriber made this test pass
    # whatever the code under test did.
    client = FakeNatsClient()
    first: list[str] = []
    second: list[str] = []
    handle = await client.subscribe_typed(subject=_Subject("a"), cb=lambda m: _record(first, m), message_type=_Message)
    await client.subscribe_typed(subject=_Subject("a"), cb=lambda m: _record(second, m), message_type=_Message)

    await client.unsubscribe(handle)
    await client.publish(subject=_Subject("a"), message=_Message(value="after"))

    assert first == [], "the unsubscribed listener still received a message"
    assert second == ["after"], "unsubscribing one listener stopped the other"


@pytest.mark.asyncio
async def test_unsubscribing_twice_leaves_the_rest_alone() -> None:
    client = FakeNatsClient()
    seen: list[str] = []
    handle = await client.subscribe_typed(subject=_Subject("a"), cb=lambda m: _record(seen, m), message_type=_Message)
    other = await client.subscribe_typed(subject=_Subject("a"), cb=lambda m: _record(seen, m), message_type=_Message)
    await client.unsubscribe(handle)
    await client.unsubscribe(handle)  # a stale handle
    await client.publish(subject=_Subject("a"), message=_Message(value="after"))
    assert seen == ["after"], "a repeated unsubscribe took another listener with it"
    await client.unsubscribe(other)
    await client.publish(subject=_Subject("a"), message=_Message(value="later"))
    assert seen == ["after"]


@pytest.mark.asyncio
async def test_a_foreign_handle_unsubscribes_nothing() -> None:
    # the silent early return, asserted: a handle from somewhere else must not look successful
    # while quietly leaving -- or removing -- a listener.
    client = FakeNatsClient()
    seen: list[str] = []
    await client.subscribe_typed(subject=_Subject("a"), cb=lambda m: _record(seen, m), message_type=_Message)
    await client.unsubscribe(object())
    await client.publish(subject=_Subject("a"), message=_Message(value="still here"))
    assert seen == ["still here"], "a foreign handle removed a live listener"


async def _record(sink: list[str], message: _Message) -> None:
    """collect a delivered message's value.

    :param sink: where to record it
    :ptype sink: list[str]
    :param message: the delivered envelope
    :ptype message: _Message
    :return: nothing
    :rtype: None
    """
    sink.append(message.value)


@pytest.mark.asyncio
async def test_bucket_age_makes_an_established_bucket() -> None:
    """The affordance every verifier test needs, and the reason it exists.

    `ReplayGuard` refuses an artifact issued before its bucket was created plus the verifier's
    tolerance. A fake bucket created at the instant a test mints its artifact is inside that
    window by construction, so the obvious test of replay semantics fails with a replay refusal
    that has nothing to do with replay -- the same trap the first real call after a broker
    restart hits.
    """
    aged = FakeNatsClient(bucket_age=timedelta(hours=1))
    bucket = await aged.kv_bucket(name="nonces")
    age = datetime.now(UTC) - await bucket.date_created()
    assert age >= timedelta(minutes=59), "bucket_age did not push the creation time back"


@pytest.mark.asyncio
async def test_without_bucket_age_a_bucket_is_brand_new() -> None:
    # the default must stay the real client's behaviour, or a watermark test written against
    # the fake would silently stop exercising the refusal it exists for.
    client = FakeNatsClient()
    bucket = await client.kv_bucket(name="nonces")
    age = datetime.now(UTC) - await bucket.date_created()
    assert age < timedelta(seconds=5), "a fresh bucket should report roughly now"


def test_a_negative_bucket_age_is_refused() -> None:
    # a bucket created in the future would make the watermark refuse everything, which reads as
    # a guard defect rather than as a mis-built double.
    with pytest.raises(ValueError, match="bucket_age"):
        FakeNatsClient(bucket_age=timedelta(seconds=-1))


@pytest.mark.asyncio
async def test_a_vanished_bucket_is_recreated_by_its_next_operation() -> None:
    # the real wrapper's self-heal: a bucket a broker restart lost is recreated by whatever
    # operation next reaches it, empty, with that operation's moment as its creation time.
    client = FakeNatsClient(bucket_age=timedelta(hours=1))
    bucket = await client.kv_bucket(name="nonces")
    await bucket.put(key="k", value=b"v")
    bucket.vanish()
    assert bucket.keys() == ()

    assert await bucket.get(key="k") is None
    age = datetime.now(UTC) - await bucket.date_created()
    assert age < timedelta(seconds=5), "the next operation should have recreated the bucket now"


@pytest.mark.asyncio
async def test_a_wiped_bucket_restarts_its_revisions_at_one() -> None:
    # a recreated stream starts its sequence again, and the revision IS the sequence. A double that
    # kept counting would hide every consumer that orders writes by revision alone and so refuses
    # every write after a broker restart.
    client = FakeNatsClient()
    bucket = await client.kv_bucket(name="collections")
    for n in range(3):
        await bucket.put(key=f"k{n}", value=b"v")
    bucket.wipe()
    assert await bucket.create(key="k0", value=b"v") == 1


@pytest.mark.asyncio
async def test_a_delete_leaves_a_marker_whose_revision_fences_a_later_write() -> None:
    # a real delete publishes a marker with its own revision. A write expecting the revision the
    # writer saw before the delete must lose; one expecting the marker's must land; and a create
    # lands over a marker, which is exactly why a create cannot fence a seed.
    client = FakeNatsClient()
    bucket = await client.kv_bucket(name="collections")
    assert await bucket.get_latest(key="k") == (None, 0)
    written = await bucket.put(key="k", value=b"v")
    assert await bucket.get_latest(key="k") == (b"v", written)
    await bucket.delete(key="k")
    assert await bucket.get_entry(key="k") is None
    _, marker = await bucket.get_latest(key="k")
    assert marker > written
    assert await bucket.update(key="k", value=b"stale", revision=written) is None
    assert await bucket.update(key="k", value=b"seed", revision=0) is None, "revision 0 expects no message at all"
    assert await bucket.update(key="k", value=b"seed", revision=marker) is not None


@pytest.mark.asyncio
async def test_an_update_at_revision_zero_lands_only_on_a_key_with_no_message() -> None:
    client = FakeNatsClient()
    bucket = await client.kv_bucket(name="collections")
    assert await bucket.update(key="fresh", value=b"v", revision=0) is not None
    assert await bucket.update(key="fresh", value=b"v2", revision=0) is None


@pytest.mark.asyncio
async def test_a_vanished_bucket_restarts_its_revisions_at_one() -> None:
    client = FakeNatsClient()
    bucket = await client.kv_bucket(name="collections")
    for n in range(3):
        await bucket.put(key=f"k{n}", value=b"v")
    bucket.vanish()
    assert await bucket.put(key="k0", value=b"v") == 1


@pytest.mark.asyncio
async def test_reconnect_runs_every_hook_in_order_past_a_failing_one() -> None:
    client = FakeNatsClient()
    ran: list[str] = []

    async def _first() -> None:
        ran.append("first")

    async def _failing() -> None:
        ran.append("failing")
        raise RuntimeError("hook failed")

    async def _last() -> None:
        ran.append("last")

    for hook in (_first, _failing, _last):
        client.add_reconnect_callback(hook)
    await client.reconnect()
    assert ran == ["first", "failing", "last"]


@pytest.mark.asyncio
async def test_the_double_declares_as_well_as_opens() -> None:
    # a consumer that declares its bucket takes a KvDeclaring, and the shipped double has to
    # satisfy that by construction, or every such consumer's test needs a double of its own.
    client = FakeNatsClient()
    assert isinstance(client, KvDeclaring)
    bucket = await client.ensure_kv_bucket(name="versions", ttl=timedelta(minutes=5), direct=True)
    assert (bucket.storage, bucket.direct, bucket.ttl) == ("memory", True, timedelta(minutes=5))
    assert await client.kv_bucket(name="versions") is bucket, "a declaration and a later open share one handle"


@pytest.mark.asyncio
async def test_a_declaration_reconciles_a_bucket_somebody_opened_first() -> None:
    # the real declaration updates the live stream in place; entries stay.
    client = FakeNatsClient()
    opened = await client.kv_bucket(name="versions")
    await opened.put(key="k", value=b"v")
    declared = await client.ensure_kv_bucket(name="versions", direct=True)
    assert declared is opened
    assert declared.direct is True
    assert await declared.get(key="k") == b"v"


@pytest.mark.asyncio
async def test_a_declaration_keeps_a_live_buckets_expiry_unless_it_owns_the_bucket() -> None:
    # the real declaration reconciles max_age only for a declarer that owns the bucket's expiry.
    client = FakeNatsClient()
    await client.kv_bucket(name="ratelimits", ttl=timedelta(seconds=300))

    kept = await client.ensure_kv_bucket(name="ratelimits", ttl=None)
    assert kept.ttl == timedelta(seconds=300)

    owned = await client.ensure_kv_bucket(name="ratelimits", ttl=None, owns_bucket=True)
    assert owned is kept
    assert owned.ttl is None


@pytest.mark.asyncio
async def test_a_bind_only_declaration_cannot_own_the_bucket() -> None:
    client = FakeNatsClient(declared_buckets=["ratelimits"])
    with pytest.raises(ValueError, match="owns_bucket"):
        await client.ensure_kv_bucket(name="ratelimits", create_if_missing=False, owns_bucket=True)


@pytest.mark.asyncio
async def test_dropping_file_storage_needs_ownership() -> None:
    client = FakeNatsClient()
    with pytest.raises(ValueError, match="drop_file_storage=True needs owns_bucket=True"):
        await client.ensure_kv_bucket(name="nonces", drop_file_storage=True)


@pytest.mark.asyncio
async def test_a_file_bucket_cannot_be_owned() -> None:
    client = FakeNatsClient()
    with pytest.raises(ValueError, match="storage='memory'"):
        await client.ensure_kv_bucket(name="durable", storage="file", owns_bucket=True)


@pytest.mark.asyncio
async def test_an_owner_recreates_a_bucket_on_another_storage_empty() -> None:
    # the real owner deletes and recreates a stream whose storage differs; a non-owner leaves it.
    client = FakeNatsClient()
    opened = await client.kv_bucket(name="nonces", storage="file", ttl=timedelta(seconds=60))
    await opened.put(key="k", value=b"v")

    kept = await client.ensure_kv_bucket(name="nonces", ttl=None)
    assert (kept.storage, kept.ttl) == ("file", timedelta(seconds=60))
    assert await kept.get(key="k") == b"v"

    with pytest.raises(KvConfigMismatch, match="drop_file_storage"):
        await client.ensure_kv_bucket(name="nonces", ttl=None, owns_bucket=True)
    assert (opened.storage, opened.ttl) == ("file", timedelta(seconds=60)), "a refused owner changed the bucket"
    assert await opened.get(key="k") == b"v", "a refused owner dropped the entries"

    owned = await client.ensure_kv_bucket(name="nonces", ttl=None, owns_bucket=True, drop_file_storage=True)
    assert owned is opened
    assert (owned.storage, owned.ttl) == ("memory", None)
    assert await owned.get(key="k") is None, "a recreate drops the entries"


@pytest.mark.asyncio
async def test_a_bind_only_declaration_of_an_absent_bucket_raises() -> None:
    client = FakeNatsClient()
    with pytest.raises(KvBucketNotFoundError, match="versions") as caught:
        await client.ensure_kv_bucket(name="versions", create_if_missing=False)
    assert caught.value.bucket == "versions"


@pytest.mark.asyncio
async def test_a_bind_only_open_of_an_absent_bucket_raises_what_the_real_client_raises() -> None:
    # the real client raises KvBucketNotFoundError, which is a KvError: code that degrades on
    # KvError must see the same thing over the double, not a KeyError that escapes its catch.
    client = FakeNatsClient()
    with pytest.raises(KvBucketNotFoundError, match="versions") as caught:
        await client.kv_bucket(name="versions", create_if_missing=False)
    assert isinstance(caught.value, KvError)
    assert caught.value.bucket == "versions"


@pytest.mark.asyncio
async def test_a_bind_only_declaration_of_a_vanished_bucket_raises() -> None:
    # a declaration never reads the client's cache; it asks the broker, which no longer has it.
    client = FakeNatsClient(declared_buckets=["hub-owned"])
    bucket = await client.kv_bucket(name="hub-owned", create_if_missing=False)
    bucket.vanish()
    with pytest.raises(KvBucketNotFoundError, match="hub-owned"):
        await client.ensure_kv_bucket(name="hub-owned", create_if_missing=False)


@pytest.mark.asyncio
async def test_a_bind_only_handle_on_a_vanished_bucket_raises_rather_than_recreating_it() -> None:
    # the real bind-only handle re-binds, finds nothing, and raises once its wait for the declarer
    # is spent: only the declarer may create the bucket. The double heals only a handle that may.
    client = FakeNatsClient(declared_buckets=["hub-owned"])
    bucket = await client.kv_bucket(name="hub-owned", create_if_missing=False)
    await bucket.put(key="k", value=b"v")
    bucket.vanish()

    with pytest.raises(KvBucketNotFoundError, match="hub-owned"):
        await bucket.get(key="k")
    assert not client.bucket_exists("hub-owned"), "a bind-only handle must not have created the bucket"


@pytest.mark.asyncio
async def test_a_declaration_brings_a_vanished_bucket_back_for_its_binders() -> None:
    client = FakeNatsClient(declared_buckets=["hub-owned"])
    bound = await client.kv_bucket(name="hub-owned", create_if_missing=False)
    await bound.put(key="k", value=b"old")
    await bound.put(key="k", value=b"older")
    bound.vanish()
    await client.ensure_kv_bucket(name="hub-owned")  # the declarer is back

    assert client.bucket_exists("hub-owned")
    assert await bound.put(key="k", value=b"v") == 1, "the redeclared bucket starts its revisions again"


@pytest.mark.asyncio
async def test_only_a_declaration_that_may_create_is_remembered_whatever_its_storage() -> None:
    # the real client remembers exactly these and creates them again after every reconnect: a
    # restart can lose file storage as well as memory (on Kubernetes the volume goes with the pod).
    # an ordinary open and a bind-only declaration are never remembered.
    client = FakeNatsClient(declared_buckets=["hub-owned"])
    await client.ensure_kv_bucket(name="declared")
    await client.ensure_kv_bucket(name="durable", storage="file")
    await client.ensure_kv_bucket(name="hub-owned", create_if_missing=False)
    await client.kv_bucket(name="opened")
    assert client.remembered_declarations == frozenset({"declared", "durable"})


@pytest.mark.asyncio
async def test_a_file_declaration_comes_back_empty_after_a_restart_that_lost_its_storage() -> None:
    client = FakeNatsClient()
    durable = await client.ensure_kv_bucket(name="durable", storage="file")
    await durable.put(key="k", value=b"v")
    seen_by_hook: list[bool] = []

    async def _hook() -> None:
        seen_by_hook.append(client.bucket_exists("durable"))

    client.add_reconnect_callback(_hook)
    await client.restart_broker()

    assert seen_by_hook == [True]
    assert durable.keys() == ()
    assert durable.storage == "file"


@pytest.mark.asyncio
async def test_a_broker_restart_puts_back_only_what_this_client_declared() -> None:
    # the real restart: every memory bucket loses its entries; the client re-creates each one it
    # declared before any reconnect hook runs; anything else is gone until an operation heals it.
    client = FakeNatsClient()
    declared = await client.ensure_kv_bucket(name="declared")
    opened = await client.kv_bucket(name="opened")
    await declared.put(key="k", value=b"v")
    await opened.put(key="k", value=b"v")
    seen_by_hook: list[tuple[bool, bool]] = []

    async def _hook() -> None:
        seen_by_hook.append((client.bucket_exists("declared"), client.bucket_exists("opened")))

    client.add_reconnect_callback(_hook)
    await client.restart_broker()

    assert seen_by_hook == [(True, False)]
    assert declared.keys() == ()
    assert await opened.get(key="k") is None
    assert client.bucket_exists("opened"), "an operation through a handle heals a vanished bucket"


@pytest.mark.asyncio
async def test_a_broker_restart_runs_a_declarations_refill_with_its_bucket_before_the_hooks() -> None:
    # the real client creates the declared bucket again, empty, and owes its declarer the refill;
    # the fake runs it in line, ahead of the reconnect hooks, as the real restoration is registered first.
    client = FakeNatsClient()
    memory = {"tool-a": b"a", "tool-b": b"b"}
    order: list[str] = []

    async def _write_back(bucket: FakeKvBucket) -> None:
        order.append("refill")
        for key, value in memory.items():
            await bucket.put(key=key, value=value)

    async def _hook() -> None:
        order.append("hook")

    catalog = await client.ensure_kv_bucket(
        name="tool_catalog", storage="file", prefix_namespace=False, on_restored=_write_back
    )
    client.add_reconnect_callback(_hook)
    assert order == [], "the declaration itself owes no refill"

    await client.restart_broker()

    assert order == ["refill", "hook"]
    assert sorted(catalog.keys()) == ["tool-a", "tool-b"]
    assert not client.refill_owed("tool_catalog")


@pytest.mark.asyncio
async def test_a_refill_that_raises_stays_owed_until_one_returns() -> None:
    client = FakeNatsClient()
    attempts: list[int] = []

    async def _write_back(bucket: FakeKvBucket) -> None:
        attempts.append(len(attempts))
        if len(attempts) == 1:
            raise RuntimeError("nats: connection closed")
        await bucket.put(key="k", value=b"v")

    bucket = await client.ensure_kv_bucket(name="catalog", on_restored=_write_back)
    await client.restart_broker()
    assert client.refill_owed("catalog")
    assert bucket.keys() == ()

    await client.reconnect()

    assert attempts == [0, 1]
    assert not client.refill_owed("catalog")
    assert bucket.keys() == ("k",)


@pytest.mark.asyncio
async def test_keys_are_listed_in_stream_order_as_the_real_bucket_lists_them() -> None:
    """Flips if the fake lists its keys in any order but the real bucket's: by the revision of each key's latest
    message (``NatsKvBucket.list_keys``: the stream's subjects, each read by its latest message, sorted by sequence),
    so a key written again moves to the end, one deleted is gone, and one put back after its deletion is last. The
    fake's maps have no order of their own (a hash trie, 0.96.6)."""
    bucket = FakeKvBucket("orders")
    for key in ("c", "a", "b", "d", "e"):
        await bucket.put(key=key, value=b"1")
    await bucket.put(key="c", value=b"2")
    await bucket.delete(key="b")
    await bucket.put(key="d", value=b"2")
    await bucket.delete(key="e")
    await bucket.put(key="e", value=b"2")

    assert bucket.keys() == ("a", "c", "d", "e")
    assert await bucket.list_keys() == ["a", "c", "d", "e"]
    many = [f"k{each:05d}" for each in range(500)]
    for key in reversed(many):
        await bucket.put(key=key, value=b"1")
    assert await bucket.list_keys(prefix="k") == list(reversed(many))


@pytest.mark.asyncio
async def test_a_redeclaration_without_a_refill_gives_it_up() -> None:
    client = FakeNatsClient()
    ran: list[str] = []

    async def _write_back(bucket: FakeKvBucket) -> None:
        del bucket
        ran.append("refill")

    await client.ensure_kv_bucket(name="catalog", on_restored=_write_back)
    await client.ensure_kv_bucket(name="catalog")
    await client.restart_broker()

    assert ran == []
    assert not client.refill_owed("catalog")


@pytest.mark.asyncio
async def test_a_bind_only_declaration_cannot_take_a_refill() -> None:
    client = FakeNatsClient(declared_buckets=["catalog"])

    async def _write_back(bucket: FakeKvBucket) -> None:
        del bucket

    with pytest.raises(ValueError, match="on_restored needs create_if_missing=True"):
        await client.ensure_kv_bucket(name="catalog", create_if_missing=False, on_restored=_write_back)


@pytest.mark.asyncio
async def test_the_doubles_declaration_takes_every_argument_the_real_one_does() -> None:
    # a bucket that declares a bound could not be tested against the double while it refused
    # ``max_bytes``; the signature is the contract, so it is compared rather than remembered
    real = inspect.signature(KvDeclaring.ensure_kv_bucket).parameters
    double = inspect.signature(FakeNatsClient.ensure_kv_bucket).parameters
    assert list(double) == list(real)
    for name, parameter in real.items():
        assert double[name].default == parameter.default, f"{name}: default differs from the real client's"


@pytest.mark.asyncio
async def test_a_bounded_bucket_refuses_writes_past_its_bound_and_nothing_else() -> None:
    # the shape of the live test (test_declared_bucket_bounds_live): a write past the bound raises
    # KvError, the bucket keeps what it held, and every other bucket still takes writes
    client = FakeNatsClient()
    bounded = await client.ensure_kv_bucket(name="pointers", owns_bucket=True, max_bytes=4096)
    neighbour = await client.ensure_kv_bucket(name="neighbour", owns_bucket=True)
    assert bounded.max_bytes == 4096
    assert neighbour.max_bytes is None
    refused_at = None
    for index in range(64):
        try:
            await bounded.put(key=f"k{index}", value=b"x" * 200)
        except KvError:
            refused_at = index
            break
    assert refused_at is not None, "a write past the bucket's bound was accepted"
    assert 0 < refused_at < 64
    assert f"k{refused_at}" not in bounded.keys(), "the refused write landed"
    assert await bounded.get(key="k0") == b"x" * 200
    await neighbour.put(key="k", value=b"y" * 10_000)
    assert await neighbour.get(key="k") == b"y" * 10_000


@pytest.mark.asyncio
async def test_a_full_bucket_still_takes_a_replacement_no_larger_than_what_it_replaces() -> None:
    # history 1: the server drops a key's old message as it stores the new one, and with
    # ``discard: new`` it admits the write at the bound when that old message is at least as large
    client = FakeNatsClient()
    bucket = await client.ensure_kv_bucket(name="pointers", owns_bucket=True, max_bytes=1024)
    index = 0
    while True:
        try:
            await bucket.put(key=f"k{index}", value=b"x" * 100)
        except KvError:
            break
        index += 1
    await bucket.put(key="k0", value=b"z" * 100)
    assert await bucket.get(key="k0") == b"z" * 100
    with pytest.raises(KvError):
        await bucket.put(key="k0", value=b"z" * 400)
    assert await bucket.get(key="k0") == b"z" * 100
    # CAS writes and creates are refused the same way, and a refusal is not a lost CAS
    entry = await bucket.get_entry(key="k1")
    assert entry is not None
    with pytest.raises(KvError):
        await bucket.update(key="k1", value=b"z" * 400, revision=entry[1])
    with pytest.raises(KvError):
        await bucket.create(key="new", value=b"z" * 100)


@pytest.mark.asyncio
async def test_a_deletion_frees_room_in_a_full_bucket() -> None:
    client = FakeNatsClient()
    bucket = await client.ensure_kv_bucket(name="pointers", owns_bucket=True, max_bytes=1024)
    index = 0
    while True:
        try:
            await bucket.put(key=f"k{index}", value=b"x" * 100)
        except KvError:
            break
        index += 1
    # the delete marker that replaces a key's value is smaller than it, so it is admitted
    assert await bucket.delete(key="k0") is True
    await bucket.put(key="fits", value=b"x" * 10)
    assert await bucket.get(key="fits") == b"x" * 10


@pytest.mark.asyncio
async def test_only_the_owner_moves_a_live_buckets_bound() -> None:
    # the real declaration reconciles max_bytes only for a declarer that owns the bucket
    client = FakeNatsClient()
    bucket = await client.ensure_kv_bucket(name="pointers", owns_bucket=True, max_bytes=4096)
    await client.ensure_kv_bucket(name="pointers", max_bytes=1)
    assert bucket.max_bytes == 4096
    await client.ensure_kv_bucket(name="pointers", owns_bucket=True, max_bytes=65536)
    assert bucket.max_bytes == 65536
    # a declaration that names no bound asks nothing of the live one
    await client.ensure_kv_bucket(name="pointers", owns_bucket=True)
    assert bucket.max_bytes == 65536


@pytest.mark.asyncio
async def test_a_bound_survives_a_broker_restart() -> None:
    client = FakeNatsClient()
    bucket = await client.ensure_kv_bucket(name="pointers", owns_bucket=True, max_bytes=512)
    await client.restart_broker()
    with pytest.raises(KvError):
        await bucket.put(key="big", value=b"x" * 600)


@pytest.mark.asyncio
async def test_a_declaration_no_longer_wanted_is_not_put_back() -> None:
    # the double's restoration asks ``still_wanted`` as the real one does
    client = FakeNatsClient()
    wanted = {"pointers": True, "kept": True}

    async def _want_pointers() -> bool:
        return wanted["pointers"]

    await client.ensure_kv_bucket(name="pointers", still_wanted=_want_pointers)
    await client.ensure_kv_bucket(name="kept")
    wanted["pointers"] = False
    await client.restart_broker()
    assert client.bucket_exists("kept")
    assert not client.bucket_exists("pointers")
    assert "pointers" not in client.remembered_declarations


@pytest.mark.asyncio
async def test_a_still_wanted_that_raises_keeps_the_declaration(caplog: pytest.LogCaptureFixture) -> None:
    # the real restoration logs a failing guard at ERROR and restores the bucket: a restoration must
    # not drop a bucket because a database read failed
    client = FakeNatsClient()

    async def _broken() -> bool:
        raise ConnectionError("database unreachable")

    await client.ensure_kv_bucket(name="pointers", still_wanted=_broken)
    with caplog.at_level("ERROR", logger="threetears.core.testing.kv"):
        await client.restart_broker()
    assert client.bucket_exists("pointers")
    assert "pointers" in client.remembered_declarations
    assert any("still wanted" in record.getMessage() for record in caplog.records)


@pytest.mark.asyncio
async def test_a_lapsed_entry_stops_counting_against_the_bound() -> None:
    # the server removes an expired message on its own, so its bytes free room for any key, not
    # only once the expired key is read again
    client = FakeNatsClient()
    bucket = await client.ensure_kv_bucket(name="pointers", owns_bucket=True, max_bytes=400)
    await bucket.put(key="brief", value=b"x" * 250, ttl=timedelta(seconds=5))
    with pytest.raises(KvError):
        await bucket.put(key="other", value=b"y" * 250)
    bucket.advance_clock(timedelta(seconds=6))
    await bucket.put(key="other", value=b"y" * 250)
    assert await bucket.get(key="other") == b"y" * 250
