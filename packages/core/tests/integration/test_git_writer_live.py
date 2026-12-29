"""Integration: one writer per repository over real NATS and real git, with a bare repository as origin.

What the unit suite cannot show: that two processes contend for the writer lease for real, that a
change set forwarded by a process that is not the writer is committed by the one that is and its
typed refusals come back, that the writer's push is announced and another clone follows it, that a
writer that lets go hands over to the next, which pushes what was left, and that a writer cut off
from NATS loses the lease and commits nothing after.

Uses the session-scoped ``nats_container`` fixture; a checkout without docker skips cleanly.
"""

from __future__ import annotations

import asyncio
import base64
import contextlib
import json
import logging
import os
import subprocess
import uuid
from collections.abc import AsyncIterator, Awaitable, Callable, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any
from urllib.parse import urlsplit

import pytest
from pydantic import SecretStr

from packages.core.tests.backends_git.support import bare_origin, character_layout
from threetears.core.testing.tcp_proxy import StallingTcpProxy
from threetears.core.backends.git import (
    Change,
    ChangeConflictError,
    GitDurableStore,
    GitRepo,
    GitRepoConfig,
    FileConflictError,
    ForwardTooLargeError,
    GitStoreError,
    HandEditPendingError,
    JsonCodec,
    NotTheWriterError,
    OpLogTail,
    RowChange,
    TableLayout,
    TemplateLayout,
    committed_seq_from,
    new_signing_seed,
)
from threetears.core.collections.durable_store import DurableStoreCollection
from threetears.core.collections.flush import WriteBuffer, flush_pending
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.entities.base import BaseEntity
from threetears.nats import NatsClient, set_default_namespace
from threetears.nats.forward import ForwardedHandlerError
from threetears.nats.kv import KvTimings
from threetears.nats.errors import OpLogError
from threetears.nats.oplog import OpLog

pytestmark = pytest.mark.integration

T0 = datetime(2026, 10, 17, 9, 0, tzinfo=UTC)

#: quick timings, so a handover takes seconds rather than the production half minute.
#: the deployment's forward seal (envelope.py): the same in every process of the test's deployment
FORWARD_SEED = new_signing_seed()

FAST = {
    "lease_ttl": timedelta(seconds=2),
    "lease_renew": timedelta(milliseconds=500),
    "watch_interval": timedelta(milliseconds=200),
    "forward_timeout": timedelta(seconds=10),
    "forward_signing_seed": FORWARD_SEED,
}


def keeper(tile: str, **extra: Any) -> dict[str, Any]:
    return {"character": "aria", "batch": "V3", "tile": tile, "date_updated": T0, **extra}


def key(tile: str) -> dict[str, str]:
    return {"character": "aria", "batch": "V3", "tile": tile}


def origin_head(origin: Path) -> str:
    return subprocess.run(
        ["git", "rev-parse", "main"], cwd=origin, capture_output=True, text=True, check=True
    ).stdout.strip()


async def eventually(check: Callable[[], Awaitable[bool] | bool], *, within: float = 10.0) -> None:
    deadline = asyncio.get_running_loop().time() + within
    while True:
        outcome = check()
        if isinstance(outcome, bool):
            done = outcome
        else:
            done = await outcome
        if done:
            return
        if asyncio.get_running_loop().time() > deadline:
            raise AssertionError("the condition never held")
        await asyncio.sleep(0.05)


@pytest.fixture()
def layout() -> TemplateLayout:
    return character_layout()


@pytest.fixture()
def origin(tmp_path: Path) -> Path:
    return bare_origin(tmp_path)


@pytest.fixture()
def namespace() -> str:
    name = f"gs{uuid.uuid4().hex[:8]}"
    set_default_namespace(name)
    return name


@pytest.fixture()
async def connect(nats_container: str, namespace: str) -> AsyncIterator[Callable[..., Awaitable[NatsClient]]]:
    clients: list[NatsClient] = []

    async def make(name: str, url: str | None = None, kv_timings: KvTimings | None = None) -> NatsClient:
        client = await NatsClient.connect(
            nats_url=url or nats_container, nats_subject_namespace=namespace, client_name=name, kv_timings=kv_timings
        )
        clients.append(client)
        return client

    yield make
    for client in clients:
        # a client cut off by the proxy may not close cleanly; that is the point of its test
        with contextlib.suppress(Exception):
            await asyncio.wait_for(client.shutdown(), timeout=5)


@pytest.fixture()
async def opened(layout: TemplateLayout) -> AsyncIterator[Callable[..., Awaitable[GitRepo]]]:
    repos: list[GitRepo] = []

    async def make(nats: NatsClient | None, **settings: Any) -> GitRepo:
        settings.setdefault("key", "characters")
        repo = GitRepo(GitRepoConfig(**{**FAST, **settings}), layout, nats=nats)
        await repo.open()
        repos.append(repo)
        return repo

    yield make
    for repo in repos:
        await repo.aclose()


async def test_a_change_from_a_clone_that_is_not_the_writer_is_committed_by_the_writer_and_followed(
    tmp_path: Path, origin: Path, connect: Any, opened: Any
) -> None:
    writer = await opened(await connect("writer"), work_tree=tmp_path / "a", remote_url=str(origin), clone="own")
    other = await opened(await connect("other"), work_tree=tmp_path / "b", remote_url=str(origin), clone="own")
    assert writer.is_writer and not other.is_writer
    followed: list[RowChange] = []

    async def record(rows: list[RowChange]) -> None:
        followed.extend(rows)

    other.on_rows_changed(record)

    store = GitDurableStore(other)
    assert await store.upsert("keepers", keeper("1", score=1)) == 1  # forwarded; the writer commits and pushes
    assert (tmp_path / "a/aria/keepers/V3/1.json").is_file()
    assert origin_head(origin) == writer.git.head()
    # the writer announced its push; the other clone fetched and fast-forwarded on its own
    await eventually(lambda: (tmp_path / "b/aria/keepers/V3/1.json").is_file())
    await eventually(lambda: any(row.pk["tile"] == "1" and not row.local for row in followed))

    # a conflict found by the writer comes back as the same typed error, naming the row
    with pytest.raises(ChangeConflictError) as raised:
        async with other.change("from a stale read") as change_set:
            await store.upsert("keepers", keeper("1", score=2), cas=T0, conn=change_set)
            await GitDurableStore(writer).upsert(
                "keepers", keeper("1", score=3, date_updated=T0 + timedelta(minutes=1)), cas=T0
            )
    assert raised.value.rows[0].pk == key("1")
    stored = await GitDurableStore(writer).fetch_one("keepers", key("1"))
    assert stored is not None and stored["score"] == 3


async def test_processes_sharing_one_working_tree_forward_to_the_writer(
    tmp_path: Path, connect: Any, opened: Any
) -> None:
    tree = tmp_path / "shared"
    writer = await opened(await connect("worker"), work_tree=tree)
    cli = await opened(await connect("cli"), work_tree=tree, seek_writer=False)
    assert writer.is_writer and not cli.is_writer
    result = await cli.commit([Change("keepers", key("1"), keeper("1"))], "from the command line")
    assert result.sha == writer.git.head()
    assert not cli.is_writer

    (tree / "aria/keepers/V3/1.json").write_text("{}\n")  # a person's edit in progress
    with pytest.raises(HandEditPendingError):
        await cli.commit([Change("keepers", key("1"), keeper("1", score=9))], "over the edit")
    adopted = await cli.commit_paths(["aria/keepers/V3/1.json"], "the person's edit")
    assert adopted.sha is not None and adopted.sha == writer.git.head()


async def test_with_no_writer_running_a_command_line_becomes_the_writer(
    tmp_path: Path, connect: Any, opened: Any
) -> None:
    cli = await opened(await connect("cli"), work_tree=tmp_path / "data", seek_writer=False)
    assert not cli.is_writer
    result = await cli.commit([Change("keepers", key("1"), keeper("1"))], "nobody else is here")
    assert result.sha is not None and cli.is_writer


async def test_the_next_writer_takes_over_and_pushes_what_the_last_one_left(
    tmp_path: Path, origin: Path, connect: Any, opened: Any
) -> None:
    tree = tmp_path / "shared"
    first = await opened(await connect("first"), work_tree=tree, remote_url=str(origin), push="never")
    second = await opened(await connect("second"), work_tree=tree, remote_url=str(origin))
    assert first.is_writer and not second.is_writer
    left = await first.commit([Change("keepers", key("1"), keeper("1"))], "committed, never pushed")
    assert left.sha is not None and not left.pushed
    await first.aclose()  # gives the lease up

    await eventually(lambda: second.is_writer)
    assert origin_head(origin) == left.sha  # takeover pushed what origin lacked
    status = await second.status()
    assert status.is_writer and status.ahead == 0 and status.writer is not None


async def test_a_writer_cut_off_from_nats_loses_the_lease_and_commits_nothing_after(
    tmp_path: Path, origin: Path, nats_container: str, connect: Any, opened: Any
) -> None:
    upstream = urlsplit(nats_container)
    proxy = StallingTcpProxy(upstream_host=upstream.hostname or "127.0.0.1", upstream_port=upstream.port or 4222)
    await proxy.start()
    try:
        tree = tmp_path / "shared"
        # after the cut, the cut-off process's commit first forwards to a writer it cannot reach, then tries the
        # lease: each waits out its own bound, the forward's and the KV operation's. the KV bound also spares the
        # 5s nats-py API timeout of each re-open and bind a transport failure would otherwise run, twice
        cut = await opened(
            await connect("cut", f"nats://127.0.0.1:{proxy.port}", KvTimings(op_timeout_seconds=2.0)),
            work_tree=tree,
            remote_url=str(origin),
            forward_timeout=timedelta(seconds=2),
        )
        survivor = await opened(await connect("survivor"), work_tree=tree, remote_url=str(origin))
        assert cut.is_writer
        first = await cut.commit([Change("keepers", key("1"), keeper("1"))], "before the cut")

        await proxy.stop()  # every connection through it ends; reconnects find nothing

        await eventually(lambda: not cut.is_writer, within=15)
        await eventually(lambda: survivor.is_writer, within=15)
        with pytest.raises(NotTheWriterError):
            await cut.commit([Change("keepers", key("2"), keeper("2"))], "after the cut")
        second = await survivor.commit([Change("keepers", key("3"), keeper("3"))], "the new writer")

        subjects = [entry.subject for entry in survivor.git.log(limit=10)]
        assert subjects == ["the new writer", "before the cut"]  # nothing lost, nothing doubled
        assert first.sha in [entry.sha for entry in survivor.git.log(limit=10)]
        assert origin_head(origin) == second.sha
        assert not (tree / "aria/keepers/V3/2.json").exists()
    finally:
        await proxy.stop()


async def test_a_forward_signed_with_another_deployments_seed_is_refused(
    tmp_path: Path, connect: Any, opened: Any
) -> None:
    # Pace chose the signed forward (2026-10-17): a connection on the forward family can't commit without the seal
    tree = tmp_path / "shared"
    writer = await opened(await connect("worker"), work_tree=tree)
    stranger = await opened(
        await connect("stranger"),
        work_tree=tree,
        seek_writer=False,
        forward_signing_seed=SecretStr(base64.b64encode(os.urandom(32)).decode()),
    )
    before = writer.git.head()
    with pytest.raises(Exception, match="refused"):
        await stranger.commit([Change("keepers", key("9"), keeper("9"))], "not ours")
    assert writer.git.head() == before  # nothing was committed


async def test_a_sealed_request_replayed_is_refused_and_the_first_ones_after_a_fresh_start_pass(
    tmp_path: Path, connect: Any, opened: Any
) -> None:
    # the first requests after the ledger's bucket is created used to be refused as possibly replayed (no anchor);
    # the repository's git directory now anchors it, so they pass at once, and a captured request still can't be
    # sent twice
    from threetears.core.backends.git.writer import COMMIT_HANDLER, FORWARD_FAMILY
    from threetears.nats.forward import forward

    tree = tmp_path / "shared"
    writer = await opened(await connect("worker"), work_tree=tree)
    cli = await opened(await connect("cli"), work_tree=tree, seek_writer=False)
    for n in ("1", "2", "3"):  # at once after start, as samhla's test did
        result = await cli.commit([Change("keepers", key(n), keeper(n))], f"save {n}")
        assert result.sha == writer.git.head()

    # a captured request, sealed with the deployment's seed exactly as a forwarder seals it, sent twice
    from threetears.core.backends.git.envelope import ForwardEnvelope, GitDirReplayAnchor

    nats = await connect("replayer")
    lease_key = writer.config.lease_key
    sealer = ForwardEnvelope(
        nats,
        seed=FORWARD_SEED,
        audience=lease_key,
        bucket="unused-by-a-sender",
        anchor=GitDirReplayAnchor(tmp_path / "sender-anchor"),
    )
    captured = sealer.seal(COMMIT_HANDLER, b"{}")
    subject = f"{lease_key}#{COMMIT_HANDLER}"
    with contextlib.suppress(Exception):  # the first may be admitted (its payload is no change set)
        await forward(nats, subject, captured, timeout=timedelta(seconds=10), family=FORWARD_FAMILY)
    head = writer.git.head()
    with pytest.raises(Exception, match="refused"):
        await forward(nats, subject, captured, timeout=timedelta(seconds=10), family=FORWARD_FAMILY)
    assert writer.git.head() == head


async def test_with_nats_a_repository_without_a_signing_seed_will_not_open(tmp_path: Path, connect: Any) -> None:
    repo = GitRepo(
        GitRepoConfig(key="characters", work_tree=tmp_path / "x"), TemplateLayout([]), nats=await connect("x")
    )
    with pytest.raises(GitStoreError, match="forward_signing_seed is required"):
        await repo.open()


async def test_a_pod_on_its_own_clone_reads_what_the_writer_just_committed_before_it_has_pulled(
    tmp_path: Path, origin: Path, connect: Any, opened: Any
) -> None:
    # Pace, 2026-10-18: switch pods and see the proper data. The writer never pushes here, so the other pod's
    # clone cannot have the change; its reads must come from the writer, or its collections would cache a stale row
    writer = await opened(
        await connect("pod-a"), work_tree=tmp_path / "a", remote_url=str(origin), clone="own", push="never"
    )
    other = await opened(await connect("pod-b"), work_tree=tmp_path / "b", remote_url=str(origin), clone="own")
    assert writer.is_writer and not other.is_writer
    await GitDurableStore(writer).upsert("keepers", keeper("7", score=1))
    await GitDurableStore(writer).upsert(
        "keepers", keeper("7", score=2, date_updated=T0 + timedelta(minutes=1)), cas=T0
    )
    assert not (tmp_path / "b/aria/keepers/V3/7.json").exists()  # pod b's clone is behind

    seen = await GitDurableStore(other).fetch_one("keepers", key("7"))
    assert seen is not None and seen["score"] == 2  # the writer's current row
    rows = await GitDurableStore(other).scan("keepers", {"character": "aria"})
    assert [r["score"] for r in rows if r["tile"] == "7"] == [2]

    # and a save based on what it read is checked against the writer's row, not this clone's older copy (which used
    # to refuse every compare-and-swap save of a row the writer had changed, for good with push="never")
    saved = await GitDurableStore(other).upsert(
        "keepers", keeper("7", score=3, date_updated=T0 + timedelta(minutes=2)), cas=seen["date_updated"]
    )
    assert saved == 1
    stored = await GitDurableStore(writer).fetch_one("keepers", key("7"))
    assert stored is not None and stored["score"] == 3


async def test_a_pod_on_its_own_clone_commits_plain_files_through_the_writer(
    tmp_path: Path, origin: Path, connect: Any, opened: Any
) -> None:
    # a training log isn't a row: a pod on a clone of its own sends the bytes, and the writer commits and pushes them
    writer = await opened(await connect("pod-a"), work_tree=tmp_path / "a", remote_url=str(origin), clone="own")
    other = await opened(await connect("pod-b"), work_tree=tmp_path / "b", remote_url=str(origin), clone="own")
    assert writer.is_writer and not other.is_writer
    await writer.commit_files({"aria/card.md": b"Aria\n"}, "a first commit")
    await other.sync()
    base = other.git.head()
    assert base is not None
    result = await other.commit_files({"aria/training-log.md": b"round 1\n"}, "log round 1", base=base)
    assert result.sha is not None and result.pushed
    assert (tmp_path / "a/aria/training-log.md").read_bytes() == b"round 1\n"
    assert not (tmp_path / "b/aria/training-log.md").exists()  # pod b's own tree is untouched until it pulls

    with pytest.raises(FileConflictError) as refused:  # based on the old commit: someone changed it since
        await other.commit_files({"aria/training-log.md": b"round 1, retold\n"}, "log again", base=base)
    assert refused.value.paths == ("aria/training-log.md",)
    assert (tmp_path / "a/aria/training-log.md").read_bytes() == b"round 1\n"


async def _append_lines(repo: GitRepo, ops: Sequence[dict[str, str]]) -> list[str]:
    """the toy op of the pending-tail test: append a line to a file, rebuilt from HEAD."""
    texts: dict[str, str] = {}
    for item in ops:
        path = item["path"]
        if path not in texts:
            texts[path] = (repo.git.show("HEAD", path) or b"").decode()
        texts[path] += item["add"] + "\n"
    for path, text in texts.items():
        (repo.config.work_tree / path).write_text(text)
    return list(texts)


async def test_saved_edits_survive_the_writer_and_the_next_one_commits_them(
    tmp_path: Path, origin: Path, connect: Any, opened: Any, namespace: str
) -> None:
    # scriob: an edit is saved (op-log + working tree) and committed later; a pod that dies before the commit
    # loses nothing, because the next writer replays the log's uncommitted tail onto origin's HEAD
    nats_a, nats_b = await connect("pod-a"), await connect("pod-b")
    a = await opened(nats_a, work_tree=tmp_path / "a", remote_url=str(origin), clone="own")
    b = await opened(nats_b, work_tree=tmp_path / "b", remote_url=str(origin), clone="own")
    assert a.is_writer and not b.is_writer
    await a.commit_files({"stories/one/scene.md": b"start\n"}, "a story")
    await b.sync()

    def tail_on(nats: NatsClient) -> Awaitable[OpLogTail[dict[str, str]]]:
        async def make() -> OpLogTail[dict[str, str]]:
            log = await OpLog.open(client=nats, repo=f"story-one-{namespace}", branch="main")
            return OpLogTail(log, scope="stories/one", decode=json.loads, apply=_append_lines)

        return make()

    tail_a, tail_b = await tail_on(nats_a), await tail_on(nats_b)
    await a.add_tail(tail_a)
    await b.add_tail(tail_b)

    def line(text: str) -> bytes:
        return json.dumps({"path": "stories/one/scene.md", "add": text}).encode()

    await tail_a.save(a, payload=line("first"), op_id="op-1")
    committed = await b.commit_intent("stories/one", "edit")  # forwarded to the writer
    assert committed.sha is not None and committed.pushed
    assert committed_seq_from(a.git.last_commit()[2]) == 1

    await tail_a.save(a, payload=line("second"), op_id="op-2")  # saved, never committed
    assert origin_head(origin) == committed.sha
    await a.aclose()  # the writer goes away

    await eventually(lambda: b.is_writer)
    scene = tmp_path / "b/stories/one/scene.md"
    assert scene.read_text() == "start\nfirst\nsecond\n"  # rebuilt from the log on origin's HEAD
    assert b.pending_paths() == {"stories/one/scene.md"}

    result = await b.commit_intent("stories/one", "edit")
    assert result.sha is not None and result.pushed and origin_head(origin) == result.sha
    assert committed_seq_from(b.git.last_commit()[2]) == 2


def _line(text: str) -> bytes:
    return json.dumps({"path": "stories/one/scene.md", "add": text}).encode()


async def _two_pods_with_a_story(
    tmp_path: Path, origin: Path, connect: Any, opened: Any, *, bare_trailer: bool = False
) -> tuple[GitRepo, GitRepo, NatsClient]:
    """pod a (the writer) and pod b on their own clones, ``stories/one/scene.md`` committed; ``bare_trailer``
    gives that commit ``Op-Seq: 2`` alone, as a commit from before the digest has it."""
    nats_a, nats_b = await connect("pod-a"), await connect("pod-b")
    a = await opened(nats_a, work_tree=tmp_path / "a", remote_url=str(origin), clone="own")
    b = await opened(nats_b, work_tree=tmp_path / "b", remote_url=str(origin), clone="own")
    assert a.is_writer and not b.is_writer
    text, message = (b"start\nold\n", "a story\n\nOp-Seq: 2\n") if bare_trailer else (b"start\n", "a story")
    await a.commit_files({"stories/one/scene.md": text}, message)
    await b.sync()
    return a, b, nats_a


async def _story_tail(nats: NatsClient, namespace: str) -> tuple[OpLog, OpLogTail[dict[str, str]]]:
    log = await OpLog.open(client=nats, repo=f"story-one-{namespace}", branch="main")
    return log, OpLogTail(log, scope="stories/one", decode=json.loads, apply=_append_lines)


async def test_an_op_log_made_again_reads_the_trailer_as_stale_and_its_edits_survive_a_takeover(
    tmp_path: Path, origin: Path, connect: Any, opened: Any, namespace: str
) -> None:
    """Flips if a stream deleted and made again (what a memory-only broker's restart or a reset leaves) behind a
    checked trailer raises, or reads as reaching git: its ops are numbered 1 and 2 again, behind ``Op-Seq: 2``."""
    a, b, nats_a = await _two_pods_with_a_story(tmp_path, origin, connect, opened)
    log_a, tail_a = await _story_tail(nats_a, namespace)
    _, tail_b = await _story_tail(await connect("pod-b-log"), namespace)
    await a.add_tail(tail_a)
    await b.add_tail(tail_b)
    for n, text in enumerate(("first", "second"), 1):
        await tail_a.save(a, payload=_line(text), op_id=f"op-{n}")
    await a.commit_intent("stories/one", "edit")
    entry = a.git.last_commit()
    assert entry is not None and committed_seq_from(entry[2]) == 2

    await nats_a.jetstream_context().delete_stream(log_a.stream)
    await OpLog.open(client=nats_a, repo=f"story-one-{namespace}", branch="main")  # made again, empty
    assert await tail_a.committed_through(a) == 0  # empty behind the trailer: stale, no refusal
    await tail_a.save(a, payload=_line("x"), op_id="op-x")  # seq 1, short of the trailer
    assert await tail_a.committed_through(a) == 0
    await tail_a.save(a, payload=_line("y"), op_id="op-y")  # seq 2: the trailer's number, another op
    assert await tail_a.committed_through(a) == 0
    await a.aclose()

    await eventually(lambda: b.is_writer)
    assert (tmp_path / "b/stories/one/scene.md").read_text() == "start\nfirst\nsecond\nx\ny\n"
    result = await b.commit_intent("stories/one", "edit")
    assert result.sha is not None
    assert b.git.show("HEAD", "stories/one/scene.md") == b"start\nfirst\nsecond\nx\ny\n"
    assert await tail_b.committed_through(b) == 2


async def test_an_op_log_purged_past_the_op_its_trailer_names_is_refused(
    tmp_path: Path, connect: Any, opened: Any, namespace: str
) -> None:
    """Flips if a purge that keeps the stream's numbering (first_seq past the trailer's op) reads as stale or as
    current: the op the trailer names is gone while its number is not, so what is committed cannot be told."""
    nats = await connect("pod-a")
    repo = await opened(nats, work_tree=tmp_path / "a")
    await repo.commit_files({"stories/one/scene.md": b"start\n"}, "a story")
    log, one = await _story_tail(nats, namespace)
    await repo.add_tail(one)
    await one.save(repo, payload=_line("first"), op_id="op-1")
    await repo.commit_intent("stories/one", "edit")

    await nats.jetstream_context().purge_stream(log.stream)
    assert await log.last_seq() == 1  # the numbering is kept
    with pytest.raises(OpLogError, match="purged or trimmed"):
        await one.committed_through(repo)


async def test_a_replayed_op_carries_the_time_the_stream_stored_it(connect: Any, namespace: str) -> None:
    """Flips if the time a replayed op carries is not the stream's stored time (it must be the same on every
    replay, and fall at its append): the tail compares it with a commit's time."""
    nats = await connect("pod-a")
    log = await OpLog.open(client=nats, repo=f"stamps-{namespace}", branch="main")
    before = datetime.now(UTC)
    await log.append(payload=b"op", op_id="op-1", expected_last_seq=0)
    after = datetime.now(UTC)
    await asyncio.sleep(1.1)
    first = [record async for record in log.replay(from_seq=1)]
    second = [record async for record in log.replay(from_seq=1)]
    assert first[0].stored_at is not None and first[0].stored_at == second[0].stored_at
    assert before - timedelta(seconds=1) <= first[0].stored_at <= after + timedelta(seconds=1)


async def test_ops_a_remade_log_stored_after_a_bare_trailers_commit_survive_a_takeover(
    tmp_path: Path, origin: Path, connect: Any, opened: Any, namespace: str, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a takeover reads a trailer from before the digest (``Op-Seq: 2`` alone) as reaching a log made
    again whose ops reached 2: the stream stored them after that commit was made, so they are pending."""
    monkeypatch.setenv("GIT_COMMITTER_DATE", "2026-01-01T00:00:00Z")
    a, b, nats_a = await _two_pods_with_a_story(tmp_path, origin, connect, opened, bare_trailer=True)
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    _, tail_a = await _story_tail(nats_a, namespace)
    _, tail_b = await _story_tail(await connect("pod-b-log"), namespace)
    await a.add_tail(tail_a)
    await b.add_tail(tail_b)
    assert await tail_a.committed_through(a) == 0  # ahead of the empty log: stale by its number
    for n in range(2):
        await tail_a.save(a, payload=_line(f"new {n}"), op_id=f"new-{n}")
    await a.aclose()

    await eventually(lambda: b.is_writer)
    assert (tmp_path / "b/stories/one/scene.md").read_text() == "start\nold\nnew 0\nnew 1\n"
    assert await tail_b.committed_through(b) == 0
    await b.commit_intent("stories/one", "edit")
    assert b.git.show("HEAD", "stories/one/scene.md") == b"start\nold\nnew 0\nnew 1\n"


async def test_a_products_own_operation_runs_on_the_writer_or_here_when_nobody_is(
    tmp_path: Path, connect: Any, opened: Any
) -> None:
    # scriob's own operations (apply_op, rename) ride forward(): with ``local``, a pod that finds no writer becomes it
    tree = tmp_path / "shared"
    ran: list[str] = []

    def runner(who: str) -> Callable[[bytes], Awaitable[bytes]]:
        async def run(payload: bytes) -> bytes:
            ran.append(who)
            return b"done by " + who.encode() + b": " + payload

        return run

    cli = await opened(await connect("cli"), work_tree=tree, seek_writer=False)
    assert not cli.is_writer
    assert await cli.forward("apply_op", b"x", local=runner("cli")) == b"done by cli: x"  # nobody was: cli became it
    assert cli.is_writer and ran == ["cli"]
    await cli.aclose()

    writer = await opened(await connect("worker"), work_tree=tree)
    await writer.serve("apply_op", runner("worker"))
    other = await opened(await connect("other"), work_tree=tree, seek_writer=False)
    assert writer.is_writer and not other.is_writer
    assert await other.forward("apply_op", b"y", local=runner("other")) == b"done by worker: y"  # forwarded
    assert not other.is_writer

    # the writer's handler raises: the sender gets that error by its type, never "the writer could not be reached"
    async def boom(_payload: bytes) -> bytes:
        raise ValueError("a stale sequence")

    await writer.serve("boom", boom)
    with pytest.raises(ForwardedHandlerError) as raised:
        await other.forward("boom", b"w", local=runner("other"))
    assert raised.value.type_name == "ValueError"

    # the writer serves no "rename": nobody answers, and the lease is held, so this pod can't take over
    with pytest.raises(NotTheWriterError):
        await other.forward("rename", b"z", local=runner("other"))
    assert ran == ["cli", "worker"]


async def test_a_pull_from_a_pod_that_is_not_the_writer_runs_on_the_writer(
    tmp_path: Path, origin: Path, connect: Any, opened: Any
) -> None:
    writer = await opened(await connect("pod-a"), work_tree=tmp_path / "a", remote_url=str(origin), clone="own")
    other = await opened(await connect("pod-b"), work_tree=tmp_path / "b", remote_url=str(origin), clone="own")
    await writer.commit_files({"a.md": b"a\n"}, "first")
    outside = tmp_path / "outside"
    subprocess.run(["git", "clone", "-q", str(origin), str(outside)], check=True)
    (outside / "b.md").write_text("b\n")
    for args in (["add", "-A"], ["commit", "-qm", "from outside"], ["push", "-q", "origin", "HEAD:main"]):
        subprocess.run(
            ["git", "-c", "user.name=P", "-c", "user.email=p@example.org", "-c", "commit.gpgsign=false", *args],
            cwd=outside,
            check=True,
        )
    result = await other.pull()  # forwarded: the writer fetches and fast-forwards
    assert result.paths == ("b.md",)
    assert (tmp_path / "a/b.md").read_text() == "b\n"


async def test_the_writer_checks_what_it_is_sent_and_runs_only_operations_it_has(
    tmp_path: Path, connect: Any, opened: Any
) -> None:
    # a sender with the deployment's seal but an older or buggy build: its paths are checked again where files are
    # touched, and every operation the wire names has a handler on the writer (an unknown one used to run a push)
    from typing import get_args

    from threetears.core.backends.git.envelope import ForwardEnvelope, GitDirReplayAnchor
    from threetears.core.backends.git.wire import ForwardedRequest, Operation, decode_reply, encode_request
    from threetears.core.backends.git.writer import COMMIT_HANDLER, FORWARD_FAMILY
    from threetears.nats.forward import forward

    tree = tmp_path / "shared"
    writer = await opened(await connect("worker"), work_tree=tree)
    nats = await connect("sender")
    lease_key = writer.config.lease_key
    sealer = ForwardEnvelope(
        nats,
        seed=FORWARD_SEED,
        audience=lease_key,
        bucket="unused-by-a-sender",
        anchor=GitDirReplayAnchor(tmp_path / "sender-anchor"),
    )

    async def send(request: ForwardedRequest) -> bytes:
        return await forward(
            nats,
            f"{lease_key}#{COMMIT_HANDLER}",
            sealer.seal(COMMIT_HANDLER, encode_request(request)),
            timeout=timedelta(seconds=10),
            family=FORWARD_FAMILY,
        )

    outside = tmp_path / "outside.txt"
    for request in (
        ForwardedRequest(op="commit_files", files={"../outside.txt": b"x"}, message="m\n"),
        ForwardedRequest(op="commit_files", files={}, moves={"../../etc/hostname": "stolen.txt"}, message="m\n"),
        ForwardedRequest(op="commit_paths", paths=(".git/config",), message="m\n"),
    ):
        with pytest.raises(ValueError, match="not a path inside the working tree"):
            decode_reply(await send(request))
    assert not outside.exists() and writer.git.head() is None

    for op in get_args(Operation):  # each one reaches a handler of its own: none is refused as unknown
        try:
            decode_reply(await send(ForwardedRequest(op=op, message="m\n", files={} if op == "commit_files" else None)))
        except GitStoreError as exc:
            assert "does not run" not in str(exc), op


class _Recipe(BaseEntity):
    primary_key_field = "character"


class _Recipes(DurableStoreCollection[_Recipe]):
    primary_key_column = "character"

    @property
    def table_name(self) -> str:
        return "recipes"

    @property
    def entity_class(self) -> type[_Recipe]:
        return _Recipe


def _commits(repo: GitRepo) -> int:
    return len(repo.git.log(limit=1000))


async def _flush_through(repo: GitRepo, rows: Sequence[dict[str, Any]]) -> int:
    """buffer ``rows`` for the recipes table over ``repo``'s store and flush them; the rows flushed."""
    store = GitDurableStore(repo)
    registry = CollectionRegistry()
    registry.configure(l3_pool=store)
    _Recipes(registry, DefaultCoreConfig(), store, nats_client=None)
    buffer = WriteBuffer()
    for row in rows:
        await buffer.add("recipes", row["character"], row)
    return await flush_pending(buffer, registry)


async def test_a_flush_from_a_clone_that_is_not_the_writer_is_one_forwarded_commit(
    tmp_path: Path, origin: Path, connect: Any, opened: Any
) -> None:
    writer = await opened(await connect("writer"), work_tree=tmp_path / "a", remote_url=str(origin), clone="own")
    other = await opened(await connect("other"), work_tree=tmp_path / "b", remote_url=str(origin), clone="own")
    assert writer.is_writer and not other.is_writer
    before = _commits(writer)
    rows = [{"character": name, "steps": 3, "date_updated": T0} for name in ("aria", "bran", "cora")]
    assert await _flush_through(other, rows) == 3
    assert _commits(writer) == before + 1
    for name in ("aria", "bran", "cora"):
        assert (tmp_path / f"a/{name}/recipe.json").is_file()


async def test_a_change_set_over_the_brokers_payload_is_refused_unsent_and_a_flush_writes_it_per_row(
    tmp_path: Path, origin: Path, connect: Any, opened: Any, caplog: pytest.LogCaptureFixture
) -> None:
    writer = await opened(await connect("writer"), work_tree=tmp_path / "a", remote_url=str(origin), clone="own")
    other = await opened(await connect("other"), work_tree=tmp_path / "b", remote_url=str(origin), clone="own")
    # six rows of 250 KB: each forwards alone, together they are over an untuned broker's 1 MB
    rows = [{"character": f"c{n}", "notes": "x" * 250_000, "date_updated": T0} for n in range(6)]
    before = _commits(writer)
    store = GitDurableStore(other)
    with pytest.raises(ForwardTooLargeError) as raised:
        async with store.transaction() as change_set:
            for row in rows:
                await store.upsert("recipes", row, conn=change_set)
    assert raised.value.size > raised.value.limit
    assert _commits(writer) == before, "nothing was sent, so nothing was committed"

    caplog.set_level(logging.INFO)
    assert await _flush_through(other, rows) == 6
    assert _commits(writer) == before + 6, "written per row, each its own forwarded commit"
    assert not [r for r in caplog.records if "Atomic batch flush failed" in r.getMessage()]
    assert [r for r in caplog.records if "Batch too large for one transaction" in r.getMessage()]


def _fast_config(**settings: Any) -> GitRepoConfig:
    """a repository's settings with the quick timings.

    :param settings: the rest of its settings
    :ptype settings: Any
    :return: the config
    :rtype: GitRepoConfig
    """
    merged: dict[str, Any] = {**FAST, **settings}
    return GitRepoConfig(**merged)


async def test_a_writer_holding_the_lease_migrates_an_older_layout_format_on_taking_over(
    tmp_path: Path, origin: Path, connect: Any
) -> None:
    """the migration commits while takeover runs, before the process counts as the writer: the lease is held."""
    tables = [
        TableLayout("keepers", "{character}/keepers/{batch}/{tile}.json", ("character", "batch", "tile"), JsonCodec())
    ]
    layout = TemplateLayout(tables)
    old = GitRepo(
        _fast_config(key="characters", work_tree=tmp_path / "old", remote_url=str(origin)),
        layout,
        nats=await connect("old"),
    )
    await old.open()
    try:
        assert await GitDurableStore(old).upsert("keepers", keeper("1", verdict="keep")) == 1
    finally:
        await old.aclose()  # gives the lease up

    async def verdict_to_decision(repo: Any, from_version: int) -> dict[str, bytes | None]:
        files: dict[str, bytes | None] = {}
        for path in sorted(repo.config.work_tree.glob("*/keepers/*/*.json")):
            data = json.loads(path.read_text())
            data["decision"] = data.pop("verdict")
            files[str(path.relative_to(repo.config.work_tree))] = (json.dumps(data, indent=2) + "\n").encode()
        return files

    newer_layout = TemplateLayout(tables, format_version=1, migrate_format=verdict_to_decision)
    newer = GitRepo(
        _fast_config(key="characters", work_tree=tmp_path / "newer", remote_url=str(origin), clone="own"),
        newer_layout,
        nats=await connect("newer"),
    )
    await newer.open()
    try:
        await eventually(lambda: newer.is_writer)
        assert (tmp_path / "newer/.threetears/layout-format").read_text().strip() == "1"
        row = await GitDurableStore(newer).fetch_one("keepers", key("1"))
        assert row is not None and row.get("decision") == "keep" and "verdict" not in row
        assert origin_head(origin) == newer.git.head()  # the migration was pushed
    finally:
        await newer.aclose()


async def test_a_pushed_commit_trims_the_op_log_and_the_next_writer_takes_over_from_it(
    tmp_path: Path, origin: Path, connect: Any, opened: Any, namespace: str
) -> None:
    """Flips if a push leaves the folder's stream holding every op, trims the op the newest trailer names, or
    leaves a log the next writer (another process, its own clone of origin) cannot take over from: its saved edit
    must be replayed, and its next commit trims again, with nothing lost and nothing raised."""
    a, b, nats_a = await _two_pods_with_a_story(tmp_path, origin, connect, opened)
    log_a, tail_a = await _story_tail(nats_a, namespace)
    _, tail_b = await _story_tail(await connect("pod-b-log"), namespace)
    await a.add_tail(tail_a)
    await b.add_tail(tail_b)
    js = nats_a.jetstream_context()

    for n, text in enumerate(("first", "second", "third"), 1):
        await tail_a.save(a, payload=_line(text), op_id=f"op-{n}")
    committed = await a.commit_intent("stories/one", "edit")
    assert committed.pushed and origin_head(origin) == committed.sha
    state = (await js.stream_info(log_a.stream)).state
    assert (state.first_seq, state.last_seq) == (3, 3)  # op 3 stays: the trailer names it

    await tail_a.save(a, payload=_line("saved"), op_id="op-4")  # never committed by pod a
    await a.aclose()

    await eventually(lambda: b.is_writer)
    scene = tmp_path / "b/stories/one/scene.md"
    assert scene.read_text() == "start\nfirst\nsecond\nthird\nsaved\n"
    assert await tail_b.committed_through(b) == 3
    await tail_b.save(b, payload=_line("after"), op_id="op-5")
    result = await b.commit_intent("stories/one", "edit")
    assert result.sha is not None and result.pushed and origin_head(origin) == result.sha
    entry = b.git.last_commit()
    assert entry is not None and committed_seq_from(entry[2]) == 5
    assert b.git.show("HEAD", "stories/one/scene.md") == b"start\nfirst\nsecond\nthird\nsaved\nafter\n"
    state = (await js.stream_info(log_a.stream)).state
    assert (state.first_seq, state.last_seq) == (5, 5)
    assert await tail_b.committed_through(b) == 5
