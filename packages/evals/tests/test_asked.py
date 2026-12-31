"""What a case asked is read apart from the world state written into it, and kept before it.

A host writes the world a case ran in into the case's own text, before what was asked, and it runs to thousands of
characters. A bundle keeps 500 of a case and an example 420, so a cut from the start kept none of what the case asked
and an example card opened on JSON. Held here, from the text to the card a page prints:

- the parts of a text join to it, and only what reads as JSON under a heading is state: a line that opens on a bracket,
  a question after the JSON and a heading written inside a string are none of them taken for it;
- a text kept to a length keeps its own words, and each state part at least by name where the words leave room;
- a text with no state, or whose state comes last, is cut exactly as it was.
"""

from __future__ import annotations

import json

import pytest

from threetears.evals.analysis.asked import asked_parts, cut_asked
from threetears.evals.analysis.bundle.caps import MAX_INPUT_CHARS, capped_text
from threetears.evals.analysis.report_input_build import EXAMPLE_EXCERPT_CHARS

_LEAD = "The world as it stood before the persona's first turn:\n\n"
_LINE = "## Jules\nwhat time is it, and who played before this?"


def _state(name: str, tracks: int) -> str:
    """A state part as a host writes one: a heading over indented JSON."""
    held = {"catalog": [{"artist": f"Artist {n}", "title": f"Title {n}"} for n in range(tracks)]}
    return f"## {name}\n{json.dumps(held, indent=2)}\n\n"


def test_the_parts_of_a_case_join_to_it_and_only_json_under_a_heading_is_state() -> None:
    text = _LEAD + _state("music", 2) + "## notes\n- {not json} here\n\n" + _state("room", 1) + _LINE
    parts = asked_parts(text)
    assert "".join(part.text for part in parts) == text
    assert [(part.name, part.state) for part in parts] == [
        ("", False),
        ("music", True),
        ("notes", False),
        ("room", True),
        ("Jules", False),
    ]
    assert parts[-1].body == "what time is it, and who played before this?"


@pytest.mark.parametrize("text", ["Where can I park?", '{"city": "Oslo"}', "## The setting\n\nA frontier."])
def test_a_case_with_no_state_is_all_its_own_words(text: str) -> None:
    assert not any(part.state for part in asked_parts(text))
    assert "".join(part.text for part in asked_parts(text)) == text


@pytest.mark.parametrize(
    ("text", "read"),
    [
        ("## Talk\n[User] Where can I park?\n[Agent] Here.", [("Talk", False)]),
        ("## Jules\n[sighs] what time is it?", [("Jules", False)]),
        ("## Note\n[1] as the sign says", [("Note", False)]),
        ('## Store\n{"hours": "9-5"} Are you open?', [("Store", True), ("", False)]),
        ("## Sum\n{1, 2} is a set, what is its size?", [("Sum", False)]),
        ('## Store\n{"hours": "9-5"}\n\nAre you open?', [("Store", True), ("", False)]),
        ('## Store\n{"hours": "9-…\n\nAre you open?', [("Store", True), ("", False)]),
        ('## log\n{"a": 1}\n{"a": 2}\n\n## Jules\nhi', [("log", True), ("Jules", False)]),
        ('## wiki\n{"page": "# One\\n## Two\\nthree"}\n\n## Jules\nhi', [("wiki", True), ("Jules", False)]),
        ('## wiki\n{"page": "# One\n## Two\nthree"}\n\n## Jules\nhi', [("wiki", True), ("Jules", False)]),
        ('## room\n{"on": tr…', [("room", True)]),
        ('## room\n{"at": -59.…', [("room", True)]),
        ("## room\n{…", [("room", True)]),
        ("## room\n[1, 2, and then what…", [("room", False)]),
        ('## room\n{"t": NaN, "low": -Infinity, "on": Na…\n\n## Jules\nhi', [("room", True), ("Jules", False)]),
        ('## log\n{"kept": [{"a": 1}, ...]}\n\n## Jules\nhi', [("log", True), ("Jules", False)]),
        ('## log\n{"kept": [{"a": 1}, {"a...\n\n## Jules\nhi', [("log", True), ("Jules", False)]),
        ("## room\n{'open': True, 'by': None}\n\n## Jules\nhi", [("room", True), ("Jules", False)]),
        ('## room\n{"open": true,}\n\n## Jules\nhi', [("room", True), ("Jules", False)]),
    ],
)
def test_state_is_only_what_reads_as_json(text: str, read: list[tuple[str, bool]]) -> None:
    parts = asked_parts(text)
    assert [(part.name, part.state) for part in parts] == read
    assert "".join(part.text for part in parts) == text


@pytest.mark.parametrize(
    ("text", "cut"),
    [
        ('## room\n{"open": true}\n\n', [False]),
        ('## room\n{"open": tr…', [True]),
        ('## room\n{"open": true}…', [True]),
        ('## room\n{"by": "wait…"}\n\n## log\n{"a...\n\n', [False, True]),
        ('## room\n{"open": true}\n\nWho shut it…', [False, False]),
    ],
)
def test_a_part_says_whether_its_json_stops_at_a_cut(text: str, cut: list[bool]) -> None:
    assert [part.cut for part in asked_parts(text)] == cut


def test_an_empty_case_has_no_part() -> None:
    assert asked_parts("") == []


@pytest.mark.parametrize("cap", [MAX_INPUT_CHARS, EXAMPLE_EXCERPT_CHARS])
def test_a_case_cut_to_a_length_keeps_what_it_asked_and_names_every_state(cap: int) -> None:
    text = _LEAD + _state("music", 40) + _state("room", 40) + _LINE
    assert _LINE not in capped_text(text, cap), "the control: a cut from the start loses it"
    kept = cut_asked(text, cap, capped_text)
    assert len(kept) <= cap
    assert kept.startswith(_LEAD) and kept.endswith(_LINE)
    assert [part.name for part in asked_parts(kept) if part.state] == ["music", "room"]
    assert len(kept) > cap - 20, "the state fills the room the words leave"


def test_a_case_cut_twice_keeps_what_it_asked() -> None:
    """A bundle cuts the case, and an example cuts what the bundle kept."""
    text = _LEAD + _state("music", 40) + _LINE
    kept = cut_asked(cut_asked(text, MAX_INPUT_CHARS, capped_text), EXAMPLE_EXCERPT_CHARS, capped_text)
    assert len(kept) <= EXAMPLE_EXCERPT_CHARS and kept.endswith(_LINE)
    assert [part.name for part in asked_parts(kept) if part.state] == ["music"]


def test_words_longer_than_the_length_are_cut_at_their_end_and_no_state_is_kept_beside_them() -> None:
    line = "## Jules\n" + "what time is it? " * 60
    kept = cut_asked(_LEAD + _state("music", 40) + line, MAX_INPUT_CHARS, capped_text)
    assert kept == capped_text(_LEAD + line, MAX_INPUT_CHARS)


def test_states_give_up_their_names_from_the_last_before_a_word_is_cut() -> None:
    line = "## Jules\n" + "x" * (MAX_INPUT_CHARS - 45)
    text = _state("music", 40) + _state("room", 40) + _state("calendar", 40) + line
    kept = cut_asked(text, MAX_INPUT_CHARS, capped_text)
    assert len(kept) <= MAX_INPUT_CHARS and kept.endswith(line)
    assert [part.name for part in asked_parts(kept) if part.state] == ["music", "room"]


def test_words_after_a_state_s_json_are_kept_and_read_as_words_when_the_state_is_cut() -> None:
    text = _state("music", 40) + "Which of these came first?"
    kept = cut_asked(cut_asked(text, MAX_INPUT_CHARS, capped_text), EXAMPLE_EXCERPT_CHARS, capped_text)
    state, words = asked_parts(kept)
    assert (state.name, state.state) == ("music", True)
    assert (words.name, words.state, words.text) == ("", False, "Which of these came first?")


@pytest.mark.parametrize(
    "text",
    ["Can you play something softer? " * 40, _LEAD + _state("music", 40), "## The setting\n\n" + "A frontier. " * 80],
    ids=["no-state", "state-last", "headings-only"],
)
def test_a_case_whose_words_come_first_is_cut_as_any_text_is(text: str) -> None:
    assert cut_asked(text, MAX_INPUT_CHARS, capped_text) == capped_text(text, MAX_INPUT_CHARS)


def test_a_case_that_fits_is_itself() -> None:
    text = _LEAD + _state("music", 1) + _LINE
    assert len(text) <= MAX_INPUT_CHARS
    assert cut_asked(text, MAX_INPUT_CHARS, capped_text) == text
