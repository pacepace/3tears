"""The process's request facts, per (provider, model): what its refusals taught, between what was declared of it.

:func:`request_facts` is the one read of what is known of a model before a request is built. It composes three
layers, highest first:

* a deployment's own override of the model (a host that sets one has a reason the provider does not know);
* what the provider's refusals taught this process (:func:`shared_learned_settings`, one store that every chat model
  the family builds teaches and reads);
* what the provider published of the model, and what the family registers of it statically.

The two declared layers come from the source a package registers (:func:`set_declared_facts_source`):
``threetears.models`` registers its capability registry and the provider catalogues it reads, on import. With no
source registered, only the learned layer answers. Nothing here names a model.

**A learned fact lasts for the process.** Nothing expires it: a host that knows a provider changed a model clears
what was learned of it with ``shared_learned_settings().forget(provider, model)``, and the next request is sent as
asked again.
"""

from __future__ import annotations

import threading
from collections.abc import Callable, Mapping
from dataclasses import dataclass, field
from typing import Final
from urllib.parse import urlsplit

from threetears.interfaces.negotiation.loop import LearnedSettings
from threetears.interfaces.negotiation.settings import SettingFacts

__all__ = [
    "DeclaredFacts",
    "declared_facts",
    "endpoint_provider",
    "request_facts",
    "set_declared_facts_source",
    "shared_learned_settings",
]


@dataclass(frozen=True, slots=True)
class DeclaredFacts:
    """What was declared of one model before any request: by a deployment, and by the provider.

    :ivar override: A deployment's override, which wins over what was learned.
    :ivar published: What the provider published, and what the family registers statically, below what was learned.
    """

    override: SettingFacts = field(default_factory=SettingFacts)
    published: SettingFacts = field(default_factory=SettingFacts)


#: What a source answers for (provider, model).
type DeclaredFactsSource = Callable[[str, str], DeclaredFacts]


def _nothing_declared(provider: str, model: str) -> DeclaredFacts:
    """The source before a package registers one: nothing declared of any model."""
    del provider, model
    return DeclaredFacts()


_SHARED = LearnedSettings(
    client="threetears.negotiation",
    declared_by="published",
    contradiction="a published fact the provider's own answer contradicts",
)

_LOCK = threading.Lock()
#: The registered source, rebound whole under the lock.
_SOURCE: DeclaredFactsSource = _nothing_declared


#: Each provider's own API host, whose models are kept under the provider's plain name.
_HOMES: Final[Mapping[str, str]] = {"anthropic": "api.anthropic.com", "openai": "api.openai.com"}


def endpoint_provider(provider: str, url: str | None) -> str:
    """The key an endpoint's facts are kept under: ``provider`` on the provider's own API (or with no URL, the SDK's
    default), else ``<provider>@<host>``, so a gateway's refusals never rewrite what is sent to the provider, nor the
    reverse, and what a provider publishes applies to its own API only.

    :param provider: The provider (``anthropic``, ``openai``; any other is keyed by host whenever a URL is given).
    :ptype provider: str
    :param url: The endpoint's base URL or a request's URL, or ``None``.
    :ptype url: str | None
    :return: The key.
    :rtype: str
    """
    host = urlsplit(url).hostname if url else None
    return provider if host in (None, _HOMES.get(provider)) else f"{provider}@{host}"


def shared_learned_settings() -> LearnedSettings:
    """The process's one store of learned request facts, shared by every chat model the family builds.

    :return: The store.
    :rtype: LearnedSettings
    """
    return _SHARED


def set_declared_facts_source(source: DeclaredFactsSource) -> DeclaredFactsSource:
    """Make ``source`` the answer to what was declared of a model, and hand back the one it replaces, so a host can
    put its own declarations over the family's (answer from its own, then from the one handed back) or restore it.

    :param source: Given a provider key and a model id, what a deployment overrides and what the provider published.
    :ptype source: DeclaredFactsSource
    :return: The source it replaces.
    :rtype: DeclaredFactsSource
    """
    global _SOURCE
    with _LOCK:
        replaced = _SOURCE
        _SOURCE = source
    return replaced


def declared_facts(provider: str, model: str) -> DeclaredFacts:
    """What was declared of ``model`` on ``provider``, by the registered source.

    :param provider: The provider key (``anthropic``, ``openai``, ``openrouter``, or ``<provider>@<host>`` for another
        endpoint of that shape).
    :ptype provider: str
    :param model: The model id.
    :ptype model: str
    :return: The override and the published facts.
    :rtype: DeclaredFacts
    """
    with _LOCK:
        source = _SOURCE
    return source(provider, model)


def request_facts(provider: str, model: str) -> SettingFacts:
    """What is known of ``model`` on ``provider``: a deployment's override, over what refusals taught this process,
    over what was published.

    :param provider: The provider key.
    :ptype provider: str
    :param model: The model id.
    :ptype model: str
    :return: The facts; a forced tool call is possible unless ``forced_tool_choice`` is ``False``.
    :rtype: SettingFacts
    """
    declared = declared_facts(provider, model)
    return declared.override.over(_SHARED.facts(provider, model)).over(declared.published)
