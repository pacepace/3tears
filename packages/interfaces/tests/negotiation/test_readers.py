"""The readers of the refusals this package added: a forced tool call, any other parameter, a thinking binding.

The Anthropic messages are verbatim from Claude Sonnet 5.5 and 5.6 tool turns, which failed every time until a model
was sent what it takes; OpenRouter relays the same body as text in ``error.metadata.raw``.
"""

from __future__ import annotations

import json
from collections.abc import Mapping
from typing import Final

import pytest

from threetears.interfaces.negotiation import (
    SettingFacts,
    SettingRefusal,
    read_anthropic_refusal,
    read_openai_refusal,
    read_router_refusal,
)

#: Claude Sonnet 5.5, replaying a thinking block across a changed system prompt and tool list.
BINDING: Final = (
    "messages.1.content.0: Invalid `signature` in `thinking` block. The block is bound to a different conversation. "
    'Remove the block, or set `thinking.block_binding.prefix_mismatch_behavior` to "drop_block". That setting '
    "requires the `thinking-binding-controls-2026-08-01` value in the `anthropic-beta` header. The `system` prompt "
    "and the `tools` list both differ from when this block was created."
)
#: Claude Sonnet 5.5, asked to call a tool.
FORCED: Final = 'tool_choice: type "tool" and "any" are not supported for this model.'
#: Claude Sonnet 5.6, sent thinking disabled.
DISABLED: Final = '"thinking.type.disabled" is not supported for this model. Use "thinking.type.adaptive" instead.'


def anthropic(message: str) -> dict[str, object]:
    return {"type": "error", "error": {"type": "invalid_request_error", "message": message}}


def relayed(upstream: Mapping[str, object]) -> dict[str, object]:
    """OpenRouter's 400 relaying an upstream's own body as text."""
    return {
        "error": {
            "code": 400,
            "message": "Provider returned error",
            "metadata": {"raw": json.dumps(upstream), "provider_name": "Anthropic"},
        }
    }


def test_a_thinking_block_bound_to_another_conversation_names_the_binding_and_its_beta() -> None:
    refusal = read_anthropic_refusal(400, anthropic(BINDING))

    assert refusal is not None
    assert (refusal.setting, refusal.behavior, refusal.beta) == (
        "thinking_binding",
        "drop_block",
        "thinking-binding-controls-2026-08-01",
    )
    taught = refusal.teach(SettingFacts())
    assert (taught.thinking_binding, taught.thinking_binding_beta) == (
        "drop_block",
        "thinking-binding-controls-2026-08-01",
    )


def test_a_forced_tool_call_refused_teaches_that_the_model_takes_none() -> None:
    refusal = read_anthropic_refusal(400, anthropic(FORCED))

    assert refusal is not None and refusal.setting == "tool_choice"
    assert refusal.teach(SettingFacts()).forced_tool_choice is False


def test_thinking_disabled_refused_is_still_read_as_the_off_switch() -> None:
    refusal = read_anthropic_refusal(400, anthropic(DISABLED))

    assert refusal is not None and refusal.setting == "disable"


@pytest.mark.parametrize(
    ("message", "parameter"),
    [
        ("`top_k` is not supported for this model.", "top_k"),
        ("top_p: Extra inputs are not permitted", "top_p"),
        ("`presence_penalty` is deprecated for this model.", "presence_penalty"),
        ("`temperature` and `top_p` cannot both be specified for this model. Please use only one.", "top_p"),
    ],
)
def test_any_other_parameter_anthropic_names_is_read_by_its_name(message: str, parameter: str) -> None:
    refusal = read_anthropic_refusal(400, anthropic(message))

    assert refusal is not None and (refusal.setting, refusal.parameter) == ("parameter", parameter)
    assert refusal.teach(SettingFacts()).refused_parameters == frozenset({parameter})


@pytest.mark.parametrize(
    "message",
    [
        "messages.1.content.0: Extra inputs are not permitted",
        "`max_tokens` is not supported for this model.",
        "`tools` is not supported for this model.",
        "max_tokens: Field required",
        "`stop_sequences` is not supported for this model.",
    ],
)
def test_what_the_request_is_is_never_read_as_a_parameter_to_drop(message: str) -> None:
    assert read_anthropic_refusal(400, anthropic(message)) is None


@pytest.mark.parametrize(
    ("error", "expected"),
    [
        (
            {
                "message": "Unsupported value: 'tool_choice' does not support 'required' with this model.",
                "param": "tool_choice",
                "code": "unsupported_value",
            },
            ("tool_choice", None),
        ),
        (
            {"message": "Unsupported parameter: 'top_p'.", "param": "top_p", "code": "unsupported_parameter"},
            ("parameter", "top_p"),
        ),
        (
            {"message": "Unsupported parameter: 'seed'.", "param": "seed", "code": "unsupported_parameter"},
            ("parameter", "seed"),
        ),
        (
            {"message": "Unsupported parameter: 'messages'.", "param": "messages", "code": "unsupported_parameter"},
            None,
        ),
        ({"message": "Bad frequency_penalty.", "param": "frequency_penalty", "code": "invalid_value"}, None),
        *(
            ({"message": f"Unsupported parameter: '{name}'.", "param": name, "code": "unsupported_parameter"}, None)
            for name in ("previous_response_id", "conversation", "prompt", "stop")
        ),
    ],
)
def test_openai_reads_a_forced_tool_call_and_any_parameter_off_param_and_code(
    error: dict[str, object], expected: tuple[str, str | None] | None
) -> None:
    refusal = read_openai_refusal(400, {"error": error})

    assert ((refusal.setting, refusal.parameter) if refusal else None) == expected


@pytest.mark.parametrize(
    ("message", "setting"),
    [(BINDING, "thinking_binding"), (FORCED, "tool_choice"), (DISABLED, "disable")],
)
def test_a_router_reads_each_upstream_refusal_it_relays(message: str, setting: str) -> None:
    refusal = read_router_refusal(400, relayed(anthropic(message)))

    assert refusal is not None and refusal.setting == setting


def test_a_router_reads_a_relayed_openai_parameter_refusal() -> None:
    upstream = {
        "error": {"message": "Unsupported parameter: 'top_k'.", "param": "top_k", "code": "unsupported_parameter"}
    }

    refusal = read_router_refusal(400, relayed(upstream))

    assert refusal is not None and (refusal.setting, refusal.parameter) == ("parameter", "top_k")


def test_a_refusal_with_nothing_to_teach_changes_nothing() -> None:
    facts = SettingFacts(accepts_temperature=False)

    assert SettingRefusal("parameter", "m").teach(facts) == facts
    assert SettingRefusal("thinking_binding", "m").teach(facts) == facts


def test_refused_parameters_and_the_new_facts_combine_across_sources() -> None:
    learned = SettingFacts(refused_parameters=frozenset({"top_k"}), forced_tool_choice=False)
    published = SettingFacts(refused_parameters=frozenset({"seed"}), forced_tool_choice=True, thinking_binding="x")

    combined = learned.over(published)

    assert combined.refused_parameters == frozenset({"top_k", "seed"})
    assert combined.forced_tool_choice is False
    assert combined.thinking_binding == "x"
