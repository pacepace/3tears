"""The negotiation on a whole request body: what is known of a model, applied to the JSON a client is about to send.

A client that builds its own request body (an SDK under a framework, or a host's own code) sends whatever its caller
asked, and the model may not take all of it. :class:`BodyNegotiation` carries one such request: it rewrites the body
from what is known of the model (:class:`~threetears.interfaces.negotiation.SettingFacts`) before it goes, and through
the provider's refusals reads each one, teaches it, rewrites the body from the original and sends again, and once a
body is served, learns what the call proved. Pure: nothing here sends. The client's own seam sends (an SDK
middleware, an HTTP client's auth flow, a wrapped SDK call), which is why the same rules serve every route.

What a body is sent without, or moved to, per fact:

* **A refused parameter** (``refused_parameters``): the top-level key is dropped, on every family.
* **A temperature** the model takes none of, or none beside reasoning while the body reasons: dropped.
* **A forced tool call** (``forced_tool_choice`` ``False``): Anthropic's ``tool_choice`` ``any`` or ``tool`` becomes
  ``auto`` (its other keys kept); OpenAI's and a router's ``required`` or named function becomes ``auto``.
* **The output cap** above the model's own (``max_output_tokens``): lowered to it, and an Anthropic thinking budget
  the lowered cap no longer exceeds lowered below it.
* **Anthropic thinking**: disabled on a model that cannot turn it off becomes adaptive (temperature and ``top_k``
  then dropped, which the API takes with no thinking only, and a forced ``tool_choice`` sent as ``auto``, the API
  taking no forced tool call beside thinking); a budget on a model that takes none becomes adaptive;
  adaptive on a model that takes no adaptive thinking is dropped. Each one falls back to sending no ``thinking``,
  the model's own default, where the model takes no adaptive thinking either.
* **An effort word** the model does not take: the closest one it does
  (:func:`~threetears.interfaces.negotiation.closest_effort`), or none.
* **A strict reply schema** on a model that takes none (``structured_output`` ``False``): OpenAI's and a router's
  ``json_schema`` goes with ``strict`` false. Anthropic's ``output_config.format`` is what the reply is, so it is
  never dropped: its refusal reaches the caller.
* **A router's enforcement** (``provider.require_parameters``) no endpoint can place: the call's temperature goes
  first, then enforcement, for that call alone, as :func:`~threetears.interfaces.negotiation.negotiate` answers it.
* **A replayed thinking block bound to another conversation** (``thinking_binding``): on Anthropic, thinking carries
  ``block_binding`` with the behavior the provider asked for, under its beta header (a body with no ``thinking``
  that replays thinking blocks gets adaptive thinking to carry it, or, on a model that takes no adaptive thinking,
  is sent without the replayed blocks); on a router, which has no binding parameter, the
  assistant messages are sent without their ``reasoning_details``, which is what ``drop_block`` does on the
  provider's side.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Final

from threetears.interfaces.negotiation.answers import Answering, Carried
from threetears.interfaces.negotiation.loop import LearnedSettings
from threetears.interfaces.negotiation.readers import read_anthropic_refusal, read_openai_refusal, read_router_refusal
from threetears.interfaces.negotiation.refusals import SettingRefusal
from threetears.interfaces.negotiation.settings import (
    ProviderFamily,
    SettingFacts,
    budget_below,
    capped_output,
    closest_effort,
    effort_for_budget,
    sent_temperature,
)

__all__ = ["BodyNegotiation", "PreparedBody"]

#: The keys that hold a body's output cap, per family.
_CAP_KEYS: Final[Mapping[ProviderFamily, tuple[str, ...]]] = {
    "anthropic": ("max_tokens",),
    "openai": ("max_tokens", "max_completion_tokens", "max_output_tokens"),
    "router": ("max_tokens", "max_completion_tokens"),
}

#: The readers of each family's refusal, by status and body.
_READERS: Final[Mapping[ProviderFamily, Callable[[int, object], SettingRefusal | None]]] = {
    "anthropic": read_anthropic_refusal,
    "openai": read_openai_refusal,
    "router": read_router_refusal,
}

#: The thinking types that think.
_THINKS: Final = frozenset({"adaptive", "enabled"})


@dataclass(frozen=True, slots=True)
class PreparedBody:
    """A request body as it is to be sent.

    :ivar body: The JSON body. The caller's own mapping is never changed: a rewritten key is a new object.
    :ivar betas: Header values the body needs (Anthropic's ``anthropic-beta``), in order, each once.
    :ivar notes: One sentence per change from the body asked, for a log.
    """

    body: dict[str, Any]  # Any: a JSON body
    betas: tuple[str, ...] = ()
    notes: tuple[str, ...] = ()


def _mapping(value: object) -> Mapping[str, Any] | None:  # Any: JSON
    return value if isinstance(value, Mapping) else None


def _reasons(family: ProviderFamily, body: Mapping[str, Any]) -> bool:  # Any: JSON
    """Whether ``body`` asks the model to reason."""
    if family == "anthropic":
        thinking = _mapping(body.get("thinking"))
        return thinking is not None and thinking.get("type") in _THINKS
    if body.get("reasoning_effort") not in (None, "none"):
        return True
    reasoning = _mapping(body.get("reasoning"))
    if reasoning is None:
        return False
    return (
        reasoning.get("effort") not in (None, "none")
        or reasoning.get("max_tokens") is not None
        or reasoning.get("enabled") is True
    )


def _replays_thinking(body: Mapping[str, Any]) -> bool:  # Any: JSON
    """Whether an Anthropic body's assistant messages carry a thinking block."""
    messages = body.get("messages")
    if not isinstance(messages, Sequence):
        return False
    for message in messages:
        held = _mapping(message)
        content = held.get("content") if held is not None and held.get("role") == "assistant" else None
        if isinstance(content, Sequence) and not isinstance(content, str):
            for block in content:
                block_map = _mapping(block)
                if block_map is not None and block_map.get("type") in ("thinking", "redacted_thinking"):
                    return True
    return False


def _unforced(family: ProviderFamily, choice: object) -> object | None:
    """``choice`` as ``auto`` when it forces a tool call, else ``None`` (nothing to change)."""
    if family == "anthropic":
        held = _mapping(choice)
        if held is None or held.get("type") not in ("any", "tool"):
            return None
        return {**{key: value for key, value in held.items() if key not in ("type", "name")}, "type": "auto"}
    if choice == "required":
        return "auto"
    held = _mapping(choice)
    if held is not None and held.get("type") == "function":
        return "auto"
    return None


def _anthropic_thinking(body: dict[str, Any], facts: SettingFacts, notes: list[str], betas: list[str]) -> None:  # Any
    """Apply the thinking, effort and binding rules to an Anthropic body, in place on the (already copied) body."""
    thinking = _mapping(body.get("thinking"))
    kind = thinking.get("type") if thinking is not None else None
    asked_thinking = kind in _THINKS
    switched_on = False
    if thinking is not None and kind == "disabled" and facts.reasoning_disable is False:
        switched_on = _rethink(body, thinking, facts, notes, "thinking disabled: the model cannot turn thinking off")
    elif thinking is not None and kind == "enabled" and facts.reasoning_budget is False:
        budget, cap = thinking.get("budget_tokens"), body.get("max_tokens")
        if _rethink(body, thinking, facts, notes, "a thinking budget: the model takes none") and (
            isinstance(budget, int)
            and isinstance(cap, int)
            and cap > 0
            and "effort" not in (_mapping(body.get("output_config")) or {})
        ):
            budget_word = effort_for_budget(budget, cap)
            body["output_config"] = {**(_mapping(body.get("output_config")) or {}), "effort": budget_word}
            notes.append(f"thinking budget {budget} of max_tokens {cap} sent as effort {budget_word!r}")
    elif thinking is not None and kind == "adaptive" and facts.adaptive_reasoning is False:
        del body["thinking"]
        notes.append("adaptive thinking sent as no thinking: the model takes no adaptive thinking")
    thinking = _mapping(body.get("thinking"))
    cap = body.get("max_tokens")
    if thinking is not None and thinking.get("type") == "enabled" and isinstance(cap, int):
        budget = thinking.get("budget_tokens")
        if isinstance(budget, int):
            fitted, moved = budget_below(budget, cap, "anthropic")
            if moved:
                notes.append(moved)
            if fitted is None:
                del body["thinking"]
            elif fitted != budget:
                body["thinking"] = {**thinking, "budget_tokens": fitted}
    output = _mapping(body.get("output_config"))
    word = output.get("effort") if output is not None else None
    if output is not None and isinstance(word, str):
        sent = closest_effort(word, facts, "anthropic")
        if sent != word:
            rest = {key: value for key, value in output.items() if key != "effort"}
            if sent is not None:
                rest["effort"] = sent
            if rest:
                body["output_config"] = rest
            else:
                del body["output_config"]
            notes.append(f"effort {word!r} sent as {sent!r}" if sent else f"effort {word!r} sent as none")
    if switched_on and body.pop("top_k", None) is not None:
        notes.append("top_k dropped: the API takes it only with thinking off")
    _bind(body, facts, notes, betas)
    # Thinking this negotiation turned on (for a model that cannot turn it off, or to carry a block binding) takes no
    # forced tool call: the API refuses one beside any thinking. A caller's own thinking keeps the choice it asked.
    thinking_sent = _mapping(body.get("thinking"))
    if not asked_thinking and thinking_sent is not None and thinking_sent.get("type") in _THINKS:
        unforced = _unforced("anthropic", body.get("tool_choice"))
        if unforced is not None:
            body["tool_choice"] = unforced
            notes.append("a forced tool call sent as tool_choice auto: the API takes none beside the thinking sent")


def _rethink(
    body: dict[str, Any],  # Any: a JSON body
    thinking: Mapping[str, Any],  # Any: JSON
    facts: SettingFacts,
    notes: list[str],
    why: str,
) -> bool:
    """Replace a thinking type the model does not take with adaptive thinking, or no thinking; ``True`` for adaptive."""
    if facts.adaptive_reasoning is not False:
        kept = {key: value for key, value in thinking.items() if key not in ("type", "budget_tokens")}
        body["thinking"] = {"type": "adaptive", **kept}
        notes.append(f"{why}; sent as adaptive thinking")
        return True
    del body["thinking"]
    notes.append(f"{why}; sent as no thinking")
    return False


def _bind(
    body: dict[str, Any],  # Any: a JSON body
    facts: SettingFacts,
    notes: list[str],
    betas: list[str],
) -> None:
    """Put ``block_binding`` on the thinking an Anthropic body carries or replays, and its beta among the headers; a
    body that replays thinking blocks to a model that takes no adaptive thinking is sent without them instead."""
    behavior, beta = facts.thinking_binding, facts.thinking_binding_beta
    if behavior is None:
        return
    thinking = _mapping(body.get("thinking"))
    if thinking is None:
        if not _replays_thinking(body):
            return
        if facts.adaptive_reasoning is False:
            _drop_replayed_thinking(body, notes)
            return
        thinking = {"type": "adaptive"}
        notes.append("adaptive thinking sent to carry the block binding: the body replays thinking blocks")
    elif thinking.get("type") not in _THINKS:
        return
    if "block_binding" not in thinking:
        body["thinking"] = {**thinking, "block_binding": {"prefix_mismatch_behavior": behavior}}
        notes.append(f"thinking sent with block_binding {behavior!r}")
    if beta is not None and beta not in betas:
        betas.append(beta)


def _drop_replayed_thinking(body: dict[str, Any], notes: list[str]) -> None:  # Any: a JSON body
    """Send an Anthropic body's assistant messages without their thinking blocks, which is what ``drop_block`` does on
    the provider's side."""
    messages = body.get("messages")
    if not isinstance(messages, Sequence) or isinstance(messages, str):
        return
    kept: list[object] = []
    for message in messages:
        held = _mapping(message)
        content = held.get("content") if held is not None and held.get("role") == "assistant" else None
        if held is not None and isinstance(content, Sequence) and not isinstance(content, str):
            blocks = [
                block
                for block in content
                if (_mapping(block) or {}).get("type") not in ("thinking", "redacted_thinking")
            ]
            kept.append({**held, "content": blocks})
        else:
            kept.append(message)
    body["messages"] = kept
    notes.append("replayed thinking blocks sent without: the model takes no adaptive thinking to carry the binding")


def _openai_shaped(
    family: ProviderFamily,
    body: dict[str, Any],  # Any: a JSON body
    facts: SettingFacts,
    notes: list[str],
) -> None:
    """Apply the effort, format, enforcement and replay rules to an OpenAI-shaped body, in place: OpenAI's chat
    completions, its Responses API (``reasoning.effort``, ``text.format``, ``max_output_tokens``), or a router's."""
    word = body.get("reasoning_effort")
    if isinstance(word, str):
        sent = closest_effort(word, facts, family)
        if sent != word:
            if sent is None:
                del body["reasoning_effort"]
            else:
                body["reasoning_effort"] = sent
            notes.append(
                f"reasoning_effort {word!r} sent as {sent!r}" if sent else f"reasoning_effort {word!r} dropped"
            )
    reasoning = _mapping(body.get("reasoning"))
    if reasoning is not None:
        _reasoning_object(family, body, reasoning, facts, notes)
    response_format = _mapping(body.get("response_format"))
    schema = _mapping(response_format.get("json_schema")) if response_format is not None else None
    if (
        response_format is not None
        and schema is not None
        and schema.get("strict") is True
        and facts.structured_output is False
    ):
        body["response_format"] = {**response_format, "json_schema": {**schema, "strict": False}}
        notes.append("the reply schema sent unenforced: the model takes no strict schema")
    text = _mapping(body.get("text"))
    text_format = _mapping(text.get("format")) if text is not None else None
    if (
        text is not None
        and text_format is not None
        and text_format.get("type") == "json_schema"
        and text_format.get("strict") is True
        and facts.structured_output is False
    ):
        body["text"] = {**text, "format": {**text_format, "strict": False}}
        notes.append("the reply schema sent unenforced: the model takes no strict schema")
    provider = _mapping(body.get("provider"))
    if (
        family == "router"
        and provider is not None
        and provider.get("require_parameters")
        and facts.enforcement is False
    ):
        rest = {key: value for key, value in provider.items() if key != "require_parameters"}
        if rest:
            body["provider"] = rest
        else:
            del body["provider"]
        notes.append("sent without require_parameters: no endpoint serves the request under it")
    if family == "router" and facts.thinking_binding is not None:
        _drop_replayed_reasoning(body, notes)


def _reasoning_object(
    family: ProviderFamily,
    body: dict[str, Any],  # Any: a JSON body
    reasoning: Mapping[str, Any],  # Any: JSON
    facts: SettingFacts,
    notes: list[str],
) -> None:
    """Apply the effort and budget rules to a body's ``reasoning`` object (a router's, or OpenAI's Responses API's),
    in place, the effort word from the family's own vocabulary."""
    rest = dict(reasoning)
    word = rest.get("effort")
    if isinstance(word, str):
        sent = closest_effort(word, facts, family)
        if sent != word:
            if sent is None:
                del rest["effort"]
            else:
                rest["effort"] = sent
            notes.append(
                f"reasoning effort {word!r} sent as {sent!r}" if sent else f"reasoning effort {word!r} dropped"
            )
    budget = rest.get("max_tokens")
    if isinstance(budget, int) and (facts.reasoning_budget is False or facts.reasoning_efforts == ()):
        notes.append(f"reasoning budget {rest.pop('max_tokens')} dropped: the model takes none")
    elif isinstance(budget, int):
        caps = [body.get(key) for key in _CAP_KEYS[family]]
        cap = next((value for value in caps if isinstance(value, int)), None)
        fitted, moved = budget_below(budget, cap, family)
        if moved:
            notes.append(moved)
        if fitted is None:
            del rest["max_tokens"]
        elif fitted != budget:
            rest["max_tokens"] = fitted
    if rest == reasoning:
        return
    if rest:
        body["reasoning"] = rest
    else:
        del body["reasoning"]


def _drop_replayed_reasoning(body: dict[str, Any], notes: list[str]) -> None:  # Any: a JSON body
    """Send a router body's assistant messages without their ``reasoning_details``."""
    messages = body.get("messages")
    if not isinstance(messages, Sequence) or isinstance(messages, str):
        return
    kept: list[object] = []
    dropped = 0
    for message in messages:
        held = _mapping(message)
        if held is not None and held.get("role") == "assistant" and "reasoning_details" in held:
            kept.append({key: value for key, value in held.items() if key != "reasoning_details"})
            dropped += 1
        else:
            kept.append(message)
    if dropped:
        body["messages"] = kept
        notes.append(f"{dropped} assistant message(s) sent without their replayed reasoning: the provider refused it")


def _prepare_body(
    provider_family: ProviderFamily,
    body: Mapping[str, Any],  # Any: a JSON body
    facts: SettingFacts,
) -> PreparedBody:
    """``body`` as it is to be sent to a model of which ``facts`` are known (the module's rules).

    Pure: the same inputs give the same answer, a fact left unknown changes nothing, and ``body`` itself is never
    changed.

    :param provider_family: The request shape the body is in.
    :ptype provider_family: ProviderFamily
    :param body: The JSON body the client built.
    :ptype body: Mapping[str, Any]
    :param facts: What is known of the model.
    :ptype facts: SettingFacts
    :return: The body to send, the headers it needs, and why it changed.
    :rtype: PreparedBody
    """
    sent: dict[str, Any] = dict(body)  # Any: a JSON body
    notes: list[str] = []
    betas: list[str] = []
    for name in sorted(facts.refused_parameters):
        if name in sent:
            del sent[name]
            notes.append(f"{name} dropped: the model refuses it")
    if facts.forced_tool_choice is False and "tool_choice" in sent:
        unforced = _unforced(provider_family, sent["tool_choice"])
        if unforced is not None:
            sent["tool_choice"] = unforced
            notes.append("a forced tool call sent as tool_choice auto: the model takes no forced tool call")
    for key in _CAP_KEYS[provider_family]:
        cap = sent.get(key)
        if isinstance(cap, int):
            capped, moved = capped_output(cap, facts)
            if moved:
                sent[key] = capped
                notes.append(moved.replace("max_tokens", key, 1))
    if provider_family == "anthropic":
        _anthropic_thinking(sent, facts, notes, betas)
    else:
        _openai_shaped(provider_family, sent, facts, notes)
    temperature = sent.get("temperature")
    if isinstance(temperature, int | float) and not isinstance(temperature, bool):
        thinking = _mapping(sent.get("thinking"))
        kept, dropped = sent_temperature(
            float(temperature),
            facts,
            provider_family,
            reasoning=_reasons(provider_family, sent),
            thinking=provider_family == "anthropic" and thinking is not None and thinking.get("type") in _THINKS,
        )
        if kept is None:
            del sent["temperature"]
            notes.append(dropped or "temperature dropped")
    return PreparedBody(body=sent, betas=tuple(betas), notes=tuple(notes))


def _carries_effort_word(family: ProviderFamily, body: Mapping[str, Any]) -> str | None:  # Any: JSON
    """The effort word ``body`` carries, or ``None``."""
    if family == "anthropic":
        output = _mapping(body.get("output_config"))
        word = output.get("effort") if output is not None else None
    else:
        word = body.get("reasoning_effort")
        reasoning = _mapping(body.get("reasoning"))
        if word is None and reasoning is not None:
            word = reasoning.get("effort")
    return word if isinstance(word, str) else None


def _enforced(body: Mapping[str, Any]) -> bool:  # Any: JSON
    provider = _mapping(body.get("provider"))
    return provider is not None and provider.get("require_parameters") is True


class BodyNegotiation:
    """One request's negotiation on its body: what to send first, what to send after a refusal, and what to learn.

    Built for one request (and so one model), from the body the client built. :meth:`first` is the body to send.
    When the provider answers with an error, :meth:`answer` reads it (the family's reader) and, when it is a refusal
    of something the body carried that this call has not answered, returns the body to send instead, rebuilt from
    the original under what the refusals taught; ``None`` means raise the provider's error as it came. At most
    :data:`~threetears.interfaces.negotiation.MAX_RESENDS` resends per request, once per setting: the rules of
    :func:`~threetears.interfaces.negotiation.negotiate`, a router's 404 included (the temperature first, keeping
    enforcement, then enforcement, for this call alone). :meth:`served` keeps what the served body proved in
    ``learned``, enforcement never.

    A refused request generated nothing, so a resend is not a hidden retry; a streaming request is refused before
    its first chunk, so its resend is safe too.
    """

    def __init__(
        self,
        provider_family: ProviderFamily,
        model: str,
        body: Mapping[str, Any],  # Any: a JSON body
        *,
        learned: LearnedSettings,
        provider: str | None = None,
        declared: SettingFacts | None = None,
        override: SettingFacts | None = None,
        read_refusal: Callable[[int, object], SettingRefusal | None] | None = None,
    ) -> None:
        """Hold the request.

        :param provider_family: The request shape the body is in.
        :ptype provider_family: ProviderFamily
        :param model: The model id, as ``learned`` keys it.
        :ptype model: str
        :param body: The JSON body the client built; never changed.
        :ptype body: Mapping[str, Any]
        :param learned: The store of learned facts.
        :ptype learned: LearnedSettings
        :param provider: The provider as ``learned`` keys it; ``None`` for the family.
        :ptype provider: str | None
        :param declared: What the provider publishes of the model, below what was learned; ``None`` for nothing.
        :ptype declared: SettingFacts | None
        :param override: A deployment's override of the model, above what was learned; ``None`` for none.
        :ptype override: SettingFacts | None
        :param read_refusal: The reading of a failed response's status and body; ``None`` for the family's reader.
        :ptype read_refusal: Callable[[int, object], SettingRefusal | None] | None
        """
        self._family: ProviderFamily = provider_family
        self._model = model
        self._key = provider if provider is not None else provider_family
        self._original = body
        self._learned = learned
        self._declared = declared if declared is not None else SettingFacts()
        self._override = override if override is not None else SettingFacts()
        self._read = read_refusal if read_refusal is not None else _READERS[provider_family]
        self._answering = Answering()
        self._sent: PreparedBody | None = None

    def _facts(self, refusals: Sequence[SettingRefusal]) -> SettingFacts:
        facts = self._override.over(self._learned.facts(self._key, self._model)).over(self._declared)
        for refusal in refusals:
            facts = refusal.teach(facts)
        return facts

    def first(self) -> PreparedBody:
        """The body to send first: the original under what is known of the model.

        :return: The prepared body.
        :rtype: PreparedBody
        """
        self._sent = _prepare_body(self._family, self._original, self._facts(self._answering.refusals))
        return self._sent

    def answer(self, status: int, error: object) -> PreparedBody | None:
        """The body to send after the provider answered ``status`` with ``error``, or ``None`` to raise its error.

        When the answer is ``None`` for a refusal of a setting the call has not answered (the call hit
        :data:`~threetears.interfaces.negotiation.MAX_RESENDS`, or the refused setting was not in the body), what the
        call's earlier resends proved is kept before the error is raised: the provider refused something else once each
        of them was gone, so the next call starts past them. A setting refused again after it was dropped proves
        nothing, and nothing is kept.

        :param status: The HTTP status.
        :ptype status: int
        :param error: The error body, parsed or as text or bytes.
        :ptype error: object
        :return: The body to resend, or ``None``.
        :rtype: PreparedBody | None
        """
        sent = self._sent if self._sent is not None else self.first()
        carried = Carried(
            enforced=_enforced(sent.body),
            temperature="temperature" in sent.body,
            reasons=_reasons(self._family, sent.body),
            effort_word=_carries_effort_word(self._family, sent.body),
        )
        read = self._read(status, error)
        step = self._answering.answer(read, carried)
        candidate = None if step is None else _prepare_body(self._family, self._original, self._facts(step[1].refusals))
        if step is None or candidate is None or (candidate.body == sent.body and candidate.betas == sent.betas):
            # Nothing closer to send. A refusal of another setting still proves the earlier resends' lessons.
            self._keep(self._answering.proved_before(read))
            return None
        self._answering = step[1]
        self._sent = candidate
        return candidate

    def served(self) -> None:
        """Keep what the served body proved (:meth:`Answering.proved`), never enforcement."""
        self._keep(self._answering.proved())

    def _keep(self, proved: tuple[SettingRefusal, ...]) -> None:
        if not proved:
            return
        sent = self._sent
        said = "; ".join(sent.notes) if sent is not None and sent.notes else "the body as asked"
        # What a refusal contradicts is the override as much as the published facts: both are declarations.
        declared = self._override.over(self._declared)
        self._learned.learn(self._key, self._model, proved, declared=declared, sent=f"a body with {said}")
