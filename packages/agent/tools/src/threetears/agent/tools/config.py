"""agent-tools config layer -- sanctioned home for platform default timeouts.

keeping every timeout default in this module satisfies the project's
enforcement test (``tests/enforcement/test_no_hardcoded_timeouts.py``)
which allowlists only explicit config layers as valid sources of
numeric timeout literals. runtime callers invoke the ``get_*`` helpers
to read values; tests and operators can override via the listed
environment variables.
"""

from __future__ import annotations

import os

from threetears.observe import get_logger

__all__ = [
    "OWNER_POLL_INTERVAL_ENV",
    "SHUTDOWN_TIMEOUT_ENV",
    "get_connect_retry_backoff_cap",
    "get_connect_retry_budget",
    "get_deliver_timeout",
    "get_engagement_scope_request_timeout",
    "get_jwks_request_timeout",
    "get_namespace_discovery_request_timeout",
    "get_object_resolve_request_timeout",
    "get_owner_poll_interval",
    "get_ready_poll_interval",
    "get_ready_timeout",
    "get_report_timeout",
    "get_serve_ready_timeout",
    "get_shutdown_timeout",
    "PDF_PARSE_TIMEOUT_SECONDS",
]

#: How long one PDF a fetch reads may take to parse, before ``web_fetch`` says it gave up.
#: A deployment changes it through ``web_fetch``'s ``pdf_parse_timeout_seconds`` config key.
PDF_PARSE_TIMEOUT_SECONDS = 30.0

log = get_logger(__name__)

_PLATFORM_DEFAULT_READY_TIMEOUT = 10.0
_PLATFORM_DEFAULT_READY_POLL_INTERVAL = 0.05
_PLATFORM_DEFAULT_SERVE_READY_TIMEOUT = 30.0
_PLATFORM_DEFAULT_JWKS_REQUEST_TIMEOUT = 5.0
_PLATFORM_DEFAULT_OBJECT_RESOLVE_REQUEST_TIMEOUT = 5.0
_PLATFORM_DEFAULT_ENGAGEMENT_SCOPE_REQUEST_TIMEOUT = 5.0
# one broker request/reply round trip, matching the other hub request/reply helpers above.
_PLATFORM_DEFAULT_NAMESPACE_DISCOVERY_REQUEST_TIMEOUT = 5.0
# the deliver tool's expected max resolve+presign time: a NATS round trip and a presign, no rendering.
_PLATFORM_DEFAULT_DELIVER_TIMEOUT = 30.0
# the report tool's expected max render+store time; a PDF through pandoc and pdflatex is the slow path.
_PLATFORM_DEFAULT_REPORT_TIMEOUT = 120.0
# a standalone tool pod that opens its OWN connection retries the initial connect for this long before
# giving up (fail-visible crash -> k8s CrashLoopBackoff). generous by design: k8s starts pods in any
# order, so the hub (auth-callout + the pod's seeded tool_pods row) may not be up yet -- the pod must
# wait it out rather than depend on start ordering.
_PLATFORM_DEFAULT_CONNECT_RETRY_BUDGET = 180.0
_PLATFORM_DEFAULT_CONNECT_RETRY_BACKOFF_CAP = 15.0
# how long a tool pod's shutdown -- the server's drain, then the bootstrap's teardown -- may take before
# the pod gives up on it and exits non-zero. inside k8s' default 30s termination grace, so the pod
# leaves on its own terms rather than being SIGKILLed mid-teardown.
_PLATFORM_DEFAULT_SHUTDOWN_TIMEOUT = 20.0
# how often a tool pod with an owner process checks that the owner still exists. one ``kill(pid, 0)``
# syscall per interval, so a short interval costs nothing measurable.
_PLATFORM_DEFAULT_OWNER_POLL_INTERVAL = 1.0

#: environment variable bounding a tool pod's shutdown, in seconds (positive)
SHUTDOWN_TIMEOUT_ENV = "THREETEARS_TOOL_POD_SHUTDOWN_TIMEOUT_SECONDS"
#: environment variable setting how often a tool pod checks its owner process, in seconds (positive)
OWNER_POLL_INTERVAL_ENV = "THREETEARS_TOOL_POD_OWNER_POLL_INTERVAL_SECONDS"


def _env_float(name: str, fallback: float) -> float:
    """read an env var as a float with a fallback default.

    :param name: environment variable name
    :ptype name: str
    :param fallback: returned when the variable is missing or malformed
    :ptype fallback: float
    :return: resolved float
    :rtype: float
    """
    raw = os.environ.get(name)
    if raw is None:
        result = fallback
    else:
        try:
            result = float(raw)
        except ValueError:
            log.warning("invalid %s=%r, using default", name, raw)
            result = fallback
    return result


def _env_positive_float(name: str, fallback: float) -> float:
    """read an env var as a positive float, falling back on a blank, malformed or non-positive value.

    a tool's declared timeout of zero or less would make every call time out at once, so such a
    value is refused with a warning naming it rather than applied.

    :param name: environment variable name
    :ptype name: str
    :param fallback: returned when the variable is blank, malformed or not positive
    :ptype fallback: float
    :return: resolved positive float
    :rtype: float
    """
    raw = os.environ.get(name)
    result = fallback
    if raw:
        try:
            value = float(raw)
        except ValueError:
            log.warning("invalid %s=%r, using default", name, raw)
        else:
            if value > 0:
                result = value
            else:
                log.warning("non-positive %s=%r, using default", name, raw)
    return result


def get_ready_timeout() -> float:
    """return ToolServer readiness wait timeout in seconds.

    :return: timeout from THREETEARS_TOOLSERVER_READY_TIMEOUT or platform default
    :rtype: float
    """
    return _env_float(
        "THREETEARS_TOOLSERVER_READY_TIMEOUT",
        _PLATFORM_DEFAULT_READY_TIMEOUT,
    )


def get_ready_poll_interval() -> float:
    """return ToolServer readiness discovery poll interval in seconds.

    :return: interval from THREETEARS_TOOLSERVER_READY_POLL_INTERVAL or platform default
    :rtype: float
    """
    return _env_float(
        "THREETEARS_TOOLSERVER_READY_POLL_INTERVAL",
        _PLATFORM_DEFAULT_READY_POLL_INTERVAL,
    )


def get_serve_ready_timeout() -> float:
    """return ToolServer.wait_ready() default timeout in seconds.

    :return: timeout from THREETEARS_TOOLSERVER_SERVE_READY_TIMEOUT or platform default
    :rtype: float
    """
    return _env_float(
        "THREETEARS_TOOLSERVER_SERVE_READY_TIMEOUT",
        _PLATFORM_DEFAULT_SERVE_READY_TIMEOUT,
    )


def get_jwks_request_timeout() -> float:
    """return the Hub JWKS fetch request/reply timeout in seconds.

    :return: timeout from THREETEARS_TOOLSERVER_JWKS_REQUEST_TIMEOUT or platform default
    :rtype: float
    """
    return _env_float(
        "THREETEARS_TOOLSERVER_JWKS_REQUEST_TIMEOUT",
        _PLATFORM_DEFAULT_JWKS_REQUEST_TIMEOUT,
    )


def get_object_resolve_request_timeout() -> float:
    """return the Hub object-resolve request/reply timeout in seconds.

    :return: timeout from THREETEARS_TOOLSERVER_OBJECT_RESOLVE_REQUEST_TIMEOUT or platform default
    :rtype: float
    """
    return _env_float(
        "THREETEARS_TOOLSERVER_OBJECT_RESOLVE_REQUEST_TIMEOUT",
        _PLATFORM_DEFAULT_OBJECT_RESOLVE_REQUEST_TIMEOUT,
    )


def get_engagement_scope_request_timeout() -> float:
    """return the Hub engagement-scope request/reply timeout in seconds.

    :return: timeout from THREETEARS_TOOLSERVER_ENGAGEMENT_SCOPE_REQUEST_TIMEOUT or platform default
    :rtype: float
    """
    return _env_float(
        "THREETEARS_TOOLSERVER_ENGAGEMENT_SCOPE_REQUEST_TIMEOUT",
        _PLATFORM_DEFAULT_ENGAGEMENT_SCOPE_REQUEST_TIMEOUT,
    )


def get_namespace_discovery_request_timeout() -> float:
    """return the broker namespace-discovery request/reply timeout in seconds.

    :return: timeout from THREETEARS_TOOLSERVER_NAMESPACE_DISCOVERY_REQUEST_TIMEOUT or platform default
    :rtype: float
    """
    return _env_float(
        "THREETEARS_TOOLSERVER_NAMESPACE_DISCOVERY_REQUEST_TIMEOUT",
        _PLATFORM_DEFAULT_NAMESPACE_DISCOVERY_REQUEST_TIMEOUT,
    )


def get_deliver_timeout() -> float:
    """return the deliver tool's declared timeout in seconds.

    :return: positive seconds from THREETEARS_DELIVER_TIMEOUT_SECONDS or the platform default
    :rtype: float
    """
    return _env_positive_float("THREETEARS_DELIVER_TIMEOUT_SECONDS", _PLATFORM_DEFAULT_DELIVER_TIMEOUT)


def get_report_timeout() -> float:
    """return the report tool's declared timeout in seconds.

    :return: positive seconds from THREETEARS_REPORT_TIMEOUT_SECONDS or the platform default
    :rtype: float
    """
    return _env_positive_float("THREETEARS_REPORT_TIMEOUT_SECONDS", _PLATFORM_DEFAULT_REPORT_TIMEOUT)


def get_connect_retry_budget() -> float:
    """return how long a standalone tool pod retries its INITIAL NATS connect before failing loud.

    :return: seconds from THREETEARS_TOOL_POD_CONNECT_RETRY_SECONDS or the platform default
    :rtype: float
    """
    return _env_float(
        "THREETEARS_TOOL_POD_CONNECT_RETRY_SECONDS",
        _PLATFORM_DEFAULT_CONNECT_RETRY_BUDGET,
    )


def get_connect_retry_backoff_cap() -> float:
    """return the max backoff (seconds) between initial-connect retry attempts.

    a cap of zero or less is refused here, with a warning naming the variable, and the default
    stands in: the retry's schedule cannot back off from it, and a value the retry refuses would stop
    a pod whose NATS is up from starting at all.

    :return: positive seconds from THREETEARS_TOOL_POD_CONNECT_RETRY_BACKOFF_CAP or the platform default
    :rtype: float
    """
    return _env_positive_float(
        "THREETEARS_TOOL_POD_CONNECT_RETRY_BACKOFF_CAP",
        _PLATFORM_DEFAULT_CONNECT_RETRY_BACKOFF_CAP,
    )


def get_shutdown_timeout() -> float:
    """return how long a tool pod's shutdown may take before the pod exits without it.

    :return: positive seconds from THREETEARS_TOOL_POD_SHUTDOWN_TIMEOUT_SECONDS or the platform default
    :rtype: float
    """
    return _env_positive_float(SHUTDOWN_TIMEOUT_ENV, _PLATFORM_DEFAULT_SHUTDOWN_TIMEOUT)


def get_owner_poll_interval() -> float:
    """return how often a tool pod checks that its owner process still exists.

    :return: positive seconds from THREETEARS_TOOL_POD_OWNER_POLL_INTERVAL_SECONDS or the platform default
    :rtype: float
    """
    return _env_positive_float(OWNER_POLL_INTERVAL_ENV, _PLATFORM_DEFAULT_OWNER_POLL_INTERVAL)
