"""Usage that knows who it belongs to.

``UsageRecord`` has always had tenant fields -- customer, user, conversation, agent -- and a sink
protocol to store it, but nothing could fill them: ``UsageTrackingCallback`` built every record from
the model name alone, and ``create_chat_model`` gave each model a fresh tracker with no sinks. So
every multi-tenant consumer (metallm, scriob) wrote a second metering path beside it. These tests pin
what closes that gap:

- a ``usage_scope`` around the calls it covers, or run metadata, attributes each record;
- a record says whether its tokens were reported, estimated or unavailable;
- ``UsageAccumulator`` totals one run for per-turn metering;
- ``attach_callbacks`` adds handlers to a factory-built model;
- ``set_default_usage_tracker`` points every factory-built model at the consumer's sinks.
"""

from __future__ import annotations

import asyncio
from decimal import Decimal
from typing import Any, cast
from uuid import UUID, uuid4

import pytest
from langchain_core.callbacks import BaseCallbackHandler
from langchain_core.language_models.fake_chat_models import GenericFakeChatModel
from langchain_core.messages import AIMessage, HumanMessage
from langchain_core.outputs import ChatGeneration, LLMResult
from langchain_core.runnables import RunnableBinding

from threetears.models import (
    CapabilityOverride,
    LlmPurpose,
    ModelType,
    UsageAccumulator,
    UsageRecord,
    UsageTracker,
    attach_callbacks,
    cost_of_usage,
    create_chat_model,
    current_usage_scope,
    get_capability_override,
    list_capabilities,
    register_capability_override,
    set_default_usage_tracker,
    unregister_capability_override,
    usage_scope,
)
from threetears.models.tracking import UsageAuditSink, extract_usage
from threetears.models.usage import MODEL_ID_METADATA_KEY


class _RecordingTracker(UsageTracker):
    """a tracker that keeps what it is asked to record, in place of exporting it."""

    def __init__(self, *, audit_sink: UsageAuditSink | None = None) -> None:
        super().__init__(audit_sink=audit_sink)
        self.recorded: list[UsageRecord] = []

    def record(self, usage: UsageRecord) -> None:
        """keep ``usage``."""
        self.recorded.append(usage)


class _Sink(UsageAuditSink):
    def __init__(self) -> None:
        self.records: list[UsageRecord] = []

    async def record(self, record: UsageRecord) -> None:
        self.records.append(record)


def _reply(text: str = "hello", *, usage: dict[str, Any] | None = None) -> AIMessage:
    return AIMessage(content=text, usage_metadata=usage)


_USAGE = {"input_tokens": 12, "output_tokens": 5, "total_tokens": 17}


def _model(sink: _Sink, *replies: AIMessage) -> tuple[Any, UsageTracker]:
    tracker = UsageTracker(audit_sink=sink)
    callback = tracker.make_callback(model_name="fake", provider_name="fake")
    model = GenericFakeChatModel(messages=iter(replies)).with_config(callbacks=[callback])
    return model, tracker


async def _settle() -> None:
    """The tracker hands records to its sinks on background tasks."""
    for _ in range(5):
        await asyncio.sleep(0)


async def test_a_usage_scope_attributes_the_calls_inside_it() -> None:
    sink = _Sink()
    model, _ = _model(sink, _reply(usage=_USAGE))
    customer, user, conversation = uuid4(), uuid4(), uuid4()
    with usage_scope(customer_id=customer, user_id=user, conversation_id=conversation, category="chat.turn"):
        await model.ainvoke([HumanMessage(content="hi")])
    await _settle()
    [record] = sink.records
    assert (record.customer_id, record.user_id, record.conversation_id) == (customer, user, conversation)
    assert record.category == "chat.turn"


async def test_outside_any_scope_the_record_is_unattributed() -> None:
    sink = _Sink()
    model, _ = _model(sink, _reply(usage=_USAGE))
    await model.ainvoke([HumanMessage(content="hi")])
    await _settle()
    assert sink.records[0].customer_id is None


async def test_run_metadata_attributes_and_wins_over_the_scope() -> None:
    sink = _Sink()
    model, _ = _model(sink, _reply(usage=_USAGE))
    scoped, direct = uuid4(), uuid4()
    with usage_scope(user_id=scoped, customer_id=scoped):
        await model.ainvoke(
            [HumanMessage(content="hi")],
            config={"metadata": {"threetears.usage.user_id": str(direct), "threetears.usage.purpose": "summarization"}},
        )
    await _settle()
    [record] = sink.records
    assert record.user_id == direct, "metadata names the payer for this one call"
    assert record.customer_id == scoped, "the scope still fills what the metadata does not"
    assert record.purpose is LlmPurpose.SUMMARIZATION


def test_scopes_nest_and_restore() -> None:
    outer, inner = uuid4(), uuid4()
    with usage_scope(customer_id=outer, user_id=outer):
        with usage_scope(user_id=inner):
            assert current_usage_scope() == {"customer_id": outer, "user_id": inner}
        assert current_usage_scope() == {"customer_id": outer, "user_id": outer}
    assert current_usage_scope() == {}


def test_an_unknown_scope_field_is_refused() -> None:
    with pytest.raises(TypeError, match="customer"):
        with usage_scope(customer=uuid4()):
            pass


async def test_reported_usage_is_marked_reported() -> None:
    sink = _Sink()
    model, _ = _model(sink, _reply(usage=_USAGE))
    await model.ainvoke([HumanMessage(content="hi")])
    await _settle()
    record = sink.records[0]
    assert (record.input_tokens, record.output_tokens, record.token_source) == (12, 5, "reported")


async def test_missing_usage_is_estimated_rather_than_recorded_as_zero() -> None:
    sink = _Sink()
    model, _ = _model(sink, _reply("a reply long enough to count several tokens"))
    await model.ainvoke([HumanMessage(content="hi")])
    await _settle()
    record = sink.records[0]
    assert record.token_source == "estimated"
    assert record.output_tokens > 0


def _result(*messages: AIMessage) -> LLMResult:
    return LLMResult(generations=[[ChatGeneration(message=m) for m in messages]])


def test_every_generation_is_counted_and_cache_tokens_are_read() -> None:
    sink = _Sink()
    tracker = _RecordingTracker(audit_sink=sink)
    recorded = tracker.recorded
    callback = tracker.make_callback(model_name="fake", provider_name="fake")
    cached = {**_USAGE, "input_token_details": {"cache_read": 4, "cache_creation": 2}}
    callback.on_llm_end(_result(_reply(usage=cached), _reply(usage=_USAGE)), run_id=uuid4())
    [record] = recorded
    assert (record.input_tokens, record.output_tokens) == (24, 10)
    assert (record.cache_read_tokens, record.cache_creation_tokens) == (4, 2)


def test_no_usage_and_no_text_is_unavailable() -> None:
    tracker = _RecordingTracker()
    recorded = tracker.recorded
    tracker.make_callback(model_name="fake", provider_name="fake").on_llm_end(_result(_reply("")), run_id=uuid4())
    assert recorded[0].token_source == "unavailable"
    assert (recorded[0].input_tokens, recorded[0].output_tokens) == (0, 0)


async def test_the_accumulator_totals_a_run() -> None:
    accumulator = UsageAccumulator(cost_per_input_token=Decimal("0.001"), cost_per_output_token=Decimal("0.002"))
    model = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE), _reply("no usage reported")]))
    bound = attach_callbacks(model, accumulator)
    await bound.ainvoke([HumanMessage(content="one")])
    await bound.ainvoke([HumanMessage(content="two")])
    assert accumulator.input_tokens > 12, "the second call reported nothing, so its input is estimated from its prompt"
    assert accumulator.output_tokens > 5
    assert accumulator.calls == 2
    assert accumulator.token_source == "estimated", "one estimated call makes the total an estimate"
    assert isinstance(accumulator.cost_usd, Decimal)
    assert (
        accumulator.cost_usd
        == Decimal("0.001") * accumulator.input_tokens + Decimal("0.002") * accumulator.output_tokens
    )


async def test_the_accumulator_prices_a_turn_as_the_tracker_prices_its_calls() -> None:
    rates: dict[str, Any] = {
        "cost_per_input_token": Decimal("0.000003"),
        "cost_per_output_token": Decimal("0.000015"),
        "cost_per_cache_read_token": Decimal("0.0000003"),
        "cost_per_cache_write_token": Decimal("0.00000375"),
        "cost_per_request": Decimal("0.001"),
    }
    # the whole prompt is 130 tokens, of which 100 were read from the cache and 20 written to it
    cached = {
        "input_tokens": 130,
        "output_tokens": 7,
        "total_tokens": 137,
        "input_token_details": {"cache_read": 100, "cache_creation": 20},
    }
    accumulator = UsageAccumulator(**rates)
    tracker = UsageTracker()
    recorded: list[UsageRecord] = []
    tracker.record = recorded.append  # type: ignore[method-assign, assignment]
    model = GenericFakeChatModel(messages=iter([_reply(usage=cached), _reply(usage=cached)])).with_config(
        callbacks=[tracker.make_callback(model_name="fake", provider_name="fake", **rates), accumulator]
    )
    await model.ainvoke([HumanMessage(content="one")])
    await model.ainvoke([HumanMessage(content="two")])

    per_call = (
        Decimal("0.000003") * 10
        + Decimal("0.0000003") * 100
        + Decimal("0.00000375") * 20
        + Decimal("0.000015") * 7
        + Decimal("0.001")
    )
    assert accumulator.cost_usd == 2 * per_call, "the accumulator priced the cache at the input rate, or once per turn"
    assert [r.cost_usd for r in recorded] == [per_call, per_call]


class _Heard(BaseCallbackHandler):
    def __init__(self) -> None:
        self.ends = 0

    def on_llm_end(self, response: LLMResult, **kwargs: Any) -> None:
        self.ends += 1


async def test_attach_callbacks_adds_to_a_factory_built_model_and_keeps_its_own() -> None:
    sink = _Sink()
    model, _ = _model(sink, _reply(usage=_USAGE))  # a RunnableBinding carrying the tracker callback
    heard = _Heard()
    await attach_callbacks(model, heard).ainvoke([HumanMessage(content="hi")])
    await _settle()
    assert heard.ends == 1
    assert len(sink.records) == 1, "the model's own tracker callback survived the attach"


def test_factory_models_use_the_default_tracker_unless_given_one() -> None:
    default = _RecordingTracker()
    explicit = _RecordingTracker()
    to_default = default.recorded
    to_explicit = explicit.recorded
    try:
        set_default_usage_tracker(default)
        built = create_chat_model("gpt-4o-mini", api_key="sk-test", provider="openai")
        chosen = create_chat_model("gpt-4o-mini", api_key="sk-test", provider="openai", tracker=explicit)
    finally:
        set_default_usage_tracker(None)

    _end_one_call(built)
    assert (len(to_default), len(to_explicit)) == (1, 0), "a model built with no tracker recorded elsewhere"
    _end_one_call(chosen)
    assert (len(to_default), len(to_explicit)) == (1, 1), "a model built with its own tracker recorded elsewhere"


def _end_one_call(model: Any) -> None:
    """runs one call's start and end through the usage-tracking callback the factory bound to ``model``.

    :param model: a factory-built model binding
    :ptype model: Any
    """
    callbacks = model.config["callbacks"]
    [tracking] = [c for c in callbacks if type(c).__name__ == "UsageTrackingCallback"]
    run = uuid4()
    tracking.on_chat_model_start({}, [[]], run_id=run)
    tracking.on_llm_end(_result(_reply(usage=_USAGE)), run_id=run)


def test_uuid_metadata_is_parsed_and_junk_is_ignored() -> None:
    tracker = _RecordingTracker()
    recorded = tracker.recorded
    callback = tracker.make_callback(model_name="fake", provider_name="fake")
    run = uuid4()
    user = uuid4()
    callback.on_chat_model_start(
        {}, [[]], run_id=run, metadata={"threetears.usage.user_id": str(user), "threetears.usage.customer_id": "junk"}
    )
    callback.on_llm_end(_result(_reply(usage=_USAGE)), run_id=run)
    assert recorded[0].user_id == user
    assert recorded[0].customer_id is None
    assert isinstance(recorded[0].user_id, UUID)


class _LoopBoundSink(UsageAuditSink):
    """Like an asyncpg-backed sink: it only works on the event loop it was built on."""

    def __init__(self) -> None:
        self.loop = asyncio.get_running_loop()
        self.records: list[UsageRecord] = []

    async def record(self, record: UsageRecord) -> None:
        assert asyncio.get_running_loop() is self.loop, "a sink was driven on a loop it does not belong to"
        await asyncio.sleep(0)
        self.records.append(record)


async def test_records_reach_a_sink_bound_to_the_running_loop() -> None:
    """The default tracker's whole point is the consumer's database sink, which lives on its loop."""
    sink = _LoopBoundSink()
    tracker = UsageTracker(audit_sink=sink)
    model = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE)])).with_config(
        callbacks=[tracker.make_callback(model_name="fake", provider_name="fake")]
    )
    await model.ainvoke([HumanMessage(content="hi")])
    await _settle()
    assert len(sink.records) == 1


def test_openai_shaped_usage_reads_its_cache_tokens() -> None:
    tracker = _RecordingTracker()
    recorded = tracker.recorded
    result = LLMResult(
        generations=[[ChatGeneration(message=_reply())]],
        llm_output={
            "token_usage": {
                "prompt_tokens": 100,
                "completion_tokens": 10,
                "prompt_tokens_details": {"cached_tokens": 80},
            }
        },
    )
    tracker.make_callback(model_name="fake", provider_name="fake").on_llm_end(result, run_id=uuid4())
    assert (recorded[0].input_tokens, recorded[0].output_tokens, recorded[0].cache_read_tokens) == (100, 10, 80)


def test_llm_output_keyed_input_output_tokens_is_read() -> None:
    result = LLMResult(
        generations=[[ChatGeneration(message=_reply())]],
        llm_output={"token_usage": {"input_tokens": 7, "output_tokens": 3}},
    )
    usage = extract_usage(result)
    assert (usage.input_tokens, usage.output_tokens, usage.source) == (7, 3, "reported")


def test_one_call_usage_repeated_on_each_choice_is_counted_once() -> None:
    """ChatOpenAI puts the whole call's usage on every choice when n > 1."""
    usage = extract_usage(_result(_reply(usage=_USAGE), _reply(usage=dict(_USAGE))))
    assert (usage.input_tokens, usage.output_tokens) == (12, 5)


def test_a_tool_call_only_reply_is_estimated_from_its_arguments() -> None:
    reply = AIMessage(content="", tool_calls=[{"name": "search", "args": {"query": "the harbor at dawn"}, "id": "c1"}])
    usage = extract_usage(_result(reply), prompt_messages=[HumanMessage(content="find the harbor scene please")])
    assert usage.source == "estimated" and usage.output_tokens > 0 and usage.input_tokens > 0


def test_a_scope_value_of_the_wrong_type_is_refused() -> None:
    with pytest.raises(ValueError, match="customer_id"):
        with usage_scope(customer_id="not-a-uuid"):
            pass


def test_a_scope_accepts_a_uuid_given_as_a_string() -> None:
    customer = uuid4()
    with usage_scope(customer_id=str(customer)):
        assert current_usage_scope() == {"customer_id": customer}


def test_the_scope_is_taken_when_the_call_starts() -> None:
    tracker = _RecordingTracker()
    recorded = tracker.recorded
    callback = tracker.make_callback(model_name="fake", provider_name="fake")
    run, customer = uuid4(), uuid4()
    with usage_scope(customer_id=customer):
        callback.on_chat_model_start({}, [[]], run_id=run)
    callback.on_llm_end(_result(_reply(usage=_USAGE)), run_id=run)
    assert recorded[0].customer_id == customer


@pytest.mark.parametrize(
    ("sources", "expected"),
    [
        (["reported", "reported"], "reported"),
        (["unavailable", "unavailable"], "unavailable"),
        (["reported", "estimated"], "estimated"),
        (["reported", "unavailable"], "estimated"),
        (["unavailable", "reported"], "estimated"),
    ],
)
def test_the_accumulated_source_is_exact_only_when_every_call_was_reported(sources: list[str], expected: str) -> None:
    # one answer of each source: counts the provider reported, text to estimate from, and nothing at all
    answers = {
        "reported": _reply(usage=_USAGE),
        "estimated": _reply("an answer with no reported usage"),
        "unavailable": _reply(""),
    }
    accumulator = UsageAccumulator()
    for source in sources:
        accumulator.on_llm_end(_result(answers[source]), run_id=uuid4())
    assert accumulator.calls == len(sources)
    assert accumulator.token_source == expected


async def test_attach_keeps_callbacks_held_by_a_callback_manager() -> None:
    from langchain_core.callbacks import AsyncCallbackManager

    first, second = _Heard(), _Heard()
    model = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE)])).with_config(
        callbacks=AsyncCallbackManager(handlers=[first])
    )
    assert isinstance(model, RunnableBinding), "with_config binds the model"
    await attach_callbacks(model, second).ainvoke([HumanMessage(content="hi")])
    assert (first.ends, second.ends) == (1, 1)


def test_the_extracted_usage_type_is_public() -> None:
    from threetears.models import ExtractedUsage

    assert isinstance(extract_usage(_result(_reply(usage=_USAGE))), ExtractedUsage)


def test_two_prompts_with_equal_usage_are_two_calls() -> None:
    result = LLMResult(
        generations=[
            [ChatGeneration(message=_reply(usage=_USAGE))],
            [ChatGeneration(message=_reply(usage=dict(_USAGE)))],
        ]
    )
    usage = extract_usage(result)
    assert (usage.input_tokens, usage.output_tokens) == (24, 10)


async def test_drain_waits_for_scheduled_sink_writes() -> None:
    written: list[UsageRecord] = []

    class _Slow(UsageAuditSink):
        async def record(self, record: UsageRecord) -> None:
            await asyncio.sleep(0.05)
            written.append(record)

    tracker = UsageTracker(audit_sink=_Slow())
    model = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE)])).with_config(
        callbacks=[tracker.make_callback(model_name="fake", provider_name="fake")]
    )
    await model.ainvoke([HumanMessage(content="hi")])
    assert written == []
    await tracker.drain()
    assert len(written) == 1


def _priced_chat_models(count: int) -> list[tuple[str, Any]]:
    """``count`` registered chat models with an input and an output price, and their capabilities.

    :param count: how many
    :ptype count: int
    :return: (model id, capabilities) pairs, the cheapest-named first
    :rtype: list[tuple[str, Any]]
    """
    priced = [
        (model_id, caps)
        for model_id, caps in sorted(list_capabilities().items())
        if caps.model_type == ModelType.CHAT
        and caps.cost_per_input_token is not None
        and caps.cost_per_output_token is not None
    ]
    assert len(priced) >= count, "the registry holds too few priced chat models for this test"
    return priced[:count]


def _cost_at(caps: Any, *, input_tokens: int, output_tokens: int) -> Decimal:
    """one call's cost at a model's own prices, as the tracker would price it."""
    return cost_of_usage(caps, input_tokens=input_tokens, output_tokens=output_tokens)


def _stamped(model: GenericFakeChatModel, model_id: str) -> RunnableBinding[Any, Any]:
    """``model`` with the run metadata create_chat_model stamps on every call, naming ``model_id``."""
    return cast("RunnableBinding[Any, Any]", model.with_config(metadata={MODEL_ID_METADATA_KEY: model_id}))


async def test_an_accumulator_without_rates_prices_each_call_at_its_own_models_prices() -> None:
    (first, first_caps), (second, second_caps) = _priced_chat_models(2)
    accumulator = UsageAccumulator()
    fake = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE), _reply(usage=_USAGE)]))
    await attach_callbacks(_stamped(fake, first), accumulator).ainvoke("one")
    await attach_callbacks(_stamped(fake, second), accumulator).ainvoke("two")

    assert accumulator.cost_usd == _cost_at(first_caps, input_tokens=12, output_tokens=5) + _cost_at(
        second_caps, input_tokens=12, output_tokens=5
    )


async def test_a_factory_built_model_names_its_model_to_the_accumulator() -> None:
    """the catalogue id create_chat_model was given reaches the accumulator through the call's metadata."""
    [(model_id, caps)] = _priced_chat_models(1)
    try:
        set_default_usage_tracker(_RecordingTracker())
        built: Any = create_chat_model(model_id, api_key="sk-test")
    finally:
        set_default_usage_tracker(None)
    # the factory's own binding config (its callbacks and metadata) around a model that answers offline
    offline: Any = type(built)(bound=GenericFakeChatModel(messages=iter([_reply(usage=_USAGE)])), config=built.config)
    accumulator = UsageAccumulator()

    await attach_callbacks(offline, accumulator).ainvoke("hi")

    assert accumulator.cost_usd == _cost_at(caps, input_tokens=12, output_tokens=5)


async def test_a_model_named_by_langchain_alone_is_priced_too() -> None:
    """a model built outside the factory is found by the model name langchain puts on the call."""
    [(model_id, caps)] = _priced_chat_models(1)

    class _Named(GenericFakeChatModel):
        model: str

    accumulator = UsageAccumulator()
    await attach_callbacks(_Named(model=model_id, messages=iter([_reply(usage=_USAGE)])), accumulator).ainvoke("hi")

    assert accumulator.cost_usd == _cost_at(caps, input_tokens=12, output_tokens=5)


async def test_one_unpriced_call_makes_the_total_unknown_not_short() -> None:
    [(model_id, _)] = _priced_chat_models(1)
    accumulator = UsageAccumulator()
    fake = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE), _reply(usage=_USAGE)]))
    await attach_callbacks(_stamped(fake, model_id), accumulator).ainvoke("one")
    assert accumulator.cost_usd is not None
    await attach_callbacks(fake, accumulator).ainvoke("a call that names no model")

    assert accumulator.cost_usd is None
    assert accumulator.calls == 2


async def test_rates_given_win_over_the_models_prices() -> None:
    [(model_id, _)] = _priced_chat_models(1)
    accumulator = UsageAccumulator(cost_per_input_token=Decimal("1"), cost_per_output_token=Decimal("10"))
    fake = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE)]))
    await attach_callbacks(_stamped(fake, model_id), accumulator).ainvoke("one")

    assert accumulator.cost_usd == Decimal(12 + 50)


_SWITCH_WARNING = "prices no call"


@pytest.mark.parametrize(
    "given",
    [{"cost_per_request": Decimal("0.01")}, {"cost_per_cache_read_token": Decimal("1")}, {"cost_per_input_token": 1}],
    ids=["a_request_price", "a_cache_price", "an_input_price_alone"],
)
async def test_prices_that_cannot_price_a_call_say_so_once_when_the_accumulator_is_built(
    given: dict[str, Any], caplog: pytest.LogCaptureFixture
) -> None:
    """Flips if a price given switches off pricing by model and leaves cost_usd None with no word of why."""
    [(model_id, _)] = _priced_chat_models(1)
    with caplog.at_level("WARNING"):
        accumulator = UsageAccumulator(**given)
        fake = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE), _reply(usage=_USAGE)]))
        await attach_callbacks(_stamped(fake, model_id), accumulator).ainvoke("one")
        await attach_callbacks(_stamped(fake, model_id), accumulator).ainvoke("two")

    assert accumulator.cost_usd is None
    said = [r for r in caplog.records if r.levelname == "WARNING" and _SWITCH_WARNING in r.getMessage()]
    assert len(said) == 1, [r.getMessage() for r in caplog.records]


@pytest.mark.parametrize(
    "given",
    [{}, {"cost_per_input_token": Decimal("1"), "cost_per_output_token": Decimal("10")}],
    ids=["no_price", "both_prices"],
)
async def test_prices_that_price_a_call_say_nothing(given: dict[str, Any], caplog: pytest.LogCaptureFixture) -> None:
    """Flips if the warning is said of an accumulator that prices every call."""
    [(model_id, _)] = _priced_chat_models(1)
    with caplog.at_level("WARNING"):
        accumulator = UsageAccumulator(**given)
        fake = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE)]))
        await attach_callbacks(_stamped(fake, model_id), accumulator).ainvoke("one")

    assert accumulator.cost_usd is not None
    assert not [r for r in caplog.records if _SWITCH_WARNING in r.getMessage()]


async def test_an_accumulator_without_rates_prices_cache_tokens_and_the_request_at_the_models_own_rates() -> None:
    """Flips if the prices read from the model's capabilities lose a cache or request price, so the accumulator
    and the factory's tracker would price one call two ways."""
    [(model_id, _)] = _priced_chat_models(1)
    override = CapabilityOverride(
        cost_per_input_token=Decimal("2"),
        cost_per_output_token=Decimal("3"),
        cost_per_cache_read_token=Decimal("0.5"),
        cost_per_cache_write_token=Decimal("7"),
        cost_per_request=Decimal("100"),
    )
    usage = {
        "input_tokens": 20,
        "output_tokens": 5,
        "total_tokens": 25,
        "input_token_details": {"cache_read": 8, "cache_creation": 4},
    }
    accumulator = UsageAccumulator()
    before = get_capability_override(model_id)
    try:
        register_capability_override(model_id, override)
        fake = GenericFakeChatModel(messages=iter([_reply(usage=usage)]))
        await attach_callbacks(_stamped(fake, model_id), accumulator).ainvoke("x")
    finally:
        if before is None:
            unregister_capability_override(model_id)
        else:
            register_capability_override(model_id, before)

    # 20 input tokens: 8 read from the cache, 4 written to it, 8 uncached
    assert accumulator.cost_usd == 2 * 8 + Decimal("0.5") * 8 + 7 * 4 + 3 * 5 + 100


async def test_an_accumulator_without_rates_reads_a_price_override_registered_after_it_was_built() -> None:
    [(model_id, _)] = _priced_chat_models(1)
    accumulator = UsageAccumulator()
    override = CapabilityOverride(cost_per_input_token=Decimal("2"), cost_per_output_token=Decimal("3"))
    before = get_capability_override(model_id)
    try:
        register_capability_override(model_id, override)
        fake = GenericFakeChatModel(messages=iter([_reply(usage=_USAGE)]))
        await attach_callbacks(_stamped(fake, model_id), accumulator).ainvoke("x")
    finally:
        if before is None:
            unregister_capability_override(model_id)
        else:
            register_capability_override(model_id, before)

    assert accumulator.cost_usd == Decimal(2 * 12 + 3 * 5)
