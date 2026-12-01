"""registry configuration sourced from environment variables.

single source of truth for all registry timeout defaults.
components read from this config rather than hardcoding values.

hierarchy: env var -> platform default (120s for tool calls).
"""

from __future__ import annotations

import math
import os

from threetears.nats.tool_events import TOOL_EVENTS_MAX_BYTES, TOOL_EVENTS_RETENTION_SECONDS
from threetears.observe import get_logger

__all__ = [
    "PLATFORM_DEFAULT_CALL_TIMEOUT",
    "get_call_timeout",
    "get_definition_ttl",
    "get_heartbeat_check_interval",
    "get_heartbeat_max_misses",
    "get_heartbeat_timeout",
    "get_identity_signing_key_ref",
    "get_jwks_request_timeout",
    "get_mcp_timeout",
    "get_delegated_token_signing_key_ref",
    "get_proxy_assertion_signing_key_ref",
    "get_nats_proxy_timeout_ms",
    "get_probe_timeout",
    "get_tool_events_max_age",
    "get_tool_events_max_bytes",
]

log = get_logger(__name__)

#: platform default for the tool call forward budget (seconds). PUBLIC because a
#: caller's own deadline has to sit ABOVE this budget so a slow tool comes back as
#: the registry's typed timeout rather than the caller's transport fault, and a
#: caller that restates the number is a caller that drifts.
PLATFORM_DEFAULT_CALL_TIMEOUT = 120.0
# platform default for heartbeat liveness timeout (seconds)
_PLATFORM_DEFAULT_HEARTBEAT_TIMEOUT = 45.0
# platform default for heartbeat check sweep interval (seconds)
_PLATFORM_DEFAULT_HEARTBEAT_CHECK_INTERVAL = 5.0
# platform default for the number of CONSECUTIVE missed sweeps a pod
# tolerates before its endpoints are fully evicted from the catalog. a
# value of 1 restores immediate eviction on the first miss; the default
# of 3 gives a transient blip (a slow sweep, a brief GC pause, a network
# hiccup) room to recover before the pod is torn out of the catalog.
_PLATFORM_DEFAULT_HEARTBEAT_MAX_MISSES = 3
# platform default for tool pod reachability probe timeout (seconds)
_PLATFORM_DEFAULT_PROBE_TIMEOUT = 3.0
# platform default for the Hub JWKS fetch request/reply timeout (seconds)
_PLATFORM_DEFAULT_JWKS_REQUEST_TIMEOUT = 5.0
# platform default for how long one pod's announced tool definition stays live without being
# re-announced (seconds). three ToolServer heartbeats at the 15s default: one lost manifest does
# not drop a copy, and a replica that stopped announcing a definition mid-rollout stops being
# shown within a minute.
_PLATFORM_DEFAULT_DEFINITION_TTL = 45.0


def get_call_timeout() -> float:
    """read tool call timeout from environment or return platform default.

    env var: THREETEARS_REGISTRY_CALL_TIMEOUT

    :return: call timeout in seconds
    :rtype: float
    """
    raw = os.environ.get("THREETEARS_REGISTRY_CALL_TIMEOUT")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            log.warning(
                "invalid THREETEARS_REGISTRY_CALL_TIMEOUT=%r, using default %.1f",
                raw,
                PLATFORM_DEFAULT_CALL_TIMEOUT,
            )
    return PLATFORM_DEFAULT_CALL_TIMEOUT


def get_heartbeat_timeout() -> float:
    """read heartbeat liveness timeout from environment or return platform default.

    env var: THREETEARS_REGISTRY_HEARTBEAT_TIMEOUT

    :return: heartbeat timeout in seconds
    :rtype: float
    """
    raw = os.environ.get("THREETEARS_REGISTRY_HEARTBEAT_TIMEOUT")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            log.warning(
                "invalid THREETEARS_REGISTRY_HEARTBEAT_TIMEOUT=%r, using default %.1f",
                raw,
                _PLATFORM_DEFAULT_HEARTBEAT_TIMEOUT,
            )
    return _PLATFORM_DEFAULT_HEARTBEAT_TIMEOUT


def get_heartbeat_check_interval() -> float:
    """read heartbeat check interval from environment or return platform default.

    env var: THREETEARS_REGISTRY_HEARTBEAT_CHECK_INTERVAL

    :return: check interval in seconds
    :rtype: float
    """
    raw = os.environ.get("THREETEARS_REGISTRY_HEARTBEAT_CHECK_INTERVAL")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            log.warning(
                "invalid THREETEARS_REGISTRY_HEARTBEAT_CHECK_INTERVAL=%r, using default %.1f",
                raw,
                _PLATFORM_DEFAULT_HEARTBEAT_CHECK_INTERVAL,
            )
    return _PLATFORM_DEFAULT_HEARTBEAT_CHECK_INTERVAL


def get_heartbeat_max_misses() -> int:
    """read heartbeat max consecutive misses from environment or return platform default.

    env var: THREETEARS_REGISTRY_HEARTBEAT_MAX_MISSES

    a pod's endpoints are quarantined (marked unavailable, kept in the
    catalog) on each missed sweep and only fully deregistered once its
    consecutive-miss count reaches this threshold, so a transient miss
    recovers on the next heartbeat instead of forcing re-registration.
    values below 1 are clamped to 1 (evict on the first miss).

    :return: max consecutive missed sweeps before full eviction
    :rtype: int
    """
    raw = os.environ.get("THREETEARS_REGISTRY_HEARTBEAT_MAX_MISSES")
    result = _PLATFORM_DEFAULT_HEARTBEAT_MAX_MISSES
    if raw is not None:
        try:
            result = int(raw)
        except ValueError:
            log.warning(
                "invalid THREETEARS_REGISTRY_HEARTBEAT_MAX_MISSES=%r, using default %d",
                raw,
                _PLATFORM_DEFAULT_HEARTBEAT_MAX_MISSES,
            )
    if result < 1:
        result = 1
    return result


def get_probe_timeout() -> float:
    """read tool pod reachability probe timeout from environment or return platform default.

    env var: THREETEARS_REGISTRY_PROBE_TIMEOUT

    :return: probe timeout in seconds
    :rtype: float
    """
    raw = os.environ.get("THREETEARS_REGISTRY_PROBE_TIMEOUT")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            log.warning(
                "invalid THREETEARS_REGISTRY_PROBE_TIMEOUT=%r, using default %.1f",
                raw,
                _PLATFORM_DEFAULT_PROBE_TIMEOUT,
            )
    return _PLATFORM_DEFAULT_PROBE_TIMEOUT


def get_tool_events_max_age() -> float:
    """read how long the tool-events stream keeps a tool pod's event, from environment or the platform default.

    env var: THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE (seconds). An event older than this is discarded whether or
    not its consumer read it, so it bounds how long a consumer may be away and still catch up. The registry
    re-declares the stream with this value at every start, so a changed value updates the live stream in place.

    :return: the stream's max age in seconds; the default (seven days) when unset, or not a finite positive number
    :rtype: float
    """
    raw = os.environ.get("THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE")
    if raw is not None:
        try:
            value = float(raw)
        except ValueError:
            value = 0.0
        if math.isfinite(value) and value > 0:
            return value
        log.warning(
            "invalid THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE=%r (not a finite positive number of seconds), "
            "using default %.1f",
            raw,
            TOOL_EVENTS_RETENTION_SECONDS,
        )
    return TOOL_EVENTS_RETENTION_SECONDS


def get_tool_events_max_bytes() -> int:
    """read the most bytes the tool-events stream holds, from environment or the platform default.

    env var: THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES. Past it the oldest event is discarded, read or not. The
    stream is on memory storage and reserves this on every server holding it, so it is a bound on the cluster's
    memory store as well as on the events kept.

    :return: the bound in bytes; the default (128 MiB) when unset, or not a positive integer
    :rtype: int
    """
    raw = os.environ.get("THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES")
    if raw is not None:
        try:
            value = int(raw)
        except ValueError:
            value = 0
        if value > 0:
            return value
        log.warning(
            "invalid THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES=%r (not a positive integer), using default %d",
            raw,
            TOOL_EVENTS_MAX_BYTES,
        )
    return TOOL_EVENTS_MAX_BYTES


def get_mcp_timeout() -> float:
    """read MCP HTTP client timeout from environment or return platform default.

    env var: THREETEARS_MCP_TIMEOUT

    :return: MCP timeout in seconds
    :rtype: float
    """
    raw = os.environ.get("THREETEARS_MCP_TIMEOUT")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            log.warning(
                "invalid THREETEARS_MCP_TIMEOUT=%r, using default %.1f",
                raw,
                PLATFORM_DEFAULT_CALL_TIMEOUT,
            )
    return PLATFORM_DEFAULT_CALL_TIMEOUT


def get_nats_proxy_timeout_ms() -> int:
    """read NATS proxy query timeout from environment or return platform default.

    env var: THREETEARS_NATS_PROXY_TIMEOUT_MS

    :return: query timeout in milliseconds
    :rtype: int
    """
    raw = os.environ.get("THREETEARS_NATS_PROXY_TIMEOUT_MS")
    if raw is not None:
        try:
            return int(raw)
        except ValueError:
            log.warning(
                "invalid THREETEARS_NATS_PROXY_TIMEOUT_MS=%r, using default 5000",
                raw,
            )
    return 5000


def get_proxy_assertion_signing_key_ref() -> str:
    """read the secret reference to the proxy's assertion-signing key.

    env var: ``THREETEARS_REGISTRY_PROXY_ASSERTION_SIGNING_KEY_REF`` (a ``scheme://locator``
    secret reference); defaults to ``env://THREETEARS_PROXY_ASSERTION_SIGNING_KEY`` -- the
    SAME key the Hub publishes in its JWKS. When the reference does not resolve, the proxy mints
    no assertion (the binding is inert until the key is provisioned).

    :return: the secret reference
    :rtype: str
    """
    return os.environ.get(
        "THREETEARS_REGISTRY_PROXY_ASSERTION_SIGNING_KEY_REF",
        "env://THREETEARS_PROXY_ASSERTION_SIGNING_KEY",
    )


def get_delegated_token_signing_key_ref() -> str:
    """read the secret reference to the registry's delegated-token signing key.

    env var: ``THREETEARS_REGISTRY_DELEGATED_TOKEN_SIGNING_KEY_REF`` (a ``scheme://locator`` secret
    reference); defaults to ``env://THREETEARS_DELEGATED_TOKEN_SIGNING_KEY``. A key of its own, not
    the proxy-assertion key: the hub publishes its public half in the JWKS the doors trust. When the
    reference does not resolve, the registry mints no delegated token and tool pods keep acting with
    their caller's own tokens until the doors' windows close.

    :return: the secret reference
    :rtype: str
    """
    return os.environ.get(
        "THREETEARS_REGISTRY_DELEGATED_TOKEN_SIGNING_KEY_REF",
        "env://THREETEARS_DELEGATED_TOKEN_SIGNING_KEY",
    )


def get_identity_signing_key_ref() -> str:
    """read the secret reference to the registry's OWN Ed25519 identity signing key.

    env var: ``THREETEARS_REGISTRY_IDENTITY_SIGNING_KEY_REF`` (a ``scheme://locator``
    secret reference); defaults to ``env://THREETEARS_REGISTRY_IDENTITY_SIGNING_KEY``.

    This is the registry's own credential and nothing else's: it signs a short-lived
    connect JWT the HOST verifies against the public half stored on the registry's
    principal row, and the host then mints the identity token every L3 request carries.
    So the key that can mint an identity never leaves the host, and this one can sign
    for exactly one principal.

    Distinct from :func:`get_proxy_assertion_signing_key_ref`, which is a key the
    registry SHARES with the host to sign proxy->pod assertions. Sharing that one is
    correct because both ends need it; sharing this one would defeat the point.

    The reference is resolved by whoever performs the handshake -- the host's
    identity-token provider factory -- rather than here, because 3tears defines no
    handshake protocol. This function only names the knob, so the name lives beside
    every other ``THREETEARS_REGISTRY_*`` setting instead of in a host module.

    :return: the secret reference
    :rtype: str
    """
    return os.environ.get(
        "THREETEARS_REGISTRY_IDENTITY_SIGNING_KEY_REF",
        "env://THREETEARS_REGISTRY_IDENTITY_SIGNING_KEY",
    )


def get_jwks_request_timeout() -> float:
    """read the Hub JWKS fetch request timeout from environment or return platform default.

    env var: THREETEARS_REGISTRY_JWKS_REQUEST_TIMEOUT

    :return: JWKS fetch request/reply timeout in seconds
    :rtype: float
    """
    raw = os.environ.get("THREETEARS_REGISTRY_JWKS_REQUEST_TIMEOUT")
    if raw is not None:
        try:
            return float(raw)
        except ValueError:
            log.warning(
                "invalid THREETEARS_REGISTRY_JWKS_REQUEST_TIMEOUT=%r, using default %.1f",
                raw,
                _PLATFORM_DEFAULT_JWKS_REQUEST_TIMEOUT,
            )
    return _PLATFORM_DEFAULT_JWKS_REQUEST_TIMEOUT


def get_definition_ttl() -> float:
    """read how long an announced tool definition stays live without re-announcement.

    env var: THREETEARS_REGISTRY_DEFINITION_TTL

    every pod re-publishes its manifest on each heartbeat, so a definition a pod still serves is
    re-announced well inside this window. one it stopped announcing -- a replica rolled onto a new
    version, a schema changed in place -- is no longer shown or routed to once the window passes.
    a value that is not a positive number falls back to the default, because a zero or negative
    window would make every definition dead the moment it was announced.

    :return: definition time-to-live in seconds
    :rtype: float
    """
    raw = os.environ.get("THREETEARS_REGISTRY_DEFINITION_TTL")
    result = _PLATFORM_DEFAULT_DEFINITION_TTL
    if raw is not None:
        try:
            parsed = float(raw)
        except ValueError:
            parsed = -1.0
        if parsed > 0:
            result = parsed
        else:
            log.warning(
                "invalid THREETEARS_REGISTRY_DEFINITION_TTL=%r, using default %.1f",
                raw,
                _PLATFORM_DEFAULT_DEFINITION_TTL,
            )
    return result
