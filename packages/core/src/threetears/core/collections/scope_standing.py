"""THE rule for where a copy stands on each scope of a table: one function the copy's label and its writer both call.

**The rule** (the owner's ruling of 2026-12-20). A scope is **caught up** to a table's head when the copy holds every
committed record of that scope up to the head. Records of writes that never committed the scope are not counted. Per
scope, never per table, from what the copy already holds and nothing read:

- the **position the label holds at** (``label_at``: the table's mark at the pass that labelled the copy, taken while
  nothing of the table was left but changes of the scopes the label holds; ``CopyFollower._marks_labelled``). Every
  record of the table at or below it is either applied or held back for a scope the label holds;
- the label's **held** scopes (``PartialStamp.held``): a write in progress, the copy behind a commit of the scope, or
  a dead write;
- of them, those **only withheld** (``PartialStamp.withheld``): every change of the scope the copy still holds back is
  of a write that never committed it, and every commit of it is applied (``copy_follower._withheld_bounds``, judged per
  scope with no read by ``CopyFollower._caught_withheld``).

So, against a head: a scope not held is **caught up** once ``label_at`` is at or past the head; a scope only withheld
is caught up too (what it lacks is only a dead write's, which does not count) and stands **withheld by a dead write**;
a scope held for anything else stands **held**; with ``label_at`` short of the head every scope stands **behind**.

**Who calls it.** The copy's status line (``copy_follower._current_said``: "withheld by a dead write", never "held by a
write in progress", for a dead write's scope), and the writer's readiness and its note's prune
(``writer_drops.WriterDrops.ready``, ``_prune``): a caught-up scope may be loaded; one withheld only by a load that
replaces what the dead write left (the rescue). No second rule beside it.

**Why** (reports' prod, 2026-12-20: write 4296, then 4309 abandoned at 02:36:30Z). A table's mark moves only when the
whole table is current (``CopyFollower._marks_current``), and a dead write's changes stay held back in the table until
a later write commits each of its scopes. Write 4310 committed 119 of 4309's 560 scopes, so the table's mark stayed
below the head; readiness judged by that table-wide mark refused every state, the replacing load that would release
the withhold among them: a circular wait, every load ``not_ready`` on all 51 states from 02:58:59Z, 1,804 runs behind
at 03:37Z. After 4296, later writes happened to commit every scope and it cleared at 02:26. The same class as the
epoch-head audit's (2026-12-20): one position computed two ways, here at two grains, per table and per scope. Holds
are per scope, so "behind" is judged per scope, here.
"""

from __future__ import annotations

from collections.abc import Iterable
from dataclasses import dataclass

from threetears.core.collections.generation import split_generation_token

__all__ = ["ScopeStandings", "scope_standings"]


def _positions_behind(at: str | None, head: str) -> int:
    """how far a position ``at`` is short of ``head``, in log positions: 0 at or past it; the head's whole sequence for
    a position of another log, or none.

    :param at: the position (``incarnation:sequence``), or None
    :ptype at: str | None
    :param head: the table's head (``incarnation:sequence``)
    :ptype head: str
    :return: the positions short
    :rtype: int
    :raises ValueError: for a head that is not ``incarnation:sequence``
    """
    top = split_generation_token(head)
    if top is None:
        raise ValueError(f"the log's head {head!r} is not a followable token, incarnation:sequence")
    mark = None if at is None else split_generation_token(at)
    if mark is None or mark[0] != top[0]:
        return top[1]
    return max(top[1] - mark[1], 0)


@dataclass(frozen=True, slots=True)
class ScopeStandings:
    """where the copy stands on each scope asked (:func:`scope_standings`): every scope in exactly one set.

    :ivar caught_up: the copy holds every committed record of the scope up to the head, and the label holds it for
        nothing: a load may go
    :ivar withheld: caught up as well, but a dead write holds it: what the copy lacks is only that write's, which never
        committed it. Only a load replacing what that write left may go
    :ivar held: the label holds it for a write in progress, or for the copy behind a commit of it
    :ivar behind: the label's position is short of the head: the copy has not heard every record up to it
    :ivar short: how far the label's position is short of the head, in log positions (0 with no head)
    """

    caught_up: frozenset[str] = frozenset()
    withheld: frozenset[str] = frozenset()
    held: frozenset[str] = frozenset()
    behind: frozenset[str] = frozenset()
    short: int = 0


def scope_standings(
    scopes: Iterable[str],
    *,
    held: frozenset[str],
    withheld: frozenset[str],
    label_at: str | None = None,
    head: str | None = None,
) -> ScopeStandings:
    """THE rule (the module's): where the copy stands on each of ``scopes``, against ``head``. Set algebra over what the
    label already carries: nothing read, one set a kind.

    :param scopes: the scopes to judge (``state:GA``)
    :ptype scopes: Iterable[str]
    :param held: the scopes the copy's label holds (``PartialStamp.held``; a settled stamp's ``pending``)
    :ptype held: frozenset[str]
    :param withheld: of ``held``, those only withheld (``PartialStamp.withheld``)
    :ptype withheld: frozenset[str]
    :param label_at: the table's position the label holds at (``WriterCopy.label_at``); unused without a head
    :ptype label_at: str | None
    :param head: the table's head to judge against; None to judge at the label's own position (the copy's status)
    :ptype head: str | None
    :return: the standings
    :rtype: ScopeStandings
    :raises ValueError: for a head that is not ``incarnation:sequence``
    """
    asked = frozenset(scopes)
    short = 0 if head is None else _positions_behind(label_at, head)
    if short:
        return ScopeStandings(behind=asked, short=short)
    dead = asked & withheld & held
    return ScopeStandings(caught_up=asked - held, withheld=dead, held=(asked & held) - dead)
