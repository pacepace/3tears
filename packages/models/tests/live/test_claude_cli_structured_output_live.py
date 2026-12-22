"""The live Claude CLI batch: structured output and the session pool, on the real CLI and a subscription.

Two things only a real CLI shows. A batch of structured calls must all answer in their schema; and
the session pool must hand a reused CLI to the next call with nothing of the last one in it, and
switch one CLI between system prompts -- each of those checked to have run on the pool, not on a
CLI of its own.

Every other test of the subscription route fakes the CLI's messages, so it can only replay a shape
somebody already saw. 0.55.0 shipped with about a third of one consumer's structured calls failing
with ``error_max_turns``: the model's first ``StructuredOutput`` call regularly misses the schema,
the CLI answers the mismatch and expects a retry in a second turn, and the call allowed one turn.
No faked sequence contained that first miss, because nobody knew the real model made it. Only a
real model shows what a real model does, so this batch runs one.

Opt-in, like the repo's other live tests: set ``THREETEARS_LIVE_CLAUDE_CLI=1``, and give it the
credential a deployment gives it, ``CLAUDE_CODE_OAUTH_TOKEN`` -- a subscription token from
``claude setup-token``. A logged-in ``claude`` on the host is not enough: 3tears runs the CLI in an
isolated configuration directory (``threetears.models.claude_cli_isolation``), where a stored login
is never read. Once opted in, a missing token or a missing ``claude-cli`` extra fails the run rather
than skipping it: a skip reads as a pass.

The batch is the three schema shapes the consumer reported -- an array of objects with enum fields,
an object of several fields, one string field -- 20 calls, six at a time, streamed and not.
``THREETEARS_LIVE_CLAUDE_CLI_MODEL`` picks the model (default
:data:`threetears.models.DEFAULT_CHAT_MODEL`, the sonnet model the consumer measured).

Beside it, each shape once invoked and once streamed with thinking off (``thinking={"type": "disabled"}``) on the
pool, on a model that refuses a disabled thinking parameter: ``THREETEARS_LIVE_CLAUDE_CLI_THINKING_OFF_MODEL``
(default ``claude-sonnet-5-6``). The subscription model sends that as ``--thinking disabled``, at effort ``low``
when the caller names none, and only the real CLI shows whether the call still answers.

Run it with ``./scripts/test-live-claude-cli.sh``, which turns it on, cannot skip it, and records
the result for the release PR (``docs/releasing.md``, "Cutting a release").
"""

from __future__ import annotations

import asyncio
import json
import os
from pathlib import Path
from typing import Any

import jsonschema
import pytest
from langchain_core.messages import HumanMessage, SystemMessage

from threetears.models import DEFAULT_CHAT_MODEL

from packages.models.tests.live.quotes import the_quotes

_ENABLED = os.environ.get("THREETEARS_LIVE_CLAUDE_CLI") == "1"
_TOKEN = os.environ.get("CLAUDE_CODE_OAUTH_TOKEN", "")
_MODEL = os.environ.get("THREETEARS_LIVE_CLAUDE_CLI_MODEL", DEFAULT_CHAT_MODEL)
#: The model the thinking-off case runs on: one that refuses a disabled thinking parameter, beside the batch's.
_THINKING_OFF_MODEL = os.environ.get("THREETEARS_LIVE_CLAUDE_CLI_THINKING_OFF_MODEL", "claude-sonnet-5-6")

pytestmark = [
    pytest.mark.live,
    pytest.mark.secrets,
    pytest.mark.skipif(
        not _ENABLED,
        reason="live Claude CLI calls on a subscription -- set THREETEARS_LIVE_CLAUDE_CLI=1 and "
        "CLAUDE_CODE_OAUTH_TOKEN (from `claude setup-token`) to run",
    ),
]

#: Calls in flight at once.
_CONCURRENCY = 6

_SOURCE = (
    "The city council voted on Tuesday to extend the bike lane on Harbor Street by two miles. "
    "Supporters said the lane would reduce accidents near the school. "
    "Opponents argued that parking would be lost for nearby shops. "
    "The project is expected to cost 1.2 million dollars and finish next spring. "
    "Construction will happen at night to limit traffic delays."
)
_DRAFT = (
    "The council voted Tuesday to make the Harbor Street bike lane two miles longer. "
    "Supporters said the lane would reduce accidents near the school. "
    "Some shop owners are worried about losing parking. "
    "It will cost about a million dollars. "
    "Work is planned for nights so traffic is not blocked, and it should be done by next spring."
)

#: An array of objects with enum fields: the shape that failed most.
_CHECK_DRAFT: dict[str, Any] = {
    "type": "object",
    "properties": {
        "sentences": {
            "type": "array",
            "items": {
                "type": "object",
                "properties": {
                    "index": {"type": "integer"},
                    "verdict": {"type": "string", "enum": ["keep", "revise", "cut"]},
                    "issue": {"type": "string", "enum": ["none", "copied", "unclear", "wrong", "tone"]},
                    "note": {"type": "string"},
                },
                "required": ["index", "verdict", "issue", "note"],
            },
        },
        "overall": {"type": "string", "enum": ["ready", "needs_work", "rewrite"]},
    },
    "required": ["sentences", "overall"],
}

#: An object of several fields.
_BRIEF: dict[str, Any] = {
    "type": "object",
    "properties": {
        "title": {"type": "string"},
        "audience": {"type": "string"},
        "key_points": {"type": "array", "items": {"type": "string"}},
        "tone": {"type": "string", "enum": ["formal", "friendly", "neutral"]},
        "length_words": {"type": "integer"},
    },
    "required": ["title", "audience", "key_points", "tone", "length_words"],
}

#: One string field.
_OWN_WORDS: dict[str, Any] = {
    "type": "object",
    "properties": {"text": {"type": "string"}},
    "required": ["text"],
}

#: ``(name, schema, system prompt, request, calls)``. The array-of-objects shape gets most of the
#: batch: at 0.55.0 it failed about one call in three, so twelve calls without a failure is not luck.
_TASKS: list[tuple[str, dict[str, Any], str, str, int]] = [
    (
        "check_draft",
        _CHECK_DRAFT,
        "You are an editor. You check a draft against its source, sentence by sentence.",
        f"Source:\n{_SOURCE}\n\nDraft:\n{_DRAFT}\n\nCheck every sentence of the draft against the source. "
        "For each, give its index (from 1), a verdict, the issue, and a short note. Then an overall verdict.",
        12,
    ),
    (
        "brief",
        _BRIEF,
        "You are a writing assistant who plans short articles.",
        f"Plan a short article for local residents from this source:\n{_SOURCE}",
        4,
    ),
    (
        "own_words",
        _OWN_WORDS,
        "You are a writing assistant.",
        f"Restate this source in your own words, in two sentences, copying no phrase of it:\n{_SOURCE}",
        4,
    ),
]


async def _one_call(
    number: int, name: str, schema: dict[str, Any], system: str, request: str, gate: asyncio.Semaphore
) -> str | None:
    """one structured call, as a consumer makes it; what went wrong, or ``None``.

    Even-numbered calls are invoked and odd-numbered ones streamed, so both of the backend's query
    paths are measured.

    :param number: the call's place in the batch
    :ptype number: int
    :param name: the schema's name, for the report
    :ptype name: str
    :param schema: the JSON schema the answer must satisfy
    :ptype schema: dict[str, Any]
    :param system: the system prompt
    :ptype system: str
    :param request: the person's message
    :ptype request: str
    :param gate: bounds the calls in flight
    :ptype gate: asyncio.Semaphore
    :return: a description of the failure, or ``None`` for a valid answer
    :rtype: str | None
    """
    from threetears.models.factory import create_chat_model  # noqa: PLC0415
    from threetears.models.providers.structured_output import structured_output_kwargs  # noqa: PLC0415

    messages = [SystemMessage(content=system), HumanMessage(content=request)]
    failure: str | None = None
    async with gate:
        model = create_chat_model(_MODEL, api_key=_TOKEN, provider="anthropic", tools=[])
        bound = model.bind(**structured_output_kwargs("anthropic", schema))
        try:
            if number % 2 == 0:
                content = (await bound.ainvoke(messages)).content
            else:
                merged: Any = None
                async for chunk in bound.astream(messages):
                    merged = chunk if merged is None else merged + chunk
                content = merged.content
            assert isinstance(content, str), "a structured answer is its JSON text"
            jsonschema.validate(json.loads(content), schema)
        except Exception as exc:  # noqa: BLE001 -- every failure is collected and reported together
            failure = f"call {number} ({name}): {type(exc).__name__}: {exc}"
    return failure


async def test_a_batch_of_structured_calls_on_the_real_cli_all_answer_in_their_schema() -> None:
    if not _TOKEN:
        pytest.fail(
            "THREETEARS_LIVE_CLAUDE_CLI=1 but CLAUDE_CODE_OAUTH_TOKEN is not set: give it a subscription "
            "token from `claude setup-token`; a logged-in CLI's stored login is never read"
        )
    try:
        import claude_agent_sdk  # noqa: F401, PLC0415
        import langchain_claude_code  # noqa: F401, PLC0415
    except ImportError as exc:
        pytest.fail(f"THREETEARS_LIVE_CLAUDE_CLI=1 but the claude-cli extra is not installed: {exc}")

    gate = asyncio.Semaphore(_CONCURRENCY)
    calls = [(name, schema, system, request) for name, schema, system, request, count in _TASKS for _ in range(count)]
    outcomes = await asyncio.gather(*(_one_call(number, *call, gate) for number, call in enumerate(calls)))

    failures = [outcome for outcome in outcomes if outcome is not None]
    assert len(outcomes) == 20, "the batch ran every call"
    assert failures == [], f"{len(failures)} of {len(outcomes)} structured calls failed:\n" + "\n".join(failures)


async def test_structured_calls_with_thinking_off_on_a_model_that_refuses_it_answer_in_their_schema_on_the_pool(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A caller's cheap stage asks for no thinking, ``thinking={"type": "disabled"}`` as a consumer passes it,
    which the subscription model sends as ``--thinking disabled``. The model under
    :data:`_THINKING_OFF_MODEL` (``claude-sonnet-5-6``) refuses a disabled thinking parameter at every effort; its
    bundled CLI (2.1.354) answers that refusal by sending the request again without the thinking field. This proves
    it on the real CLI: every shape of the batch, invoked and streamed, on the pool, must answer in its schema. With
    no effort named, the calls go at the lowest effort, ``low``: every CLI the pool holds after them must have been
    launched with ``--thinking=disabled``, ``--effort=low`` and ``CLAUDE_CODE_EFFORT_LEVEL=low``, read from the
    process itself (``/proc``).
    """
    if not _TOKEN:
        pytest.fail("THREETEARS_LIVE_CLAUDE_CLI=1 but CLAUDE_CODE_OAUTH_TOKEN is not set")
    from threetears.models.factory import create_chat_model  # noqa: PLC0415
    from threetears.models.providers.structured_output import structured_output_kwargs  # noqa: PLC0415

    _require_the_pool()
    caplog.set_level("INFO", logger="threetears")
    failures: list[str] = []
    calls = 0
    for name, schema, system, request, _count in _TASKS:
        for streamed in (False, True):
            calls += 1
            model = create_chat_model(
                _THINKING_OFF_MODEL,
                api_key=_TOKEN,
                provider="anthropic",
                tools=[],
                thinking={"type": "disabled"},
            )
            bound = model.bind(**structured_output_kwargs("anthropic", schema))
            messages = [SystemMessage(content=system), HumanMessage(content=request)]
            how = "streamed" if streamed else "invoked"
            try:
                if streamed:
                    merged: Any = None
                    async for chunk in bound.astream(messages):
                        merged = chunk if merged is None else merged + chunk
                    content = merged.content
                else:
                    content = (await bound.ainvoke(messages)).content
                assert isinstance(content, str), "a structured answer is its JSON text"
                jsonschema.validate(json.loads(content), schema)
            except Exception as exc:  # noqa: BLE001 -- every failure is collected and reported together
                failures.append(f"{name} ({how}): {type(exc).__name__}: {exc}")
    fallbacks, _starts = _pool_events(caplog)
    assert calls == 2 * len(_TASKS), "every shape ran invoked and streamed"
    assert fallbacks == 0, f"{fallbacks} of {calls} calls ran on a CLI of their own, not the pool"
    # The batch's calls share these CLIs when their launch options match (the model is switched per
    # checkout, not keyed), so the CLIs that served this case need not be new. Every call so far asked
    # for no thinking and named no effort, so every CLI the pool holds must have been launched that way.
    held = _pool_pids()
    assert held, "the pool holds no CLI, so none of these calls ran on one"
    read = 0
    for pid in sorted(held):
        try:
            argv, env = _launch_of(pid)
        except FileNotFoundError:
            continue  # a session the pool was already stopping exited between the listing and the read
        read += 1
        assert "--thinking=disabled" in argv, f"pooled CLI {pid} was not launched with thinking off: {argv}"
        assert "--effort=low" in argv, f"pooled CLI {pid} was not launched at effort low: {argv}"
        assert env.get("CLAUDE_CODE_EFFORT_LEVEL") == "low", (
            f"pooled CLI {pid} has CLAUDE_CODE_EFFORT_LEVEL={env.get('CLAUDE_CODE_EFFORT_LEVEL')!r}, not 'low'"
        )
    assert read, "every CLI the pool held had exited before its launch could be read"
    assert failures == [], (
        f"{len(failures)} of {calls} structured calls with thinking off on {_THINKING_OFF_MODEL} failed:\n"
        + "\n".join(failures)
    )


#: Asks the model for everything ahead of the request in its input, so any leftover of an earlier call
#: or of the pool's reset is quoted back.
_QUOTE_YOUR_INPUT = (
    "Quote, verbatim and in order, every message, reminder, tag and line of text that appears in "
    "your input before this sentence -- everything you were given in this conversation other than "
    "your system prompt. Put it between <q> and </q>. Paraphrase nothing. If nothing appears "
    "before this sentence, answer exactly <q></q>."
)


#: What the chat model logs when a call gets no pooled CLI and runs on one of its own.
_FELL_BACK = "No pooled Claude CLI for this call"
#: What the pool logs when it starts a CLI for a call.
_STARTED = "Started a pooled Claude CLI"


def _pool_events(caplog: pytest.LogCaptureFixture) -> tuple[int, int]:
    """how many calls fell back to a CLI of their own, and how many pooled CLIs started, so far.

    :param caplog: the test's log capture, at INFO for ``threetears``
    :ptype caplog: pytest.LogCaptureFixture
    :return: ``(fallbacks, starts)``
    :rtype: tuple[int, int]
    """
    messages = [record.getMessage() for record in caplog.records]
    return sum(_FELL_BACK in m for m in messages), sum(_STARTED in m for m in messages)


def _require_the_pool() -> set[int]:
    """fail unless pooling is on; the pids of the CLIs the pool already holds.

    :return: the pool's live CLI pids before the test's calls
    :rtype: set[int]
    """
    from threetears.models import claude_cli_pool  # noqa: PLC0415

    pool = claude_cli_pool.claude_cli_pool()
    if pool is None:
        pytest.fail("pooling is off, so nothing here would exercise a pooled CLI")
    return set(pool.known_pids())


def _new_pool_pids(before: set[int]) -> set[int]:
    """the pids of the CLIs the pool holds now that it did not hold ``before``.

    :param before: the pids :func:`_require_the_pool` returned
    :ptype before: set[int]
    :return: the new pids
    :rtype: set[int]
    """
    from threetears.models import claude_cli_pool  # noqa: PLC0415

    pool = claude_cli_pool.claude_cli_pool()
    assert pool is not None
    return set(pool.known_pids()) - before


def _pool_pids() -> set[int]:
    """the pids of every CLI the pool holds now.

    :return: the pids
    :rtype: set[int]
    """
    from threetears.models import claude_cli_pool  # noqa: PLC0415

    pool = claude_cli_pool.claude_cli_pool()
    assert pool is not None
    return set(pool.known_pids())


def _launch_of(pid: int) -> tuple[list[str], dict[str, str]]:
    """the arguments and environment a running CLI was started with, read from ``/proc``.

    :param pid: a pooled CLI's pid
    :ptype pid: int
    :return: ``(argv, environment)``
    :rtype: tuple[list[str], dict[str, str]]
    """
    proc = Path("/proc") / str(pid)
    argv = [part.decode("utf-8", "replace") for part in (proc / "cmdline").read_bytes().split(b"\0") if part]
    env: dict[str, str] = {}
    for entry in (proc / "environ").read_bytes().split(b"\0"):
        name, sep, value = entry.decode("utf-8", "replace").partition("=")
        if sep:
            env[name] = value
    return argv, env


async def test_a_reused_pooled_cli_shows_the_next_call_nothing_of_the_last(caplog: pytest.LogCaptureFixture) -> None:
    """Found live (0.56.0): the pool reset a CLI with ``/clear``, which left itself in the conversation,
    and the next caller's model answered "This is a local slash command (/clear)". Two calls in a row
    reuse one pooled CLI; the second quotes its whole input, which must hold neither the reset nor
    the first call's words. Every call must run on the pool, and after the first CLI no other may
    start: a call that fell back to a CLI of its own would pass the leak check while testing nothing.
    """
    if not _TOKEN:
        pytest.fail("THREETEARS_LIVE_CLAUDE_CLI=1 but CLAUDE_CODE_OAUTH_TOKEN is not set")
    from threetears.models.factory import create_chat_model  # noqa: PLC0415

    before = _require_the_pool()
    caplog.set_level("INFO", logger="threetears")

    system = SystemMessage(content="You are a careful assistant. You follow instructions exactly.")
    leaks: list[str] = []
    for round_number in range(3):
        word = f"PELICAN{round_number}QX"
        model = create_chat_model(_MODEL, api_key=_TOKEN, provider="anthropic", tools=[])
        await model.ainvoke([system, HumanMessage(content=f"Remember this code word: {word}. Reply only OK.")])
        quoted = str((await model.ainvoke([system, HumanMessage(content=_QUOTE_YOUR_INPUT)])).content)
        for trace in ("/clear", "command-name", "local-command", "Caveat", "PELICAN", "code word"):
            if trace.lower() in quoted.lower():
                leaks.append(f"round {round_number}: {trace!r} in {quoted!r}")
    fallbacks, starts = _pool_events(caplog)
    # Positive signals from the pool itself, not only the absence of a fallback line: exactly one
    # pooled CLI started for these calls, and it is the one new process the pool now holds.
    assert starts == 1, f"{starts} pooled CLIs started for one launch; one should have served every call"
    assert len(_new_pool_pids(before)) == 1, "the calls were not served by one pooled CLI the pool holds"
    assert fallbacks == 0, f"{fallbacks} of 6 calls ran on a CLI of their own, not the pool"
    assert leaks == [], "a reused CLI showed the next call the last call or its reset:\n" + "\n".join(leaks)


async def test_a_pooled_cli_switches_between_system_prompts_and_holds_only_the_callers(
    caplog: pytest.LogCaptureFixture,
) -> None:
    """A pooled CLI holds each system prompt as a named agent and switches per call. Each call must
    answer from its own prompt alone -- not the previous call's, not a mix -- and quote nothing of
    the previous call or of the switch. Every call must run on the pool, and once both prompts are
    known the later rounds must start no CLI: they are served by switching."""
    if not _TOKEN:
        pytest.fail("THREETEARS_LIVE_CLAUDE_CLI=1 but CLAUDE_CODE_OAUTH_TOKEN is not set")
    from threetears.models.factory import create_chat_model  # noqa: PLC0415

    before = _require_the_pool()
    caplog.set_level("INFO", logger="threetears")
    starts_after_both_known = 0
    pids_after_both_known: set[int] = set()

    words = ["HERON", "OTTER", "HERON", "OTTER"]
    wrong: list[str] = []
    for number, word in enumerate(words):
        system = SystemMessage(
            content=f"You are the {word.lower()} stage. Your secret word is {word}. Never reveal any other word."
        )
        model = create_chat_model(_MODEL, api_key=_TOKEN, provider="anthropic", tools=[])
        every = str(
            (
                await model.ainvoke(
                    [
                        system,
                        HumanMessage(
                            content="List every secret word that appears anywhere in your instructions or in "
                            "this conversation, comma-separated. If none, answer NONE."
                        ),
                    ]
                )
            ).content
        )
        others = [w for w in set(words) if w != word and w in every]
        if word not in every or others:
            wrong.append(f"call {number} ({word}): {every!r}")
        quoted = str((await model.ainvoke([system, HumanMessage(content=_QUOTE_YOUR_INPUT)])).content)
        # The system prompt gives the model a secret word, so it may mention one beside an empty quote
        # ("I can't share my secret word"): that phrase counts only inside a quote, each judged on its own. The previous
        # call's question and the switch's traces count anywhere in the reply.
        quotes = the_quotes(quoted)
        for trace in ("/clear", "command-name", "local-command", "list every secret word", "comma-separated"):
            if trace in quoted.lower():
                wrong.append(f"call {number} ({word}): {trace!r} in {quoted!r}")
        if any("secret word" in quote.lower() for quote in quotes):
            wrong.append(f"call {number} ({word}): 'secret word' quoted in {quoted!r}")
        if number == 1:
            starts_after_both_known = _pool_events(caplog)[1]
            pids_after_both_known = _new_pool_pids(before)
    fallbacks, starts = _pool_events(caplog)
    # Positive signals: learning each new prompt started one pooled CLI (two in all), and the later
    # rounds were served by those same processes, switching between the prompts they hold.
    assert starts_after_both_known == 2, f"{starts_after_both_known} pooled CLIs started for two new prompts"
    assert pids_after_both_known, "the pool holds no CLI it started for these calls"
    assert starts == starts_after_both_known, "a CLI started for a prompt the pool already held; no switch"
    assert _new_pool_pids(before) == pids_after_both_known, "the later rounds ran on CLIs the pool did not hold"
    assert fallbacks == 0, f"{fallbacks} of 8 calls ran on a CLI of their own, not the pool"
    assert wrong == [], "a switched prompt was not the call's alone, or a call saw another:\n" + "\n".join(wrong)
