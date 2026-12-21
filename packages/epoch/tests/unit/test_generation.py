"""collection write generations over the epoch change log.

The contract this pins:

- a table's first read declares the log and returns the same token until a write advances it;
- every advance changes the token, and concurrent advances each get their own epoch, none lost;
- a log lost by a broker restart yields tokens that match nothing issued before it;
- every failure reaches the caller as ``GenerationUnavailableError``, never as a stale token;
- a walk that stops short says why: a record gone for good is ``record_dropped``, never the ``record_missing`` of a log
  that moved under it.
"""

from __future__ import annotations

import asyncio
from contextlib import aclosing
from datetime import timedelta

import pytest

from threetears.core.backends.broker_generation import BrokerGenerationSource
from threetears.core.collections.epoch_change import RECORD_DROPPED, ChangedRow
from threetears.core.collections.generation import GenerationSource
from threetears.core.exceptions import GenerationUnavailableError
from threetears.core.testing.kv import FakeChangeLog, FakeNatsClient
from threetears.epoch import (
    EPOCH_CHANGES_BUCKET,
    EpochGenerationReader,
    EpochGenerationSource,
    GenerationReader,
    generation_kv_key,
)
from threetears.nats import KvError
from threetears.nats.subjects import set_default_namespace

_TABLE = "revocation_standing"
#: a watch on an absent log looks again this often in these tests, not the production second
_QUICK = timedelta(milliseconds=10)


@pytest.fixture(autouse=True)
def _namespace() -> None:
    set_default_namespace("genprobe")


def _log(client: FakeNatsClient) -> FakeChangeLog:
    return client.change_log(EPOCH_CHANGES_BUCKET)


class TestTheTokenChangesExactlyWhenItShould:
    @pytest.mark.asyncio
    async def test_satisfies_the_core_protocol(self) -> None:
        assert isinstance(EpochGenerationSource(FakeNatsClient()), GenerationSource)

    @pytest.mark.asyncio
    async def test_the_first_read_mints_a_token_that_repeated_reads_return(self) -> None:
        source = EpochGenerationSource(FakeNatsClient())
        first = await source.current(_TABLE)
        assert await source.current(_TABLE) == first

    @pytest.mark.asyncio
    async def test_an_advance_changes_the_token(self) -> None:
        source = EpochGenerationSource(FakeNatsClient())
        before = await source.current(_TABLE)
        await source.advance(_TABLE)
        assert await source.current(_TABLE) != before

    @pytest.mark.asyncio
    async def test_tables_do_not_share_a_generation(self) -> None:
        source = EpochGenerationSource(FakeNatsClient())
        other_before = await source.current("other_table")
        await source.advance(_TABLE)
        assert await source.current("other_table") == other_before

    @pytest.mark.asyncio
    async def test_concurrent_advances_are_all_counted(self) -> None:
        client = FakeNatsClient()
        source = EpochGenerationSource(client)
        await source.current(_TABLE)
        await asyncio.gather(*(source.advance(_TABLE) for _ in range(12)))
        token = await source.current(_TABLE)
        assert token.endswith(":12")

    @pytest.mark.asyncio
    async def test_a_wiped_bucket_yields_a_token_no_earlier_one_can_match(self) -> None:
        # after a broker restart the count restarts; the incarnation is what keeps a token issued
        # before the wipe from ever equalling one issued after it.
        client = FakeNatsClient()
        source = EpochGenerationSource(client)
        await source.current(_TABLE)
        earlier = {await source.current(_TABLE)}
        for _ in range(3):
            await source.advance(_TABLE)
            earlier.add(await source.current(_TABLE))
        _log(client).vanish()
        later = {await source.current(_TABLE)}
        for _ in range(3):
            await source.advance(_TABLE)
            later.add(await source.current(_TABLE))
        assert earlier.isdisjoint(later)

    @pytest.mark.asyncio
    async def test_an_advance_on_an_emptied_bucket_starts_a_new_incarnation(self) -> None:
        client = FakeNatsClient()
        source = EpochGenerationSource(client)
        before = await source.current(_TABLE)
        _log(client).vanish()
        await source.advance(_TABLE)
        after = await source.current(_TABLE)
        assert after.rpartition(":")[0] != before.rpartition(":")[0]


class TestFailuresAreNeverAToken:
    @pytest.mark.asyncio
    async def test_a_malformed_record_is_unavailable(self) -> None:
        client = FakeNatsClient()
        source = EpochGenerationSource(client)
        before = await source.current(_TABLE)
        seq = await _log(client).append(generation_kv_key(_TABLE), b"not-a-record", msg_id="m1")
        token = f"{before.rpartition(':')[0]}:{seq}"
        with pytest.raises(GenerationUnavailableError):
            await EpochGenerationReader(client).change(_TABLE, token)
        with pytest.raises(GenerationUnavailableError):
            await EpochGenerationReader(client).changes_after(_TABLE, before, token)

    @pytest.mark.asyncio
    async def test_an_unreachable_store_is_unavailable(self) -> None:
        client = FakeNatsClient()
        _log(client).unreachable = KvError("broker unreachable")
        source = EpochGenerationSource(client)
        with pytest.raises(GenerationUnavailableError):
            await source.current(_TABLE)
        with pytest.raises(GenerationUnavailableError):
            await source.advance(_TABLE)


class TestTheDataHeadIsTheNewestRecordThatIsNotCleanups:
    """``current_data`` / ``read_data``: what a takeover judges a copy's data mark against (``WriterDrops``). WHY (prod
    2026-12-19, lsf_county_projections: a history load stalled 8 hours): judged against the newest record of any
    kind, a quiet table whose newest record was quiet-time cleanup's held every state behind for ever."""

    @pytest.mark.asyncio
    async def test_cleanup_records_past_the_newest_data_record_leave_the_data_head_at_it(self) -> None:
        """Flips if a cleanup record past the table's newest data record moves the data head, or the data head reads
        more of the log than ``current`` does (one keyed get a key, never a walk)."""
        client = FakeNatsClient()
        source = EpochGenerationSource(client)
        data = await source.advance_with_change(_TABLE, [ChangedRow(ids=["TX", "0"])])
        for _ in range(3):
            await source.advance_with_change(_TABLE, [ChangedRow(ids=["TX", "0"])], cleanup_floor=7)
        newest = await source.current(_TABLE)
        assert newest != data, "the cleanup records are the table's newest"
        reads = _log(client).last_reads
        await source.current(_TABLE)
        per_current = _log(client).last_reads - reads
        reads = _log(client).last_reads
        assert await source.current_data(_TABLE) == data
        assert _log(client).last_reads - reads == per_current, "the data head reads what current reads, no more"
        pod = BrokerGenerationSource(EpochGenerationReader(client))
        assert await pod.current(_TABLE) == newest
        assert await pod.current_data(_TABLE) == data, "a pod's source answers the same data head"

    @pytest.mark.asyncio
    async def test_a_data_record_after_the_cleanup_records_is_the_data_head(self) -> None:
        """Flips if a data record past the cleanup records does not move the data head to it."""
        source = EpochGenerationSource(FakeNatsClient())
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["TX", "0"])])
        await source.advance_with_change(_TABLE, [ChangedRow(ids=["TX", "0"])], cleanup_floor=7)
        later = await source.advance_with_change(_TABLE, [ChangedRow(ids=["NC", "0"])])
        assert await source.current_data(_TABLE) == later == await source.current(_TABLE)

    @pytest.mark.asyncio
    async def test_a_pods_reader_that_cannot_say_a_data_record_is_refused_never_read_as_the_newest(self) -> None:
        """Flips if a pod's source whose reader cannot say a data record answers the newest record of any kind."""

        class _OnlyNewest:
            async def read(self, table_name: str) -> str | None:
                return "inc:9"

        with pytest.raises(GenerationUnavailableError, match="read_data"):
            await BrokerGenerationSource(_OnlyNewest()).current_data(_TABLE)

    def test_a_source_says_at_start_whether_it_reads_data_heads(self) -> None:
        """Flips if a source that would refuse every data head says it reads them, or one that reads them says it does
        not: a consumer checks ``reads_data`` as it starts (``LogHead``'s docstring), so a pod whose reader cannot say
        a data record refuses its start rather than every takeover after."""

        class _OnlyNewest:
            async def read(self, table_name: str) -> str | None:
                return "inc:9"

        client = FakeNatsClient()
        assert EpochGenerationSource(client).reads_data
        assert BrokerGenerationSource(EpochGenerationReader(client)).reads_data
        assert not BrokerGenerationSource(_OnlyNewest()).reads_data
        assert not BrokerGenerationSource().reads_data


class TestAShortWalkSaysWhyItIsShort:
    """``changes_after`` stops short in three ways; only one is a record gone for good (owner's ruling 2026-12-04)."""

    @pytest.mark.asyncio
    async def test_a_record_gone_from_a_log_that_still_reaches_the_mark_is_dropped_never_missing(self) -> None:
        """Flips if a walk under the mark's own incarnation, the log's front not past the mark, that stops short of
        the generation read is answered ``record_missing`` (which three readers took as a wait that ends on its own,
        so a dropped record held them for ever) rather than ``record_dropped``: the record is gone for good. The
        records it did find are still answered."""
        client = FakeNatsClient()
        source = EpochGenerationSource(client)
        before = await source.current(_TABLE)
        first = await source.advance(_TABLE)
        second = await source.advance(_TABLE)
        # the generation read names a sequence the log holds no record of the table at: that record was dropped
        read = await source.advance("other_table")
        walk = await EpochGenerationReader(client).changes_after(_TABLE, before, read)
        assert not walk.complete
        assert walk.reason == RECORD_DROPPED
        assert [change.token for change in walk.changes] == [first, second]

    @pytest.mark.asyncio
    async def test_a_log_that_moved_under_the_walk_is_still_record_missing(self) -> None:
        """Flips if a walk whose log is under another incarnation than the mark, or absent, is answered anything but
        ``record_missing``: the log moved, and the next pass judges it as it then is (replaced, or carried over a
        restore). Never ``record_dropped``."""
        client = FakeNatsClient()
        source = EpochGenerationSource(client)
        await source.advance(_TABLE)
        reader = EpochGenerationReader(client)
        moved = await reader.changes_after(_TABLE, "gone-incarnation:0", "gone-incarnation:5")
        assert (moved.complete, moved.reason) == (False, "record_missing")
        before = await source.current(_TABLE)
        _log(client).vanish()
        absent = await reader.changes_after(_TABLE, before, f"{before.rpartition(':')[0]}:9")
        assert (absent.complete, absent.reason) == (False, "record_missing")

    @pytest.mark.asyncio
    async def test_a_walk_past_the_log_s_front_is_still_aged_out(self) -> None:
        """Flips if a walk whose mark the log's retention passed is answered ``record_dropped``: retention is its own
        reason, ``aged_out``, as before."""
        client = FakeNatsClient()
        source = EpochGenerationSource(client)
        before = await source.current(_TABLE)
        first = await source.advance(_TABLE)
        await source.advance(_TABLE)
        read = await source.advance("other_table")
        _log(client).age_out(int(first.rpartition(":")[2]))
        walk = await EpochGenerationReader(client).changes_after(_TABLE, before, read)
        assert (walk.complete, walk.reason) == (False, "aged_out")


class TestAWatchOnALogNotYetDeclaredWaitsForIt:
    """a follower starts before any write declares the log: an absent log is a table with no epoch yet."""

    @pytest.mark.asyncio
    async def test_it_yields_nothing_and_raises_nothing_while_the_log_is_absent(self) -> None:
        client = FakeNatsClient()
        assert await _log(client).state() is None
        async with aclosing(EpochGenerationReader(client, absent_log_poll=_QUICK).watch(_TABLE)) as pushed:
            first = asyncio.ensure_future(anext(pushed))
            await asyncio.sleep(0.1)
            assert not first.done()
            first.cancel()
            with pytest.raises(asyncio.CancelledError):
                await first

    @pytest.mark.asyncio
    async def test_the_first_write_that_declares_the_log_is_pushed(self) -> None:
        client = FakeNatsClient()
        async with aclosing(EpochGenerationReader(client, absent_log_poll=_QUICK).watch(_TABLE)) as pushed:
            first = asyncio.ensure_future(anext(pushed))
            await asyncio.sleep(0.05)
            written = await EpochGenerationSource(client).advance(_TABLE)
            assert await asyncio.wait_for(first, timeout=1) == written
            again = await EpochGenerationSource(client).advance(_TABLE)
            assert await asyncio.wait_for(anext(pushed), timeout=1) == again

    @pytest.mark.asyncio
    async def test_a_connection_that_closes_while_it_waits_ends_the_watch_as_a_close(self) -> None:
        client = FakeNatsClient()
        async with aclosing(EpochGenerationReader(client, absent_log_poll=_QUICK).watch(_TABLE)) as pushed:
            first = asyncio.ensure_future(anext(pushed))
            await asyncio.sleep(0.05)
            client.is_closed = True  # type: ignore[attr-defined]
            with pytest.raises(KvError, match="connection closed"):
                await asyncio.wait_for(first, timeout=1)


def test_the_reader_is_what_a_marking_follower_types_it_as() -> None:
    """A parameter typed ``GenerationReader`` takes the platform's reader, statically and at run time."""
    reader: GenerationReader = EpochGenerationReader(FakeNatsClient())
    assert isinstance(reader, GenerationReader)
