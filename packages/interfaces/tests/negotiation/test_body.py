"""A request body sent as the model takes it: what is known applied before it goes, and a refusal answered after.

The refusals are the verbatim 400s Claude Sonnet 5.5 and 5.6 answered every metallm tool turn with. No model is
named to the code under test: each body says only ``"model": "m"``, and what the model takes comes from the facts or
the refusal alone.
"""

from __future__ import annotations

import json
from typing import Any, Final

import pytest

from threetears.interfaces.negotiation import (
    MAX_RESENDS,
    BodyNegotiation,
    LearnedSettings,
    PreparedBody,
    ProviderFamily,
    SettingFacts,
    WireSettings,
    negotiate,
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


def test_the_three_sonnet_refusals_are_each_answered_once_and_the_fourth_body_is_served() -> None:
    """Thinking disabled, a forced tool call, and a bound replayed block: each answered with one resend, from the
    original body, and once served, all three are learned for the next request."""
    learned = LearnedSettings()
    negotiation = BodyNegotiation("anthropic", "m", TOOL_TURN, learned=learned, provider="anthropic")
    first = negotiation.first()
    assert first.body == TOOL_TURN

    after_disable = negotiation.answer(400, refused(DISABLED))
    assert after_disable is not None
    assert after_disable.body["thinking"] == {"type": "adaptive"}
    assert "temperature" not in after_disable.body and "top_k" not in after_disable.body

    after_forced = negotiation.answer(400, refused(FORCED))
    assert after_forced is not None
    assert after_forced.body["tool_choice"] == {"type": "auto", "disable_parallel_tool_use": True}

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
    assert (known.reasoning_disable, known.forced_tool_choice, known.thinking_binding) == (False, False, "drop_block")

    following = BodyNegotiation("anthropic", "m", TOOL_TURN, learned=learned, provider="anthropic").first()
    assert following.body == after_binding.body and following.betas == (BETA,), "the next request goes right first"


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
