"""A request body sent as the model takes it: what is known applied before it goes, and a refusal answered after.

The refusals are the verbatim 400s Claude Sonnet 5.5 and 5.6 answered every metallm tool turn with. No model is
named to the code under test: each body says only ``"model": "m"``, and what the model takes comes from the facts or
the refusal alone.
"""

from __future__ import annotations

import json
import logging
from typing import Any, Final, get_args

import pytest

from threetears.interfaces.negotiation import (
    MAX_RESENDS,
    BodyNegotiation,
    LearnedSettings,
    PreparedBody,
    ProviderFamily,
    RefusedSetting,
    SettingRefusal,
    SettingFacts,
    WireSettings,
    closest_settings,
    negotiate,
    read_openai_refusal,
    read_router_refusal,
)

BINDING: Final = (
    "messages.1.content.0: Invalid `signature` in `thinking` block. The block is bound to a different conversation. "
    'Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to "drop_block". That setting '
    "requires the `thinking-binding-controls-2026-08-01` value in the `anthropic-beta` header. The `system` prompt "
    "and the `tools` list both differ from when this block was created."
)
FORCED: Final = 'tool_choice: type "tool" and "any" are not supported for this model.'
DISABLED: Final = '"thinking.type.disabled" is not supported for this model. Use "thinking.type.adaptive" ...'
BETA: Final = "thinking-binding-controls-2026-08-01"


def prepare_body(family: ProviderFamily, body: dict[str, Any], facts: SettingFacts) -> PreparedBody:
    """The body sent first for a model of which ``facts`` are published, through the front door."""
    return BodyNegotiation(family, "m", body, learned=LearnedSettings(), declared=facts).first()


def refused(message: str) -> bytes:
    return json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": message}}).encode()


def relayed(message: str) -> str:
    raw = json.dumps({"type": "error", "error": {"type": "invalid_request_error", "message": message}})
    return json.dumps({"error": {"code": 400, "message": "Provider returned error", "metadata": {"raw": raw}}})


#: A tool turn as LangChain builds it for an Anthropic model: forced tool call, thinking off, a replayed block.
TOOL_TURN: Final[dict[str, Any]] = {
    "model": "m",
    "max_tokens": 4096,
    "temperature": 0.2,
    "top_k": 5,
    "thinking": {"type": "disabled"},
    "tool_choice": {"type": "any", "disable_parallel_tool_use": True},
    "tools": [{"name": "t", "input_schema": {"type": "object"}}],
    "messages": [
        {"role": "user", "content": "go"},
        {"role": "assistant", "content": [{"type": "thinking", "thinking": "...", "signature": "s"}]},
        {"role": "user", "content": "again"},
    ],
}


def test_nothing_known_sends_the_body_as_built() -> None:
    for family in ("anthropic", "openai", "router"):
        prepared = prepare_body(family, TOOL_TURN, SettingFacts())
        assert prepared.body == TOOL_TURN and prepared.betas == () and prepared.notes == ()


def test_the_body_handed_in_is_never_changed() -> None:
    held = json.dumps(TOOL_TURN, sort_keys=True)
    prepare_body(
        "anthropic",
        TOOL_TURN,
        SettingFacts(reasoning_disable=False, forced_tool_choice=False, thinking_binding="drop_block"),
    )

    assert json.dumps(TOOL_TURN, sort_keys=True) == held


def test_the_sonnet_refusals_are_each_answered_once_and_the_body_after_them_is_served() -> None:
    """Thinking disabled and a bound replayed block: each answered with one resend, from the original body, and once
    served, both are learned for the next request. The thinking the first resend turns on goes out with the forced
    tool call as ``auto``, which the API takes no forced call beside, so Sonnet's refusal of the forced call never
    comes."""
    learned = LearnedSettings()
    negotiation = BodyNegotiation("anthropic", "m", TOOL_TURN, learned=learned, provider="anthropic")
    first = negotiation.first()
    assert first.body == TOOL_TURN

    after_disable = negotiation.answer(400, refused(DISABLED))
    assert after_disable is not None
    assert after_disable.body["thinking"] == {"type": "adaptive"}
    assert "temperature" not in after_disable.body and "top_k" not in after_disable.body
    assert after_disable.body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}

    after_binding = negotiation.answer(400, refused(BINDING))
    assert after_binding is not None
    assert after_binding.body["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert after_binding.betas == (BETA,)

    assert learned.facts("anthropic", "m") == SettingFacts(), "nothing is learned before a body is served"
    negotiation.served()
    known = learned.facts("anthropic", "m")
    assert (known.reasoning_disable, known.forced_tool_choice, known.thinking_binding) == (False, None, "drop_block")

    following = BodyNegotiation("anthropic", "m", TOOL_TURN, learned=learned, provider="anthropic").first()
    assert following.body == after_binding.body and following.betas == (BETA,), "the next request goes right first"


#: The tool turn with no thinking at all, replaying its thinking block.
UNTHINKING_TOOL_TURN: Final[dict[str, Any]] = {key: value for key, value in TOOL_TURN.items() if key != "thinking"}


@pytest.mark.parametrize(
    ("body", "facts", "thinking"),
    [
        (TOOL_TURN, SettingFacts(reasoning_disable=False), {"type": "adaptive"}),
        (
            UNTHINKING_TOOL_TURN,
            SettingFacts(thinking_binding="drop_block", thinking_binding_beta=BETA),
            {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "drop_block"}},
        ),
    ],
    ids=["for-a-model-that-cannot-turn-thinking-off", "to-carry-a-block-binding"],
)
def test_thinking_the_negotiation_turns_on_sends_a_forced_tool_call_as_auto(
    body: dict[str, Any], facts: SettingFacts, thinking: dict[str, Any]
) -> None:
    """The API takes no forced tool call beside thinking, on any model, so thinking turned on here unforces it."""
    prepared = prepare_body("anthropic", body, facts)

    assert prepared.body["thinking"] == thinking
    assert prepared.body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}


@pytest.mark.parametrize("kind", ["adaptive", "enabled"])
def test_a_caller_s_own_thinking_keeps_the_tool_choice_it_asked(kind: str) -> None:
    """Thinking the caller asked for, beside a forced call, is the caller's request: its refusal reaches the caller."""
    thinking = {"type": kind, "budget_tokens": 1024} if kind == "enabled" else {"type": kind}
    body = {**TOOL_TURN, "thinking": thinking}

    assert prepare_body("anthropic", body, SettingFacts()).body["tool_choice"] == TOOL_TURN["tool_choice"]


def test_a_refusal_answered_once_is_not_answered_again() -> None:
    negotiation = BodyNegotiation("anthropic", "m", TOOL_TURN, learned=LearnedSettings())
    negotiation.first()

    assert negotiation.answer(400, refused(FORCED)) is not None
    assert negotiation.answer(400, refused(FORCED)) is None


def test_a_refusal_of_something_the_body_did_not_carry_is_raised() -> None:
    plain = {"model": "m", "max_tokens": 100, "messages": [{"role": "user", "content": "hi"}]}
    negotiation = BodyNegotiation("anthropic", "m", plain, learned=LearnedSettings())
    negotiation.first()

    assert negotiation.answer(400, refused(FORCED)) is None
    assert negotiation.answer(400, refused("`top_k` is not supported for this model.")) is None


def test_an_error_no_reader_knows_is_raised_and_teaches_nothing() -> None:
    learned = LearnedSettings()
    negotiation = BodyNegotiation("anthropic", "m", TOOL_TURN, learned=learned)
    negotiation.first()

    assert negotiation.answer(400, refused("messages: roles must alternate")) is None
    assert negotiation.answer(429, refused(FORCED)) is None
    negotiation.served()
    assert learned.facts("anthropic", "m") == SettingFacts()


def test_at_most_max_resends_per_request() -> None:
    body = {
        "model": "m",
        "messages": [],
        **{name: 1 for name in ("top_p", "top_k", "seed", "min_p", "presence_penalty", "frequency_penalty")},
    }
    negotiation = BodyNegotiation("openai", "m", body, learned=LearnedSettings())
    negotiation.first()
    answered = 0
    for name in ("top_p", "top_k", "seed", "min_p", "presence_penalty", "frequency_penalty"):
        error = {
            "error": {"message": f"Unsupported parameter: '{name}'.", "param": name, "code": "unsupported_parameter"}
        }
        if negotiation.answer(400, error) is None:
            break
        answered += 1

    assert answered == MAX_RESENDS


@pytest.mark.parametrize("family", ["openai", "router"])
def test_an_openai_shaped_forced_tool_call_goes_as_auto(family: Any) -> None:
    body = {"model": "m", "messages": [], "tool_choice": "required"}
    named = {"model": "m", "messages": [], "tool_choice": {"type": "function", "function": {"name": "t"}}}
    facts = SettingFacts(forced_tool_choice=False)

    assert prepare_body(family, body, facts).body["tool_choice"] == "auto"
    assert prepare_body(family, named, facts).body["tool_choice"] == "auto"
    assert prepare_body(family, {**body, "tool_choice": "none"}, facts).body["tool_choice"] == "none"


@pytest.mark.parametrize("family", ["anthropic", "openai", "router"])
def test_refused_sampling_parameters_are_dropped_by_name(family: Any) -> None:
    body = {"model": "m", "messages": [], "top_p": 0.9, "top_k": 4, "seed": 7, "presence_penalty": 0.1}

    prepared = prepare_body(family, body, SettingFacts(refused_parameters=frozenset({"top_p", "seed"})))

    assert prepared.body == {"model": "m", "messages": [], "top_k": 4, "presence_penalty": 0.1}


@pytest.mark.parametrize(
    ("family", "key"),
    [("anthropic", "max_tokens"), ("openai", "max_completion_tokens"), ("router", "max_tokens")],
)
def test_the_output_cap_is_lowered_to_the_model_s_own(family: Any, key: str) -> None:
    prepared = prepare_body(family, {"model": "m", key: 64000}, SettingFacts(max_output_tokens=32000))

    assert prepared.body[key] == 32000
    assert prepare_body(family, {"model": "m", key: 1000}, SettingFacts(max_output_tokens=32000)).body[key] == 1000


def test_a_lowered_cap_lowers_the_thinking_budget_under_it() -> None:
    body = {"model": "m", "max_tokens": 64000, "thinking": {"type": "enabled", "budget_tokens": 40000}}

    prepared = prepare_body("anthropic", body, SettingFacts(max_output_tokens=32000))

    assert prepared.body["thinking"] == {"type": "enabled", "budget_tokens": 31999}


def test_an_anthropic_budget_on_a_model_that_takes_none_becomes_adaptive() -> None:
    body = {"model": "m", "max_tokens": 8000, "thinking": {"type": "enabled", "budget_tokens": 2048}}

    assert prepare_body("anthropic", body, SettingFacts(reasoning_budget=False)).body["thinking"] == {
        "type": "adaptive"
    }
    no_adaptive = SettingFacts(reasoning_budget=False, adaptive_reasoning=False)
    assert "thinking" not in prepare_body("anthropic", body, no_adaptive).body


def test_an_effort_word_moves_to_the_closest_the_model_takes_or_goes() -> None:
    anthropic_body = {"model": "m", "output_config": {"effort": "minimal", "format": {"type": "json_schema"}}}
    openai_body = {"model": "m", "reasoning_effort": "max"}
    router_body = {"model": "m", "reasoning": {"effort": "xhigh"}}

    assert prepare_body("anthropic", anthropic_body, SettingFacts()).body["output_config"]["effort"] == "low"
    assert prepare_body("openai", openai_body, SettingFacts()).body["reasoning_effort"] == "xhigh"
    assert prepare_body("router", router_body, SettingFacts(refused_efforts=frozenset({"xhigh"}))).body[
        "reasoning"
    ] == {"effort": "high"}
    none = SettingFacts(reasoning_efforts=())
    assert prepare_body("anthropic", anthropic_body, none).body["output_config"] == {"format": {"type": "json_schema"}}
    assert "reasoning_effort" not in prepare_body("openai", openai_body, none).body
    assert "reasoning" not in prepare_body("router", router_body, none).body


def test_a_temperature_goes_where_the_model_takes_none() -> None:
    body = {"model": "m", "temperature": 0.3, "reasoning_effort": "high"}

    assert "temperature" not in prepare_body("openai", body, SettingFacts(accepts_temperature=False)).body
    assert "temperature" not in prepare_body("openai", body, SettingFacts(temperature_beside_reasoning=False)).body
    calm = {**body, "reasoning_effort": "none"}
    assert prepare_body("openai", calm, SettingFacts(temperature_beside_reasoning=False)).body["temperature"] == 0.3


def test_a_strict_schema_goes_unenforced_where_the_model_takes_none() -> None:
    body = {"model": "m", "response_format": {"type": "json_schema", "json_schema": {"name": "r", "strict": True}}}

    prepared = prepare_body("openai", body, SettingFacts(structured_output=False))

    assert prepared.body["response_format"]["json_schema"]["strict"] is False


def test_a_router_404_drops_the_temperature_first_then_enforcement_for_the_call_alone() -> None:
    body = {"model": "m", "messages": [], "temperature": 0.0, "provider": {"require_parameters": True, "only": ["a"]}}
    no_endpoint = {"error": {"code": 404, "message": "No endpoints found that can handle the requested parameters."}}
    learned = LearnedSettings()
    negotiation = BodyNegotiation("router", "m", body, learned=learned, provider="openrouter")
    negotiation.first()

    without_temperature = negotiation.answer(404, no_endpoint)
    assert without_temperature is not None
    assert "temperature" not in without_temperature.body
    assert without_temperature.body["provider"] == {"require_parameters": True, "only": ["a"]}

    unenforced = negotiation.answer(404, no_endpoint)
    assert unenforced is not None
    assert unenforced.body["temperature"] == 0.0, "the temperature was not why: it goes back"
    assert unenforced.body["provider"] == {"only": ["a"]}

    assert negotiation.answer(404, no_endpoint) is None
    negotiation.served()
    assert learned.facts("openrouter", "m") == SettingFacts(), "enforcement is never learned"


def test_a_router_404_served_without_the_temperature_learns_the_temperature() -> None:
    body = {"model": "m", "messages": [], "temperature": 0.0, "provider": {"require_parameters": True}}
    no_endpoint = {"error": {"code": 404, "message": "No endpoints found that can handle the requested parameters."}}
    learned = LearnedSettings()
    negotiation = BodyNegotiation("router", "m", body, learned=learned)
    negotiation.first()

    assert negotiation.answer(404, no_endpoint) is not None
    negotiation.served()

    assert learned.facts("router", "m").accepts_temperature is False


def test_a_router_relaying_a_bound_block_is_resent_without_the_replayed_reasoning() -> None:
    """A router has no binding parameter: the replayed reasoning is left out, which is what drop_block does."""
    body = {
        "model": "m",
        "messages": [
            {"role": "user", "content": "go"},
            {"role": "assistant", "content": "", "reasoning_details": [{"type": "reasoning.text", "signature": "s"}]},
            {"role": "user", "content": "again"},
        ],
    }
    negotiation = BodyNegotiation("router", "m", body, learned=LearnedSettings())
    negotiation.first()

    resend = negotiation.answer(400, relayed(BINDING))

    assert resend is not None
    assert resend.body["messages"][1] == {"role": "assistant", "content": ""}
    assert resend.body["messages"][0] == body["messages"][0]


def test_an_anthropic_body_with_no_thinking_that_replays_a_block_gets_adaptive_thinking_to_carry_the_binding() -> None:
    body = {key: value for key, value in TOOL_TURN.items() if key != "thinking"}

    prepared = prepare_body("anthropic", body, SettingFacts(thinking_binding="drop_block", thinking_binding_beta=BETA))

    assert prepared.body["thinking"] == {
        "type": "adaptive",
        "block_binding": {"prefix_mismatch_behavior": "drop_block"},
    }
    assert prepared.betas == (BETA,)
    plain = {"model": "m", "max_tokens": 10, "messages": [{"role": "user", "content": "hi"}]}
    assert "thinking" not in prepare_body("anthropic", plain, SettingFacts(thinking_binding="drop_block")).body


def test_a_binding_the_caller_set_is_kept() -> None:
    body = {"model": "m", "thinking": {"type": "adaptive", "block_binding": {"prefix_mismatch_behavior": "error"}}}

    prepared = prepare_body("anthropic", body, SettingFacts(thinking_binding="drop_block", thinking_binding_beta=BETA))

    assert prepared.body["thinking"]["block_binding"] == {"prefix_mismatch_behavior": "error"}


def test_a_binding_on_a_model_that_takes_no_adaptive_thinking_drops_the_replayed_blocks() -> None:
    """Adaptive thinking cannot carry the binding there, so the blocks go, which is what drop_block does."""
    body = {key: value for key, value in TOOL_TURN.items() if key != "thinking"}
    facts = SettingFacts(thinking_binding="drop_block", thinking_binding_beta=BETA, adaptive_reasoning=False)

    prepared = prepare_body("anthropic", body, facts)

    assert "thinking" not in prepared.body
    assert prepared.body["messages"][1] == {"role": "assistant", "content": []}
    assert prepared.body["messages"][0] == body["messages"][0]


class Refused(Exception):
    """A provider's refusal as a client's transport raises it: a status and a body."""

    def __init__(self, status: int, body: object) -> None:
        super().__init__(status)
        self.status = status
        self.body = body


NO_ENDPOINT: Final = {"error": {"code": 404, "message": "No endpoints found that can handle the requested parameters."}}
EFFORT_REFUSED: Final = json.dumps(
    {
        "error": {
            "code": 400,
            "message": "Provider returned error",
            "metadata": {
                "raw": json.dumps(
                    {
                        "error": {
                            "message": "Unsupported value: 'reasoning_effort' does not support 'high' with this model. "
                            "Supported values are: 'low' and 'medium'.",
                            "param": "reasoning_effort",
                            "code": "unsupported_value",
                        }
                    }
                )
            },
        }
    }
)


@pytest.mark.parametrize(
    "refusals",
    [
        [(400, EFFORT_REFUSED), (404, NO_ENDPOINT), (404, NO_ENDPOINT)],
        [(404, NO_ENDPOINT)],
        [(400, EFFORT_REFUSED), (404, NO_ENDPOINT)],
    ],
    ids=["effort-then-two-404s", "one-404", "effort-then-one-404"],
)
async def test_one_refusal_sequence_teaches_the_settings_loop_and_the_body_seam_the_same(
    refusals: list[tuple[int, object]],
) -> None:
    """The two seams answer through one decision, so the same refusals teach the same facts."""
    settings_store, body_store = LearnedSettings(), LearnedSettings()
    scripted = list(refusals)

    async def send(wire: WireSettings, facts: SettingFacts) -> str:
        if scripted:
            raise Refused(*scripted.pop(0))
        return "served"

    await negotiate(
        WireSettings(max_tokens=1000, temperature=0.5, reasoning_effort="high", strict_output=True),
        provider_family="router",
        model="m",
        send=send,
        read_refusal=lambda exc: read_router_refusal(exc.status, exc.body) if isinstance(exc, Refused) else None,
        learned=settings_store,
    )
    body = {
        "model": "m",
        "messages": [],
        "max_tokens": 1000,
        "temperature": 0.5,
        "reasoning": {"effort": "high"},
        "provider": {"require_parameters": True},
    }
    negotiation = BodyNegotiation("router", "m", body, learned=body_store)
    negotiation.first()
    for status, error in refusals:
        assert negotiation.answer(status, error) is not None
    negotiation.served()

    assert settings_store.facts("router", "m") == body_store.facts("router", "m")
    assert body_store.facts("router", "m") != SettingFacts(), "the sequence taught something"


# --- the Responses API's body ----------------------------------------------------------------------------------


def test_a_responses_body_is_negotiated_as_a_chat_completions_one() -> None:
    """OpenAI's Responses API names its settings its own way; the same facts reach each."""
    body = {
        "model": "m",
        "input": [],
        "max_output_tokens": 64000,
        "temperature": 0.3,
        "top_p": 0.9,
        "reasoning": {"effort": "max"},
        "text": {"format": {"type": "json_schema", "name": "r", "schema": {}, "strict": True}},
        "tool_choice": "required",
        "tools": [{"type": "function", "name": "t", "parameters": {}}],
    }
    facts = SettingFacts(
        max_output_tokens=32000,
        accepts_temperature=False,
        refused_parameters=frozenset({"top_p"}),
        structured_output=False,
        forced_tool_choice=False,
    )

    sent = prepare_body("openai", body, facts).body

    assert sent["max_output_tokens"] == 32000
    assert "temperature" not in sent and "top_p" not in sent
    assert sent["reasoning"] == {"effort": "xhigh"}, "OpenAI's own words: no max"
    assert sent["text"]["format"]["strict"] is False
    assert sent["tool_choice"] == "auto"
    assert sent["input"] == [] and sent["tools"] == body["tools"]


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            {"param": "reasoning.effort", "code": "unsupported_value", "message": "Unsupported value: 'max'."},
            "effort_word",
        ),
        (
            {
                "param": "text.format",
                "code": "unsupported_parameter",
                "message": "Unsupported parameter: 'text.format'.",
            },
            "format",
        ),
        (
            {
                "param": "temperature",
                "code": "unsupported_parameter",
                "message": "Unsupported parameter: 'temperature'.",
            },
            "temperature",
        ),
        (
            {
                "param": "max_output_tokens",
                "code": "invalid_value",
                "message": "max_output_tokens is too large. This model supports at most 32000 output tokens.",
            },
            "max_tokens",
        ),
    ],
)
def test_the_responses_api_s_refusals_are_read_off_its_own_parameter_names(
    error: dict[str, str], expected: str
) -> None:
    """The SDK reads one ``{"error": {...}}`` envelope for every path; the Responses API names its own params."""
    refusal = read_openai_refusal(400, {"error": {"type": "invalid_request_error", **error}})

    assert refusal is not None and refusal.setting == expected


# --- what a refused call keeps, and how a lesson is logged -----------------------------------------------------


def test_a_call_that_reaches_max_resends_keeps_what_its_resends_proved() -> None:
    names = ("top_p", "top_k", "seed", "min_p", "presence_penalty", "frequency_penalty")
    body: dict[str, Any] = {"model": "m", "messages": [], **dict.fromkeys(names, 1)}
    learned = LearnedSettings()

    def refused(name: str) -> dict[str, Any]:
        return {
            "error": {"message": f"Unsupported parameter: '{name}'.", "param": name, "code": "unsupported_parameter"}
        }

    first = BodyNegotiation("openai", "m", body, learned=learned)
    first.first()
    for name in names[:MAX_RESENDS]:
        assert first.answer(400, refused(name)) is not None
    assert first.answer(400, refused(names[MAX_RESENDS])) is None, "the call is out of resends"

    assert learned.facts("openai", "m").refused_parameters == frozenset(names[:MAX_RESENDS])
    following = BodyNegotiation("openai", "m", body, learned=learned).first()
    assert set(following.body) == {"model", "messages", *names[MAX_RESENDS:]}, "the next call starts past them"


def test_an_unread_failure_after_resends_teaches_nothing() -> None:
    """Only a refusal the reader recognised proves the earlier resends; any other failure leaves the store as it was."""
    body: dict[str, Any] = {"model": "m", "messages": [], "top_p": 1}
    learned = LearnedSettings()
    negotiation = BodyNegotiation("openai", "m", body, learned=learned)
    negotiation.first()
    refusal = {"error": {"message": "no", "param": "top_p", "code": "unsupported_parameter"}}
    assert negotiation.answer(400, refusal) is not None

    assert negotiation.answer(400, {"error": {"message": "something else"}}) is None
    assert learned.facts("openai", "m") == SettingFacts()


@pytest.mark.parametrize(
    ("declared", "override", "level"),
    [
        (SettingFacts(), SettingFacts(), logging.INFO),
        (SettingFacts(reasoning_disable=True), SettingFacts(), logging.WARNING),
        (SettingFacts(), SettingFacts(reasoning_disable=True), logging.WARNING),
    ],
    ids=["nothing-declared", "published-contradicted", "override-contradicted"],
)
def test_a_lesson_logs_at_info_unless_it_contradicts_a_declaration(
    caplog: pytest.LogCaptureFixture, declared: SettingFacts, override: SettingFacts, level: int
) -> None:
    learned = LearnedSettings()
    negotiation = BodyNegotiation("anthropic", "m", TOOL_TURN, learned=learned, declared=declared, override=override)
    negotiation.first()
    with caplog.at_level(logging.INFO, logger="threetears.interfaces.negotiation.loop"):
        assert negotiation.answer(400, refused(DISABLED)) is not None
        negotiation.served()

    records = [r for r in caplog.records if r.name == "threetears.interfaces.negotiation.loop"]
    assert [r.levelno for r in records] == [level]


@pytest.mark.parametrize("setting", get_args(RefusedSetting))
def test_every_refused_setting_teaches_and_is_named_its_own_way(setting: Any) -> None:
    """Each setting has its own answer in every dispatch: a setting added and missed in one fails here."""
    refusal = SettingRefusal(setting, "m", word="high", parameter="top_k", behavior="drop_block", limit=10)

    taught = refusal.teach(SettingFacts(max_output_tokens=100))
    learned = LearnedSettings()
    learned.learn("p", "m", [refusal], declared=SettingFacts(), sent="the body")

    assert isinstance(refusal.label, str) and refusal.label
    if setting == "enforcement":
        assert taught == SettingFacts(max_output_tokens=100, enforcement=False)
        assert learned.facts("p", "m") == SettingFacts(), "never learned"
    else:
        assert taught != SettingFacts(max_output_tokens=100), "it teaches something"
        assert learned.facts("p", "m") == refusal.teach(SettingFacts())
    others = [other for other in get_args(RefusedSetting) if other != setting]
    assert all(SettingRefusal(other, "m").label != SettingRefusal(setting, "m").label for other in others)


async def test_the_settings_loop_keeps_what_a_call_proved_before_a_refusal_it_cannot_answer() -> None:
    """A temperature answered, then a refusal the request did not carry: the call raises, the temperature is kept."""
    learned = LearnedSettings()
    temperature = {"error": {"message": "no", "param": "temperature", "code": "unsupported_parameter"}}
    forced = {"error": {"message": "no", "param": "tool_choice", "code": "unsupported_value"}}
    scripted: list[object] = [temperature, forced]

    async def send(wire: WireSettings, facts: SettingFacts) -> str:
        raise Refused(400, scripted.pop(0))

    with pytest.raises(Refused):
        await negotiate(
            WireSettings(max_tokens=100, temperature=0.4),
            provider_family="openai",
            model="m",
            send=send,
            read_refusal=lambda exc: read_openai_refusal(exc.status, exc.body) if isinstance(exc, Refused) else None,
            learned=learned,
        )

    assert learned.facts("openai", "m").accepts_temperature is False


def test_a_setting_refused_again_after_it_was_dropped_proves_nothing() -> None:
    """The provider refused the dropped parameter again: its first refusal was misread, so nothing is kept."""
    body: dict[str, Any] = {"model": "m", "messages": [], "top_p": 1}
    learned = LearnedSettings()
    refusal = {"error": {"message": "no", "param": "top_p", "code": "unsupported_parameter"}}
    negotiation = BodyNegotiation("openai", "m", body, learned=learned)
    negotiation.first()
    assert negotiation.answer(400, refusal) is not None

    assert negotiation.answer(400, refusal) is None
    assert learned.facts("openai", "m") == SettingFacts()


async def test_an_override_wins_over_a_lesson_in_the_settings_loop_and_its_contradiction_logs_at_warning(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A deployment says the model takes a temperature; the provider refuses one. The refusal is learned at WARNING,
    as the override's error, and the next call still sends the temperature: the override has the last word."""
    learned = LearnedSettings()
    sent: list[float | None] = []
    refusal = {"error": {"message": "no", "param": "temperature", "code": "unsupported_parameter"}}

    async def send(wire: WireSettings, facts: SettingFacts) -> str:
        sent.append(wire.temperature)
        if len(sent) == 1:
            raise Refused(400, refusal)
        return "served"

    async def call() -> None:
        await negotiate(
            WireSettings(max_tokens=100, temperature=0.4),
            provider_family="openai",
            model="m",
            send=send,
            read_refusal=lambda exc: read_openai_refusal(exc.status, exc.body) if isinstance(exc, Refused) else None,
            learned=learned,
            override=SettingFacts(accepts_temperature=True),
        )

    with caplog.at_level(logging.INFO, logger="threetears.interfaces.negotiation.loop"):
        await call()
    assert learned.facts("openai", "m").accepts_temperature is False, "the lesson is kept"
    assert [r.levelno for r in caplog.records if r.name == "threetears.interfaces.negotiation.loop"] == [
        logging.WARNING
    ]

    await call()
    assert sent == [0.4, None, 0.4], "the next call sends the temperature the override says the model takes"


# --- one rule, two seams: closest_settings and the body negotiation agree, row by row ----------------------------


def _as_body(family: ProviderFamily, asked: WireSettings) -> dict[str, Any]:
    """The request body a client of ``family`` builds for ``asked``, before any negotiation."""
    body: dict[str, Any] = {"model": "m", "messages": []}
    if asked.temperature is not None:
        body["temperature"] = asked.temperature
    if family == "anthropic":
        body["max_tokens"] = asked.max_tokens
        if asked.reasoning_max_tokens is not None:
            body["thinking"] = {"type": "enabled", "budget_tokens": asked.reasoning_max_tokens}
        elif asked.reasoning_effort is not None:
            body["thinking"] = {"type": "adaptive"}
            body["output_config"] = {"effort": asked.reasoning_effort}
    elif family == "router":
        body["max_tokens"] = asked.max_tokens
        if asked.reasoning_max_tokens is not None:
            body["reasoning"] = {"max_tokens": asked.reasoning_max_tokens}
        elif asked.reasoning_effort is not None:
            body["reasoning"] = {"effort": asked.reasoning_effort}
    else:
        body["max_completion_tokens"] = asked.max_tokens
        if asked.reasoning_effort is not None:
            body["reasoning_effort"] = asked.reasoning_effort
    return body


def _read_body(family: ProviderFamily, body: dict[str, Any]) -> tuple[Any, ...]:
    """What a body carries, as (cap, budget, effort word, temperature)."""
    if family == "anthropic":
        thinking = body.get("thinking") or {}
        return (
            body.get("max_tokens"),
            thinking.get("budget_tokens"),
            (body.get("output_config") or {}).get("effort"),
            body.get("temperature"),
        )
    if family == "router":
        reasoning = body.get("reasoning") or {}
        return body.get("max_tokens"), reasoning.get("max_tokens"), reasoning.get("effort"), body.get("temperature")
    return body.get("max_completion_tokens"), None, body.get("reasoning_effort"), body.get("temperature")


#: Rows the two seams must send alike: (family, asked, facts).
RULE_ROWS: Final[list[tuple[ProviderFamily, WireSettings, SettingFacts]]] = [
    ("router", WireSettings(max_tokens=64000, reasoning_max_tokens=40000), SettingFacts(max_output_tokens=32000)),
    ("anthropic", WireSettings(max_tokens=64000, reasoning_max_tokens=40000), SettingFacts(max_output_tokens=32000)),
    ("router", WireSettings(max_tokens=8000, reasoning_max_tokens=2000), SettingFacts(max_output_tokens=32000)),
    ("anthropic", WireSettings(max_tokens=8000, temperature=0.5, reasoning_max_tokens=2048), SettingFacts()),
    ("anthropic", WireSettings(max_tokens=8000, temperature=0.5, reasoning_effort="high"), SettingFacts()),
    ("anthropic", WireSettings(max_tokens=8000, temperature=0.5), SettingFacts()),
    ("openai", WireSettings(max_tokens=8000, temperature=0.5), SettingFacts(accepts_temperature=False)),
    (
        "openai",
        WireSettings(max_tokens=8000, temperature=0.5, reasoning_effort="high"),
        SettingFacts(temperature_beside_reasoning=False),
    ),
    ("openai", WireSettings(max_tokens=8000, temperature=0.5, reasoning_effort="none"), SettingFacts()),
    (
        "anthropic",
        WireSettings(max_tokens=10240, reasoning_max_tokens=8192),
        SettingFacts(reasoning_budget=False),
    ),
    (
        "router",
        WireSettings(max_tokens=8000, reasoning_effort="xhigh"),
        SettingFacts(refused_efforts=frozenset({"xhigh"})),
    ),
]


@pytest.mark.parametrize(("family", "asked", "facts"), RULE_ROWS)
def test_closest_settings_and_the_body_negotiation_send_alike(
    family: ProviderFamily, asked: WireSettings, facts: SettingFacts
) -> None:
    """Each rule (the cap, a budget under it, a temperature, a budget a model takes none of) has one implementation."""
    wire, _ = closest_settings(asked, facts, family)
    expected = (wire.max_tokens, wire.reasoning_max_tokens, wire.reasoning_effort, wire.temperature)

    assert _read_body(family, prepare_body(family, _as_body(family, asked), facts).body) == expected
