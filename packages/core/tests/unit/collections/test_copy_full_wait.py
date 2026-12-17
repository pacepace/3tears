"""Two waits for one table's full join into one that keeps every policy either had.

Why (2026-12-03): the copy's wait kept one ``why``, the newest heard, and its policies branched on it, so
a lost or covered file's wait, or a refused partition's, joining a wait past the held cap or past a whole-table note
stopped asking the writer for the full the wait's bar needs (the shape of cobalt prod 2026-12-01: every scope held,
every report empty for over ten minutes). Every pair of reasons the copy can join is checked here as values: the wait
standing any reason, the one heard any reason the copy joins into a standing wait (a reset, a schema change, a wait
past the held cap: they forget what was heard; a lost or covered file, a refused partition: they keep it).
"""

from __future__ import annotations

import itertools
from typing import get_args

import pytest

from threetears.core.collections.copy_full_wait import FullWait, ReloadWhy, merged_wait

#: the reasons the copy joins into a wait already standing (``CopyFollower._wait_for_reload``), and whether each keeps
#: what was heard. A lost log and a whole-table note begin a wait only when none stands (or replace one a lost log
#: ends), so they are only ever the wait standing
_JOINED: dict[ReloadWhy, bool] = {
    "reset": False,
    "schema_change": False,
    "held_past_cap": False,
    "file_lost": True,
    "file_covered": True,
    "partition_refused": True,
}


def _alone(why: ReloadWhy, count: int) -> FullWait:
    """the wait ``why`` begins alone, its bar at ``count`` under the log read now (``inc``); a lost log's bar is the
    copy's mark under the lost log (``old``), and it needs a full under ``inc``."""
    if why == "lost epoch log":
        return FullWait(why=why, token=f"old:{count}", inclusive=False, incarnation="inc")
    scopes = frozenset({"state:VA"}) if why in ("file_lost", "file_covered", "partition_refused") else None
    return FullWait(why=why, token=f"inc:{count}", inclusive=why != "held_past_cap", scopes=scopes)


def _pairs() -> list[tuple[ReloadWhy, ReloadWhy, int, int]]:
    return [
        (standing, heard, have, new)
        for standing, heard in itertools.product(get_args(ReloadWhy), _JOINED)
        for have, new in ((5, 9), (9, 5))
    ]


@pytest.mark.parametrize(("standing", "heard", "have", "new"), _pairs(), ids=lambda value: str(value).replace(" ", "_"))
def test_a_joined_wait_keeps_every_policy_either_wait_had(
    standing: ReloadWhy, heard: ReloadWhy, have: int, new: int
) -> None:
    """Flips if a wait joined into another loses a policy either had: the ask for the states at its bar (a wait past
    the held cap or a whole-table note), the ask for the writer's recovery (a lost log), the reload of only the parts
    the full moved (a lost log, a whole-table note), the count of either's reload, or the end a lost log brings to a
    wait for a full of the log it lost; or if a wait that keeps what was heard lowers its bar or drops the incarnation
    its full must be under."""
    waiting, alone = _alone(standing, have), _alone(heard, new)
    joined = merged_wait(waiting, alone, keep=_JOINED[heard])

    assert joined.why == heard, "the status says the newest reason heard"
    assert {standing, heard} <= joined.reasons
    assert joined.asks_states == (waiting.asks_states or alone.asks_states)
    assert joined.asks_recovery == (waiting.asks_recovery or alone.asks_recovery)
    assert joined.reloads_moved_parts == (waiting.reloads_moved_parts or alone.reloads_moved_parts)
    assert waiting.counted | alone.counted <= joined.counted
    assert joined.ended_by_lost_log("lost-again:1"), "a lost log still ends the joined wait"
    assert not joined.ended_by_lost_log("inc:12"), "a wait the log read now can meet stands"
    # a policy is never read off ``why``: the same wait renamed keeps every one
    renamed = merged_wait(joined, _alone(heard, 1), keep=True)
    assert (renamed.asks_states, renamed.asks_recovery, renamed.reloads_moved_parts) == (
        joined.asks_states,
        joined.asks_recovery,
        joined.reloads_moved_parts,
    )
    if _JOINED[heard]:
        assert joined.incarnation == (waiting.incarnation or alone.incarnation)
        if standing != "lost epoch log":
            assert joined.token == f"inc:{max(have, new)}", "the bar is never lowered"
        assert joined.scopes == (None if waiting.scopes is None else waiting.scopes | (alone.scopes or frozenset()))


@pytest.mark.parametrize("why", get_args(ReloadWhy), ids=lambda value: str(value).replace(" ", "_"))
def test_a_lost_log_ends_every_wait_for_a_full_of_the_log_it_lost(why: ReloadWhy) -> None:
    """Flips if a wait of any reason for a full under a log since lost stands (the writer's recovery publishes the
    table under the new log only, so it would wait until a restart), or if a wait the log read now can meet, or one
    with no bar, is ended."""
    wait = _alone(why, 4)
    assert wait.ended_by_lost_log("lost-again:1")
    assert not wait.ended_by_lost_log("inc:7")
    assert not wait.ended_by_lost_log(None)
    assert not FullWait(why=why, token=None, inclusive=False).ended_by_lost_log("lost-again:1")


@pytest.mark.parametrize("why", sorted(_JOINED))
def test_a_wait_part_reloaded_in_groups_keeps_the_groups_swapped_in_only_when_what_joins_keeps_what_was_heard(
    why: ReloadWhy,
) -> None:
    """Flips if a wait whose first groups of states already landed (``reloaded``, their oldest version) loses them when a
    reason that keeps what was heard joins it (a file wait spanning those groups and the states left would then never
    end by the swap), or keeps them when a reason that forgets joins (that wait ends every file wait itself)."""
    standing = FullWait(
        why="file_covered",
        token="inc:5",
        inclusive=True,
        scopes=frozenset({"state:IL"}),
        reloaded=frozenset({"state:VA"}),
        reloaded_floor="inc:5",
    )
    joined = merged_wait(standing, _alone(why, 7), keep=_JOINED[why])
    if _JOINED[why]:
        assert joined.reloaded == {"state:VA"} and joined.reloaded_floor == "inc:5"
    else:
        assert joined.reloaded == frozenset() and joined.reloaded_floor is None


@pytest.mark.parametrize("why", sorted(why for why, keeps in _JOINED.items() if keeps))
def test_a_standing_bar_under_the_new_log_stays_when_a_lost_logs_bar_joins_it(why: ReloadWhy) -> None:
    """Flips if a wait for the writer's recovery of a lost log, its bar a token of the new log, takes the bar of a wait
    heard after it under the lost log: any full of the new log meets that token, so the bar would drop to one a full
    from before the standing bar meets (2026-12-05). The standing bar stays, with the incarnation, the states of both
    and every reason."""
    standing = FullWait(
        why="lost epoch log", token="new:7", inclusive=True, incarnation="new", scopes=frozenset({"state:IL"})
    )
    heard = FullWait(why=why, token="old:9", inclusive=False, scopes=frozenset({"state:VA"}))
    joined = merged_wait(standing, heard, keep=True)
    assert (joined.token, joined.inclusive) == ("new:7", True), "the bar is never lowered to the lost log's"
    assert joined.incarnation == "new"
    assert joined.why == why
    assert joined.reasons == {"lost epoch log", why}
    assert joined.scopes == frozenset({"state:IL", "state:VA"})


@pytest.mark.parametrize(
    ("standing", "heard", "token"),
    [
        # one incarnation: the higher bar, never lowered
        (
            FullWait(why="file_lost", token="inc:9", inclusive=True),
            FullWait(why="file_lost", token="inc:5", inclusive=True),
            "inc:9",
        ),
        (
            FullWait(why="file_lost", token="inc:5", inclusive=True),
            FullWait(why="file_lost", token="inc:9", inclusive=True),
            "inc:9",
        ),
        # a lost log's bar of the lost log, a file of the new log heard: the heard bar, under the incarnation
        (
            FullWait(why="lost epoch log", token="old:9", inclusive=False, incarnation="new"),
            FullWait(why="file_lost", token="new:3", inclusive=True),
            "new:3",
        ),
        # two bars, no incarnation to compare them through: the heard bar, as before
        (
            FullWait(why="file_lost", token="a:9", inclusive=True),
            FullWait(why="file_lost", token="b:3", inclusive=True),
            "b:3",
        ),
        # the standing wait with no bar: the heard bar
        (
            FullWait(why="file_lost", token=None, inclusive=False),
            FullWait(why="file_lost", token="inc:3", inclusive=True),
            "inc:3",
        ),
    ],
    ids=[
        "same_incarnation_higher_standing",
        "same_incarnation_higher_heard",
        "lost_log_bar_then_new_log",
        "no_incarnation",
        "no_standing_bar",
    ],
)
def test_a_kept_wait_still_joins_bars_as_before_the_new_logs_bar_rule(
    standing: FullWait, heard: FullWait, token: str
) -> None:
    """Flips if the rule keeping a standing bar of the new log (above) changes a join it does not name: two bars of one
    incarnation give the higher, a lost log's own bar or two bars with no incarnation to compare them through give the
    heard one, and a standing wait with no bar gives the heard one."""
    assert merged_wait(standing, heard, keep=True).token == token
