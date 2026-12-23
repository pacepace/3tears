"""What a router's catalogue says of a model's request settings: only what no endpoint of it takes.

OpenRouter's models endpoint (``GET /api/v1/models``) lists, per model, the ``supported_parameters`` its endpoints
take. The list is a union: a parameter is listed when SOME endpoint serving the model takes it, never that ONE
endpoint takes every listed parameter together, so it cannot say a request carrying several of them will be placed
under ``require_parameters``, and it cannot rule a temperature out of a 404 "no endpoint" answer. What it can say is
the opposite: a parameter it does not list, no endpoint takes. :func:`facts_from_router_catalogue` reads exactly that,
as the facts :func:`~threetears.interfaces.negotiation.closest_settings` uses to not send such a parameter at all.
"""

from __future__ import annotations

from collections.abc import Collection
from typing import Final

from threetears.interfaces.negotiation.settings import SettingFacts

__all__ = ["facts_from_router_catalogue"]

#: The sampling parameters a router's catalogue lists by name, each one a request may carry and leave out: one the
#: model's row does not list is a parameter no endpoint takes, sent without.
_SAMPLING_PARAMETERS: Final = frozenset(
    {
        "top_p",
        "top_k",
        "top_a",
        "min_p",
        "presence_penalty",
        "frequency_penalty",
        "repetition_penalty",
        "seed",
        "logit_bias",
        "logprobs",
        "top_logprobs",
    }
)


def facts_from_router_catalogue(supported_parameters: Collection[str] | None) -> SettingFacts:
    """The facts a router's catalogue row states of a model: each parameter it does not list, as not taken.

    Only the negative facts: a listed parameter is left unknown (sent as asked, for a refusal to teach otherwise),
    because a parameter SOME endpoint takes may still be one no endpoint takes beside the request's others. A
    temperature not listed is not sent; ``reasoning`` not listed, no effort word and no budget; ``structured_outputs``
    not listed, no strict schema (the request then goes unenforced); ``tool_choice`` not listed, no forced tool call;
    a sampling parameter (``top_p``, ``top_k``, ``seed`` and the rest) not listed, a refused parameter. A caller passes
    these as ``declared`` to
    :func:`~threetears.interfaces.negotiation.negotiate`, under its own registry's facts (:meth:`SettingFacts.over`).

    When the catalogue is read is the caller's choice, and the family's two readers choose differently: the evals
    client reads it once per ``Catalogue`` and keeps those rows for the catalogue's life, while
    ``threetears.models.load_published_request_facts("openrouter")`` reads it when the host calls it (at startup and
    daily) into the process's published layer, which every call reads afresh (a chat model through
    :func:`~threetears.interfaces.negotiation.request_facts`, the evals client through
    :func:`~threetears.interfaces.negotiation.declared_facts` in the same order). So a refresh applies from the next
    call, and each completion records the settings it sent.

    :param supported_parameters: The model's ``supported_parameters`` as the catalogue lists them, or ``None`` when the
        catalogue was not read, does not list the model, or lists it without them.
    :ptype supported_parameters: Collection[str] | None
    :return: The facts: every one unknown for ``None``.
    :rtype: SettingFacts
    """
    if supported_parameters is None:
        return SettingFacts()
    listed = frozenset(supported_parameters)
    return SettingFacts(
        accepts_temperature=None if "temperature" in listed else False,
        reasoning_efforts=None if "reasoning" in listed else (),
        reasoning_budget=None if "reasoning" in listed else False,
        structured_output=None if "structured_outputs" in listed else False,
        forced_tool_choice=None if "tool_choice" in listed else False,
        refused_parameters=_SAMPLING_PARAMETERS - listed,
    )
