"""saved but not yet committed: a pending tail of edits under one folder, and the op-log that holds it.

Some products save an edit at once but commit only when the user means it (a file switch, an accept,
a checkpoint) or after a quiet stretch (scriob: an edit is saved in a NATS op-log and in the working
tree, and committed on Save or by the 6-hour safety commit). Between the save and the commit the
working tree holds changes no commit has; they are the store's own work, not a hand edit.

A :class:`PendingTail` is that work for one folder of a repository (its ``scope``; ``None`` for the
whole repository). The repository asks it to rebuild the uncommitted files (:meth:`PendingTail.replay`)
when it becomes the writer, before a commit that takes them, and when the commit intent comes; and for
the trailers that commit carries (:meth:`PendingTail.trailers`), which say how far the commits reach.

:class:`OpLogTail` is the tail kept in a :class:`threetears.nats.OpLog`, lifted from scriob's
coordinator. Each commit carries ``Op-Seq: <n>``: every op up to ``n`` is in git. The ops after it are
the tail; after a crash or a writer change they are replayed onto HEAD. The op type and how ops change
a file stay the product's (``decode``, ``apply``).

A sequence alone cannot say whether an op is in git. When the op-log is younger than git (its stream
deleted and made again, a fresh stream beside a cloned history), the last trailer names a number the new
log numbers again: ``trailer 1, log head 1`` reads as "op 1 is committed" when op 1 of this log is a
saved edit no commit has, and a replay from HEAD drops it with no error. So each commit also carries
``Op-Seq-Hash: <digest>``, a digest of the id and bytes of the op its ``Op-Seq`` names. The trailer counts
only while the log holds that same op at that number; otherwise it is stale, and every logged op is
uncommitted (committed-through 0) until a commit under the scope writes a trailer of its own. That is
decided from git and the log each time, so a process taking the repository over reaches the same verdict
as the one that saved the edit.

A trailer from before the digest (``Op-Seq`` alone) names no op, so its commit's own time is what is
read. An op the stream stored after that commit was made cannot be in it: when the log stored the op at
the trailer's number later than the commit's committer time plus a 60-second allowance, the trailer is
stale, decided from the stream's stored time and git, so a takeover reaches it too. The two times come
from two clocks (the broker's and the committing process's), and the allowance covers their skew and
git's whole seconds. Within it, or from a log that does not stamp its ops, the number decides: the
trailer is stale when it is ahead of the log, and stays so, in this process, until a newer trailer commit
under the scope. Either way it becomes the checked form at the next commit under the scope.

Only the op the newest trailer names and the ops after it are read again, so once origin holds that commit the
ops below it are dropped from the log (:meth:`OpLogTail.pushed`, which :class:`GitRepo` calls after a push that
carried a commit under the scope). Never before origin has it: a clone that lacks the commit would read an older
trailer, whose op the log no longer holds.
"""

from __future__ import annotations

import asyncio
import hashlib
import inspect
import re
from collections.abc import AsyncIterator, Awaitable, Callable, Mapping, Sequence
from dataclasses import dataclass
from datetime import timedelta
from typing import TYPE_CHECKING, Final, Generic, Protocol, TypeVar, runtime_checkable

from threetears.observe import get_logger

from threetears.core.backends.git.errors import GitStoreError

if TYPE_CHECKING:
    from threetears.core.backends.git.repo import GitRepo
    from threetears.nats.oplog import AppendResult, OpRecord

__all__ = ["OpLogLike", "OpLogTail", "PendingTail", "PushedTail", "committed_seq_from"]

log = get_logger(__name__)

OpT = TypeVar("OpT")

#: the trailer key a commit records its committed-through sequence under.
DEFAULT_TRAILER: Final[str] = "Op-Seq"
_TRAILER_KEY: Final[re.Pattern[str]] = re.compile(r"[A-Za-z0-9][A-Za-z0-9-]*")
#: what the companion trailer's key adds to the sequence trailer's (``Op-Seq-Hash``).
_HASH_SUFFIX: Final[str] = "-Hash"
#: hex digits of the op digest a commit records: 64 bits, against a handful of ops that could share a number.
_HASH_DIGITS: Final[int] = 16
#: how far the broker's clock (an op's stored time) may run ahead of a committing process's (a commit's committer
#: time, in whole seconds) before an op stored after a commit is told from one stored before it. Hosts kept by NTP
#: differ by milliseconds; past this, a trailer without a digest whose commit is older than the op at its number
#: is stale. Too small, and a skewed broker would make a current trailer stale (its ops replayed onto a HEAD that
#: holds them); too large, and edits made again within it after a commit fall back to the number.
_CLOCK_ALLOWANCE: Final[timedelta] = timedelta(seconds=60)


@runtime_checkable
class PendingTail(Protocol):
    """saved work under one folder that no commit has yet.

    :ivar scope: the folder, relative to the root (``"stories/one"``); ``None`` for the whole repository
    """

    scope: str | None

    async def replay(self, repo: GitRepo) -> Sequence[str]:
        """write the uncommitted work into the working tree, rebuilt from HEAD. Runs on the writer, under
        the repository's lock; the same tail gives the same bytes every time.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: every path the tail touches, relative to the root
        :rtype: Sequence[str]
        """
        ...

    async def trailers(self, repo: GitRepo) -> Mapping[str, str]:
        """the trailers of a commit that takes everything the last :meth:`replay` wrote.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: ``Key: value`` lines (``{"Op-Seq": "41"}``)
        :rtype: Mapping[str, str]
        """
        ...


class OpLogLike(Protocol):
    """what :class:`OpLogTail` needs of an op-log (:class:`threetears.nats.OpLog` has it)."""

    async def append(self, *, payload: bytes, op_id: str, expected_last_seq: int) -> AppendResult:
        """append one op, only if the log's last sequence is still ``expected_last_seq``.

        :param payload: the op's bytes
        :ptype payload: bytes
        :param op_id: the op's id, so a retried append is not logged twice
        :ptype op_id: str
        :param expected_last_seq: the last sequence the caller read
        :ptype expected_last_seq: int
        :return: where the op landed
        :rtype: AppendResult
        """
        ...

    def replay(self, from_seq: int) -> AsyncIterator[OpRecord]:
        """the ops from ``from_seq`` on, in order.

        :param from_seq: the first sequence wanted
        :ptype from_seq: int
        :return: the ops
        :rtype: AsyncIterator[OpRecord]
        """
        ...

    async def last_seq(self) -> int:
        """the sequence of the log's newest op (0 when empty).

        :return: the sequence
        :rtype: int
        """
        ...


@runtime_checkable
class _TrimmableOpLog(Protocol):
    """an :class:`OpLogLike` that can drop the ops no reader needs again, with ``trim(keep_from=)``
    (:class:`threetears.nats.OpLog` can). A log without it keeps every op; :class:`OpLogTail` trims only a log with it.
    """

    async def trim(self, *, keep_from: int) -> None:
        """drop every op below ``keep_from``; it and every op after stay, numbered as they were.

        :param keep_from: the first sequence to keep
        :ptype keep_from: int
        :return: None
        :rtype: None
        """
        ...


@runtime_checkable
class PushedTail(Protocol):
    """a :class:`PendingTail` told when origin holds every commit under its folder, so it can let go of what no
    reader needs again. A tail that is not one is never told. :class:`OpLogTail` is one.

    :ivar scope: the folder, relative to the root; ``None`` for the whole repository
    """

    scope: str | None

    async def pushed(self, repo: GitRepo) -> None:
        """origin took a push carrying a commit under the folder. Runs on the writer, under the repository's lock.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: None
        :rtype: None
        """
        ...


def committed_seq_from(message: str, trailer: str = DEFAULT_TRAILER) -> int:
    """the committed-through sequence a commit message records: its last ``trailer`` line (none: 0).

    :param message: the whole message
    :ptype message: str
    :param trailer: the trailer key
    :ptype trailer: str
    :return: the sequence
    :rtype: int
    """
    found = re.findall(rf"^{re.escape(trailer)}:\s*(\d+)\s*$", message, flags=re.MULTILINE)
    return int(found[-1]) if found else 0


def _op_digest(record: OpRecord) -> str:
    """the digest a commit records of the op its sequence trailer names: its id and its bytes.

    :param record: the op
    :ptype record: OpRecord
    :return: hex digits
    :rtype: str
    """
    op_id = record.op_id.encode("utf-8", "surrogatepass")
    digest = hashlib.sha256(b"%d:" % len(op_id) + op_id + record.payload)
    return digest.hexdigest()[:_HASH_DIGITS]


def _recorded_digest(message: str, key: str) -> str | None:
    """the op digest a commit message records: its last ``key`` line (none: ``None``).

    :param message: the whole message
    :ptype message: str
    :param key: the companion trailer's key
    :ptype key: str
    :return: the digest
    :rtype: str | None
    """
    found = re.findall(rf"^{re.escape(key)}:\s*([0-9a-f]+)\s*$", message, flags=re.MULTILINE)
    return str(found[-1]) if found else None


@dataclass(frozen=True, slots=True)
class _Read:
    """what git and the log say together: how far git reaches, the op it names there, and the ops after.

    :ivar committed: the committed-through sequence
    :ivar named: the op at ``committed``, when it was read (a checked trailer); ``None`` otherwise
    :ivar pending: the logged ops after ``committed``
    :ivar unreached: why git reaches no op of this log, when ``named`` is ``None``: no trailer, one at 0, or a stale
        one, and why it is stale
    """

    committed: int
    named: OpRecord | None
    pending: list[OpRecord]
    unreached: str = ""


class OpLogTail(Generic[OpT]):
    """the uncommitted ops after the last commit's ``Op-Seq`` trailer, as a :class:`PendingTail`.

    Save an edit with :meth:`save` (on the writer: a product forwards its own save there with
    :meth:`GitRepo.serve` / :meth:`GitRepo.forward`); commit with :meth:`GitRepo.commit_intent`.

    The log must keep every op after the newest trailer and the op that trailer names: the committed-through
    check reads that op back (a :class:`threetears.nats.OpLog` refuses a replay from an op it no longer holds).
    Once origin holds that trailer's commit, the ops below it are never read again, so the tail trims them
    (:meth:`pushed`, on a log with ``trim(keep_from=)``).

    :ivar scope: the folder its ops change; ``None`` for the whole repository
    :ivar oplog: the log
    :ivar trailer: the trailer key
    """

    def __init__(
        self,
        oplog: OpLogLike,
        *,
        scope: str | None,
        decode: Callable[[bytes], OpT],
        apply: Callable[[GitRepo, Sequence[OpT]], Awaitable[Sequence[str]]],
        trailer: str = DEFAULT_TRAILER,
    ) -> None:
        """describe the tail.

        :param oplog: the op-log, one per scope (scriob keys it by story)
        :ptype oplog: OpLogLike
        :param scope: the folder its ops change, relative to the root; ``None`` for the whole repository
        :ptype scope: str | None
        :param decode: an op from its logged bytes
        :ptype decode: Callable[[bytes], OpT]
        :param apply: write the files ``ops`` (in sequence order) make of HEAD's files, and return every path
            written. It must rebuild from HEAD (``repo.git.show("HEAD", path)``), never edit the file in place,
            so a second replay of the same ops gives the same bytes
        :ptype apply: Callable[[GitRepo, Sequence[OpT]], Awaitable[Sequence[str]]]
        :param trailer: the trailer key commits record the committed-through sequence under
        :ptype trailer: str
        :return: None
        :rtype: None
        :raises ValueError: for a trailer key that cannot be one trailer line
        """
        if not _TRAILER_KEY.fullmatch(trailer):
            raise ValueError(f"trailer key {trailer!r}: letters, digits and '-' only")
        self.oplog = oplog
        self.scope = scope
        self.trailer = trailer
        self._decode = decode
        self._apply = apply
        self._hash_key = trailer + _HASH_SUFFIX
        #: the commit whose trailer was found stale: for a trailer without a digest it stays stale until a newer
        #: trailer commit under the scope; for one with a digest it only keeps the warning to one per commit
        self._stale_commit: str | None = None
        #: the sequence the last replay reached, and the op there, for the next commit's trailers
        self._through: int | None = None
        self._through_op: OpRecord | None = None

    async def committed_through(self, repo: GitRepo) -> int:
        """the last sequence git holds: the newest trailer under the scope, unless it is stale.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: the sequence; 0 when no commit records one, or the one found names an op this log does not hold
        :rtype: int
        :raises GitStoreError: when the log holds ops after the trailer's but not the op it names
        """
        return (await self._read(repo)).committed

    async def _read(self, repo: GitRepo) -> _Read:
        """how far git reaches into this log, and the ops after: the newest trailer under the scope, checked.

        A trailer with a digest counts when the log holds the op it names, at its number. A trailer without one
        counts when the log holds an op at its number that it stored no later than the commit (plus
        a 60-second allowance), or did not stamp. A stale trailer counts as 0, every logged op uncommitted.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: the committed-through sequence, the op there when read, and the ops after it
        :rtype: _Read
        :raises GitStoreError: when the log holds ops after the trailer's but not the op it names
        """
        grep = rf"^{self.trailer}:[[:space:]]*[0-9]+"
        found = await asyncio.to_thread(repo.git.last_commit, self.scope, grep=grep)
        if found is None:
            return _Read(0, None, await self.records(0), "no commit under the folder carries a trailer")
        sha, committed_at, message = found
        in_git = committed_seq_from(message, self.trailer)
        if self._stale_commit is not None and self._stale_commit != sha:
            self._stale_commit = None
            log.info(
                "git_store.tail.healed: a commit under the folder wrote a trailer past the stale one",
                extra={"extra_data": {"key": repo.config.key, "scope": self.scope}},
            )
        if in_git == 0:
            return _Read(0, None, await self.records(0), "the newest trailer is at 0")
        recorded = _recorded_digest(message, self._hash_key)
        if recorded is None and self._stale_commit == sha:
            return _Read(0, None, await self.records(0), "the newest trailer is stale, as found before")
        held = await self.records(in_git - 1)
        if held and held[0].seq != in_git:
            raise GitStoreError(
                f"{repo.config.key}: git's {self.trailer} trailer under {self.scope!r} names op {in_git}, which "
                f"the op-log no longer holds (it starts at {held[0].seq}); what is committed cannot be told. To "
                f"recover, make the log again (delete its stream; the ops it still holds, saved and never committed, "
                f"are lost); a trim must keep op {in_git}"
            )
        if not held:
            why = "the log has not reached it"
        elif recorded is not None:
            if _op_digest(held[0]) == recorded:
                return _Read(in_git, held[0], held[1:])
            why = "another op holds that number"
        else:
            stored = held[0].stored_at
            if stored is None or stored <= committed_at + _CLOCK_ALLOWANCE:
                return _Read(in_git, held[0], held[1:])
            why = f"the log stored that op at {stored.isoformat()}, after the commit ({committed_at.isoformat()})"
        if self._stale_commit != sha:
            self._stale_commit = sha
            log.warning(
                "git_store.tail.stale_trailer: git's trailer names an op this log does not hold; every logged op "
                "counts as uncommitted until a commit under the folder",
                extra={"extra_data": {"key": repo.config.key, "scope": self.scope, "git": in_git, "why": why}},
            )
        return _Read(0, None, await self.records(0), f"the newest trailer, at {in_git}, is stale: {why}")

    async def records(self, after: int) -> list[OpRecord]:
        """the logged ops after sequence ``after``.

        :param after: the sequence
        :ptype after: int
        :return: the records, in sequence order
        :rtype: list[OpRecord]
        """
        return [record async for record in self.oplog.replay(from_seq=after + 1)]

    async def pending_ops(self, repo: GitRepo) -> list[OpRecord]:
        """the uncommitted ops.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: the records after the committed-through sequence
        :rtype: list[OpRecord]
        """
        return (await self._read(repo)).pending

    async def head_seq(self, repo: GitRepo) -> int:
        """the sequence the next op is appended after: the tail's last, else the committed-through one.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: the sequence
        :rtype: int
        """
        read = await self._read(repo)
        return read.pending[-1].seq if read.pending else read.committed

    async def _materialise(self, repo: GitRepo, read: _Read, tail: Sequence[OpRecord]) -> list[str]:
        """apply ``tail`` onto HEAD and remember how far it reaches, and the op there.

        :param repo: the repository
        :ptype repo: GitRepo
        :param read: the committed-through point the tail follows
        :ptype read: _Read
        :param tail: the records
        :ptype tail: Sequence[OpRecord]
        :return: the paths written
        :rtype: list[str]
        """
        self._through, self._through_op = (tail[-1].seq, tail[-1]) if tail else (read.committed, read.named)
        if not tail:
            return []
        return list(await self._apply(repo, [self._decode(record.payload) for record in tail]))

    async def replay(self, repo: GitRepo) -> list[str]:
        """write the uncommitted ops into the working tree, rebuilt from HEAD.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: the paths written
        :rtype: list[str]
        """
        read = await self._read(repo)
        return await self._materialise(repo, read, read.pending)

    async def trailers(self, repo: GitRepo) -> dict[str, str]:
        """``{trailer: <the sequence the last replay reached>, trailer-Hash: <its op's digest>}``, for the commit
        that takes it.

        Every commit under the scope carries the sequence, an empty tail's too, so the newest trailer always says
        how far git reaches. The digest of that op's id and bytes rides along whenever the op there is known, so a
        later reader can tell this log's op at that number from another log's; at 0 there is none.

        :param repo: the repository
        :ptype repo: GitRepo
        :return: the trailers
        :rtype: dict[str, str]
        """
        if self._through is None:
            read = await self._read(repo)
            through, op = read.committed, read.named
        else:
            through, op = self._through, self._through_op
        trailers = {self.trailer: str(through)}
        if op is not None:
            trailers[self._hash_key] = _op_digest(op)
        return trailers

    async def pushed(self, repo: GitRepo) -> None:
        """origin holds every commit under the scope: drop the logged ops below the one the newest trailer names.

        That op stays: the committed-through check reads it back, here and in a process that takes the repository
        over. Nothing is dropped when no commit under the scope carries a trailer, when the trailer is stale or at
        0 (every logged op is uncommitted then), or when the log has no ``trim(keep_from=)``.

        :param repo: the repository; its HEAD is what origin took
        :ptype repo: GitRepo
        :return: None
        :rtype: None
        :raises GitStoreError: when the log holds ops after the trailer's but not the op it names
        :raises OpLogError: when the log refuses the read or the trim
        """
        if not isinstance(self.oplog, _TrimmableOpLog):
            self._trim_skipped(repo, "the op-log has no trim(keep_from=), so it keeps every op")
            return
        read = await self._read(repo)
        if read.named is None:  # no trailer, a stale one, or 0: git reaches no op of this log
            # said each push it holds: a folder whose trailer stays stale grows its op-log, and this line finds it
            self._trim_skipped(repo, read.unreached)
            return
        await self.oplog.trim(keep_from=read.committed)
        log.debug(
            "git_store.tail.trimmed: the op-log keeps the op the newest trailer names and the ops after",
            extra={"extra_data": {"key": repo.config.key, "scope": self.scope, "keep_from": read.committed}},
        )

    def _trim_skipped(self, repo: GitRepo, why: str) -> None:
        """say, at DEBUG, that a push origin took trimmed nothing of this folder's op-log, and why.

        :param repo: the repository
        :ptype repo: GitRepo
        :param why: what kept the trim from running
        :ptype why: str
        :return: None
        :rtype: None
        """
        log.debug(
            "git_store.tail.trim_skipped: origin took the push, and the op-log keeps every op",
            extra={"extra_data": {"key": repo.config.key, "scope": self.scope, "why": why}},
        )

    async def save(
        self,
        repo: GitRepo,
        *,
        payload: bytes,
        op_id: str,
        expected_last_seq: int | None = None,
        check: Callable[[Sequence[OpT], OpT], Awaitable[None] | None] | None = None,
    ) -> AppendResult:
        """save one op: append it to the log, then write the whole tail into the working tree. No commit.

        Runs on the writer, under the repository's lock. The committed-through sequence is worked out once,
        before the append, and the same value is used after it: the append moves the log's head, and working
        it out again could count the op just appended as committed and leave it out of the files.

        :param repo: the repository
        :ptype repo: GitRepo
        :param payload: the op's bytes, as the log keeps them
        :ptype payload: bytes
        :param op_id: the op's id; a retry with the same id is not appended twice
        :ptype op_id: str
        :param expected_last_seq: the sequence the sender saw last; a stale one is refused by the log.
            ``None``: append after the current head (the writer decides the order)
        :ptype expected_last_seq: int | None
        :param check: refuse an op that would not replay, before it is logged (raise): called with the
            pending ops and the new one. An op that can't replay, once logged, would fail every replay after it
        :ptype check: Callable[[Sequence[OpT], OpT], Awaitable[None] | None] | None
        :return: the log's answer; ``seq`` is the op's sequence (the original one for a retry)
        :rtype: AppendResult
        :raises NotTheWriterError: when this process isn't the writer
        """
        async with repo.pending(self.scope) as pending:
            read = await self._read(repo)
            prior = read.pending
            if check is not None:
                verdict = check([self._decode(record.payload) for record in prior], self._decode(payload))
                if inspect.isawaitable(verdict):
                    await verdict
            expected = expected_last_seq
            if expected is None:
                expected = prior[-1].seq if prior else read.committed
            result = await self.oplog.append(payload=payload, op_id=op_id, expected_last_seq=expected)
            pending.wrote(await self._materialise(repo, read, await self.records(read.committed)))
        return result
