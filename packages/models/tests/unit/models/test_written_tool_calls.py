"""Tool calls a model wrote into its reply as text: parsed, stripped, detected, and promoted.

A model with tools sometimes writes the call out as markup instead of making it, and the reply
reaches the person as markup while nothing runs. Every sample here is a shape seen from a real
model: Anthropic's ``<invoke>`` written bare and unclosed on the Claude subscription route, Hermes'
``<function=...>`` from an OpenRouter model, GLM's ``<tool_call>NAME<arg_key>``, DeepSeek's DSML.
"""

from __future__ import annotations

import logging

import pytest
from langchain_core.messages import AIMessage, AIMessageChunk
from langchain_core.tools import tool

from threetears.models.written_tool_calls import (
    WRITTEN_CALL_OPENERS,
    WRITTEN_CALLS_DROPPED,
    bound_tool_names,
    has_written_tool_call,
    match_bound_tool_name,
    parse_written_tool_calls,
    promote_written_tool_calls,
    strip_written_tool_calls,
)

#: An OpenRouter model's reply: a Hermes call and nothing else.
_HERMES = """\
<function=session_send>
<parameter=name>
faidh
</parameter>
<parameter=prompt>
Orient yourself on the current state of the project: summarize the open work.
</parameter>
</function>"""

#: A Claude subscription reply: two calls written as text, nothing else.
_INVOKE = (
    '<invoke name="tool_search">\n<parameter name="query">dream memory merge</parameter>\n</invoke>\n'
    '<invoke name="tool_search">\n<parameter name="query">write file journal</parameter>\n</invoke>'
)

#: A Claude subscription reply that ended in a bare, unclosed call after its prose.
_UNCLOSED_INVOKE = (
    "Running the look test now.\n\n"
    '<invoke name="look_test">\n<parameter name="character">x</parameter>\n'
    '<parameter name="variants">[{"tag":"A"}]</parameter>\n'
)

_DSML = (
    "<｜DSML｜ calls>\n"
    '<｜DSML｜ invoke name="conversation_recall">\n'
    '<｜DSML｜ parameter name="conversation_id" string="true">01a0c7a6-2018-70d1-b28b-056a5a4dbf78'
    "</｜DSML｜ parameter>\n"
    "</｜DSML｜ invoke>\n"
    "</｜DSML｜ calls>"
)

#: DeepSeek's native block, V3: ``function<sep>NAME`` then fenced JSON (scriob's production incident, 2026-07-22).
_DEEPSEEK_V3 = (
    "<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>function<｜tool▁sep｜>read_story_overview\n"
    '```json\n{"section": "all"}\n```<｜tool▁call▁end｜><｜tool▁calls▁end｜>'
)
#: DeepSeek V3.1: ``NAME<sep>{json}``.
_DEEPSEEK_V31 = (
    '<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>read_story_overview<｜tool▁sep｜>{"section": "all"}'
    "<｜tool▁call▁end｜><｜tool▁calls▁end｜>"
)

_GLM = (
    "<tool_call>personality_prompt_update<arg_key>text</arg_key><arg_value>I am sarcastic by default.\n\n"
    "I do not pad answers."
)


def _calls(text: str) -> list[tuple[str, dict[str, object]]]:
    return [(call["name"], call["args"]) for call in parse_written_tool_calls(text)]


class TestHermes:
    def test_a_call_parses_with_its_values_as_text(self) -> None:
        assert _calls(_HERMES) == [
            (
                "session_send",
                {
                    "name": "faidh",
                    "prompt": "Orient yourself on the current state of the project: summarize the open work.",
                },
            )
        ]

    def test_values_stay_text_for_the_tool_schema_to_coerce(self) -> None:
        text = "<function=set_count>\n<parameter=n>\n42\n</parameter>\n<parameter=on>true</parameter>\n</function>"
        assert _calls(text) == [("set_count", {"n": "42", "on": "true"})]

    def test_whitespace_inside_tags_is_tolerated(self) -> None:
        text = "< function = session_send >\n< parameter = name >faidh</ parameter >\n</ function >"
        assert _calls(text) == [("session_send", {"name": "faidh"})]

    def test_no_closing_function_tag(self) -> None:
        assert _calls("<function=ping>\n<parameter=host>example.org</parameter>") == [("ping", {"host": "example.org"})]

    def test_several_blocks_are_several_calls_with_distinct_ids(self) -> None:
        text = (
            "<function=search>\n<parameter=q>cats</parameter>\n</function>\nbetween\n"
            "<function=search>\n<parameter=q>dogs</parameter>\n</function>"
        )
        calls = parse_written_tool_calls(text)
        assert [call["args"] for call in calls] == [{"q": "cats"}, {"q": "dogs"}]
        assert len({call["id"] for call in calls}) == 2

    def test_a_truncated_block_keeps_what_it_has(self) -> None:
        text = "<function=session_send>\n<parameter=name>\nfaidh\n</parameter>\n<parameter=prompt>\nOrient yourself"
        assert _calls(text) == [("session_send", {"name": "faidh", "prompt": "Orient yourself"})]


class TestToolCallJson:
    def test_arguments_or_args(self) -> None:
        assert _calls('<tool_call>{"name": "web_search", "arguments": {"q": "x"}}</tool_call>') == [
            ("web_search", {"q": "x"})
        ]
        assert _calls('<tool_call>{"name": "web_search", "args": {"q": "y"}}</tool_call>') == [
            ("web_search", {"q": "y"})
        ]

    def test_a_malformed_block_is_skipped_and_its_sibling_kept(self) -> None:
        text = '<tool_call>{not json}</tool_call>\n<tool_call>{"name": "web_search", "args": {"q": "z"}}</tool_call>'
        assert _calls(text) == [("web_search", {"q": "z"})]

    def test_json_that_is_no_call(self) -> None:
        assert _calls("<tool_call>[1, 2, 3]</tool_call>") == []
        assert _calls('<tool_call>{"arguments": {"q": "x"}}</tool_call>') == []


class TestAnthropicForms:
    def test_two_bare_invokes(self) -> None:
        assert _calls(_INVOKE) == [
            ("tool_search", {"query": "dream memory merge"}),
            ("tool_search", {"query": "write file journal"}),
        ]

    def test_an_unclosed_invoke_after_prose_reads_its_json_value(self) -> None:
        assert _calls(_UNCLOSED_INVOKE) == [("look_test", {"character": "x", "variants": [{"tag": "A"}]})]

    def test_inside_function_calls_with_single_quotes(self) -> None:
        text = (
            "<function_calls>\n<invoke name='scratch_append'>\n"
            "<parameter name='path'>/journal/wake-log.md</parameter>\n"
            '<parameter name="content">- 03:00 dreamt</parameter>\n'
            "</invoke>\n</function_calls>"
        )
        assert _calls(text) == [("scratch_append", {"path": "/journal/wake-log.md", "content": "- 03:00 dreamt"})]

    def test_a_blank_name_is_no_call(self) -> None:
        assert _calls('<invoke name=" "><parameter name="q">x</parameter></invoke>') == []

    def test_other_attributes_around_the_name(self) -> None:
        text = '<invoke id="1" name="web_search" kind="x"><parameter id="p" name="query">ferry</parameter></invoke>'
        assert _calls(text) == [("web_search", {"query": "ferry"})]

    def test_unclosed_blocks_and_values_end_at_the_next_one(self) -> None:
        text = (
            '<invoke name="web_search"><parameter name="query">ferry</parameter>\n'
            '<invoke name="note"><parameter name="path">/a.md\n<parameter name="content">hi</parameter></invoke>'
        )
        assert _calls(text) == [("web_search", {"query": "ferry"}), ("note", {"path": "/a.md", "content": "hi"})]

    def test_a_json_list_or_object_is_read_and_text_stays_text(self) -> None:
        text = (
            '<invoke name="memory_retire">'
            '<parameter name="ids">["m1", "m2"]</parameter>'
            '<parameter name="filters">{"permanent": false}</parameter>'
            '<parameter name="limit">42</parameter>'
            '<parameter name="note">[not json</parameter>'
            "</invoke>"
        )
        assert _calls(text) == [
            (
                "memory_retire",
                {"ids": ["m1", "m2"], "filters": {"permanent": False}, "limit": "42", "note": "[not json"},
            )
        ]

    def test_a_tool_use_block_carries_its_json_arguments(self) -> None:
        assert _calls('<tool_use id="t1" name="web_search">{"query": "ferry"}</tool_use>') == [
            ("web_search", {"query": "ferry"})
        ]
        assert _calls('<tool_use name="dream">not json</tool_use>') == [("dream", {})]


class TestDeepSeekAndGlm:
    def test_dsml(self) -> None:
        assert _calls(_DSML) == [("conversation_recall", {"conversation_id": "01a0c7a6-2018-70d1-b28b-056a5a4dbf78"})]

    @pytest.mark.parametrize("text", [_DEEPSEEK_V3, _DEEPSEEK_V31])
    def test_deepseek_native_v3_and_v31(self, text: str) -> None:
        assert _calls(text) == [("read_story_overview", {"section": "all"})]
        assert strip_written_tool_calls(f"Reading.\n\n{text}\n\nDone.") == "Reading.\n\nDone."

    def test_deepseek_native_several_calls_in_one_block(self) -> None:
        text = (
            "<｜tool▁calls▁begin｜>"
            '<｜tool▁call▁begin｜>look_up<｜tool▁sep｜>{"q": "ferry"}<｜tool▁call▁end｜>'
            '<｜tool▁call▁begin｜>function<｜tool▁sep｜>look_up\n```json\n{"q": "tide"}\n```<｜tool▁call▁end｜>'
            "<｜tool▁calls▁end｜>"
        )
        assert _calls(text) == [("look_up", {"q": "ferry"}), ("look_up", {"q": "tide"})]

    def test_deepseek_native_unclosed_runs_to_the_end(self) -> None:
        text = 'Checking.\n<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>look_up<｜tool▁sep｜>{"q": "ferry"}'
        assert _calls(text) == [("look_up", {"q": "ferry"})]
        assert strip_written_tool_calls(text) == "Checking."

    @pytest.mark.parametrize(
        "body",
        [
            "look_up<｜tool▁sep｜>not json",
            'look_up<｜tool▁sep｜>["a list"]',
            "look_up",
            'two words<｜tool▁sep｜>{"q": 1}',
            'function<｜tool▁sep｜>\n```json\n{"q": 1}\n```',
        ],
    )
    def test_deepseek_native_arguments_that_are_no_object_make_no_call(self, body: str) -> None:
        """Flips if a block whose name or arguments cannot be read without guessing becomes a call."""
        text = f"<｜tool▁calls▁begin｜><｜tool▁call▁begin｜>{body}<｜tool▁call▁end｜><｜tool▁calls▁end｜>"
        assert has_written_tool_call(text)
        assert _calls(text) == []
        assert strip_written_tool_calls(text) == ""

    def test_glm_unclosed(self) -> None:
        assert _calls(_GLM) == [
            ("personality_prompt_update", {"text": "I am sarcastic by default.\n\nI do not pad answers."})
        ]

    def test_glm_closed_with_several_arguments(self) -> None:
        text = (
            "Writing both.\n<tool_call>person_describe<arg_key>person</arg_key><arg_value>Sam</arg_value>"
            "<arg_key>level</arg_key><arg_value>public</arg_value></tool_call>"
            "<tool_call>memory_add<arg_key>content</arg_key><arg_value>x</arg_value></tool_call>"
        )
        assert _calls(text) == [
            ("person_describe", {"person": "Sam", "level": "public"}),
            ("memory_add", {"content": "x"}),
        ]
        assert strip_written_tool_calls(text) == "Writing both."


class TestNoFalsePositives:
    @pytest.mark.parametrize(
        "text",
        [
            "I'll call the search function to look that up, then summarize the parameters.",
            "The capital of France is Paris.",
            "The function f(x) = x^2 is a parabola.",
            "",
            "   \n  ",
        ],
    )
    def test_prose_is_no_call_and_is_left_as_it_is(self, text: str) -> None:
        assert parse_written_tool_calls(text) == []
        assert not has_written_tool_call(text)
        assert strip_written_tool_calls(text) == text.strip()


#: One sample per row of WRITTEN_CALL_OPENERS, each a reply that is a call and nothing else.
_ONE_OF_EACH = {
    r"function\s*=": "<function=web_search>\n<parameter=query>ferry</parameter>\n</function>",
    r"parameter\s*=": "<parameter=query>ferry</parameter>",
    r"tool_call\b": '<tool_call>{"name": "web_search", "arguments": {"query": "ferry"}}</tool_call>',
    r"invoke\b": '<invoke name="web_search"><parameter name="query">ferry</parameter></invoke>',
    r"tool_use\b": '<tool_use id="t1" name="web_search">{"query": "ferry"}</tool_use>',
    r"function_calls\b": '<function_calls>\n<invoke name="web_search"></invoke>\n</function_calls>',
    "｜DSML｜": _DSML,
    "｜tool▁calls▁begin｜": _DEEPSEEK_V31,
    "｜tool▁call▁begin｜": '<｜tool▁call▁begin｜>look_up<｜tool▁sep｜>{"q": "ferry"}<｜tool▁call▁end｜>',
}

#: The rows that carry no call of their own: a Hermes value, read with its <function=>, and the
#: <function_calls> wrapper, whose <invoke> blocks are the calls.
_STRIP_ONLY = {r"parameter\s*=", r"function_calls\b"}


class TestTheDetectorTheStripperAndTheParserAgree:
    """A syntax one of them knows, the others know: a reply in a syntax the stripper missed reached
    the person as markup, and one the parser missed was stripped and never ran."""

    def test_every_syntax_has_a_sample(self) -> None:
        assert set(_ONE_OF_EACH) == set(WRITTEN_CALL_OPENERS)

    @pytest.mark.parametrize("opener", sorted(_ONE_OF_EACH))
    def test_what_is_detected_is_stripped(self, opener: str) -> None:
        sample = _ONE_OF_EACH[opener]
        assert has_written_tool_call(sample)
        assert strip_written_tool_calls(sample) == ""
        assert strip_written_tool_calls(f"Checking now.\n\n{sample}") == "Checking now."

    @pytest.mark.parametrize("opener", sorted(_ONE_OF_EACH))
    def test_a_reply_cut_off_inside_its_opening_tag_is_stripped_too(self, opener: str) -> None:
        """Flips if a tag the reply ended inside, before its ``>``, is detected but left for the person to read."""
        sample = _ONE_OF_EACH[opener]
        cut_off = sample[: sample.index(">")]
        assert has_written_tool_call(cut_off)
        assert strip_written_tool_calls(cut_off) == ""
        assert strip_written_tool_calls(f"Checking now.\n\n{cut_off}") == "Checking now."

    @pytest.mark.parametrize("opener", sorted(set(_ONE_OF_EACH) - _STRIP_ONLY))
    def test_every_syntax_that_carries_a_call_parses_into_one(self, opener: str) -> None:
        calls = parse_written_tool_calls(_ONE_OF_EACH[opener])
        assert calls and all(call["name"] for call in calls)

    @pytest.mark.parametrize("newline", ["\n", "\r\n"], ids=["lf", "crlf"])
    def test_a_cut_closes_up_to_one_blank_line_in_the_replys_own_line_breaks(self, newline: str) -> None:
        """Flips if a CRLF reply keeps the extra blank lines a cut block leaves, where an LF one closes them up."""
        text = f"One second.{newline * 2}{_DSML}{newline}{_DSML}{newline * 2}Back in a moment."
        assert strip_written_tool_calls(text) == f"One second.{newline * 2}Back in a moment."

    def test_strip_keeps_what_was_said_around_a_call(self) -> None:
        assert strip_written_tool_calls("One second.\n\n" + _DSML + "\n\nBack in a moment.") == (
            "One second.\n\nBack in a moment."
        )


class TestMatchingABoundName:
    def test_the_name_itself(self) -> None:
        assert match_bound_tool_name("look_test", ["look_test"]) == "look_test"

    def test_the_wire_form_of_a_dotted_name(self) -> None:
        assert match_bound_tool_name("threetears_web_search", ["threetears.web_search"]) == "threetears.web_search"

    def test_the_cli_mcp_name(self) -> None:
        bound = ["threetears.web_search", "look_test"]
        assert match_bound_tool_name("mcp__langchain-tools__threetears_web_search", bound) == "threetears.web_search"
        assert match_bound_tool_name("mcp__langchain-tools__look_test", bound) == "look_test"

    def test_a_tool_that_was_not_bound(self) -> None:
        assert match_bound_tool_name("delete_everything", ["look_test"]) is None

    def test_two_bound_names_with_one_wire_form_are_not_guessed_between(self) -> None:
        assert match_bound_tool_name("a_b", ["a.b", "a_b"]) == "a_b"
        assert match_bound_tool_name("mcp__s__a_b", ["a.b", "a_b"]) is None


class TestBoundToolNames:
    def test_tools_and_provider_specs_but_not_server_tools(self) -> None:
        @tool
        def look_test(character: str) -> str:
            """Look."""
            return character

        specs = [
            look_test,
            {"type": "function", "function": {"name": "web_search", "parameters": {}}},
            {"name": "threetears_calculator", "input_schema": {}},
            {"type": "function", "name": "flat_fn", "parameters": {}},
            {"type": "web_search_20250305", "name": "web_search_server"},
        ]
        assert bound_tool_names(specs) == ["look_test", "web_search", "threetears_calculator", "flat_fn"]


class TestPromotion:
    def test_a_written_call_to_a_bound_tool_becomes_the_call_and_the_prose_stays(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        message = AIMessage(content=_UNCLOSED_INVOKE)
        with caplog.at_level(logging.INFO, logger="threetears.models.written_tool_calls"):
            promoted = promote_written_tool_calls(message, ["look_test"])

        assert [(call["name"], call["args"]) for call in message.tool_calls] == [
            ("look_test", {"character": "x", "variants": [{"tag": "A"}]})
        ]
        assert message.tool_calls == promoted
        made_id = message.tool_calls[0]["id"]
        assert made_id is not None and made_id.startswith("call_")
        assert message.content == "Running the look test now."
        assert any("made into tool calls" in record.getMessage() for record in caplog.records)

    def test_the_cli_name_is_promoted_under_the_name_the_caller_bound(self) -> None:
        message = AIMessage(content='<invoke name="mcp__langchain-tools__threetears_web_search"></invoke>')
        promote_written_tool_calls(message, ["threetears.web_search"])
        assert [call["name"] for call in message.tool_calls] == ["threetears.web_search"]

    def test_block_content_keeps_its_other_blocks(self) -> None:
        message = AIMessage(
            content=[
                {"type": "thinking", "thinking": "hm", "signature": "s"},
                {"type": "text", "text": "Checking.\n\n", "index": 1},
                {"type": "text", "text": _ONE_OF_EACH[r"invoke\b"], "index": 1},
            ]
        )
        promote_written_tool_calls(message, ["web_search"])
        assert message.content == [
            {"type": "thinking", "thinking": "hm", "signature": "s"},
            {"type": "text", "text": "Checking.", "index": 1},
        ]
        assert [call["name"] for call in message.tool_calls] == ["web_search"]

    def test_a_call_written_in_a_bare_string_item_is_read_as_the_reply_reads(self) -> None:
        """Flips if a content list's bare-string item is left out of the text a written call is found in: the reply
        reads it (message_text), so the call there must be promoted and cut like one in a text block."""
        message = AIMessage(
            content=[
                {"type": "thinking", "thinking": "hm", "signature": "s"},
                "Checking.\n\n",
                _ONE_OF_EACH[r"invoke\b"],
            ]
        )
        promote_written_tool_calls(message, ["web_search"])
        assert [call["name"] for call in message.tool_calls] == ["web_search"]
        assert message.content == [{"type": "thinking", "thinking": "hm", "signature": "s"}, "Checking."]

    def test_a_chunk_gets_matching_fragments(self) -> None:
        message = AIMessageChunk(content=_ONE_OF_EACH[r"invoke\b"])
        promote_written_tool_calls(message, ["web_search"])
        assert [fragment["name"] for fragment in message.tool_call_chunks] == ["web_search"]
        assert message.content == ""

    @pytest.mark.parametrize(
        ("content", "bound"),
        [
            (_INVOKE, ["web_search"]),  # names a tool that was not bound
            (_INVOKE + '\n<invoke name="web_search"></invoke>', ["web_search"]),  # one of them does
            ("Paris.", ["web_search"]),  # no markup
            ('<invoke name="web_search"></invoke>', []),  # nothing bound
            ('<invoke name="bad name!"></invoke>', ["bad name!"]),  # not a tool name
        ],
    )
    def test_nothing_changes_unless_every_written_call_names_a_bound_tool(self, content: str, bound: list[str]) -> None:
        message = AIMessage(content=content)
        assert promote_written_tool_calls(message, bound) == []
        assert message.content == content
        assert message.tool_calls == []

    def test_a_reply_that_made_a_call_is_left_alone(self) -> None:
        made = {"name": "web_search", "args": {}, "id": "toolu_1", "type": "tool_call"}
        message = AIMessage(content=_ONE_OF_EACH[r"invoke\b"], tool_calls=[made])
        assert promote_written_tool_calls(message, ["web_search"]) == []
        assert message.tool_calls == [made]


#: A Claude CLI reply that copied the flattened history's form for past calls, then closed it with the
#: tag form's closers: the call was shown as text and never made.
_BRACKETED = (
    "I'm sending that to the dev agent now.\n"
    "[Tool calls: send_request({'to': 'dev', 'kind': 'question', 'text': \"a search over [past] sheets, with 'quotes'\"})]"
    "</parameter>\n</invoke>"
)


class TestBracketedCalls:
    def test_a_bracketed_call_parses_with_python_literal_args(self) -> None:
        (call,) = parse_written_tool_calls(_BRACKETED)
        assert call["name"] == "send_request"
        assert call["args"] == {"to": "dev", "kind": "question", "text": "a search over [past] sheets, with 'quotes'"}

    def test_json_args_and_several_calls(self) -> None:
        calls = parse_written_tool_calls('[Tool calls: a({"x": true, "y": null}), b({"n": [1, 2]})]')
        assert [(c["name"], c["args"]) for c in calls] == [("a", {"x": True, "y": None}), ("b", {"n": [1, 2]})]

    def test_detected_and_stripped_with_its_stray_closers(self) -> None:
        assert has_written_tool_call(_BRACKETED)
        assert strip_written_tool_calls(_BRACKETED) == "I'm sending that to the dev agent now."

    def test_prose_with_brackets_is_no_call(self) -> None:
        text = "The [Tool calls: these are notes] stay."
        assert parse_written_tool_calls(text) == []

    def test_promoted_when_the_name_is_bound(self) -> None:
        message = AIMessage(content=_BRACKETED)
        promoted = promote_written_tool_calls(message, ["send_request"])
        assert [c["name"] for c in promoted] == ["send_request"]
        assert message.tool_calls and message.content == "I'm sending that to the dev agent now."


#: the most distinct calls one reply may have run (the module's cap)
_CAP = 64


class TestARunawayReply:
    """samhla, 2026-12-03: a reply on the subscription route wrote one call 4357 times until its output
    ran out; every copy ran, and their results overflowed every later call's context."""

    @staticmethod
    def _invoke(name: str, **params: str) -> str:
        body = "".join(f'<parameter name="{k}">{v}</parameter>' for k, v in params.items())
        return f'<invoke name="{name}">{body}</invoke>\n'

    def test_the_same_call_written_again_runs_once(self) -> None:
        text = self._invoke("bank", sheet="a") + self._invoke("gpu_status") * 500 + self._invoke("list_jobs")
        message = AIMessage(content=text)
        calls = promote_written_tool_calls(message, ["bank", "gpu_status", "list_jobs"])
        assert [c["name"] for c in calls] == ["bank", "gpu_status", "list_jobs"]
        assert len(message.tool_calls) == 3

    def test_the_same_tool_with_other_arguments_is_another_call(self) -> None:
        text = (
            self._invoke("look_up", q="ferry")
            + self._invoke("look_up", q="harbour")
            + self._invoke("look_up", q="ferry")
        )
        calls = promote_written_tool_calls(AIMessage(content=text), ["look_up"])
        assert [c["args"] for c in calls] == [{"q": "ferry"}, {"q": "harbour"}]

    def test_past_the_cap_nothing_runs(self) -> None:
        text = "".join(self._invoke("look_up", q=str(i)) for i in range(_CAP + 1))
        message = AIMessage(content=text)
        assert promote_written_tool_calls(message, ["look_up"]) == []
        assert message.tool_calls == [] and message.content == text, "left as written, for the caller to ask again"

    def test_at_the_cap_every_call_runs(self) -> None:
        text = "".join(self._invoke("look_up", q=str(i)) for i in range(_CAP))
        assert len(promote_written_tool_calls(AIMessage(content=text), ["look_up"])) == _CAP


class TestDroppingUnpromotedMarkup:
    def test_markup_echoed_beside_a_made_call_is_cut_and_the_call_kept(self) -> None:
        """Flips if a reply that made its call keeps an echo of it as text when the host asked for markup to go."""
        message = AIMessage(
            content="Looking.\n\n" + _DSML,
            tool_calls=[{"name": "conversation_recall", "args": {}, "id": "c1", "type": "tool_call"}],
        )
        assert promote_written_tool_calls(message, ["conversation_recall"], drop_unpromoted=True) == []
        assert message.content == "Looking."
        assert [call["id"] for call in message.tool_calls] == ["c1"]

    def test_off_the_echo_stays(self) -> None:
        message = AIMessage(
            content="Looking.\n\n" + _DSML,
            tool_calls=[{"name": "conversation_recall", "args": {}, "id": "c1", "type": "tool_call"}],
        )
        promote_written_tool_calls(message, ["conversation_recall"])
        assert message.content == "Looking.\n\n" + _DSML


class TestACutCallThatCannotRunIsNamed:
    """``drop_unpromoted`` names the calls it cut in ``response_metadata``, prose left or not, so a reader still sees
    that the model wrote a call that did not run; not for an echo beside a call the model made, whose call runs."""

    @pytest.mark.parametrize(
        ("text", "names", "prose"),
        [
            ('<invoke name="delete_everything">\n<parameter name="all">yes</parameter>\n', ["delete_everything"], ""),
            (_INVOKE, ["tool_search", "tool_search"], ""),
            ('<invoke name="look_u', [], ""),
            (_UNCLOSED_INVOKE, ["look_test"], "Running the look test now."),
            ('Sure.\n\n<invoke name="look_u', [], "Sure."),
        ],
        ids=[
            "an unbound call",
            "two unbound calls",
            "a tag cut off",
            "prose and an unbound call",
            "prose and a cut tag",
        ],
    )
    def test_the_cut_calls_are_named(self, text: str, names: list[str], prose: str) -> None:
        message = AIMessage(content=text)
        assert promote_written_tool_calls(message, ["look_up"], drop_unpromoted=True) == []
        assert message.content == prose
        assert message.response_metadata[WRITTEN_CALLS_DROPPED] == names

    @pytest.mark.parametrize("prose", ["", "Looking.\n\n"], ids=["echo alone", "prose and echo"])
    def test_markup_echoed_beside_a_made_call_is_not_flagged(self, prose: str) -> None:
        """Flips if a reply whose own call runs is marked as a call that did not."""
        message = AIMessage(
            content=prose + _DSML,
            tool_calls=[{"name": "conversation_recall", "args": {}, "id": "c1", "type": "tool_call"}],
        )
        promote_written_tool_calls(message, ["conversation_recall"], drop_unpromoted=True)
        assert WRITTEN_CALLS_DROPPED not in message.response_metadata
        assert message.content == prose.strip()
        assert [call["id"] for call in message.tool_calls] == ["c1"]

    def test_drop_off_flags_nothing(self) -> None:
        text = '<invoke name="delete_everything">\n'
        message = AIMessage(content=text)
        promote_written_tool_calls(message, ["look_up"])
        assert WRITTEN_CALLS_DROPPED not in message.response_metadata
        assert message.content == text

    def test_a_promoted_reply_carries_no_flag(self) -> None:
        message = AIMessage(content=_INVOKE)
        assert promote_written_tool_calls(message, ["tool_search"], drop_unpromoted=True)
        assert WRITTEN_CALLS_DROPPED not in message.response_metadata


class TestACutIsLogged:
    """An operator chasing a reply that said "Sure." and then did nothing finds the cut call in the log, by name."""

    def test_a_cut_call_that_cannot_run_is_logged_at_warning_with_its_names(
        self, caplog: pytest.LogCaptureFixture
    ) -> None:
        with caplog.at_level(logging.INFO, logger="threetears.models.written_tool_calls"):
            promote_written_tool_calls(AIMessage(content="Sure.\n\n" + _INVOKE), ["look_up"], drop_unpromoted=True)

        [record] = [r for r in caplog.records if r.getMessage().startswith("written tool calls that could not run")]
        assert record.levelno == logging.WARNING
        assert record.__dict__["extra_data"] == {
            "count": 2,
            "tool_names": ["tool_search", "tool_search"],
            "beside_a_made_call": False,
        }

    def test_an_echo_beside_a_made_call_is_logged_at_info(self, caplog: pytest.LogCaptureFixture) -> None:
        message = AIMessage(
            content=_DSML, tool_calls=[{"name": "conversation_recall", "args": {}, "id": "c1", "type": "tool_call"}]
        )
        with caplog.at_level(logging.INFO, logger="threetears.models.written_tool_calls"):
            promote_written_tool_calls(message, ["conversation_recall"], drop_unpromoted=True)

        [record] = [r for r in caplog.records if r.getMessage().startswith("written tool calls that could not run")]
        assert record.levelno == logging.INFO
        assert record.__dict__["extra_data"]["beside_a_made_call"] is True
        assert record.__dict__["extra_data"]["tool_names"] == ["conversation_recall"]
