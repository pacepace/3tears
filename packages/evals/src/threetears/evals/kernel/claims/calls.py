"""One model call of a claims step: sent, billed, recorded and, where its reply was cut short, refused.

The extraction, the verify steps and the web check each ask a model in their own words, and every call of all three is
kept the same way, so it is written once here (:func:`recorded_reply`): how a claim call is billed cannot differ by
the step that made it. So are the two pieces of wording the steps share: why a reply could not be read
(:func:`unreadable_reason`), and where a host's guidance stands in a prompt (:func:`guided`). What a step says when it
fails, and the failure step it records, stay the step's own, and it hands them in.

Engine-internal: the claims steps call it, and nothing here is exported.
"""

from __future__ import annotations

from typing import Any, Final, Literal

from pydantic import ValidationError

from threetears.evals.kernel.claims.call_sink import ClaimCallSink
from threetears.evals.kernel.claims.failures import ClaimGradingFailed
from threetears.evals.kernel.provider import describe_incomplete_completion
from threetears.evals.kernel.usage_capture import RoleUsageLedger
from threetears.evals.schema.completion import (
    CompletionClient,
    CompletionProtocolDefect,
    CompletionResult,
    sent_settings_of,
)
from threetears.evals.schema.models import MODEL_DEFAULT_TEMPERATURE, ClaimCall, ClaimStep, KnownClaimFailureStep

#: What a claim call was asked, as its record names it.
type ClaimCallRole = Literal["extract", "truth", "ground", "repair", "web"]

#: A reply that is not the shape its response format states, as the model is told. The verify and web steps' definitions
#: read it, so a change to it moves their criteria's fingerprints.
SHAPE_FAULT: Final = "it is not the shape the response format states ({problems})"


async def recorded_reply(
    client: CompletionClient,
    *,
    role: ClaimCallRole,
    step: ClaimStep,
    system: str,
    user: str,
    response_format: dict[str, Any],
    ledger: RoleUsageLedger,
    calls: list[ClaimCall],
    sink: ClaimCallSink | None,
    reason: str | None,
    named: str,
    failure_step: KnownClaimFailureStep | None,
) -> tuple[str, int]:
    """One call's finished reply, and its place among ``calls``.

    The reply is billed first, then recorded, then written to the sink, and only then refused if it was cut short: a
    reply was paid for whether or not a grade can record it or a step can use it.

    :param client: The judge's client.
    :param role: What the call is asked, as its record names it.
    :param step: The step that asks it, as the sink records it.
    :param system: The system prompt.
    :param user: The user message.
    :param response_format: The strict directive the reply is asked for in.
    :param ledger: The cell's ``judge`` ledger, which bills it.
    :param calls: The calls the grade keeps, which it is added to.
    :param sink: Where it is also written as it returns; None writes none.
    :param reason: The failure the call names to the model, for a call that asks again; None for a first ask.
    :param named: The reply as the step's failure names it ("the claim extractor's reply").
    :param failure_step: The failure step a reply cut short is recorded under; None where the step's failure is never
        the criterion's.
    :return: The reply's text, and its place.
    :raises ClaimGradingFailed: The reply was cut short.
    :raises CompletionProtocolDefect: The completion breaks the protocol, so no grade could record it.
    """
    completion = await client.generate(system=system, user=user, response_format=response_format)
    ledger.add_llm_result(completion)
    call = _claim_call(role, completion)
    calls.append(call)
    if sink is not None:
        sink.write(call, step=step, reason=reason)
    cut_short = describe_incomplete_completion(completion)
    if cut_short is not None:
        raise ClaimGradingFailed(f"{named} was cut short: {cut_short}", loss="cut_short", step=failure_step)
    return completion.content, len(calls) - 1


def _claim_call(role: ClaimCallRole, completion: CompletionResult) -> ClaimCall:
    """One completion as a claim grade records its call: the role, and the judge's identity as the reply reported it.

    :param role: What the call was asked.
    :param completion: The completion.
    :return: The call.
    :raises CompletionProtocolDefect: The completion carries no ``temperature``, or a ``sent_settings`` of the wrong
        type.
    """
    try:
        sent = completion.temperature
    except AttributeError as missing:
        raise CompletionProtocolDefect(
            completion, "temperature", "a claim's grade records the temperature each call was sent at"
        ) from missing
    return ClaimCall(
        role=role,
        served_model=getattr(completion, "served_model", None) or None,
        judge_temperature=MODEL_DEFAULT_TEMPERATURE if sent is None else float(sent),
        judge_sent_settings=sent_settings_of(completion),
    )


def unreadable_reason(refused: ValueError) -> str:
    """Why a reply could not be read, in a line a model can act on: at most five of its shape's problems.

    :param refused: What reading it raised.
    :return: The line.
    """
    if isinstance(refused, ValidationError):
        problems = "; ".join(
            f"{'/'.join(str(part) for part in error['loc']) or 'the reply'}: {error['msg']}"
            for error in refused.errors()[:5]
        )
        return SHAPE_FAULT.format(problems=problems)
    return str(refused)


def guided(prompt: str, *, heading: str, guidance: str) -> str:
    """A system prompt with the host's guidance after it, or as it is where the guidance is blank.

    :param prompt: The step's prompt.
    :param heading: The step's own heading over the guidance.
    :param guidance: The host's notes.
    :return: The prompt to send.
    """
    notes = guidance.strip()
    return prompt + heading + notes if notes else prompt


__all__: list[str] = []
