"""The process's request facts: what each provider publishes of a model, and what its refusals taught, by (provider,
model).

Two layers, one key. The published layer holds what a provider's own catalogue says (Anthropic's Models API, a
router's model list), written by whoever reads that catalogue (:func:`publish_request_facts`); the learned layer is
one :class:`~threetears.interfaces.negotiation.LearnedSettings` for the whole process
(:func:`shared_learned_settings`), which every chat model the family builds teaches and reads. :func:`request_facts`
reads both, learned over published, so a caller can ask before it builds a request whether, say, a forced tool call
is possible. Nothing here names a model: every fact comes from a provider.
"""

from __future__ import annotations

import threading
from collections.abc import Mapping
from types import MappingProxyType

from threetears.interfaces.negotiation.loop import LearnedSettings
from threetears.interfaces.negotiation.settings import SettingFacts

__all__ = ["publish_request_facts", "published_request_facts", "request_facts", "shared_learned_settings"]

_SHARED = LearnedSettings(
    client="threetears.negotiation",
    declared_by="published",
    contradiction="a published fact the provider's own answer contradicts",
)

_LOCK = threading.Lock()
#: (provider, model) -> the facts its provider published (a read-only map replaced whole under the lock).
_PUBLISHED: Mapping[tuple[str, str], SettingFacts] = MappingProxyType({})


def shared_learned_settings() -> LearnedSettings:
    """The process's one store of learned request facts, shared by every chat model the family builds.

    :return: The store.
    :rtype: LearnedSettings
    """
    return _SHARED


def publish_request_facts(provider: str, model: str, facts: SettingFacts) -> None:
    """Record what ``provider`` publishes of ``model``, replacing what it published before (a fresh read is the whole
    current answer).

    :param provider: The provider, as the family names it (``anthropic``, ``openai``, ``openrouter``).
    :ptype provider: str
    :param model: The model id, as the provider names it.
    :ptype model: str
    :param facts: The published facts; an unknown one stays unknown.
    :ptype facts: SettingFacts
    """
    global _PUBLISHED
    with _LOCK:
        _PUBLISHED = MappingProxyType({**_PUBLISHED, (provider, model): facts})


def published_request_facts(provider: str, model: str) -> SettingFacts:
    """What ``provider`` published of ``model``; every fact unknown when nothing was published.

    :param provider: The provider.
    :ptype provider: str
    :param model: The model id.
    :ptype model: str
    :return: The published facts.
    :rtype: SettingFacts
    """
    with _LOCK:
        return _PUBLISHED.get((provider, model), SettingFacts())


def request_facts(provider: str, model: str) -> SettingFacts:
    """What is known of ``model`` on ``provider``: what its refusals taught this process, over what was published.

    :param provider: The provider.
    :ptype provider: str
    :param model: The model id.
    :ptype model: str
    :return: The facts; a forced tool call is possible unless ``forced_tool_choice`` is ``False``.
    :rtype: SettingFacts
    """
    return _SHARED.facts(provider, model).over(published_request_facts(provider, model))
