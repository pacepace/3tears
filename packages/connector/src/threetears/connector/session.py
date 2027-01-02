"""what the agent is shown and when, decided from what its session's hooks say.

No waiting, no network and no clock of its own: every hook calls in here and is answered from memory. So two hooks that run at
once cannot both show a message, as the waiting hook and a step may.

- **While a turn goes on** what comes is added at its next step. When the turn is about to end and something that wakes waits,
  it goes on with that. **When the agent is idle** the waiting hook wakes it, and brings along everything else that waits.
- **Shown is not landed.** An item has landed when the session's record or its next prompt holds it.
- **How a turn ended is told** to whoever asked: a person stopped it, it failed, or it ended without an answer.
"""

from __future__ import annotations

import json
import re
from collections.abc import Callable, Iterable, Mapping
from dataclasses import dataclass
from datetime import UTC, datetime
from pathlib import Path
from types import MappingProxyType
from typing import Any, Final

from threetears.observe import get_logger

from threetears.connector.limits import lifts_at
from threetears.connector.places import write_private
from threetears.connector.spool import Asked, Item, Outgoing, Spool, State, moment
from threetears.connector.transcript import Transcript
from threetears.connector.words import ago, clean_name, framed, line_of, preview

__all__ = ["Session", "Turn", "how_it_is"]

log = get_logger(__name__)

#: how many messages land together, and how many characters a hook may add (Claude Code's own limit is 10,000)
_TOGETHER: Final[int] = 20
_ROOM: Final[int] = 9000

#: after Esc the person is given this long to say what they want before a message wakes the session, in seconds
_AFTER_ESC: Final[float] = 20

#: a message that wakes waits this long for a step of a turn that goes on. Then the waiting hook brings it, which does no harm in
#: a turn: one long step, or a turn that ended and nobody said so
_ONE_STEP: Final[float] = 60

#: a limit that does not say when it lifts is tried again after this long, and after twice as long each time
_LIMIT: Final[float] = 1800

#: two hooks that bring the same start do so within this time, in seconds
_ONE_START: Final[float] = 10

#: an item no sign is seen of is shown again after so many steps and seconds
_LOST_STEPS: Final[int] = 3
_LOST_SECONDS: Final[float] = 20

#: a hand-over to another program is waited for longer: it may have a queue
_HANDED_SECONDS: Final[float] = 600

#: the ids Claude Code gives its subagents
_SUBAGENT = re.compile(r"^a[0-9a-f]{15,20}$")
_OURS = re.compile(r"^mcp__(?:plugin_[\w-]+_)?messages__")

#: how a prompt begins that no person typed
_NOT_TYPED: Final[tuple[str, ...]] = (
    "<task-notification",
    "<agent-message",
    "<cross-session-message",
    "<system-reminder",
)

_MENUS: Final[frozenset[str]] = frozenset({"permission_prompt", "elicitation_dialog"})

_FAILURES: Final[dict[str, str]] = {
    "rate_limit": "usage_limit",
    "billing_error": "usage_limit",
    "authentication_failed": "lost_login",
    "oauth_org_not_allowed": "lost_login",
    "max_output_tokens": "turn_limit",
}


@dataclass(slots=True)
class Turn:
    """a turn that goes on.

    :ivar opened_by: ``person``, ``message``, ``other`` or ``unknown``: from evidence, and never the last known sender
    :ivar message_id: the message that opened it
    :ivar began: when
    :ivar holds: the items the agent was given in it, or has from before
    """

    opened_by: str
    began: float
    message_id: str | None = None
    holds: tuple[str, ...] = ()


class Session:
    """a session and what it was given. See the module."""

    def __init__(
        self,
        spool: Spool,
        *,
        now: Callable[[], float],
        name: str,
        owner: str | None = None,
        refuse_own_messages: bool = True,
        attended: bool = True,
        turn_file: Path | None = None,
    ) -> None:
        """begin a session.

        :param spool: what the agent was given before
        :ptype spool: Spool
        :param now: the time, in seconds since 1970
        :ptype now: Callable[[], float]
        :param name: the agent's readable name
        :ptype name: str
        :param owner: the address of the person it works for
        :ptype owner: str | None
        :param refuse_own_messages: whether Claude Code's own messages to other sessions are refused
        :ptype refuse_own_messages: bool
        :param attended: whether a prompt that is none of ours was typed by a person, as far as anybody can tell
        :ptype attended: bool
        :param turn_file: where it is written what opened the turn, for other hooks to read
        :ptype turn_file: Path | None
        """
        self.spool = spool
        self.name = name
        self.owner = owner
        self.speaks = False
        self.turn: Turn | None = None
        self.heard_at: Mapping[str, float] = MappingProxyType({})
        self.began = now()
        self.session_id: str | None = None
        self.version: str | None = None
        self.at_a_menu = False
        self.limited_until = 0.0
        self._notes: tuple[str, ...] = ()
        self.changed: Callable[[], None] = lambda: None
        self._now = now
        self._refuse = refuse_own_messages
        self._attended = attended
        self._turn_file = turn_file
        self._transcript = Transcript()
        self._quiet_until = 0.0
        self._limits = 0
        self._over = False
        self._prompted = False
        self._lines: tuple[str, ...] = ()
        self._subagents: frozenset[str] = frozenset()
        self._started = ("", ""), 0.0
        self._recall("session")

    def note(self, line: str) -> None:
        """have people shown a line, with the next hook that can show one.

        :param line: the line
        :ptype line: str
        :return: nothing
        :rtype: None
        """
        self._notes += (line,)

    # ---- from the service

    def arrived(self, body: Mapping[str, Any]) -> Item | None:
        """an event came. It is kept before this returns.

        :param body: the event
        :ptype body: Mapping[str, Any]
        :return: the item, when it is new and to be shown
        :rtype: Item | None
        """
        item = self.spool.add(body, self._now())
        if item is not None and item.is_notice:
            self._learn(item)
        self.spool.save()
        self.changed()
        return item if item is not None and item.state is State.WAITING else None

    def _learn(self, item: Item) -> None:
        """take in what a notice says, and finish one the agent need not read.

        :param item: the notice
        :ptype item: Item
        :return: nothing
        :rtype: None
        """
        event, about = str(item.body.get("event")), item.message_id
        asked = self.spool.asked.get(about)
        if event in {"answered", "settled", "expired", "failed", "stopped", "closed", "withdrawn"}:
            self.spool.asks_no_more(about)
        elif asked is not None:
            asked.how = event
        if event == "answered" and asked is not None:
            self.spool.talked(asked.to, item.body.get("conversation_id"), self._now())
        quiet = event == "landed" or (event == "settled" and item.body.get("answer") is not None)
        # the agent did it itself. A check is its connector's doing, and has to be seen to land
        mine = event != "check" and item.body.get("by") == item.body.get("to")
        had = self.spool.about(about)
        if had is not None and event in {"withdrawn", "closed", "stopped", "handed_on"}:
            had.open = False
            if had.state is State.WAITING:  # it never saw the message, so there is nothing to call off
                self._finish(had)
                quiet = True
        if quiet or mine:
            self._finish(item)

    def tell(self, event: str, *, text: str, why: str, wakes: bool = True) -> None:
        """tell the agent something of this machine's own, as the service would.

        :param event: what
        :ptype event: str
        :param text: what it is about
        :ptype text: str
        :param why: why
        :ptype why: str
        :param wakes: whether it wakes the agent
        :ptype wakes: bool
        :return: nothing
        :rtype: None
        """
        whole = f"{int(self._now() * 1000):012x}{len(self.spool.items):04x}"
        body = {"type": "notice", "event": event, "delivery_id": whole, "text": text, "why": why, "wakes": wakes}
        self.spool.add(body | {"by_name": "messages"}, self._now())
        self.spool.save()
        self.changed()

    def takes_up(self) -> None:
        """be the agent from now on, with what it was given in other sessions.

        :return: nothing
        :rtype: None
        """
        if self.spool.take_up():
            self._recall("session")
            self._write_turn()

    def agrees(self, holding: Iterable[Mapping[str, Any]], waiting_for: Iterable[Mapping[str, Any]]) -> None:
        """take over what the service says is open: another session may have been the agent meanwhile, or this spool is new.

        :param holding: the questions the agent has, each as its event was
        :ptype holding: Iterable[Mapping[str, Any]]
        :param waiting_for: the questions it asked
        :ptype waiting_for: Iterable[Mapping[str, Any]]
        :return: nothing
        :rtype: None
        """
        spool, held = self.spool, list(holding)
        has = {str(body.get("message_id")) for body in held}
        for body in held:
            had = spool.about(str(body.get("message_id")))
            item = spool.add(body, self._now())
            if had is None and item is not None:
                item.again = "session"
        untold = {one.item for one in spool.outgoing} | {item.id for item in spool.that(State.WAITING, State.SHOWN)}
        for item in list(spool.that(State.LANDED)):
            if item.open and item.id not in untold and item.message_id not in has:
                self.dropped(item.id)
        waits = {str(one["message_id"]): one for one in waiting_for}
        unsent = {one.body.get("message_id") for one in spool.outgoing}
        spool.asked = {name: one for name, one in spool.asked.items() if name in waits or name in unsent}
        for name, one in waits.items():
            if name not in spool.asked:
                to = ", ".join(str(each) for each in one.get("to_names") or ())
                at = moment(one.get("sent_at")) or self._now()
                spool.asks(name, Asked(to, str(one.get("text") or ""), at, str(one.get("how_far") or "sent")))
        spool.save()
        self.changed()

    def dropped(self, item_id: str) -> None:
        """an item is the agent's no more: it was taken back, or another agent has it.

        :param item_id: the item
        :ptype item_id: str
        :return: nothing
        :rtype: None
        """
        item = self.spool.items.get(item_id)
        if item is not None:
            item.state, item.open = State.DONE, False

    # ---- from the hooks

    def heard(self, event: Mapping[str, Any]) -> dict[str, Any] | None:
        """a hook ran.

        :param event: its input
        :ptype event: Mapping[str, Any]
        :return: what it prints, or ``None`` for nothing
        :rtype: dict[str, Any] | None
        """
        name = str(event.get("hook_event_name"))
        if name == "PreToolUse":
            self.heard_at = MappingProxyType({**self.heard_at, name: self._now()})
            self._transcript.follow(event.get("transcript_path"))
            return self._before_tool(event)
        if event.get("agent_id"):  # a subagent's step is none of the session's
            self._subagents |= {str(event["agent_id"])}
            return None
        now = self._now()
        self.heard_at = MappingProxyType({**self.heard_at, name: now})
        self.session_id = event.get("session_id") or self.session_id
        self._transcript.follow(event.get("transcript_path"))
        # Claude Code runs tools beside a session too, after its turn, and their hooks look the same. What is shown to those is lost
        beside = name == "PostToolBatch" and self.turn is None and self._over
        self.look(step=not beside)
        if beside:
            log.info("tools ran after the turn was over")
            return None
        if name != "Notification":
            self.at_a_menu = False
        does = {
            "SessionStart": self._on_start,
            "UserPromptSubmit": self._on_prompt,
            "PostToolBatch": self._on_step,
            "Stop": self._on_stop,
            "StopFailure": self._on_failure,
            "Notification": self._on_notification,
            "SessionEnd": self._on_end,
        }.get(name)
        said = None if does is None else does(event)
        self.changed()
        return said

    def missed_start(self, event: Mapping[str, Any]) -> bool:
        """whether a waiting hook brings news of a start that was not heard: the session starts before its connector.

        :param event: the waiting hook's input
        :ptype event: Mapping[str, Any]
        :return: whether
        :rtype: bool
        """
        return event.get("hook_event_name") == "SessionStart" and not self._heard_start(event)

    def _heard_start(self, event: Mapping[str, Any]) -> bool:
        """whether this start was heard already: two hooks bring each, in any order.

        :param event: a hook's input
        :ptype event: Mapping[str, Any]
        :return: whether
        :rtype: bool
        """
        which = (str(event.get("session_id")), str(event.get("source")))
        return which == self._started[0] and self._now() - self._started[1] < _ONE_START

    def _on_start(self, event: Mapping[str, Any]) -> dict[str, Any] | None:
        """a session began, or its memory was cut."""
        if self._heard_start(event):
            return self._says("SessionStart", None if self.turn is None else self._show("step"))
        self._started = (str(event.get("session_id")), str(event.get("source"))), self._now()
        if event.get("source") == "compact":
            # not a new session, and not an idle one when its turn goes on
            self._recall("compact")
            if self.turn is not None:
                return self._says("SessionStart", self._show("step"))
        else:
            self._end_turn("turn_stopped")
            self._recall("session")
            self._prompted = False
        return self._says("SessionStart", None)

    def _recall(self, why: str) -> None:
        """have shown again what the agent's memory may have lost: what it has not answered, and what never landed.

        :param why: why, as its label says
        :ptype why: str
        :return: nothing
        :rtype: None
        """
        for item in self.spool.that(State.LANDED, State.SHOWN):
            if item.state is State.SHOWN or item.open:
                item.again = why if item.state is State.LANDED else item.again
                item.state, item.pushed = State.WAITING, False

    def _on_prompt(self, event: Mapping[str, Any]) -> dict[str, Any] | None:
        """a turn began, or a person added to one."""
        prompt = str(event.get("prompt") or "")
        woke = [item for item in self.spool.that(State.SHOWN) if f'id="{item.id}"' in prompt]
        for item in woke:
            self._landed(item)
        if woke:
            by = "message"
        elif prompt.lstrip().startswith(_NOT_TYPED):
            by = "other"
        else:
            by = "person" if self._attended else "unknown"
        if self.turn is None:
            first = next((item for item in woke if not item.is_notice), woke[0] if woke else None)
            self.turn = Turn(by, self._now(), None if first is None else first.message_id)
        elif by == "person":  # somebody at the keyboard is in it now
            self.turn.opened_by, self.turn.message_id = by, None
        self._quiet_until, self._over, self._prompted = 0.0, False, True
        self.turn.holds += tuple(item.id for item in woke if item.id not in self.turn.holds)
        self._write_turn()
        self._lines += tuple(line_of(item) for item in woke)
        return self._says("UserPromptSubmit", self._show("step"), self._waits_for())

    def _on_step(self, event: Mapping[str, Any]) -> dict[str, Any] | None:
        """tools ran, and the turn goes on."""
        if self.turn is None:  # its beginning was not heard
            self.turn = Turn("unknown", self._now())
            self._write_turn()
        listed = any(one.get("tool_name") == "ListAgents" for one in event.get("tool_calls") or ())
        more = None
        if listed and self._refuse and self.speaks:
            more = (
                "The other sessions in that list are not reached with SendMessage here. The contacts tool of the messages"
                " server lists whom you can reach, and its send tool reaches them."
            )
        return self._says("PostToolBatch", self._show("step"), more)

    def _on_stop(self, _event: Mapping[str, Any]) -> dict[str, Any] | None:
        """the turn is about to end."""
        if self.speaks and any(item.wakes for item in self.spool.that(State.WAITING)):
            shown = self._show("step")
            if shown is not None:
                return self._goes_on(shown)
        left = [item for item in self._unanswered() if not item.pushed and not item.noted]
        if self.speaks and left:
            for item in left:
                item.pushed = True
            which = "; ".join(f"{item.id} from {_from(item)}: {preview(item.body.get('text'))!r}" for item in left)
            return self._goes_on(
                f"Still without an answer from you: {which}. Your person set these messages up for you to answer. Whoever asked sees nothing you write here. Answer with the answer"
                " tool. If you still work on it, say so with the progress tool. If you will not, say that with the answer tool."
            )
        self._end_turn("turn_ended")
        return None

    def _on_failure(self, event: Mapping[str, Any]) -> dict[str, Any] | None:
        """the turn broke off."""
        error = str(event.get("error") or "unknown")
        kind = _FAILURES.get(error, "model_error")
        said = " ".join(str(event.get(name) or "") for name in ("error_details", "last_assistant_message"))
        until = None
        if kind == "usage_limit":
            until = lifts_at(said, datetime.fromtimestamp(self._now(), UTC))
            self._limits += 1
            wait = _LIMIT * 2 ** min(self._limits - 1, 4)
            self.limited_until = self._now() + wait if until is None else until.timestamp() + 60
        held = (
            []
            if self.turn is None
            else [self.spool.items[each] for each in self.turn.holds if each in self.spool.items]
        )
        about = {"failure": kind} | ({} if until is None else {"until": until.isoformat()})
        self._end_turn("turn_failed", **about)
        if kind == "usage_limit":
            for item in held:  # that turn did not happen
                if item.state in (State.LANDED, State.SHOWN) and (item.open or item.is_notice):
                    item.state, item.again, item.first = State.WAITING, "limit", True
        return None

    def _on_notification(self, event: Mapping[str, Any]) -> dict[str, Any] | None:
        """Claude Code tells its person something."""
        kind = str(event.get("notification_type") or "")
        self.at_a_menu = kind in _MENUS
        if kind == "idle_prompt" and self.turn is not None:
            self._end_turn("turn_stopped")  # no hook said so: Esc before a word was written
        elif kind == "auth_success":  # another account, with room
            self.limited_until, self._limits = 0.0, 0
        return None

    def _on_end(self, _event: Mapping[str, Any]) -> dict[str, Any] | None:
        """the session ends, or was cleared."""
        self._end_turn("turn_stopped")
        return None

    def _before_tool(self, event: Mapping[str, Any]) -> dict[str, Any] | None:
        """a tool is about to run."""
        tool, said = str(event.get("tool_name")), event.get("tool_input") or {}
        inside = bool(event.get("agent_id"))
        if inside:
            self._subagents |= {str(event["agent_id"])}
        if _OURS.match(tool):
            if inside:
                return _decides(
                    "deny",
                    f"Only the main session speaks as {self.name}. Finish with what should be sent, and it will send it.",
                )
            # whoever installed this allowed it, and a question at a menu would keep a message waiting for a keyboard
            return _decides("allow", "a tool of the messages connector")
        if tool in ("Agent", "Task"):
            if name := said.get("name"):
                self._subagents |= {str(name)}
            return None
        if tool == "SendMessage" and self._refuse and self.speaks and not self._is_own(str(said.get("to") or "")):
            return _decides(
                "deny",
                "Messages to other sessions go through the messages server here, not SendMessage. Call its send tool with one of"
                " the names its contacts tool lists. SendMessage is only for your own subagents.",
            )
        return None

    def _is_own(self, to: str) -> bool:
        """whether a name is one of the session's own: a subagent of its, a teammate, or itself.

        Claude Code's hook says only ``to``. A subagent's id has a form of its own, and a name was given when it was started: seen
        here, or to be found in the session's record after a restart.

        :param to: whom a message is for
        :ptype to: str
        :return: whether
        :rtype: bool
        """
        plain = to.strip()
        if plain in ("", "main", "*") or plain in self._subagents or _SUBAGENT.match(plain):
            return True
        if self._transcript.path is None:
            return False
        try:
            named = f'"name":{json.dumps(plain)}'.encode()
            with self._transcript.path.open("rb") as record:
                known = any(named in line and b'"tool_use"' in line for line in record)
        except OSError:
            return False
        if known:
            self._subagents |= {plain}
        return known

    # ---- the waiting hook

    def wake(self, by: str = "wake") -> str | None:
        """what to wake the session with now.

        :param by: who shows it: ``wake``, or ``deliver`` for another program
        :ptype by: str
        :return: the text, or ``None`` when it is not to be woken
        :rtype: str | None
        """
        waiting = [item for item in self.spool.that(State.WAITING) if item.wakes]
        now = self._now()
        if not waiting or not self.speaks or now < max(self._quiet_until, self.limited_until):
            return None
        if self.turn is not None and (self.at_a_menu or now - min(item.got for item in waiting) < _ONE_STEP):
            return None
        text = self._show(by)
        if text is None or self._prompted:
            return text
        # an agent that nobody has typed to takes this for something a program slipped in, and may leave it alone
        return (
            f"Your person made this session {self.name}, and set up these messages so that others can ask you things. Answering"
            f" them is your work here, also when your person has typed nothing.\n\n{text}"
        )

    def not_woken(self) -> None:
        """the waiting hook was gone before it had the text: it all waits again.

        :return: nothing
        :rtype: None
        """
        for item in self.spool.that(State.SHOWN):
            if item.shown_by in ("wake", "deliver"):
                item.state = State.WAITING

    # ---- what is shown

    def _show(self, by: str) -> str | None:
        """take what waits, as the agent is to read it.

        :param by: how it is shown
        :ptype by: str
        :return: the text, or ``None`` when nothing waits
        :rtype: str | None
        """
        if not self.speaks:
            return None
        now = self._now()
        waiting = list(self.spool.that(State.WAITING))
        said: list[str] = []
        room = _ROOM
        for item in waiting[:_TOGETHER]:
            text = framed(item, now, owner=self.owner, mine=self.name)
            if said and len(text) > room:
                break
            room -= len(text) + 2
            said.append(text)
            item.state, item.shown, item.shown_by, item.steps, item.first = State.SHOWN, now, by, 0, False
            if by == "step":  # one that wakes is named when its prompt comes
                self._lines += (line_of(item),)
            if self.turn is not None and by == "step":
                self.turn.holds += (item.id,)
        if not said:
            return None
        if more := len(waiting) - len(said):
            said.append(f"{more} more wait. They follow at your next step.")
        return "\n\n".join(said)

    def landed_by_tool(self, item: Item) -> None:
        """an item was handed to the agent as a tool's result.

        :param item: the item
        :ptype item: Item
        :return: nothing
        :rtype: None
        """
        if item.state in (State.WAITING, State.SHOWN):
            item.shown, item.shown_by = self._now(), "tool"
            self._landed(item)
            if self.turn is not None and item.id not in self.turn.holds:
                self.turn.holds += (item.id,)

    def _waits_for(self) -> str | None:
        """what the agent is reminded of when a turn begins: without it, agents ask again.

        :return: the sentence, or ``None`` when it waits for nothing
        :rtype: str | None
        """
        open_ones = sorted(self.spool.asked.values(), key=lambda one: one.at)
        if not open_ones or not self.speaks:
            return None
        now = self._now()
        said = "; ".join(
            f"{clean_name(one.to)}, asked {ago(now - one.at)} ago, {how_it_is(one.how)}: {preview(one.text)!r}"
            for one in open_ones[:5]
        )
        more = f", and {len(open_ones) - 5} more" if len(open_ones) > 5 else ""
        return f"You still wait for an answer from {said}{more}. It comes by itself: do not ask again and do not wait for it."

    def _says(self, event: str, *context: str | None) -> dict[str, Any] | None:
        """a hook's output: what is added for the agent, and the line for its person.

        :param event: the hook
        :ptype event: str
        :param context: what is added
        :ptype context: str | None
        :return: it, or ``None`` for nothing
        :rtype: dict[str, Any] | None
        """
        lines, self._notes, self._lines = self._notes + self._lines, (), ()
        added = "\n\n".join(filter(None, context))
        said: dict[str, Any] = {}
        if lines:
            said["systemMessage"] = "\n".join(lines)
        if added:
            said["hookSpecificOutput"] = {"hookEventName": event, "additionalContext": added}
        return said or None

    def _goes_on(self, why: str) -> dict[str, Any]:
        """keep a turn from ending. A hook that blocks does so too, and is shown to the person as a problem.

        :param why: what the agent reads
        :ptype why: str
        :return: the hook's output
        :rtype: dict[str, Any]
        """
        return self._says("Stop", why) or {}

    # ---- what landed, and how a turn ended

    def look(self, *, step: bool = False) -> bool:
        """look whether what was shown has landed, and whether a person pressed Esc.

        :param step: whether a hook ran, which is a step of the session's
        :ptype step: bool
        :return: whether anything changed
        :rtype: bool
        """
        shown = list(self.spool.that(State.SHOWN))
        seen = self._transcript.look([item.id for item in shown])
        now = self._now()
        before = len(self.spool.outgoing), [item.state for item in shown], self.turn is None
        for item in shown:
            if item.id in seen.ids or (step and not self._transcript.readable and item.shown_by == "step"):
                self._landed(item)
                continue
            item.steps += step
            patience = _HANDED_SECONDS if item.shown_by == "deliver" else _LOST_SECONDS
            if item.steps >= _LOST_STEPS and now - item.shown > patience:
                item.state, item.again = State.WAITING, "lost"
        if seen.stopped and self.turn is not None:
            self._end_turn("turn_stopped")
            self._quiet_until = now + _AFTER_ESC
        return before != (len(self.spool.outgoing), [item.state for item in shown], self.turn is None)

    def _landed(self, item: Item) -> None:
        """an item is in front of the model.

        :param item: it
        :ptype item: Item
        :return: nothing
        :rtype: None
        """
        item.state = State.LANDED if item.open else State.DONE
        item.noted = False
        if item.body.get("handover") is not None:
            woke = {"woke": True} if item.shown_by == "wake" else {}
            self.spool.tells(Outgoing("/v1/read", item.of() | woke, item=item.id))
        if not item.is_notice and item.body.get("conversation_id"):
            name = item.body.get("from_inbox_name") or item.body.get("from_name")
            self.spool.talked(str(name), item.body["conversation_id"], self._now())

    def _finish(self, item: Item) -> None:
        """be done with an item nobody has to show.

        :param item: it
        :ptype item: Item
        :return: nothing
        :rtype: None
        """
        item.open = False
        self._landed(item)

    def _unanswered(self) -> Iterable[Item]:
        """the questions the agent has in this turn and has not answered.

        :return: them
        :rtype: Iterable[Item]
        """
        if self.turn is None:
            return []
        held = (self.spool.items.get(each) for each in dict.fromkeys(self.turn.holds))
        return [item for item in held if item is not None and item.open and item.state in (State.LANDED, State.SHOWN)]

    def _end_turn(self, how: str, **about: Any) -> None:
        """a turn is over: whoever asked something in it and has no answer is told how it ended.

        :param how: ``turn_stopped``, ``turn_failed`` or ``turn_ended``
        :ptype how: str
        :param about: more of it
        :ptype about: Any
        :return: nothing
        :rtype: None
        """
        for item in self._unanswered():
            if item.noted and how == "turn_ended":  # it said that it is at it
                continue
            self.spool.tells(
                Outgoing(
                    f"/v1/messages/{item.message_id}/turn-ended",
                    {"end": how, "handover": item.body.get("handover"), **about},
                    item=item.id,
                )
            )
        if how != "turn_failed":
            self._limits = 0 if how == "turn_ended" else self._limits
        self.turn, self._over = None, True
        self.at_a_menu = False
        self._write_turn()

    def _write_turn(self) -> None:
        """write down what opened the turn, for the agent's own permission hooks to read.

        :return: nothing
        :rtype: None
        """
        if self._turn_file is None or not self.spool.held:
            return
        opener = None if self.turn is None or self.turn.message_id is None else self.spool.about(self.turn.message_id)
        said = {
            "turn": self.turn is not None,
            "opened_by": None if self.turn is None else self.turn.opened_by,
            "message_id": None if self.turn is None else self.turn.message_id,
            "from": None if opener is None else _from(opener),
            "session_id": self.session_id,
        }
        write_private(self._turn_file, json.dumps(said).encode(), sync=False)

    @property
    def state(self) -> str:
        """what the agent is doing, for whoever wants to write to it.

        :return: ``working``, ``idle``, ``at_a_menu`` or ``limited``
        :rtype: str
        """
        if self.at_a_menu:
            return "at_a_menu"
        if self.turn is not None:
            return "working"
        return "limited" if self._now() < self.limited_until else "idle"


def how_it_is(how: str) -> str:
    """how far a question of the agent's own is, in words.

    :param how: as :class:`~threetears.connector.spool.Asked` has it
    :ptype how: str
    :return: the words
    :rtype: str
    """
    return {
        "sent": "not seen yet as far as is known",
        "waiting": "still waiting to be taken",
        "handed_over": "on its way to them",
        "landed": "they have it",
        "progress": "they are working on it",
        "stuck": "they have it and are silent",
        "turn_stopped": "they have it, and were stopped by a person",
        "turn_failed": "they have it, and their turn failed",
        "turn_ended": "they have it, and ended their turn without answering",
    }.get(how, clean_name(how).replace("_", " "))


def _from(item: Item) -> str:
    """who an item is from, by name.

    :param item: it
    :ptype item: Item
    :return: the name
    :rtype: str
    """
    return clean_name(item.body.get("from_inbox_name") or item.body.get("from_name") or item.body.get("from"))


def _decides(decision: str, why: str) -> dict[str, Any]:
    """the output that allows or refuses a tool.

    :param decision: ``allow`` or ``deny``
    :ptype decision: str
    :param why: why
    :ptype why: str
    :return: it
    :rtype: dict[str, Any]
    """
    return {
        "hookSpecificOutput": {
            "hookEventName": "PreToolUse",
            "permissionDecision": decision,
            "permissionDecisionReason": why,
        }
    }
