"""Bulk-register product model rows in the shared capabilities registry.

Every product that talks to LLMs stores its own per-row model metadata
somewhere -- one product has the ``models`` table, another has its
own equivalent, the agent products will too.  All of them want the
same downstream observability: cost-per-call recorded on
``threetears_llm_cost_usd_total``, latency histogram on
``threetears_llm_latency_seconds``, ``llm.usage`` OTel spans tagged
with ``llm.tier``.  All of those flows depend on
:class:`threetears.models.capabilities.ModelCapabilities` being
registered for the model_name the factory is invoked with.

This module lets every product feed its rows into the registry with a
single call instead of each one writing its own dict-to-Pydantic
conversion.  Stable kwarg shape across products -- pre-existing
callers (the per-provider ``register_capabilities_batch()`` calls done at
import time by the LangChain provider modules) keep working
unchanged.

Typical usage from a FastAPI lifespan startup::

    from threetears.models.registry_loader import register_model_capabilities_bulk

    rows = await pool.fetch(
        '''
        SELECT m.name_api AS model_name,
               p.name AS provider_name,
               m.cost_per_1m_prompt_tokens AS cost_per_1m_input_tokens,
               m.cost_per_1m_completion_tokens AS cost_per_1m_output_tokens,
               m.context_window_tokens AS context_window,
               m.supports_streaming, m.supports_vision
          FROM models m
          JOIN providers p ON m.provider_id = p.provider_id
        '''
    )
    register_model_capabilities_bulk(dict(r) for r in rows)

The registry is process-local and refreshed only at startup (or on an
explicit re-call); admin edits to per-row costs require a process
restart to take effect on cost accounting.  Hot-reload-on-admin-edit
is filed as a follow-up.
"""

from __future__ import annotations

from decimal import Decimal
from typing import Any, Iterable, Mapping

from threetears.models.capabilities import (
    ModelCapabilities,
    register_capabilities_batch,
)
from threetears.models.enums import ModelStatus, ModelTier, ModelType

__all__ = [
    "register_model_capabilities_bulk",
]


_PER_MILLION = Decimal(1_000_000)


def _first_present(row: Mapping[str, Any], *keys: str) -> Any:
    """return the first key PRESENT and non-None, in the order given.

    Not ``a or b``. A cost of ``Decimal("0")`` and a ``context_window`` of ``0``
    are falsy but entirely real, and the ``or`` form silently discarded them:
    it fell through to the alternate column name, found nothing, and produced
    ``None``. Every EMBEDDING model tripped it, because an embedding has no
    output tokens and therefore a genuinely zero output cost -- so the registry
    recorded no output price, the cost calculator took its "capability row
    missing cost rates" branch, and the call was priced at nothing while the
    admin-entered price sat unread in the product's own table.

    Absent stays absent: a key that is missing from every alternative returns
    ``None``, because inventing a zero would be a fabricated price rather than
    a recovered one.

    :param row: the source row
    :ptype row: Mapping[str, Any]
    :param keys: candidate column names, most-canonical first
    :ptype keys: str
    :return: the first non-None value, or None when no candidate is present
    :rtype: Any
    """
    result: Any = None
    for key in keys:
        value = row.get(key)
        if value is not None:
            result = value
            break
    return result


def _per_token(per_million: Any) -> Decimal | None:
    """convert a per-1M-tokens cost (admin-friendly) to per-token Decimal.

    accepts ``None`` / numeric / numeric-string / ``Decimal`` inputs
    so callers can pass straight asyncpg row values without coercion.
    returns ``None`` for absent data so the registry's
    ``cost_per_input_token`` / ``cost_per_output_token`` fields stay
    ``None`` and the UsageTrackingCallback skips the cost increment
    rather than recording a zero (which would dilute averages).

    :param per_million: cost per 1M tokens in USD
    :ptype per_million: Any
    :return: cost per token as Decimal, or ``None``
    :rtype: Decimal | None
    """
    if per_million is None:
        return None
    if isinstance(per_million, Decimal):
        result = per_million / _PER_MILLION
    else:
        # str() round-trip avoids float-induced precision drift on
        # asyncpg numeric values that arrive as Python float on some
        # codecs.
        result = Decimal(str(per_million)) / _PER_MILLION
    return result


def _resolve_enum(value: Any, enum_cls: Any, default: Any) -> Any:
    """coerce a row value to an enum member, with a default fallback.

    accepts: ``None`` (returns default), already-an-enum-instance
    (returns as-is), string (looks up by value).  Unknown strings
    fall back to the default rather than raising so a single
    bad row never blocks startup.

    :param value: row value (enum, string, or None)
    :ptype value: Any
    :param enum_cls: target enum class
    :ptype enum_cls: Any
    :param default: fallback value
    :ptype default: Any
    :return: enum member
    :rtype: Any
    """
    if value is None:
        return default
    if isinstance(value, enum_cls):
        return value
    try:
        return enum_cls(value)
    except ValueError, KeyError:
        return default


def register_model_capabilities_bulk(
    rows: Iterable[Mapping[str, Any]],
    *,
    default_model_type: ModelType = ModelType.CHAT,
    default_model_tier: ModelTier = ModelTier.MEDIUM,
    default_model_status: ModelStatus = ModelStatus.ACTIVE,
) -> int:
    """register every row in the shared 3tears capabilities registry.

    Each row is a mapping with a flexible set of keys; the loader
    accepts both the legacy column names (``cost_per_1m_prompt_tokens``,
    ``context_window_tokens``) and the canonical 3tears names
    (``cost_per_1m_input_tokens``, ``context_window``).  Either set
    works; the loader picks whichever is present.

    Required:
      - ``model_name`` (or ``name_api`` or ``model_id``) -- the
        registry key.  This must match what callers pass to
        :func:`threetears.models.create_chat_model`.

    Common optional keys:
      - ``provider_name``
      - ``cost_per_1m_input_tokens`` / ``cost_per_1m_prompt_tokens``
      - ``cost_per_1m_output_tokens`` /
        ``cost_per_1m_completion_tokens``
      - ``context_window`` / ``context_window_tokens``
      - ``supports_streaming``
      - ``supports_tools``
      - ``supports_vision``
      - ``accepts_temperature``, ``reasoning_efforts`` (a list of effort
        words; ``[]`` = no effort parameter), ``reasoning_budget``,
        ``adaptive_reasoning``, ``reasoning_disable``, ``structured_output``
        -- the request settings the model accepts, tri-state like the
        other flags (absent or NULL = not declared), recorded as metadata: a
        row registered here is a static entry, and no request reads a static
        entry's request fields (``threetears.models.request_facts``); to change
        what a request sends, register them as a capability override. see
        :class:`~threetears.models.capabilities.ModelCapabilities` for each
      - ``model_type`` (defaults to CHAT)
      - ``model_tier`` (defaults to STANDARD)
      - ``model_status`` (defaults to ACTIVE)

    Rows missing the model-name key are silently skipped (so a NULL
    column doesn't blow up startup); the count returned reflects
    only successfully registered rows.

    :param rows: iterable of row dicts
    :ptype rows: Iterable[Mapping[str, Any]]
    :param default_model_type: applied when the row omits ``model_type``
    :ptype default_model_type: ModelType
    :param default_model_tier: applied when the row omits ``model_tier``
    :ptype default_model_tier: ModelTier
    :param default_model_status: applied when the row omits ``model_status``
    :ptype default_model_status: ModelStatus
    :return: count of rows registered
    :rtype: int
    """
    # gathered here and registered as one batch at the end: one registry copy a row made a catalogue's load
    # quadratic in its size (see register_capabilities_batch). in ``finally``, so the rows before one that raises
    # still register, as they did one at a time. function-local, never shared.
    gathered: dict[str, ModelCapabilities] = {}
    count = 0
    try:
        for row in rows:
            count += _gather_row(row, gathered, default_model_type, default_model_tier, default_model_status)
    finally:
        register_capabilities_batch(gathered)
    return count


def _gather_row(
    row: Mapping[str, Any],
    gathered: dict[str, ModelCapabilities],
    default_model_type: ModelType,
    default_model_tier: ModelTier,
    default_model_status: ModelStatus,
) -> int:
    """build one row's capabilities into ``gathered`` (the caller's function-local batch).

    :param row: the row (see :func:`register_model_capabilities_bulk` for its keys)
    :ptype row: Mapping[str, Any]
    :param gathered: the batch being built, keyed by model name; a later row for the same name wins
    :ptype gathered: dict[str, ModelCapabilities]
    :param default_model_type: applied when the row omits ``model_type``
    :ptype default_model_type: ModelType
    :param default_model_tier: applied when the row omits ``model_tier``
    :ptype default_model_tier: ModelTier
    :param default_model_status: applied when the row omits ``model_status``
    :ptype default_model_status: ModelStatus
    :return: 1 when the row was gathered, 0 when it names no model
    :rtype: int
    """
    # Resolve canonical model name -- the registry key.  Try the
    # legacy column name first, then alternates, so the same
    # helper works for every product without a
    # per-product adapter.
    name_value = row.get("model_name") or row.get("name_api") or row.get("model_id")
    if not name_value:
        return 0
    model_name = str(name_value)

    caps = ModelCapabilities(
        model_name=model_name,
        model_type=_resolve_enum(
            row.get("model_type"),
            ModelType,
            default_model_type,
        ),
        model_tier=_resolve_enum(
            row.get("model_tier"),
            ModelTier,
            default_model_tier,
        ),
        model_status=_resolve_enum(
            row.get("model_status"),
            ModelStatus,
            default_model_status,
        ),
        provider_name=row.get("provider_name"),
        context_window=_first_present(row, "context_window", "context_window_tokens"),
        max_output_tokens=row.get("max_output_tokens"),
        supports_streaming=row.get("supports_streaming"),
        supports_tools=row.get("supports_tools"),
        supports_vision=row.get("supports_vision"),
        accepts_temperature=row.get("accepts_temperature"),
        reasoning_efforts=row.get("reasoning_efforts"),
        reasoning_budget=row.get("reasoning_budget"),
        adaptive_reasoning=row.get("adaptive_reasoning"),
        reasoning_disable=row.get("reasoning_disable"),
        structured_output=row.get("structured_output"),
        cost_per_input_token=_per_token(
            _first_present(row, "cost_per_1m_input_tokens", "cost_per_1m_prompt_tokens"),
        ),
        cost_per_output_token=_per_token(
            _first_present(row, "cost_per_1m_output_tokens", "cost_per_1m_completion_tokens"),
        ),
        cost_per_cache_read_token=_per_token(row.get("cost_per_1m_cache_read_tokens")),
        cost_per_cache_write_token=_per_token(row.get("cost_per_1m_cache_write_tokens")),
    )
    gathered[model_name] = caps
    return 1
