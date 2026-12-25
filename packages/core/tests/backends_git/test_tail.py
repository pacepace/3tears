"""saved, not yet committed: OpLogTail on an in-memory log with a toy op, against real git, without NATS."""

from __future__ import annotations

import asyncio
import json
import logging
import time
from collections.abc import AsyncIterator, Sequence
from datetime import UTC, datetime, timedelta
from pathlib import Path
from typing import Any

import pytest
from pydantic import SecretStr

from threetears.core.backends.git import (
    CommitResult,
    DivergedError,
    GitRepo,
    GitRepoConfig,
    GitStoreError,
    OpLogTail,
    TakeoverDeferredError,
    committed_seq_from,
    new_signing_seed,
)
from threetears.core.backends.git.git import GitError
from threetears.core.testing.kv import FakeNatsClient
from threetears.core.backends.git.wire import (
    ForwardedRequest,
    decode_reply,
    decode_request,
    encode_failure,
    encode_request,
)
from threetears.nats.errors import OpLogError, OpLogTrimmedError
from threetears.nats.oplog import AppendResult, OpRecord


class SequenceConflict(Exception):
    """the sender's expected sequence is not the log's last."""


class MemoryLog:
    """an op-log in memory: append with an expected-sequence check and id dedup, replay from a sequence. Each
    appended op is stamped with the time it was stored, as a JetStream stream stamps it."""

    def __init__(self) -> None:
        self.records: list[OpRecord] = []

    async def last_seq(self) -> int:
        return self.records[-1].seq if self.records else 0

    async def append(self, *, payload: bytes, op_id: str, expected_last_seq: int) -> AppendResult:
        for record in self.records:
            if record.op_id == op_id:
                return AppendResult(record.seq, True)
        if expected_last_seq != await self.last_seq():
            raise SequenceConflict(f"expected {expected_last_seq}, log is at {await self.last_seq()}")
        seq = await self.last_seq() + 1
        self.records.append(OpRecord(seq, payload, op_id, stored_at=datetime.now(UTC)))
        return AppendResult(seq, False)

    async def replay(self, from_seq: int) -> AsyncIterator[OpRecord]:
        for record in list(self.records):
            if record.seq >= from_seq:
                yield record


# the toy op: {"path": ..., "add": "a line"} appends a line; {"path": ..., "set": "text"} replaces the file


def op(path: str, **change: str) -> bytes:
    return json.dumps({"path": path, **change}).encode()


async def apply(repo: GitRepo, ops: Sequence[dict[str, str]]) -> list[str]:
    """rebuild each touched file from HEAD, then apply its ops in order."""
    texts: dict[str, str] = {}
    for item in ops:
        path = item["path"]
        if path not in texts:
            base = repo.git.show("HEAD", path) if repo.git.head() else None
            texts[path] = (base or b"").decode()
        texts[path] = item["set"] if "set" in item else texts[path] + item["add"] + "\n"
    for path, text in texts.items():
        target = repo.config.work_tree / path
        target.parent.mkdir(parents=True, exist_ok=True)
        target.write_text(text)
    return list(texts)


def tail(log: MemoryLog, scope: str | None = "stories/one") -> OpLogTail[dict[str, str]]:
    return OpLogTail(log, scope=scope, decode=json.loads, apply=apply)


def last_message(repo: GitRepo) -> str:
    entry = repo.git.last_commit()
    assert entry is not None
    return entry[2]


async def seeded(make_repo: Any, git_cli: Any, **settings: Any) -> GitRepo:
    """a repository with two stories committed by hand."""
    repo: GitRepo = await make_repo(**settings)
    root = repo.config.work_tree
    for story in ("one", "two"):
        (root / f"stories/{story}").mkdir(parents=True)
        (root / f"stories/{story}/scene.md").write_text("start\n")
    git_cli(root, "add", "-A")
    git_cli(root, "commit", "-qm", "two stories")
    await repo.sync()
    return repo


async def test_a_save_is_written_but_not_committed_until_the_intent(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    log = MemoryLog()
    one = tail(log)
    await repo.add_tail(one)
    head = repo.git.head()

    await one.save(repo, payload=op("stories/one/scene.md", add="first"), op_id="a")
    await one.save(repo, payload=op("stories/one/scene.md", add="second"), op_id="b")

    scene = repo.config.work_tree / "stories/one/scene.md"
    assert scene.read_text() == "start\nfirst\nsecond\n"
    assert repo.git.head() == head  # saved, not committed
    assert repo.pending_paths() == {"stories/one/scene.md"}
    assert (await repo.status()).dirty == ()  # the store's own work is not a hand edit

    result = await repo.commit_intent("stories/one", "edit")
    assert result.sha is not None and result.paths == ("stories/one/scene.md",)
    assert committed_seq_from(last_message(repo)) == 2
    assert repo.pending_paths() == set()
    assert (await repo.commit_intent("stories/one", "edit again")).sha is None  # nothing new


async def test_a_retried_save_is_not_applied_twice(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    first = await one.save(repo, payload=op("stories/one/scene.md", add="x"), op_id="same")
    again = await one.save(repo, payload=op("stories/one/scene.md", add="x"), op_id="same")
    assert again.deduplicated and again.seq == first.seq
    assert (repo.config.work_tree / "stories/one/scene.md").read_text() == "start\nx\n"


async def test_edits_that_net_to_nothing_make_no_commit(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    head = repo.git.head()
    await one.save(repo, payload=op("stories/one/scene.md", set="changed\n"), op_id="a")
    await one.save(repo, payload=op("stories/one/scene.md", set="start\n"), op_id="b")
    assert (await repo.commit_intent("stories/one", "edit")).sha is None
    assert repo.git.head() == head


async def test_an_op_the_check_refuses_is_never_logged(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    log = MemoryLog()
    one = tail(log)
    await repo.add_tail(one)

    def refuse(_pending: Sequence[dict[str, str]], new: dict[str, str]) -> None:
        raise ValueError(f"{new['path']} does not exist")

    with pytest.raises(ValueError, match="does not exist"):
        await one.save(repo, payload=op("stories/one/nope.md", add="x"), op_id="a", check=refuse)
    assert log.records == []


async def test_a_new_writer_rebuilds_saved_edits_over_a_dirty_folder(
    make_repo: Any, git_cli: Any, layout: Any, tmp_path: Path
) -> None:
    repo = await seeded(make_repo, git_cli)
    log = MemoryLog()
    one = tail(log)
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    await repo.aclose()

    root = repo.config.work_tree
    (root / "stories/one/scene.md").write_text("half-written garbage\n")  # the old writer died mid-write
    (root / "stories/two/scene.md").write_text("a hand edit elsewhere\n")

    again = GitRepo(repo.config, layout, nats=None)
    await again.add_tail(tail(log))  # before open: open is the takeover
    await again.open()
    try:
        assert (root / "stories/one/scene.md").read_text() == "start\nsaved\n"
        assert (root / "stories/two/scene.md").read_text() == "a hand edit elsewhere\n"  # outside the folder: kept
        assert [item.path for item in (await again.status()).dirty] == ["stories/two/scene.md"]
    finally:
        await again.aclose()


async def test_adding_a_tail_on_the_writer_replays_it(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    log = MemoryLog()
    log.records.append(OpRecord(1, op("stories/one/scene.md", add="from the log"), "a"))
    await repo.add_tail(tail(log))
    assert (repo.config.work_tree / "stories/one/scene.md").read_text() == "start\nfrom the log\n"
    assert repo.pending_paths("stories/one") == {"stories/one/scene.md"}


async def test_a_trailer_ahead_of_the_log_counts_nothing_committed_until_head_moves(
    make_repo: Any, git_cli: Any
) -> None:
    repo = await seeded(make_repo, git_cli)
    old = MemoryLog()
    one = tail(old)
    await repo.add_tail(one)
    for n in range(3):
        await one.save(repo, payload=op("stories/one/scene.md", add=f"old {n}"), op_id=f"old{n}")
    await repo.commit_intent("stories/one", "edit")
    assert committed_seq_from(last_message(repo)) == 3

    fresh = MemoryLog()  # the log was reset: git's trailer (3) is ahead of it
    repo.remove_tail("stories/one")
    again = tail(fresh)
    await repo.add_tail(again)
    for n in range(3):  # the log grows to the stale trailer's own number with no commit
        await again.save(repo, payload=op("stories/one/scene.md", add=f"new {n}"), op_id=f"new{n}")
    assert await again.committed_through(repo) == 0  # sticky: still nothing of this log is committed
    assert (repo.config.work_tree / "stories/one/scene.md").read_text().endswith("new 0\nnew 1\nnew 2\n")

    await repo.commit_intent("stories/one", "edit")  # HEAD moves: the marker heals
    assert await again.committed_through(repo) == 3
    assert repo.pending_paths() == set()


async def test_each_folder_keeps_its_own_trailer_and_commits(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    one, two = tail(MemoryLog(), "stories/one"), tail(MemoryLog(), "stories/two")
    await repo.add_tail(one)
    await repo.add_tail(two)
    for n in range(3):
        await one.save(repo, payload=op("stories/one/scene.md", add=f"{n}"), op_id=f"{n}")
    await two.save(repo, payload=op("stories/two/scene.md", add="two"), op_id="t")

    result = await repo.commit_intent("stories/one", "edit one")
    assert result.paths == ("stories/one/scene.md",)
    assert repo.pending_paths() == {"stories/two/scene.md"}  # the sibling's saved edit is left out
    await repo.commit_intent("stories/two", "edit two")
    assert await one.committed_through(repo) == 3  # the sibling's later commit (Op-Seq 1) doesn't count here
    assert await two.committed_through(repo) == 1


async def test_tails_may_not_overlap(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    await repo.add_tail(tail(MemoryLog(), "stories/one"))
    with pytest.raises(ValueError, match="overlaps"):
        await repo.add_tail(tail(MemoryLog(), "stories"))
    with pytest.raises(ValueError, match="overlaps"):
        await repo.add_tail(tail(MemoryLog(), None))


async def test_a_structural_commit_in_the_folder_takes_the_saved_edits_along(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")

    result = await repo.commit_files({"stories/one/new.md": b"a new entry\n"}, "create an entry")
    assert set(result.paths) == {"stories/one/new.md", "stories/one/scene.md"}
    assert committed_seq_from(last_message(repo)) == 1  # the trailer says the saved edit is in git
    assert repo.pending_paths() == set()
    assert repo.git.dirty() == []

    await repo.commit_files({"stories/two/new.md": b"elsewhere\n"}, "outside the folder")
    assert "Op-Seq" not in last_message(repo)


async def test_a_write_over_a_saved_file_is_refused(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    with pytest.raises(GitStoreError, match="saved edits not yet committed"):
        await repo.commit_files({"stories/one/scene.md": b"whole new text\n"}, "overwrite")
    assert (repo.config.work_tree / "stories/one/scene.md").read_text() == "start\nsaved\n"


async def test_a_hand_commit_in_the_folder_carries_the_trailer(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    (repo.config.work_tree / "stories/one/notes.md").write_text("by hand\n")

    result = await repo.commit_paths(None, "adopt a hand edit")
    assert set(result.paths) == {"stories/one/notes.md", "stories/one/scene.md"}
    assert committed_seq_from(last_message(repo)) == 1


async def test_a_safety_commit_waits_for_the_idle_window(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    head = repo.git.head()
    assert (await repo.commit_intent("stories/one", "safety", idle=timedelta(hours=6))).sha is None
    assert repo.git.head() == head  # the folder's last commit is seconds old
    assert (await repo.commit_intent("stories/one", "safety", idle=timedelta(0))).sha is not None


async def test_the_sweep_commits_saved_edits_left_idle(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli, safety_idle=timedelta(0), sweep_interval=timedelta(milliseconds=50))
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    for _ in range(100):
        if not repo.pending_paths():
            break
        await asyncio.sleep(0.05)
    assert repo.pending_paths() == set()
    assert committed_seq_from(last_message(repo)) == 1


async def test_commit_listeners_hear_every_commit(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    heard: list[CommitResult] = []

    async def listen(result: CommitResult) -> None:
        heard.append(result)

    stop = repo.on_committed(listen)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    assert heard == []  # a save is not a commit
    await repo.commit_intent("stories/one", "edit")
    await repo.commit_files({"stories/two/new.md": b"x\n"}, "create")
    stop()
    await repo.commit_files({"stories/two/other.md": b"y\n"}, "create")
    assert [result.paths for result in heard] == [("stories/one/scene.md",), ("stories/two/new.md",)]


async def test_a_listener_can_tell_the_sweeps_commits_from_an_intents(make_repo: Any, git_cli: Any) -> None:
    """Flips if a commit the sweep made reaches a listener looking like one a caller asked for: a host that meters
    its users' commits counts an intent once and must not count the sweep's commit of the same edits as another."""
    repo = await seeded(make_repo, git_cli, safety_idle=timedelta(0), sweep_interval=timedelta(hours=1))
    one = tail(MemoryLog())
    await repo.add_tail(one)
    heard: list[CommitResult] = []

    async def listen(result: CommitResult) -> None:
        heard.append(result)

    repo.on_committed(listen)
    await repo.commit_files({"stories/two/new.md": b"x\n"}, "create")
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    await repo.sweep()  # the loop's pass, run here: the loop itself sleeps an hour
    assert [(result.paths, result.swept) for result in heard] == [
        (("stories/two/new.md",), False),
        (("stories/one/scene.md",), True),
    ]


async def test_sweep_commits_idle_saved_edits_now_and_says_what_it_made(make_repo: Any, git_cli: Any) -> None:
    """Flips if a host that opened a repository with saved edits must wait for the sweep loop, or must commit them
    itself (as no sweep commit: unmetered apart, and no stale-hand-edit warning)."""
    repo = await seeded(make_repo, git_cli, safety_idle=timedelta(0), sweep_interval=timedelta(hours=1))
    one = tail(MemoryLog())
    await repo.add_tail(one)
    heard: list[CommitResult] = []

    async def listen(result: CommitResult) -> None:
        heard.append(result)

    repo.on_committed(listen)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")

    made = await repo.sweep()

    assert [(result.paths, result.swept) for result in made] == [(("stories/one/scene.md",), True)]
    assert heard == made
    assert repo.pending_paths() == set()
    assert await repo.sweep() == []  # nothing left to commit


async def test_a_save_needs_the_folders_tail(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    with pytest.raises(GitStoreError, match="add_tail first"):
        async with repo.pending("stories/one"):
            pass
    with pytest.raises(GitStoreError, match="no pending tail"):
        await repo.commit_intent("stories/one", "edit")


def test_commit_intent_crosses_the_wire() -> None:
    request = ForwardedRequest(op="commit_intent", scope="stories/one", idle=21600.0, message="edit\n")
    back = decode_request(encode_request(request))
    assert (back.op, back.scope, back.idle, back.message) == ("commit_intent", "stories/one", 21600.0, "edit\n")


def test_the_last_trailer_counts() -> None:
    assert committed_seq_from("edit\n\nOp-Seq: 3\nOp-Seq: 7\n") == 7
    assert committed_seq_from("edit\n") == 0


async def test_without_nats_a_products_operation_runs_here(make_repo: Any) -> None:
    repo = await make_repo()

    async def run(payload: bytes) -> bytes:
        return payload.upper()

    assert await repo.forward("apply_op", b"x", local=run) == b"X"


def test_git_and_value_failures_keep_their_type_across_the_wire() -> None:
    with pytest.raises(GitError) as failed:
        decode_reply(encode_failure(GitError(["commit", "-q"], 128, "fatal: index.lock exists")))
    assert failed.value.returncode == 128 and failed.value.git_args == ("commit", "-q") and failed.value.index_locked
    with pytest.raises(ValueError, match="not a path inside"):
        decode_reply(encode_failure(ValueError("'../x' is not a path inside the working tree")))


def outside_push(origin: Path, tmp_path: Path, git_cli: Any, files: dict[str, str], name: str = "outside") -> str:
    """someone pushes to origin from a clone of their own (a desktop editor, a merged PR)."""
    clone = tmp_path / name
    if not clone.exists():
        git_cli(tmp_path, "clone", "-q", str(origin), str(clone))
    git_cli(clone, "pull", "-q", "--ff-only")
    for path, text in files.items():
        (clone / path).parent.mkdir(parents=True, exist_ok=True)
        (clone / path).write_text(text)
    git_cli(clone, "add", "-A")
    git_cli(clone, "commit", "-qm", "from outside")
    git_cli(clone, "push", "-q", "origin", "HEAD:main")
    head: str = git_cli(clone, "rev-parse", "HEAD")
    return head.strip()


async def test_a_pull_takes_an_outside_push_and_reports_its_rows(
    make_repo: Any, git_cli: Any, origin: Path, tmp_path: Path
) -> None:
    repo = await make_repo(remote_url=str(origin))
    await repo.commit_files({"stories/one/scene.md": b"start\n"}, "a story")
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    seen: list[Any] = []

    async def record(rows: list[Any]) -> None:
        seen.extend(rows)

    repo.on_rows_changed(record)
    pushed = outside_push(
        origin,
        tmp_path,
        git_cli,
        {"aria/keepers/V3/1.json": '{"date_updated": null}\n', "stories/one/scene.md": "start\nby hand\n"},
    )

    result = await repo.pull()
    assert result.sha == pushed == repo.git.head()
    assert set(result.paths) == {"aria/keepers/V3/1.json", "stories/one/scene.md"}
    assert any(row.table == "keepers" and row.pk["tile"] == "1" and not row.local for row in seen)
    # the saved edit is rebuilt on the pulled text
    assert (repo.config.work_tree / "stories/one/scene.md").read_text() == "start\nby hand\nsaved\n"
    assert (await repo.pull()).paths == ()  # nothing more to take


async def test_a_pull_refuses_a_branch_that_diverged_and_changes_nothing(
    make_repo: Any, git_cli: Any, origin: Path, tmp_path: Path
) -> None:
    repo = await make_repo(remote_url=str(origin), push="never")
    await repo.commit_files({"a.md": b"a\n"}, "first")
    await repo.push()
    await repo.commit_files({"b.md": b"b\n"}, "local, not pushed")
    outside_push(origin, tmp_path, git_cli, {"c.md": "c\n"})
    head = repo.git.head()
    with pytest.raises(DivergedError):
        await repo.pull()
    assert repo.git.head() == head and not (repo.config.work_tree / "c.md").exists()


async def test_a_pull_without_an_origin_is_refused(make_repo: Any) -> None:
    repo = await make_repo()
    with pytest.raises(GitStoreError, match="no origin"):
        await repo.pull()


def test_a_diverged_refusal_crosses_the_wire() -> None:
    with pytest.raises(DivergedError) as refused:
        decode_reply(encode_failure(DivergedError("main", "a" * 40, "b" * 40)))
    assert refused.value.head == "a" * 40 and "both moved on" in str(refused.value)


async def test_a_saved_file_moves_with_its_edits_in_one_commit(make_repo: Any, git_cli: Any) -> None:
    # scriob's rename: the new heading is saved as an op, then the file moves to its new name, all one commit
    repo = await seeded(make_repo, git_cli)
    root = repo.config.work_tree
    (root / "stories/one/other.md").write_text("see james\n")
    git_cli(root, "add", "-A")
    git_cli(root, "commit", "-qm", "a reference")
    await repo.sync()
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="# jimmy"), op_id="heading")
    await one.save(repo, payload=op("stories/one/other.md", set="see jimmy\n"), op_id="relabel")
    head = repo.git.head()

    result = await repo.commit_files({}, "rename", moves={"stories/one/scene.md": "stories/one/jimmy.md"})
    assert [entry.sha for entry in repo.git.log(rev=f"{head}..HEAD")] == [result.sha]  # one commit
    assert set(result.paths) == {"stories/one/scene.md", "stories/one/jimmy.md", "stories/one/other.md"}
    assert (root / "stories/one/jimmy.md").read_text() == "start\n# jimmy\n"
    assert not (root / "stories/one/scene.md").exists()
    assert repo.git.show("HEAD", "stories/one/other.md") == b"see jimmy\n"  # the folder's other saved edit too
    assert committed_seq_from(last_message(repo)) == 2  # the trailer covers the tail
    assert repo.pending_paths() == set() and repo.git.dirty() == []

    await one.replay(repo)  # nothing after the trailer: the old file is not brought back
    assert not (root / "stories/one/scene.md").exists()


async def test_a_move_onto_an_existing_file_or_from_a_missing_one_is_refused(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    with pytest.raises(GitStoreError, match="exists"):
        await repo.commit_files({}, "rename", moves={"stories/one/scene.md": "stories/two/scene.md"})
    with pytest.raises(GitStoreError, match="no such file"):
        await repo.commit_files({}, "rename", moves={"stories/one/nope.md": "stories/one/new.md"})
    with pytest.raises(ValueError, match="moved path"):
        await repo.commit_files({"stories/one/new.md": b"x"}, "x", moves={"stories/one/scene.md": "stories/one/new.md"})


async def test_a_second_desync_after_the_heal_is_found_again(make_repo: Any, git_cli: Any) -> None:
    repo = await seeded(make_repo, git_cli)
    first = MemoryLog()
    one = tail(first)
    await repo.add_tail(one)
    for n in range(2):
        await one.save(repo, payload=op("stories/one/scene.md", add=f"a{n}"), op_id=f"a{n}")
    await repo.commit_intent("stories/one", "edit")  # trailer 2

    second = MemoryLog()  # reset: trailer 2 is ahead of it
    repo.remove_tail("stories/one")
    two = tail(second)
    await repo.add_tail(two)
    await two.save(repo, payload=op("stories/one/scene.md", add="b0"), op_id="b0")
    assert await two.committed_through(repo) == 0
    for n in range(1, 5):
        await two.save(repo, payload=op("stories/one/scene.md", add=f"b{n}"), op_id=f"b{n}")
    await repo.commit_intent("stories/one", "edit")  # heals: trailer 5
    assert await two.committed_through(repo) == 5

    third = MemoryLog()  # reset again, behind the newer trailer
    repo.remove_tail("stories/one")
    three = tail(third)
    await repo.add_tail(three)
    for n in range(5):  # grows to the stale trailer's own number with no commit
        await three.save(repo, payload=op("stories/one/scene.md", add=f"c{n}"), op_id=f"c{n}")
    assert await three.committed_through(repo) == 0  # stale again, detected on its own
    assert (repo.config.work_tree / "stories/one/scene.md").read_text().endswith("c3\nc4\n")
    await repo.commit_intent("stories/one", "edit")
    assert await three.committed_through(repo) == 5


async def committed_by_another_log(
    make_repo: Any, git_cli: Any, *, op_id: str = "new-1", line: str = "saved", **settings: Any
) -> tuple[GitRepo, MemoryLog, OpLogTail[dict[str, str]]]:
    """a repository whose newest trailer under ``stories/one`` (``Op-Seq: 1``) was written with a log since deleted
    (its op: id ``old-1``, adding ``committed``), and the fresh log that replaced it, holding one saved edit at that
    same sequence (1), not yet committed."""
    repo = await seeded(make_repo, git_cli, **settings)
    old = MemoryLog()
    one = tail(old)
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="committed"), op_id="old-1")
    await repo.commit_intent("stories/one", "edit")
    assert committed_seq_from(last_message(repo)) == 1

    fresh = MemoryLog()  # the stream was deleted and made again: it numbers from 1
    repo.remove_tail("stories/one")
    again = tail(fresh)
    await repo.add_tail(again)
    saved = await again.save(repo, payload=op("stories/one/scene.md", add=line), op_id=op_id)
    assert saved.seq == 1  # the same number the stale trailer names
    return repo, fresh, again


@pytest.mark.parametrize(
    ("op_id", "line"),
    [("new-1", "saved"), ("old-1", "saved"), ("new-1", "committed")],
    ids=["another-op", "same-id-other-bytes", "same-bytes-other-id"],
)
async def test_a_takeover_keeps_an_edit_saved_at_the_stale_trailers_own_sequence(
    make_repo: Any, git_cli: Any, layout: Any, op_id: str, line: str
) -> None:
    """Flips if a process taking the repository over reads "trailer 1, log head 1" as "op 1 is committed": the edit
    saved in the fresh log at that sequence is put back as HEAD has it, and nothing ever commits it. An op is the
    committed one only with the same id and the same bytes."""
    repo, fresh, _ = await committed_by_another_log(
        make_repo, git_cli, op_id=op_id, line=line, safety_idle=timedelta(0)
    )
    scene = repo.config.work_tree / "stories/one/scene.md"
    expected = f"start\ncommitted\n{line}\n"
    assert scene.read_text() == expected
    await repo.aclose()  # the process stops before any commit

    again = GitRepo(repo.config, layout, nats=None)
    taking = tail(fresh)
    await again.add_tail(taking)  # before open: open is the takeover
    await again.open()
    try:
        assert scene.read_text() == expected
        assert again.pending_paths() == {"stories/one/scene.md"}
        made = await again.sweep()
        assert [result.paths for result in made] == [("stories/one/scene.md",)]
        assert again.git.show("HEAD", "stories/one/scene.md") == expected.encode()
        assert committed_seq_from(last_message(again)) == 1
        assert await taking.committed_through(again) == 1  # the new trailer names this log's op: it counts
        assert await again.sweep() == []
    finally:
        await again.aclose()


async def test_a_takeover_does_not_replay_an_op_its_trailer_took(make_repo: Any, git_cli: Any, layout: Any) -> None:
    """Flips if a trailer that does name this log's op is not believed: the committed op would be replayed onto the
    HEAD that already holds it, and committed twice."""
    repo = await seeded(make_repo, git_cli)
    log = MemoryLog()
    one = tail(log)
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="committed"), op_id="a")
    await repo.commit_intent("stories/one", "edit")
    assert "\nOp-Seq-Hash: " in last_message(repo)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="b")
    await repo.aclose()

    again = GitRepo(repo.config, layout, nats=None)
    taking = tail(log)
    await again.add_tail(taking)
    await again.open()
    try:
        scene = repo.config.work_tree / "stories/one/scene.md"
        assert scene.read_text() == "start\ncommitted\nsaved\n"  # op 1 once, op 2 replayed
        assert await taking.committed_through(again) == 1
        assert [record.op_id for record in await taking.pending_ops(again)] == ["b"]
        await again.commit_intent("stories/one", "edit")
        assert again.git.show("HEAD", "stories/one/scene.md") == b"start\ncommitted\nsaved\n"
        assert committed_seq_from(last_message(again)) == 2
        assert (await again.commit_intent("stories/one", "edit again")).sha is None
    finally:
        await again.aclose()


async def test_a_trailer_without_a_digest_still_counts_and_takes_one_at_the_next_commit(
    make_repo: Any, git_cli: Any
) -> None:
    """Flips if a history written before the digest (``Op-Seq`` alone) stops counting: every op it took would be
    replayed onto a HEAD that holds it. The first commit that takes a saved op writes the checked form."""
    repo = await seeded(make_repo, git_cli)
    root = repo.config.work_tree
    (root / "stories/one/scene.md").write_text("start\na\nb\n")
    git_cli(root, "commit", "-qam", "edit\n\nOp-Seq: 2")
    await repo.sync()
    log = MemoryLog()
    log.records += [
        OpRecord(1, op("stories/one/scene.md", add="a"), "a"),
        OpRecord(2, op("stories/one/scene.md", add="b"), "b"),
    ]
    one = tail(log)
    await repo.add_tail(one)
    assert await one.committed_through(repo) == 2
    assert (root / "stories/one/scene.md").read_text() == "start\na\nb\n"
    assert repo.pending_paths() == set()

    await one.save(repo, payload=op("stories/one/scene.md", add="c"), op_id="c")
    await repo.commit_intent("stories/one", "edit")
    assert repo.git.show("HEAD", "stories/one/scene.md") == b"start\na\nb\nc\n"
    assert committed_seq_from(last_message(repo)) == 3
    assert "\nOp-Seq-Hash: " in last_message(repo)
    assert await one.committed_through(repo) == 3


async def test_a_trailer_without_a_digest_ahead_of_the_log_stays_stale_until_a_commit_under_the_folder(
    make_repo: Any, git_cli: Any
) -> None:
    """Flips if a stale trailer of the old form (``Op-Seq`` alone, so only its number can be read) counts once the
    log catches up with it, or once a commit outside the folder moves HEAD: the saved edits would be dropped."""
    repo = await seeded(make_repo, git_cli)
    root = repo.config.work_tree
    (root / "stories/one/scene.md").write_text("start\nold\n")
    git_cli(root, "commit", "-qam", "edit\n\nOp-Seq: 3")
    await repo.sync()
    fresh = MemoryLog()
    one = tail(fresh)
    await repo.add_tail(one)
    for n in range(3):  # the log grows to the stale trailer's own number with no commit under the folder
        await one.save(repo, payload=op("stories/one/scene.md", add=f"new {n}"), op_id=f"new{n}")
    assert await one.committed_through(repo) == 0
    await repo.commit_files({"stories/two/new.md": b"x\n"}, "create")  # HEAD moves; the folder's trailer does not
    await one.save(repo, payload=op("stories/one/scene.md", add="new 3"), op_id="new3")
    assert await one.committed_through(repo) == 0
    lines = b"start\nold\nnew 0\nnew 1\nnew 2\nnew 3\n"
    assert (root / "stories/one/scene.md").read_bytes() == lines

    await repo.commit_intent("stories/one", "edit")
    assert repo.git.show("HEAD", "stories/one/scene.md") == lines
    assert await one.committed_through(repo) == 4


async def test_a_commit_with_nothing_saved_keeps_the_digest_of_the_op_it_names(make_repo: Any, git_cli: Any) -> None:
    """Flips if a commit under the folder that takes no saved op writes its sequence without the digest: the next
    log to number an op 1 would read that bare trailer as naming its own op."""
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="a"), op_id="a")
    await repo.commit_intent("stories/one", "edit")
    await repo.commit_files({"stories/one/other.md": b"x\n"}, "create")  # under the folder, nothing saved
    assert committed_seq_from(last_message(repo)) == 1

    fresh = MemoryLog()
    fresh.records.append(OpRecord(1, op("stories/one/scene.md", add="b"), "b"))
    assert await tail(fresh).committed_through(repo) == 0


@pytest.mark.parametrize("new_ops", [0, 1, 2, 3], ids=["empty", "short-of-the-trailer", "at-it", "past-it"])
async def test_a_log_made_again_reads_the_trailer_as_stale_and_never_refuses(
    make_repo: Any, git_cli: Any, layout: Any, new_ops: int
) -> None:
    """Flips if a log made again (a memory-only broker restarted, a stream deleted) behind a checked trailer is
    refused, or read as reaching git: every op it holds is pending, whatever its number, and a takeover replays
    them all."""
    repo = await seeded(make_repo, git_cli)
    old = tail(MemoryLog())
    await repo.add_tail(old)
    for n in range(2):
        await old.save(repo, payload=op("stories/one/scene.md", add=f"old {n}"), op_id=f"old{n}")
    await repo.commit_intent("stories/one", "edit")  # Op-Seq: 2, with its digest
    repo.remove_tail("stories/one")

    fresh = MemoryLog()
    again = tail(fresh)
    await repo.add_tail(again)
    for n in range(new_ops):
        await again.save(repo, payload=op("stories/one/scene.md", add=f"new {n}"), op_id=f"new{n}")
    assert await again.committed_through(repo) == 0
    assert [record.op_id for record in await again.pending_ops(repo)] == [f"new{n}" for n in range(new_ops)]
    await repo.aclose()

    taking = GitRepo(repo.config, layout, nats=None)
    await taking.add_tail(tail(fresh))
    await taking.open()
    try:
        expected = "start\nold 0\nold 1\n" + "".join(f"new {n}\n" for n in range(new_ops))
        assert (repo.config.work_tree / "stories/one/scene.md").read_text() == expected
    finally:
        await taking.aclose()


async def old_form_history(make_repo: Any, git_cli: Any, monkeypatch: pytest.MonkeyPatch, when: str) -> GitRepo:
    """a repository whose newest trailer under ``stories/one`` is ``Op-Seq: 2`` alone (no digest: a commit made
    before it existed), committed at ``when`` by the committer's clock."""
    repo = await seeded(make_repo, git_cli)
    root = repo.config.work_tree
    (root / "stories/one/scene.md").write_text("start\nold\n")
    monkeypatch.setenv("GIT_COMMITTER_DATE", when)
    git_cli(root, "commit", "-qam", "edit\n\nOp-Seq: 2")
    monkeypatch.delenv("GIT_COMMITTER_DATE")
    await repo.sync()
    return repo


async def test_ops_logged_after_the_commit_its_bare_trailer_is_on_are_pending_after_a_takeover(
    make_repo: Any, git_cli: Any, layout: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a takeover reads a bare trailer (``Op-Seq: 2``, no digest) as reaching a log made again whose ops
    reached 2: those ops were stored after that commit was made, so it cannot hold them, and they are replayed."""
    repo = await old_form_history(make_repo, git_cli, monkeypatch, "2026-01-01T00:00:00Z")
    fresh = MemoryLog()
    one = tail(fresh)
    await repo.add_tail(one)
    for n in range(2):  # stamped now: long after the commit
        await one.save(repo, payload=op("stories/one/scene.md", add=f"new {n}"), op_id=f"new{n}")
    await repo.aclose()

    taking = GitRepo(repo.config, layout, nats=None)
    again = tail(fresh)
    await taking.add_tail(again)
    await taking.open()
    try:
        scene = repo.config.work_tree / "stories/one/scene.md"
        assert scene.read_text() == "start\nold\nnew 0\nnew 1\n"
        assert await again.committed_through(taking) == 0
        await taking.commit_intent("stories/one", "edit")
        assert taking.git.show("HEAD", "stories/one/scene.md") == b"start\nold\nnew 0\nnew 1\n"
        assert await again.committed_through(taking) == 2  # the new trailer is checked, and names this log's op
    finally:
        await taking.aclose()


@pytest.mark.parametrize(
    ("after_commit", "counted"),
    [
        (timedelta(seconds=-30), 2),  # stored before the commit: it may hold them
        (timedelta(seconds=30), 2),  # within the clock allowance: the number decides, as before
        (timedelta(seconds=61), 0),  # past it: the commit cannot hold them
        (None, 2),  # a log that does not say when it stored an op: the number decides
    ],
    ids=["before", "within-the-allowance", "past-the-allowance", "no-stamp"],
)
async def test_a_bare_trailer_counts_only_for_ops_the_log_stored_before_its_commit(
    make_repo: Any, git_cli: Any, monkeypatch: pytest.MonkeyPatch, after_commit: timedelta | None, counted: int
) -> None:
    """Flips if the stored-time rule moves either way: a stamp past the commit plus the clock allowance must make a
    bare trailer stale, and anything else (before it, within the allowance, no stamp) must leave the number rule."""
    when = datetime(2026, 6, 1, 12, 0, tzinfo=UTC)
    repo = await old_form_history(make_repo, git_cli, monkeypatch, when.isoformat())
    log = MemoryLog()
    stamp = None if after_commit is None else when + after_commit
    log.records += [OpRecord(n, op("stories/one/scene.md", add=f"op {n}"), f"op{n}", stored_at=stamp) for n in (1, 2)]
    assert await tail(log).committed_through(repo) == counted


@pytest.mark.parametrize(
    ("one_ops", "two_ops", "refused"),
    [(1, 1, True), (1, 2, True), (0, 0, False)],
    ids=["same-number-other-ops", "other-numbers", "both-at-0"],
)
async def test_one_commit_across_two_pending_folders_needs_one_value_of_each_trailer(
    make_repo: Any, git_cli: Any, one_ops: int, two_ops: int, refused: bool
) -> None:
    """Flips if a commit touching the folders of two pending tails is made when their trailers differ (at other
    numbers, or at one number with other ops, whose digests differ), so one folder's trailer would name the other's
    op; or is refused when both sit at 0 and carry the same bare ``Op-Seq: 0``. A refusal changes nothing."""
    repo = await seeded(make_repo, git_cli)
    root = repo.config.work_tree
    logs = {"one": MemoryLog(), "two": MemoryLog()}
    for name, count in (("one", one_ops), ("two", two_ops)):
        folder = tail(logs[name], f"stories/{name}")
        await repo.add_tail(folder)
        for n in range(count):
            await folder.save(repo, payload=op(f"stories/{name}/scene.md", add=f"{name} {n}"), op_id=f"{name}{n}")
    head = repo.git.head()
    scenes = {name: (root / f"stories/{name}/scene.md").read_bytes() for name in logs}
    records = {name: list(log.records) for name, log in logs.items()}
    pending = repo.pending_paths()
    files = {"stories/one/new.md": b"x\n", "stories/two/new.md": b"y\n"}

    if refused:
        with pytest.raises(GitStoreError, match="commit them apart"):
            await repo.commit_files(files, "across")
        assert repo.git.head() == head
        assert not (root / "stories/one/new.md").exists() and not (root / "stories/two/new.md").exists()
        assert {name: (root / f"stories/{name}/scene.md").read_bytes() for name in logs} == scenes
        assert {name: list(log.records) for name, log in logs.items()} == records
        assert repo.pending_paths() == pending
    else:
        result = await repo.commit_files(files, "across")
        assert result.sha is not None
        assert committed_seq_from(last_message(repo)) == 0
        assert "Op-Seq-Hash" not in last_message(repo)


class PurgingLog(MemoryLog):
    """a log that, once ``purged``, refuses every replay as a JetStream stream purged past its start does."""

    def __init__(self) -> None:
        super().__init__()
        self.purged = False

    async def replay(self, from_seq: int) -> AsyncIterator[OpRecord]:
        if self.purged:
            raise OpLogError(f"op-log replay cannot start at {from_seq}: purged or trimmed")
        async for record in super().replay(from_seq):
            yield record


async def test_a_sweep_goes_on_past_a_folder_whose_op_log_refuses(
    make_repo: Any, git_cli: Any, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if one folder's op-log failing (a stream purged past its trailer's op) ends the sweep's pass: the
    folders after it would never be committed, nor hand edits warned about, on any pass."""
    repo = await seeded(make_repo, git_cli, safety_idle=timedelta(0), sweep_interval=timedelta(hours=1))
    broken = PurgingLog()
    one, two = tail(broken, "stories/one"), tail(MemoryLog(), "stories/two")
    await repo.add_tail(one)  # first: the sweep reaches it before the healthy folder
    await repo.add_tail(two)
    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="a")
    await two.save(repo, payload=op("stories/two/scene.md", add="saved"), op_id="b")
    broken.purged = True

    with caplog.at_level(logging.WARNING, logger="threetears.core.backends.git.repo"):
        made = await repo.sweep()

    assert [result.paths for result in made] == [("stories/two/scene.md",)]
    failed = [record for record in caplog.records if "git_store.safety_commit.failed" in record.getMessage()]
    assert [record.extra_data["scope"] for record in failed] == ["stories/one"]  # type: ignore[attr-defined]
    assert "OpLogError" in failed[0].extra_data["error"]  # type: ignore[attr-defined]


async def test_a_log_missing_the_op_its_trailer_names_is_refused(make_repo: Any, git_cli: Any) -> None:
    """Flips if a log that lost the op git's trailer names, while holding later ones, is read as stale (every op
    replayed onto HEAD again) or as current (an unchecked guess): neither can be told, so the tail says so."""
    repo = await seeded(make_repo, git_cli)
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="a"), op_id="a")
    await repo.commit_intent("stories/one", "edit")  # Op-Seq: 1, with its digest

    trimmed = MemoryLog()
    trimmed.records.append(OpRecord(2, op("stories/one/scene.md", add="b"), "b"))
    with pytest.raises(GitStoreError, match="no longer holds"):
        await tail(trimmed).committed_through(repo)


async def test_a_commit_elsewhere_does_not_make_the_stale_trailer_count(make_repo: Any, git_cli: Any) -> None:
    """Flips if a commit outside the folder (it moves HEAD, not the folder's trailer) clears the stale verdict: the
    fresh log has caught up with the stale number, so the edit saved there would count as committed and the next
    save, rebuilt from HEAD, would leave it out."""
    repo, _, one = await committed_by_another_log(make_repo, git_cli)
    await repo.commit_files({"stories/two/new.md": b"x\n"}, "create")  # HEAD moves; stories/one's trailer does not

    await one.save(repo, payload=op("stories/one/scene.md", add="later"), op_id="new-2")
    assert await one.committed_through(repo) == 0
    result = await repo.commit_intent("stories/one", "edit")
    assert result.paths == ("stories/one/scene.md",)
    assert repo.git.show("HEAD", "stories/one/scene.md") == b"start\ncommitted\nsaved\nlater\n"
    assert committed_seq_from(last_message(repo)) == 2


def test_moves_cross_the_wire() -> None:
    request = ForwardedRequest(op="commit_files", files={}, moves={"a.md": "b.md"}, message="rename\n")
    assert decode_request(encode_request(request)).moves == {"a.md": "b.md"}


async def test_a_file_saved_but_never_committed_moves_and_leaves_nothing_behind(make_repo: Any, git_cli: Any) -> None:
    # scriob's create-then-rename: the entry exists only as saved edits when it is renamed
    repo = await seeded(make_repo, git_cli)
    root = repo.config.work_tree
    one = tail(MemoryLog())
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/james.md", set="# james\n"), op_id="create")
    assert repo.git.show("HEAD", "stories/one/james.md") is None  # never committed

    result = await repo.commit_files({}, "rename", moves={"stories/one/james.md": "stories/one/jimmy.md"})
    assert result.sha is not None
    assert not (root / "stories/one/james.md").exists()
    assert repo.git.show("HEAD", "stories/one/jimmy.md") == b"# james\n"
    assert repo.git.show("HEAD", "stories/one/james.md") is None
    assert repo.git.dirty() == []


async def test_a_cancelled_commit_finishes_before_the_cancel_gets_out(make_repo: Any) -> None:
    repo = await make_repo()
    real = repo.git.commit

    def slow(*args: Any, **kwargs: Any) -> str:
        time.sleep(0.4)
        made: str = real(*args, **kwargs)
        return made

    repo.git.commit = slow
    task = asyncio.create_task(repo.commit_files({"a.md": b"a\n"}, "slow"))
    await asyncio.sleep(0.1)
    task.cancel()
    with pytest.raises(asyncio.CancelledError):
        await task
    # the commit ran to its end before the cancel was let out, so nothing was left half written
    assert repo.git.show("HEAD", "a.md") == b"a\n"
    assert repo.git.dirty() == []
    assert not repo.git.git_path("git-store/inflight.json").exists()


# trimming the op-log once origin has the commit


class TrimmingLog(MemoryLog):
    """a log that trims as a JetStream stream purged up to a sequence does: the numbering is kept, and a replay
    from below the first op it still holds is refused. ``fail`` makes every trim raise it."""

    def __init__(self, *, fail: Exception | None = None) -> None:
        super().__init__()
        self.first_seq = 1
        self.trims: list[int] = []
        self.fail = fail

    async def last_seq(self) -> int:
        return self.records[-1].seq if self.records else self.first_seq - 1

    async def trim(self, *, keep_from: int) -> None:
        if keep_from < 1:
            raise ValueError(f"keep_from must be >= 1, got {keep_from}")
        self.trims.append(keep_from)
        if self.fail is not None:
            raise self.fail
        self.records = [record for record in self.records if record.seq >= keep_from]
        self.first_seq = max(self.first_seq, keep_from)

    async def replay(self, from_seq: int) -> AsyncIterator[OpRecord]:
        last = await self.last_seq()
        if from_seq <= last and from_seq < self.first_seq:
            raise OpLogTrimmedError(
                f"op-log replay cannot start at {from_seq}: purged or trimmed",
                from_seq=from_seq,
                first_seq=self.first_seq,
                last_seq=last,
            )
        async for record in super().replay(from_seq):
            yield record


def held(log: MemoryLog) -> list[int]:
    return [record.seq for record in log.records]


async def test_a_pushed_commit_trims_the_log_to_the_op_its_trailer_names(
    make_repo: Any, git_cli: Any, layout: Any, origin: Path
) -> None:
    """Flips if a push leaves every op in the log (it grows until the broker restarts), or trims the op the newest
    trailer names: the committed-through check reads that op back, here and in the process that takes over."""
    repo = await seeded(make_repo, git_cli, remote_url=str(origin))
    log = TrimmingLog()
    one = tail(log)
    await repo.add_tail(one)
    for n in range(3):
        await one.save(repo, payload=op("stories/one/scene.md", add=f"a{n}"), op_id=f"a{n}")
    result = await repo.commit_intent("stories/one", "edit")
    assert result.pushed and committed_seq_from(last_message(repo)) == 3
    assert held(log) == [3]  # op 3 stays: the trailer names it
    assert await one.committed_through(repo) == 3

    await one.save(repo, payload=op("stories/one/scene.md", add="saved"), op_id="b")  # seq 4, never committed
    await repo.aclose()
    again = GitRepo(repo.config, layout, nats=None)
    taking = tail(log)
    await again.add_tail(taking)
    await again.open()  # the takeover reads trailer 3 and replays op 4
    try:
        scene = again.config.work_tree / "stories/one/scene.md"
        assert scene.read_text() == "start\na0\na1\na2\nsaved\n"
        assert again.pending_paths() == {"stories/one/scene.md"}
        made = await again.commit_intent("stories/one", "edit")
        assert made.pushed and committed_seq_from(last_message(again)) == 4
        assert held(log) == [4]
        assert again.git.show("HEAD", "stories/one/scene.md") == b"start\na0\na1\na2\nsaved\n"
    finally:
        await again.aclose()


async def test_a_push_that_fails_trims_nothing_and_the_next_one_does(
    make_repo: Any, git_cli: Any, origin: Path
) -> None:
    """Flips if the log is trimmed for a commit origin never took: a clone taking over from origin would read the
    older trailer there, whose op the log no longer holds, and every saved edit would be refused."""
    repo = await seeded(make_repo, git_cli, remote_url=str(origin))
    log = TrimmingLog()
    one = tail(log)
    await repo.add_tail(one)
    for n in range(2):
        await one.save(repo, payload=op("stories/one/scene.md", add=f"a{n}"), op_id=f"a{n}")
    gone = origin.rename(origin.with_name("gone.git"))
    result = await repo.commit_intent("stories/one", "edit")
    assert result.sha is not None and not result.pushed
    assert held(log) == [1, 2] and log.trims == []

    gone.rename(origin)
    assert await repo.push()
    assert held(log) == [2]


def _trims_skipped(caplog: pytest.LogCaptureFixture) -> list[str]:
    """why each push origin took trimmed nothing, as the tail said it at DEBUG."""
    return [
        record.__dict__["extra_data"]["why"]
        for record in caplog.records
        if record.levelno == logging.DEBUG and "git_store.tail.trim_skipped" in record.getMessage()
    ]


async def test_a_stale_trailer_trims_nothing(
    make_repo: Any, git_cli: Any, origin: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a push trims to the number a stale trailer names: that trailer was written with a log since made
    again, so op 1 of this log is a saved edit no commit has, and trimming to 2 would lose it; or if the skip says
    nothing, so a folder whose trailer stays stale grows its log unseen."""
    repo = await seeded(make_repo, git_cli, remote_url=str(origin), push="never")
    old = tail(MemoryLog())
    await repo.add_tail(old)
    for n in range(2):
        await old.save(repo, payload=op("stories/one/scene.md", add=f"old{n}"), op_id=f"old{n}")
    await repo.commit_intent("stories/one", "edit")  # Op-Seq: 2, not pushed
    repo.remove_tail("stories/one")

    fresh = TrimmingLog()  # the stream was made again; its ops 1..3 are saved, never committed
    again = tail(fresh)
    await repo.add_tail(again)
    for n in range(3):
        await again.save(repo, payload=op("stories/one/scene.md", add=f"new{n}"), op_id=f"new{n}")
    assert await again.committed_through(repo) == 0

    with caplog.at_level(logging.DEBUG, logger="threetears.core.backends.git.tail"):
        assert await repo.push()
    assert held(fresh) == [1, 2, 3] and fresh.trims == []
    assert _trims_skipped(caplog) == ["the newest trailer, at 2, is stale: another op holds that number"]


async def test_a_folder_with_no_trailer_trims_nothing(
    make_repo: Any, git_cli: Any, origin: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a push of a commit under the folder that carries no trailer (a hand commit) trims the log: nothing
    of it is in git; or if the skip says nothing."""
    repo = await seeded(make_repo, git_cli, remote_url=str(origin), push="never")  # the hand commit: no trailer
    log = TrimmingLog()
    one = tail(log)
    await repo.add_tail(one)
    for n in range(2):
        await one.save(repo, payload=op("stories/one/scene.md", add=f"a{n}"), op_id=f"a{n}")

    with caplog.at_level(logging.DEBUG, logger="threetears.core.backends.git.tail"):
        assert await repo.push()
    assert held(log) == [1, 2] and log.trims == []
    assert _trims_skipped(caplog) == ["no commit under the folder carries a trailer"]


async def test_a_log_that_cannot_trim_keeps_every_op_and_says_so(
    make_repo: Any, git_cli: Any, origin: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a push over a log with no trim(keep_from=) passes in silence: its folder's log grows for ever."""
    repo = await seeded(make_repo, git_cli, remote_url=str(origin), push="never")
    log = MemoryLog()
    one = tail(log)
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="a"), op_id="a")
    await repo.commit_intent("stories/one", "edit")

    with caplog.at_level(logging.DEBUG, logger="threetears.core.backends.git.tail"):
        assert await repo.push()
    assert _trims_skipped(caplog) == ["the op-log has no trim(keep_from=), so it keeps every op"]


async def test_a_trim_that_fails_is_logged_and_the_commit_and_push_stand(
    make_repo: Any, git_cli: Any, origin: Path, caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a log refusing the trim fails the commit or the push (both already happened) or goes unlogged."""
    repo = await seeded(make_repo, git_cli, remote_url=str(origin))
    log = TrimmingLog(fail=OpLogError("op-log trim failed: broker gone"))
    one = tail(log)
    await repo.add_tail(one)
    await one.save(repo, payload=op("stories/one/scene.md", add="a"), op_id="a")
    await one.save(repo, payload=op("stories/one/scene.md", add="b"), op_id="b")

    with caplog.at_level(logging.WARNING, logger="threetears.core.backends.git.repo"):
        result = await repo.commit_intent("stories/one", "edit")

    assert result.sha is not None and result.pushed
    assert git_cli(origin, "rev-parse", "main").strip() == result.sha
    assert log.trims == [2] and held(log) == [1, 2]
    failed = [record for record in caplog.records if "git_store.tail.trim_failed" in record.getMessage()]
    assert [record.extra_data["scope"] for record in failed] == ["stories/one"]  # type: ignore[attr-defined]
    assert "OpLogError" in failed[0].extra_data["error"]  # type: ignore[attr-defined]


async def test_only_the_folders_a_push_carried_a_commit_for_are_trimmed(
    make_repo: Any, git_cli: Any, origin: Path
) -> None:
    """Flips if every folder's log is read and trimmed on every push, whatever it carried: one folder's commit
    would cost a read of every other folder's log."""
    repo = await seeded(make_repo, git_cli, remote_url=str(origin))
    first, second = TrimmingLog(), TrimmingLog()
    one, two = tail(first, "stories/one"), tail(second, "stories/two")
    await repo.add_tail(one)
    await repo.add_tail(two)
    await two.save(repo, payload=op("stories/two/scene.md", add="b"), op_id="b")
    await repo.commit_intent("stories/two", "edit")
    assert second.trims == [1]

    await one.save(repo, payload=op("stories/one/scene.md", add="a"), op_id="a")
    await repo.commit_intent("stories/one", "edit")
    assert first.trims == [1] and second.trims == [1]


# a takeover whose clone could not catch up with origin, after the log was trimmed


class ServingNats(FakeNatsClient):
    """the in-memory NATS double, able to carry a writer: it holds the lease in the double's KV and takes the forward
    subscriptions a writer serves. Nothing is forwarded in these tests, so a subscription is never delivered to."""

    async def subscribe(
        self, subject: Any, *, cb: Any, queue: str | None = None, deadletter_on_failure: bool = True
    ) -> object:
        return object()

    async def flush(self) -> None:
        return None


def unreachable_origin(*args: Any, **kwargs: Any) -> None:
    raise GitError(["fetch", "-q", "origin"], 128, "fatal: Could not read from remote repository.")


async def until(check: Any, *, within: float = 10.0) -> None:
    deadline = time.monotonic() + within
    while not check():
        if time.monotonic() > deadline:
            raise AssertionError("the condition never held")
        await asyncio.sleep(0.05)


async def lagging_clone_of_a_trimmed_log(layout: Any, nats: ServingNats, config: Any) -> TrimmingLog:
    """pod a commits op 1 (trailer 1); pod b clones origin there and stops; pod a commits ops 2 and 3 (trailer 3,
    pushed, the log trimmed to op 3), saves op 4 without committing it, and stops, giving the lease up. Pod b's clone
    is left at trailer 1, which names an op the log no longer holds."""
    a = GitRepo(config("a"), layout, nats=nats)  # type: ignore[arg-type]  # the double stands in for NatsClient
    await a.open()
    assert a.is_writer
    await a.commit_files({"stories/one/scene.md": b"start\n"}, "a story")
    log = TrimmingLog()
    one = tail(log)
    await a.add_tail(one)
    await one.save(a, payload=op("stories/one/scene.md", add="first"), op_id="op-1")
    await a.commit_intent("stories/one", "edit")

    b = GitRepo(config("b"), layout, nats=nats)  # type: ignore[arg-type]  # the double stands in for NatsClient
    await b.open()  # a reader: its own clone of origin, at trailer 1
    assert not b.is_writer
    await b.aclose()

    for n, text in ((2, "second"), (3, "third")):
        await one.save(a, payload=op("stories/one/scene.md", add=text), op_id=f"op-{n}")
    result = await a.commit_intent("stories/one", "edit")
    assert result.pushed and held(log) == [3]
    await one.save(a, payload=op("stories/one/scene.md", add="saved"), op_id="op-4")
    await a.aclose()
    return log


def pod_config(tmp_path: Path, origin: Path, seed: SecretStr) -> Any:
    def config(name: str, **settings: Any) -> GitRepoConfig:
        settings.setdefault("watch_interval", timedelta(hours=1))
        return GitRepoConfig(
            work_tree=tmp_path / name,
            key="characters",
            remote_url=str(origin),
            clone="own",
            forward_signing_seed=seed,
            **settings,
        )

    return config


async def test_a_takeover_that_cannot_fetch_past_a_trimmed_log_gives_the_lease_back_and_the_next_claim_takes_over(
    tmp_path: Path, origin: Path, layout: Any, caplog: pytest.LogCaptureFixture, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if a process that won the lease but could not fetch origin, on a clone whose trailer names an op the
    log has trimmed, raises out of the claim (opening the repository fails, and nothing tries again), stays the
    writer of a working tree it could not make current, or leaves saved edits half replayed: it must give the lease
    back as a reader, say which folder and which sequences, and take over at its next claim once the fetch works,
    with every saved edit there."""
    monkeypatch.setenv("THREETEARS_NATS_SUBJECT_NAMESPACE", "gitstoreunit")
    nats = ServingNats()
    config = pod_config(tmp_path, origin, new_signing_seed())
    log = await lagging_clone_of_a_trimmed_log(layout, nats, config)

    again = GitRepo(config("b", watch_interval=timedelta(milliseconds=100)), layout, nats=nats)  # type: ignore[arg-type]
    again.git.fetch = unreachable_origin  # type: ignore[method-assign]
    other = MemoryLog()  # a second folder, rebuilt first, whose saved edit must not be left behind half a takeover
    other.records.append(OpRecord(1, op("stories/two/scene.md", add="other"), "two-1"))
    await again.add_tail(tail(other, "stories/two"))
    await again.add_tail(tail(log))
    with caplog.at_level(logging.WARNING, logger="threetears.core.backends.git.repo"):
        await again.open()  # wins the free lease; the takeover gives it back
    try:
        assert not again.is_writer
        deferred = [record for record in caplog.records if "git_store.takeover.deferred" in record.getMessage()]
        assert deferred, "the deferred takeover was not logged"
        said = deferred[0].extra_data  # type: ignore[attr-defined]
        assert (said["scope"], said["replay_from_seq"], said["log_first_seq"]) == ("stories/one", 1, 3)
        assert said["origin_fetched"] is False
        scene = tmp_path / "b/stories/one/scene.md"
        assert scene.read_text() == "start\nfirst\n"  # HEAD's text: nothing replayed onto the older HEAD
        assert not (tmp_path / "b/stories/two/scene.md").exists()  # the folder rebuilt first is put back too
        assert again.pending_paths() == set()
        assert held(log) == [3, 4]  # nothing dropped

        del again.git.fetch  # origin answers again
        await until(lambda: again.is_writer)  # the watch loop claims again
        assert scene.read_text() == "start\nfirst\nsecond\nthird\nsaved\n"
        assert (tmp_path / "b/stories/two/scene.md").read_text() == "other\n"
        assert again.pending_paths() == {"stories/one/scene.md", "stories/two/scene.md"}
        result = await again.commit_intent("stories/one", "edit")
        assert result.pushed and committed_seq_from(last_message(again)) == 4
        assert again.git.show("HEAD", "stories/one/scene.md") == b"start\nfirst\nsecond\nthird\nsaved\n"
        assert held(log) == [4]
    finally:
        await again.aclose()


async def test_without_nats_a_takeover_that_cannot_fetch_past_a_trimmed_log_refuses_to_open(
    tmp_path: Path, origin: Path, layout: Any, monkeypatch: pytest.MonkeyPatch
) -> None:
    """Flips if, with no lease to give back (without NATS this process is always the writer), a takeover that could
    not rebuild a folder's saved edits opens anyway, or replays them onto its older HEAD: it must refuse to open,
    and a later open whose fetch works must take over with every saved edit there."""
    monkeypatch.setenv("THREETEARS_NATS_SUBJECT_NAMESPACE", "gitstoreunit")
    config = pod_config(tmp_path, origin, new_signing_seed())
    log = await lagging_clone_of_a_trimmed_log(layout, ServingNats(), config)

    alone = GitRepo(config("b"), layout, nats=None)
    alone.git.fetch = unreachable_origin  # type: ignore[method-assign]
    await alone.add_tail(tail(log))
    with pytest.raises(TakeoverDeferredError, match="stories/one") as refused:
        await alone.open()
    assert refused.value.scope == "stories/one"
    assert isinstance(refused.value.__cause__, OpLogTrimmedError)
    assert (tmp_path / "b/stories/one/scene.md").read_text() == "start\nfirst\n"
    assert held(log) == [3, 4]

    later = GitRepo(config("b"), layout, nats=None)
    await later.add_tail(tail(log))
    await later.open()
    try:
        assert (tmp_path / "b/stories/one/scene.md").read_text() == "start\nfirst\nsecond\nthird\nsaved\n"
    finally:
        await later.aclose()
