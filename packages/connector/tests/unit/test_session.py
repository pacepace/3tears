"""what an agent is shown, when it wakes, and what the service is told of it."""

from __future__ import annotations

import json
from dataclasses import FrozenInstanceError
from pathlib import Path
from typing import Any

import pytest

from packages.connector.tests.unit.session_support import Driven
from threetears.connector.spool import Asked, State


@pytest.fixture
def at(tmp_path: Path) -> Driven:
    return Driven(tmp_path)


def _woken(at: Driven) -> str:
    """the waiting hook wakes the session, and the prompt that makes comes."""
    text = at.session.wake()
    assert text is not None
    said = at.hook("UserPromptSubmit", prompt=f"<task-notification>\n{text}")
    assert said is not None
    assert said["systemMessage"].startswith("Message from bob/helper: it asks")
    return text


def test_no_message_no_word(at: Driven) -> None:
    for name in (
        "SessionStart",
        "UserPromptSubmit",
        "PostToolBatch",
        "Stop",
        "StopFailure",
        "Notification",
        "SessionEnd",
    ):
        assert at.hook(name) is None, name
    assert at.session.wake() is None


def test_a_question_wakes_and_has_landed_with_the_prompt(at: Driven) -> None:
    question = at.comes("how long is it?")
    text = _woken(at)
    assert f'id="{question.id}"' in text and "how long is it?" in text
    assert question.state is State.LANDED
    assert at.told() == [("/v1/read", question.of() | {"woke": True})]
    assert at.session.turn is not None
    assert (at.session.turn.opened_by, at.session.turn.message_id) == ("message", question.message_id)


def test_a_plain_message_wakes_nobody_and_comes_along_with_a_question_behind_it(at: Driven) -> None:
    plain = at.comes("for your information", kind="message")
    assert at.session.wake() is None
    question = at.comes()
    text = at.session.wake()
    assert text is not None
    assert text.index(plain.id) < text.index(question.id)


def test_shown_is_not_landed(at: Driven) -> None:
    at.hook("UserPromptSubmit", prompt="do it")
    question = at.comes()
    said = at.hook("PostToolBatch")
    assert at.told() == []
    at.lands(said)
    assert at.session.look()
    assert question.state is State.LANDED
    assert at.told() == [("/v1/read", question.of())]


def test_what_never_shows_up_is_shown_again_and_says_so(at: Driven) -> None:
    at.hook("UserPromptSubmit", prompt="do it")
    at.comes()
    assert at.hook("PostToolBatch") is not None
    at.clock += 30
    said = [at.hook("PostToolBatch") for _ in range(3)]
    assert said[:2] == [None, None]
    assert said[2] is not None
    assert "may have been given this a moment ago" in said[2]["hookSpecificOutput"]["additionalContext"]


def test_twenty_land_together_and_the_rest_follows(at: Driven) -> None:
    at.hook("UserPromptSubmit", prompt="do it")
    for number in range(23):
        at.comes(f"number {number}", kind="message")
    first = at.lands(at.hook("PostToolBatch"))
    assert first.count("<message id=") == 20
    assert "3 more wait" in first
    assert len(first) < 10_000
    assert at.lands(at.hook("PostToolBatch")).count("<message id=") == 3


def test_a_turn_goes_on_with_what_wakes_and_ends_with_what_does_not(at: Driven) -> None:
    at.hook("UserPromptSubmit", prompt="do it")
    at.comes(kind="message")
    assert at.hook("Stop") is None
    at.hook("UserPromptSubmit", prompt="more")
    at.comes("and this?")
    said = at.hook("Stop")
    assert said is not None
    assert "and this?" in said["hookSpecificOutput"]["additionalContext"]


def test_tools_that_run_after_a_turn_are_not_shown_a_message_and_it_wakes_at_once(at: Driven) -> None:
    at.hook("UserPromptSubmit", prompt="do it")
    at.hook("PostToolBatch")
    at.hook("Stop")
    at.hook("PostToolBatch")
    question = at.comes("what colour is it?")
    assert at.hook("PostToolBatch") is None
    said = at.session.wake()
    assert said is not None and question.id in said
    for _ in range(4):  # nor do they count as steps in which it should have been seen
        at.clock += 10
        at.hook("PostToolBatch")
    assert question.state is State.SHOWN


def test_an_agent_nobody_typed_to_is_told_once_who_set_the_messages_up(at: Driven) -> None:
    at.hook("SessionStart", source="startup")
    at.comes()
    said = at.session.wake()
    assert said is not None and said.startswith("Your person made this session ann/builder")
    at.hook("UserPromptSubmit", prompt=f"<task-notification>{said}")
    while at.hook("Stop") is not None:
        pass
    at.comes("one more")
    said = at.session.wake()
    assert said is not None and said.startswith("<message id=")


def test_a_question_left_is_named_once_and_then_reported(at: Driven) -> None:
    question = at.comes()
    _woken(at)
    at.told()
    said = at.hook("Stop", stop_hook_active=False)
    assert said is not None and question.id in said["hookSpecificOutput"]["additionalContext"]
    assert at.hook("Stop", stop_hook_active=True) is None
    [(path, body)] = at.told()
    assert (path, body["end"]) == (f"/v1/messages/{question.message_id}/turn-ended", "turn_ended")


def test_esc_is_told_to_whoever_asked_and_leaves_the_person_time(at: Driven) -> None:
    question = at.comes()
    _woken(at)
    at.told()
    at.comes("another")
    at.writes("assistant", "[Request interrupted by user]")  # only quoted
    assert not at.session.look()
    at.writes("user", "[Request interrupted by user for tool use]")
    assert at.session.look()
    [(path, body)] = at.told()
    assert (question.message_id in path, body["end"]) == (True, "turn_stopped")
    assert at.session.wake() is None
    at.clock += 21
    assert at.session.wake() is not None


@pytest.mark.parametrize("source", ["compact", "clear", "resume"])
def test_an_open_question_is_given_back_when_the_memory_was_cut(at: Driven, source: str) -> None:
    question = at.comes("still open")
    _woken(at)
    at.told()
    if source != "compact":
        at.hook("SessionEnd", reason=source)
    at.hook("SessionStart", source=source)
    assert question.state in (State.WAITING, State.SHOWN)
    text = at.session.wake() or ""
    if question.state is State.SHOWN and not text:
        assert at.session.turn is not None  # compacted in the middle of a turn: it came with the start
        return
    assert "still open" in text
    assert "memory was cut" in text if source == "compact" else "earlier session" in text


def test_a_start_two_hooks_bring_gives_a_question_back_once(at: Driven) -> None:
    at.comes()
    _woken(at)
    event = {"hook_event_name": "SessionStart", "source": "compact", "session_id": "s"}
    at.hook("Stop")
    at.hook("Stop")
    assert at.session.missed_start(event)
    at.hook("SessionStart", source="compact")
    assert at.session.wake() is not None
    assert not at.session.missed_start(event)
    at.hook("SessionStart", source="compact")
    assert at.session.wake() is None


def test_another_session_has_what_this_one_left(at: Driven) -> None:
    question = at.comes("left over")
    _woken(at)
    at.session.spool.save()
    after = at.begin()
    assert "left over" in (after.wake() or "")
    assert after.spool.items[question.id].again == "session"


def test_a_usage_limit_is_told_with_its_end_and_nothing_wakes_before(at: Driven) -> None:
    at.comes()
    _woken(at)
    at.told()
    at.hook("StopFailure", error="rate_limit", error_details="", last_assistant_message="limit resets 3pm (UTC)")
    [(_, body)] = at.told()
    assert (body["end"], body["failure"], body["until"][11:16]) == ("turn_failed", "usage_limit", "15:00")
    assert at.session.state == "limited"
    assert at.session.wake() is None
    at.clock += 86_400
    assert "usage limit refused" in (at.session.wake() or "")


def test_all_that_a_refused_turn_held_is_shown_again_but_what_is_settled(at: Driven) -> None:
    earlier = at.comes("of a turn that was no failure", kind="message")
    at.lands(at.hook("UserPromptSubmit", prompt="go on"))
    at.hook("Stop")
    plain = at.comes("the build is green", kind="message")
    at.session.spool.asks("m1", Asked("bob/helper", "which port?", at.clock))
    answer = {"type": "notice", "event": "answered", "delivery_id": "n1", "message_id": "m1", "by": "agent:other"}
    at.session.arrived(
        answer | {"handover": 1, "by_name": "bob/helper", "text": "which port?", "answer": "8080", "wakes": True}
    )
    gone = at.comes("taken back in that turn")
    at.lands(at.hook("UserPromptSubmit", prompt="what is new?"))
    at.hook("PostToolBatch")
    assert plain.state is State.DONE
    at.session.arrived({"type": "notice", "event": "withdrawn", "delivery_id": "n2", "message_id": gone.message_id})
    at.hook("StopFailure", error="rate_limit", last_assistant_message="limit resets 3pm (UTC)")
    at.clock += 86_400
    text = at.lands(at.hook("UserPromptSubmit", prompt="and now?"))
    assert "the build is green" in text and "8080" in text
    assert "usage limit refused" in text
    assert "taken back in that turn" not in text.split("</message>")[0]
    assert earlier.id not in text and f'id="{gone.id}"' not in text


@pytest.mark.parametrize("kind", ["message", "notice"])
def test_what_was_read_and_comes_again_is_reported_read_by_its_new_number(at: Driven, kind: str) -> None:
    if kind == "message":
        item = at.comes("for your information", kind="message")
    else:
        item = at.comes(type="notice", event="expired", kind="notice")
    at.lands(at.hook("UserPromptSubmit", prompt="hi"))
    at.hook("PostToolBatch")
    assert item.state is State.DONE
    # not told yet: the service was away, and the number it came with is old by now
    assert at.again(item, 2) is None
    assert [(path, body["handover"]) for path, body in at.told()] == [("/v1/read", 2)]
    assert at.hook("PostToolBatch") is None  # and the agent is not shown it twice


def test_only_an_item_s_own_steps_change_it(at: Driven) -> None:
    item = at.comes()
    with pytest.raises(FrozenInstanceError):
        item.state = State.DONE  # type: ignore[misc]


def test_a_message_taken_back_before_it_was_seen_is_never_shown(at: Driven) -> None:
    question = at.comes()
    notice = {
        "type": "notice",
        "event": "withdrawn",
        "delivery_id": "n1",
        "message_id": question.message_id,
        "handover": 1,
    }
    assert at.session.arrived(notice) is None
    assert at.session.wake() is None


def test_what_it_asked_is_called_to_mind_and_forgotten_with_the_answer(at: Driven) -> None:
    at.session.spool.asks("m1", Asked("bob/helper", "which port?", at.clock - 300))
    said = at.hook("UserPromptSubmit", prompt="go on")
    assert said is not None
    assert "bob/helper, asked 5 minutes ago" in said["hookSpecificOutput"]["additionalContext"]
    answer = {
        "type": "notice",
        "event": "answered",
        "delivery_id": "n1",
        "request_id": "m1",
        "by": "agent:other",
        "by_name": "bob/helper",
        "answer": "8080",
        "text": "which port?",
        "wakes": True,
        "handover": 1,
    }
    at.session.arrived(answer)
    assert at.session.spool.asked == {}
    assert "8080" in (at.lands(at.hook("PostToolBatch")))


def test_a_subagent_gets_nothing_of_the_session_s(at: Driven) -> None:
    at.hook("UserPromptSubmit", prompt="do it")
    at.comes()
    assert at.hook("PostToolBatch", agent_id="a0123456789abcdef0") is None
    assert at.hook("Stop", agent_id="a0123456789abcdef0") is None
    assert at.hook("PostToolBatch") is not None


def _decision(said: dict[str, Any] | None) -> str | None:
    return None if said is None else said["hookSpecificOutput"]["permissionDecision"]


def test_claude_code_s_own_messages_go_to_its_own_subagents_only(at: Driven) -> None:
    def sends(to: str) -> str | None:
        return _decision(at.hook("PreToolUse", tool_name="SendMessage", tool_input={"to": to, "message": "x"}))

    assert sends("other-session") == "deny"
    for own in ("main", "*", "a0123456789abcdef0"):
        assert sends(own) is None, own
    assert at.hook("PreToolUse", tool_name="Agent", tool_input={"name": "calc", "prompt": "x"}) is None
    assert sends("calc") is None
    at.record.write_text('{"type":"assistant","x":[{"type":"tool_use","input":{"name":"before"}}]}\n')
    assert sends("before") is None
    at.session.speaks = False  # with nothing to take its place, it is left alone
    assert sends("other-session") is None


def test_its_own_tools_ask_nobody_and_a_subagent_may_not_use_them(at: Driven) -> None:
    for name in ("mcp__messages__send", "mcp__plugin_3tears_messages__answer"):
        assert _decision(at.hook("PreToolUse", tool_name=name, tool_input={})) == "allow"
        assert _decision(at.hook("PreToolUse", tool_name=name, tool_input={}, agent_id="a1")) == "deny"
    assert at.hook("PreToolUse", tool_name="mcp__other__send", tool_input={}) is None


def test_who_opened_the_turn_is_written_down_for_other_hooks(tmp_path: Path) -> None:
    at = Driven(tmp_path)
    at.begin(turn_file=tmp_path / "turn.json")
    at.comes()
    _woken(at)
    said = json.loads((tmp_path / "turn.json").read_text())
    assert (said["opened_by"], said["from"]) == ("message", "bob/helper")
    at.hook("UserPromptSubmit", prompt="and now me")
    assert json.loads((tmp_path / "turn.json").read_text())["opened_by"] == "person"


def test_a_session_that_is_not_the_agent_writes_nothing_over_the_one_that_is(at: Driven) -> None:
    first = at.session
    second = at.begin()
    second.speaks = second.spool.held = False
    at.session = first
    question = at.comes()
    second.spool.save()
    second.takes_up()
    assert question.id in second.spool.items


def test_what_the_service_has_open_is_taken_over(at: Driven) -> None:
    gone = at.comes("settled elsewhere")
    _woken(at)
    at.told()
    held = {
        "type": "delivery",
        "delivery_id": "d9",
        "message_id": "d9",
        "handover": 2,
        "to": "agent:me",
        "kind": "question",
        "expects_answer": True,
        "text": "from before",
        "from_name": "bob/helper",
        "wakes": True,
    }
    asked = {"message_id": "m7", "to_names": ["bob/helper"], "text": "mine", "sent_at": None, "how_far": "landed"}
    at.session.agrees([held], [asked])
    assert not gone.open
    assert at.session.spool.asked["m7"].how == "landed"
    assert "from before" in at.lands(at.hook("PostToolBatch"))


def test_a_check_has_landed_only_when_the_session_took_it(at: Driven) -> None:
    check = {"type": "notice", "event": "check", "check": "c1", "delivery_id": "n1", "by": "agent:me", "to": "agent:me"}
    item = at.session.arrived(check | {"wakes": True, "handover": 1})
    assert item is not None
    text = at.session.wake()
    assert at.told() == []
    at.hook("UserPromptSubmit", prompt=f"<task-notification>{text}")
    assert [path for path, _ in at.told()] == ["/v1/read"]
