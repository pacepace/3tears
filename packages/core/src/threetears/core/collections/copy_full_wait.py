"""A copy's wait for the writer's full of one table, and how two waits for it join into one.

**Why this module.** A copy follower (:class:`~threetears.core.collections.copy_follower.CopyFollower`) waits for the
writer's full of a table for several reasons (:data:`ReloadWhy`), and each reason asks something of the wait: a wait
past the held cap or past a whole-table note asks the writer to fold the states it waits for, a lost epoch log asks the
writer to recover the table, a lost log's or a whole note's full is reloaded only as far as it moved, and each reason's
reload is counted under its own why. A second reason heard while the table waits joins the wait already standing.

**The policies are of every reason that joined, never of the newest** (2026-12-03). The wait kept one
``why``, the newest heard, and every policy above branched on it, so a lost or covered file's wait, or a refused
partition's, joining a wait past the held cap or past a whole-table note switched off the ask for the states: the bar
stayed at the generation the full must reach, and nothing asked the writer for a full at it (the shape of cobalt prod
2026-12-01: every scope held, every report empty for over ten minutes). Here a wait carries :attr:`FullWait.reasons`,
every reason that joined it, :func:`merged_wait` unions them, and each policy is read off them alone
(:attr:`FullWait.asks_states`, :attr:`FullWait.asks_recovery`, :attr:`FullWait.reloads_moved_parts`,
:attr:`FullWait.counted`). ``why`` stays, the newest reason heard, for the status and the log only.

**Pure.** Nothing here reads the volume, L3 or the follower's state: a wait is a value, joined by a function, so every
pair of reasons is checked as a value (``tests/unit/collections/test_copy_full_wait.py``).
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Any, Final, Literal

from threetears.core.collections.generation import split_generation_token
from threetears.core.collections.volume_fulls import FullManifest, FullTable, full_table_floor
from threetears.core.collections.whole_reloads import LOST_FILE, LOST_LOG, NOTES_WHOLE

__all__ = ["FullWait", "ReloadWhy", "merged_wait"]


#: each why a copy waits for the writer's full under (:attr:`FullWait.why`): a reset, a schema change, a lost epoch
#: log, a lost delta file or one a fold swept because a full covers it, more held than the cap while a table waited for
#: a file, a partition the copy refused, change notes naming a whole-table write the copy cannot walk past
ReloadWhy = Literal[
    "lost epoch log",
    "reset",
    "schema_change",
    "file_lost",
    "file_covered",
    "held_past_cap",
    "partition_refused",
    "notes_whole",
]

#: the reasons whose full is reloaded only as far as it moved (``CopyFollower._recovered_parts_moved``), the table's
#: mark and every state's version taken from it, and counted once it lands, as what it reloaded
#: (``CopyFollower._count_recovered``): a lost log's recovered full, and the full past a whole-table note
RECOVERED_WHYS: Final[frozenset[ReloadWhy]] = frozenset({"lost epoch log", "notes_whole"})

#: the reasons whose wait asks the writer to fold its states now and mark their parts current, at every look
#: (``CopyFollower._ask_for_states``): the fold would otherwise fold a state only once its changes reach half its part,
#: so the full at the wait's bar may never come
STATES_ASKED_WHYS: Final[frozenset[ReloadWhy]] = frozenset({"held_past_cap", "notes_whole"})

#: the reason whose wait asks the writer, once a wait, to recover the table now (``CopyFollower._ask_for_recovery``)
RECOVERY_ASKED_WHY: Final[ReloadWhy] = "lost epoch log"


def _counted_why(why: ReloadWhy) -> str:
    """the why a wait's whole reload is counted under (``collection_whole_reloads_total``,
    :data:`~threetears.core.collections.whole_reloads.WHOLE_RELOADS`): a lost file and one a fold swept because a full
    covers it are both a file that never comes. Exhaustive over :data:`ReloadWhy`: a why it does not answer is a
    type error (a missing return), never a lookup that fails in the follower's message handling.

    :param why: what the table waits for
    :ptype why: ReloadWhy
    :return: the counted why
    :rtype: str
    """
    match why:
        case "lost epoch log":
            return LOST_LOG
        case "file_lost" | "file_covered":
            return LOST_FILE
        case "notes_whole":
            return NOTES_WHOLE
        case "reset" | "schema_change" | "held_past_cap" | "partition_refused":
            return why


def _states_floor(table: str, entry: FullTable, states: frozenset[str]) -> str:
    """the oldest version of some states in a full: each one's part's, or the table's for a state with no part (it
    holds no rows at it). A reload of those states alone catches up from here (``VolumeFulls.stage`` with ``states``).

    :param table: the table, for the error
    :ptype table: str
    :param entry: its entry in the manifest
    :ptype entry: FullTable
    :param states: the states, as scopes
    :ptype states: frozenset[str]
    :return: the generation token
    :rtype: str
    :raises ValueError: when a version is not a generation token, or two are of different incarnations
    """
    held = {part.scope: part.version for part in entry.parts if part.scope in states}
    versions = [*held.values(), *([entry.version] if len(held) < len(states) else [])]
    split = []
    for version in versions:
        parsed = split_generation_token(version)
        if parsed is None:
            raise ValueError(f"{table}: a full's version must be a generation token, got {version!r}")
        split.append((parsed, version))
    if len({incarnation for (incarnation, _), _ in split}) != 1:
        raise ValueError(f"{table}: a full's parts are of incarnations {sorted({i for (i, _), _ in split})}, not one")
    return min(split)[1]


@dataclass(frozen=True, slots=True)
class FullWait:
    """the full an opted-in table reset or recreated while the follower ran must be reloaded from: one that holds the
    table at or past the reset (decisions 12 and 14 of the delta-files design: the writer rebuilds the table from L3
    once and publishes it; a copy never reads it from L3). A full from before the reset holds the table the reset
    replaced, so it is never taken.

    :ivar why: what it waits for (:data:`ReloadWhy`)
    :ivar token: the reset's generation token when the record named it; else the newest generation the copy had heard
        of the table, which the reset came after (a reset in this process is told before its advance is written);
        None when the copy had heard none
    :ivar inclusive: whether ``token`` is the reset's own (a full at it holds the reset table) or one it came after
    :ivar incarnation: for a lost epoch log (decision 28), the incarnation of the log the copy reads now: a full is
        taken only once it holds the table under it, which only the writer's recovery (or a later full) does; a full
        of it is past a ``token`` of the lost log's incarnation. None for a reset or a schema change
    :ivar scopes: for a wait for a full that covers lost or deleted delta files (``file_lost``, ``file_covered``), the
        scopes (states) those files' commits touched, as their records name them: the parts of the full the change
        reaches (decision 54 (c)). None when any one of them is not known (a record naming none, a reset, a schema
        change, a lost log): the full is then the whole table's. For ``held_past_cap`` (0.96.1), the states the changes
        it forgot touched, once :attr:`judge` is named
    :ivar judge: for ``held_past_cap``, the keys heard it forgot (read-only batches, never edited): the states they
        name join :attr:`scopes` in the copy's worker process before the full is looked for
        (``CopyFollower._judge_held_states``), then this is None. Until then the wait holds every state
    :ivar reasons: every reason that joined the wait (:func:`merged_wait`), ``why`` always among them: each policy of
        the wait is read off these, never off ``why``, which is only the newest reason heard, for the status
    :ivar reloaded: the states this wait already swapped in from a full, a group of them at a time
        (``CopyFollower._swap_in_states``); its :attr:`scopes` then name only the states left. Empty until a group lands
    :ivar reloaded_floor: the oldest version of the parts those states were swapped in from (a generation token); None
        while :attr:`reloaded` is empty, or once two groups' versions cannot be compared (another incarnation): a file
        wait then ends by its own path, never by the swap. With :attr:`reloaded`, what ends a file wait whose commit's
        states the groups reloaded between them (a waited file's states may span several groups, and a failed group's
        next look resumes with only the states left)
    """

    why: ReloadWhy
    token: str | None
    inclusive: bool
    incarnation: str | None = None
    scopes: frozenset[str] | None = None
    judge: tuple[Any, ...] | None = None
    reasons: frozenset[ReloadWhy] = frozenset()
    reloaded: frozenset[str] = frozenset()
    reloaded_floor: str | None = None

    def __post_init__(self) -> None:
        """hold ``why`` among :attr:`reasons`, so a wait built or replaced with a new ``why`` keeps its policies.

        :return: nothing
        :rtype: None
        """
        if self.why not in self.reasons:
            # a frozen dataclass sets its own field once, as it is built: the one way a frozen value completes itself
            object.__setattr__(self, "reasons", self.reasons | {self.why})

    @property
    def asks_states(self) -> bool:
        """whether the wait asks the writer to fold its states at its bar at every look (:data:`STATES_ASKED_WHYS`).

        :return: whether it asks
        :rtype: bool
        """
        return not self.reasons.isdisjoint(STATES_ASKED_WHYS)

    @property
    def asks_recovery(self) -> bool:
        """whether the wait asks the writer, once, to recover the table now (:data:`RECOVERY_ASKED_WHY`).

        :return: whether it asks
        :rtype: bool
        """
        return RECOVERY_ASKED_WHY in self.reasons

    @property
    def reloads_moved_parts(self) -> bool:
        """whether the full it waits for is reloaded only as far as it moved, its mark taken from it
        (:data:`RECOVERED_WHYS`).

        :return: whether it does
        :rtype: bool
        """
        return not self.reasons.isdisjoint(RECOVERED_WHYS)

    @property
    def counted(self) -> frozenset[str]:
        """each why its reload is counted under (``collection_whole_reloads_total``): one a reason that joined it, a
        lost and a covered file one why.

        :return: the counted whys
        :rtype: frozenset[str]
        """
        return frozenset(_counted_why(why) for why in self.reasons)

    def ended_by_lost_log(self, token: str | None) -> bool:
        """whether a lost epoch log, the table's generation now read as ``token``, replaces this wait by the wait for
        the writer's recovered full: the wait needs a full of another incarnation than the log is under now (its
        :attr:`incarnation`, else its bar's). The writer's recovery publishes the table under the incarnation read now,
        never one of the old, so the wait would never end; a full of the new log holds every commit of the lost one,
        whatever this wait was for among them. A wait with no bar, or one under the log read now, can be met and stands.

        Why every reason (2026-12-03): only a wait past a whole-table note was replaced, so a reset's,
        a file's or a held cap's wait standing when the log was lost waited until a restart.

        :param token: the table's generation as read now, None when its store holds none
        :ptype token: str | None
        :return: whether the wait is replaced
        :rtype: bool
        """
        now = None if token is None else split_generation_token(token)
        if now is None:
            return False
        if self.incarnation is not None:
            return self.incarnation != now[0]
        held = None if self.token is None else split_generation_token(self.token)
        return held is not None and held[0] != now[0]

    def short_of(self, table: str, manifest: FullManifest | None, states: frozenset[str] | None = None) -> str | None:
        """why ``manifest`` cannot be reloaded from; None when it can.

        A wait whose reload loads only some states (the follower's ``_reload_states``) is judged by those states' parts
        alone (a state with no part by the table's version): the reload takes nothing else of the full. Why (0.96.1, cobalt
        prod 2026-12-01): judged by the table's oldest part, a wait for the states a copy held past its cap was never
        met: the fold moves only the parts it folds, so a state no load wrote since kept the table's oldest version
        below the wait's bar, and lsf_county_projections waited for its full from 03:54 on, its scopes held.

        :param table: the table
        :ptype table: str
        :param manifest: the current manifest, None when none is published
        :ptype manifest: FullManifest | None
        :param states: the states the reload loads; None for the whole table
        :ptype states: frozenset[str] | None
        :return: why not, for the status
        :rtype: str | None
        :raises ValueError: when the table's versions in it are not generation tokens of one incarnation
        """
        if manifest is None:
            return "no full on the volume; the writer publishes one"
        entry = manifest.tables.get(table)
        if entry is None:
            return f"full {manifest.name} does not hold the table; the writer publishes one that does"
        if self.token is None and self.incarnation is None:
            return None
        floor = full_table_floor(table, entry) if states is None else _states_floor(table, entry, states)
        held = split_generation_token(floor)
        if self.incarnation is not None and (held is None or held[0] != self.incarnation):
            return (
                f"full {manifest.name} holds the table at {floor}, not yet under incarnation {self.incarnation}: the "
                f"writer's recovery of the {self.why} publishes one"
            )
        if self.token is None:
            return None
        after = split_generation_token(self.token)
        if self.incarnation is not None and after is not None and after[0] != self.incarnation:
            # the mark is of the lost log's incarnation: every full of the log read now holds the table past it
            return None
        if held is None or after is None or held[0] != after[0]:
            # a count under one incarnation is never compared with one under another: the reset's own full is awaited
            return f"full {manifest.name} holds the table at {floor}, of another incarnation than the {self.why} at {self.token}"
        if held[1] > after[1] or (self.inclusive and held[1] == after[1]):
            return None
        return f"full {manifest.name} holds the table at {floor}, from before the {self.why} at {self.token}"


def merged_wait(waiting: FullWait | None, new: FullWait, *, keep: bool) -> FullWait:
    """the wait a table holds once ``new`` is heard while it holds ``waiting``: one wait, for the full that meets both.

    Every reason of either joins it (:attr:`FullWait.reasons`), so it keeps every policy either had: what it asks the
    writer, how its full is reloaded, what it is counted under. Its ``why`` is the newest heard, for the status.

    A wait that keeps what was heard (``keep``: a lost or covered file's, a refused partition's: the table was not
    replaced) waits for a full covering both: the states of each, or the whole table once either's are not known; the
    keys a wait past the held cap forgot still to be named while the union is known; the lost log's incarnation, which a
    full must be under; and the higher bar of the two, never lowered (a full past it is past the other's). Bars under
    two incarnations are compared through the incarnation the joined wait keeps: a standing bar under it (a token of
    the new log) stays the bar when the wait heard has a bar under another (a token of the lost log), since any full of
    the new log meets the lost log's token, while the standing one still needs a full past it. Why (2026-12-05): taking
    the heard bar there dropped the bar to one any full of the new log meets, so a full from before the standing bar was
    taken, whichever of the two waits was merged later. A wait that
    forgets what was heard (a reset, a schema change, a wait past the held cap) waits for its own bar, as it did: what
    the copy waited for before was of what it forgot. Its states join those of the wait standing (the whole table when
    either's are not known), and the keys either still has to name are named together.

    :param waiting: the wait the table holds, None when none
    :ptype waiting: FullWait | None
    :param new: the wait heard now, as heard alone
    :ptype new: FullWait
    :param keep: whether ``new`` keeps what the copy heard of the table
    :ptype keep: bool
    :return: the one wait
    :rtype: FullWait
    """
    if waiting is None:
        return new
    reasons = waiting.reasons | new.reasons
    reach = None if waiting.scopes is None or new.scopes is None else waiting.scopes | new.scopes
    if not keep:
        # the forgetting wait's forgotten keys and the standing wait's still to be named are named together
        named = (*(waiting.judge or ()), *(new.judge or ()))
        return replace(new, scopes=reach, judge=(named or None) if reach is not None else None, reasons=reasons)
    # a wait past the held cap whose forgotten keys' states are not yet named keeps them to name (its judge): they
    # join the union once named. Why (2026-12-03): such a wait merged with a lost or covered file's reloaded
    # the whole table, though both waits' states were known or still to be named from keys it held
    judge = waiting.judge if reach is not None else None
    incarnation = new.incarnation if new.incarnation is not None else waiting.incarnation
    if waiting.token is not None and new.token is not None:
        have, now = split_generation_token(waiting.token), split_generation_token(new.token)
        if have is not None and now is not None and have[0] == now[0] and have[1] >= now[1]:
            # the full it waits for already holds the newer epoch: the bar is never lowered. Its why is the newest
            # heard (a lost file the writer then answered covered waits as ``file_covered``), said in the status
            return replace(waiting, why=new.why, scopes=reach, judge=judge, reasons=reasons)
        if (
            have is not None
            and now is not None
            and incarnation is not None
            and have[0] == incarnation
            and now[0] != incarnation
        ):
            # the standing bar is of the new log, the heard one of the lost log: any full of the new log meets the lost
            # log's token, so the standing bar stays, never lowered to one any full meets (2026-12-05)
            return replace(
                new,
                token=waiting.token,
                inclusive=waiting.inclusive,
                scopes=reach,
                judge=judge,
                incarnation=incarnation,
                reasons=reasons,
                reloaded=waiting.reloaded,
                reloaded_floor=waiting.reloaded_floor,
            )
    # the groups the standing wait already swapped in stay swapped in: the table was not replaced, so their parts still
    # hold what they held, and a file wait spanning them and the states left still ends once the last group lands. A
    # forgetting wait (above) drops them: it ends every file wait itself
    return replace(
        new,
        scopes=reach,
        judge=judge,
        incarnation=incarnation,
        reasons=reasons,
        reloaded=waiting.reloaded,
        reloaded_floor=waiting.reloaded_floor,
    )
