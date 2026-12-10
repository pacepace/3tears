"""error translation layer for AI model provider exceptions.

maps raw LLM API exceptions into user-friendly message strings.
functions are synchronous, pure inspection — they do not raise,
log, or include raw tracebacks in output.
"""

from __future__ import annotations

from typing import Any, Final

__all__ = [
    "NO_KEY_AVAILABLE_REASON",
    "ModelCallTimeout",
    "ModelProviderError",
    "ModelRateLimitError",
    "ModelRefusalError",
    "friendly_api_error",
    "identify_provider",
    "is_provider_answer",
    "is_provider_error",
    "is_rate_limit",
    "is_request_rejected",
]


#: The ``reason`` a key pool's ``NoKeyAvailableError`` carries, which :func:`friendly_api_error` answers
#: with a fixed message: the error names every key's label and state, which is for an operator, not a user.
NO_KEY_AVAILABLE_REASON: Final = "no_key_available"


class ModelCallTimeout(TimeoutError):
    """A model call ran past its whole-call deadline.

    Its own class, so a caller can tell the provider running long from any other
    ``TimeoutError`` -- its own deadlines included.
    """


class ModelProviderError(RuntimeError):
    """A model call's provider reported that the call failed.

    For a provider that answers a failure as data rather than raising an SDK
    exception of its own -- the Claude CLI behind a subscription sends its
    errors as messages. Raised in place of an answer, so the provider's error
    text never reaches a caller as the model's words, and a circuit breaker
    counts the call as the failure it was.

    :param detail: what the provider said, in its own words
    :ptype detail: str
    :param provider: human-readable name of the provider
    :ptype provider: str
    :param reason: the provider's own code for the failure (``"server_error"``,
        ``"authentication_failed"``, ...), when it gave one
    :ptype reason: str | None
    :param status: HTTP status of the provider's failing API call, when known
    :ptype status: int | None
    :param rejected_output: for a call asked for a structured answer, the last answer the
        provider rejected against the schema, exactly as the model gave it
    :ptype rejected_output: dict[str, Any] | None
    :param rejection: why the provider rejected ``rejected_output``, in its own words
    :ptype rejection: str | None
    """

    def __init__(
        self,
        detail: str,
        *,
        provider: str,
        reason: str | None = None,
        status: int | None = None,
        rejected_output: dict[str, Any] | None = None,
        rejection: str | None = None,
    ) -> None:
        self.detail = detail
        self.provider = provider
        self.reason = reason
        self.status = status
        self.rejected_output = rejected_output
        self.rejection = rejection
        #: What ran the call, when the provider drives a local process: for the Claude CLI its
        #: ``pid``, ``session_id``, ``calls_served`` before this one, ``uptime_s``, whether it was
        #: ``pooled``, and ``agents``, the names of the system prompts it was launched with.
        #: ``None`` for a provider with nothing of the kind to say.
        self.ran_on: dict[str, Any] | None = None
        said = f"{detail} (last rejected answer: {rejection})" if rejection else detail
        super().__init__(f"{provider} call failed ({reason or status or 'error'}): {said}")


class ModelRateLimitError(ModelProviderError):
    """The provider refused a call for a rate or usage limit.

    Its own class so a caller can wait for the limit rather than treat the
    provider as down. A subscription's session limit is one.

    :param detail: what the provider said, in its own words
    :ptype detail: str
    :param provider: human-readable name of the provider
    :ptype provider: str
    :param reason: the provider's own code for the failure, when it gave one
    :ptype reason: str | None
    :param status: HTTP status of the provider's failing API call, when known
    :ptype status: int | None
    :param resets: when the limit resets, in the provider's words, when it said
    :ptype resets: str | None
    :param rejected_output: the last structured answer the provider rejected, as for
        :class:`ModelProviderError`
    :ptype rejected_output: dict[str, Any] | None
    :param rejection: why the provider rejected ``rejected_output``, in its own words
    :ptype rejection: str | None
    """

    def __init__(
        self,
        detail: str,
        *,
        provider: str,
        reason: str | None = None,
        status: int | None = None,
        resets: str | None = None,
        rejected_output: dict[str, Any] | None = None,
        rejection: str | None = None,
    ) -> None:
        self.resets = resets
        super().__init__(
            detail,
            provider=provider,
            reason=reason,
            status=status,
            rejected_output=rejected_output,
            rejection=rejection,
        )


class ModelRefusalError(ModelProviderError):
    """The provider's safeguards refused the call.

    Its own class so a caller can tell a refusal from a provider that is down: the provider is up,
    and the same request on a new session of the same model is often answered. The Claude CLI
    reports one as an assistant message whose stop reason is ``refusal`` and whose text says the
    model's safeguards flagged the message.

    :param detail: what the provider said, in its own words
    :ptype detail: str
    :param provider: human-readable name of the provider
    :ptype provider: str
    :param reason: the provider's own code for the failure, when it gave one
    :ptype reason: str | None
    :param status: HTTP status of the provider's failing API call, when known
    :ptype status: int | None
    :param category: the safeguard that refused, as the provider names it
        (``"reasoning_extraction"``), when it said
    :ptype category: str | None
    :param request_id: the provider's id for the refused request, when it gave one
    :ptype request_id: str | None
    :param message_id: the provider's id for the refused message, when it gave one
    :ptype message_id: str | None
    """

    def __init__(
        self,
        detail: str,
        *,
        provider: str,
        reason: str | None = None,
        status: int | None = None,
        category: str | None = None,
        request_id: str | None = None,
        message_id: str | None = None,
    ) -> None:
        self.category = category
        self.request_id = request_id
        self.message_id = message_id
        super().__init__(detail, provider=provider, reason=reason, status=status)


class CircuitOpenError(Exception):
    """raised when circuit breaker is open and request should be rejected.

    defined here, beside the errors that classify it, and re-exported by
    :mod:`threetears.models.circuit_breaker`, the module that raises it.

    :param provider_name: name of provider whose circuit is open
    :ptype provider_name: str
    :param remaining_seconds: seconds until recovery timeout expires
    :ptype remaining_seconds: float
    :param credential_scoped: whether the open circuit is ONE credential's on the provider
        rather than the provider's own -- a revoked key, not an outage. the credential is
        never named
    :ptype credential_scoped: bool
    :param model_name: the one model whose circuit is open for its rate limit, ``None`` when
        the provider's is
    :ptype model_name: str | None
    """

    def __init__(
        self,
        provider_name: str,
        remaining_seconds: float,
        *,
        credential_scoped: bool = False,
        model_name: str | None = None,
    ) -> None:
        self.provider_name = provider_name
        self.remaining_seconds = remaining_seconds
        self.credential_scoped = credential_scoped
        self.model_name = model_name
        scope = " (one credential on it; the provider itself may be healthy)" if credential_scoped else ""
        target = (
            f"{model_name} on {provider_name} (rate-limited; its other models are not)" if model_name else provider_name
        )
        super().__init__(f"Circuit open for {target}{scope}, retry in {remaining_seconds:.0f}s")


#: The packages a model call's own errors come from.
_PROVIDER_PACKAGES = frozenset({"anthropic", "openai", "openrouter", "httpx", "httpcore"})

try:
    from anthropic import (
        APIConnectionError,
        APIStatusError,
        APITimeoutError,
    )

    _HAS_ANTHROPIC = True
except ImportError:
    _HAS_ANTHROPIC = False


def identify_provider(exc: Exception) -> str:
    """inspects exception to determine originating provider name.

    checks exception module path first, then falls back to
    inspecting string representation for provider keywords.

    :param exc: exception instance from LLM API call
    :ptype exc: Exception
    :return: human-readable provider name string
    :rtype: str
    """
    module = type(exc).__module__ or ""

    result = "The LLM provider"

    if isinstance(exc, ModelProviderError):
        result = exc.provider
    elif "anthropic" in module:
        result = "Anthropic"
    elif "openai" in module:
        result = "OpenAI"
    elif "openrouter" in str(exc).lower():
        result = "OpenRouter"
    elif "openai" in str(exc).lower():
        result = "OpenAI"

    return result


def _extract_provider_body_message(body: Any) -> str | None:
    """extract the provider's own user-facing error message from an API response body.

    Anthropic and OpenAI both return a structured ``{"error": {"message": "..."}}``
    shape on most non-transient client errors (400/401/402/403). That string is the
    most actionable thing we can show the user -- it names the actual problem in
    the provider's own words (``"Your credit balance is too low to access the
    Anthropic API. Please go to Plans & Billing to upgrade or purchase credits."``)
    rather than a generic "HTTP 4xx" fallback that throws away the diagnostic.

    Returns ``None`` if the body doesn't have the expected shape or the message
    field is missing/empty.
    """
    if not isinstance(body, dict):
        return None
    error_obj = body.get("error")
    if not isinstance(error_obj, dict):
        return None
    msg = error_obj.get("message")
    if not isinstance(msg, str) or not msg.strip():
        return None
    return msg.strip()


def _friendly_reported_failure(exc: ModelProviderError) -> str:
    """the user-facing message for a failure a provider reported as data.

    worded as :func:`friendly_api_error` words the API route's status of the
    same kind, so a caller shows one message whichever route failed. a limit
    that says when it resets says so; the provider's own words are shown where
    the API route shows them -- a billing or request problem the caller can act
    on.

    :param exc: the reported failure
    :ptype exc: ModelProviderError
    :return: user-friendly error message string
    :rtype: str
    """
    provider = exc.provider
    status = exc.status or 0
    message = f"{provider} returned an unexpected error. Please retry in a minute."
    if exc.reason == NO_KEY_AVAILABLE_REASON:
        message = f"No {provider} key can take this request right now. Please retry later or contact an administrator."
    elif isinstance(exc, ModelRateLimitError):
        message = (
            f"{provider} has reached its usage limit. It resets {exc.resets}."
            if exc.resets
            else f"{provider} rate-limited our request. Please retry in about 30 seconds."
        )
    elif exc.reason == "authentication_failed" or status == 401:
        message = f"{provider} rejected our credentials. Please contact an administrator."
    elif status == 529:
        message = f"{provider} is overloaded right now. Please retry in 1-2 minutes."
    elif exc.reason == "server_error" or 500 <= status < 600:
        message = f"{provider} is having a server-side outage. Please retry in 2-3 minutes."
    elif exc.reason in ("billing_error", "invalid_request") and exc.detail.strip():
        message = f"{provider}: {exc.detail.strip()}"
    return message


def friendly_api_error(exc: Exception) -> str:
    """maps exception to user-facing error message string.

    translates raw LLM provider exceptions into friendly messages
    suitable for display to end users. never includes tracebacks
    or raw error details.

    For known transient classes (overloaded, rate-limited, 5xx) we
    substitute our own "please retry" guidance because the provider's
    own message is rarely better than the categorized advice. For
    non-recoverable client errors (400, 402, 403) we PREFER the
    provider's own ``body.error.message`` when present -- those
    messages contain the actual problem ("credit balance too low",
    "context window exceeded", "content policy violation") which is
    the only thing the user can act on. 401 is the exception: it
    indicates a server-side configuration problem (bad API key),
    not something the end user can fix, so we keep our own message.

    :param exc: exception instance from LLM API call
    :ptype exc: Exception
    :return: user-friendly error message string
    :rtype: str
    """
    provider = identify_provider(exc)

    message = f"Something unexpected went wrong ({type(exc).__name__}). Please retry or contact an administrator."

    if isinstance(exc, ModelProviderError):
        message = _friendly_reported_failure(exc)
    elif _HAS_ANTHROPIC and isinstance(exc, APIStatusError):
        body = exc.body
        error_obj = body.get("error", {}) if isinstance(body, dict) else {}
        is_overloaded = isinstance(error_obj, dict) and error_obj.get("type") == "overloaded_error"
        body_message = _extract_provider_body_message(body)

        if exc.status_code == 529 or is_overloaded:
            message = f"{provider} is overloaded right now. Please retry in 1-2 minutes."
        elif exc.status_code == 429:
            message = f"{provider} rate-limited our request. Please retry in about 30 seconds."
        elif 500 <= exc.status_code < 600:
            message = f"{provider} is having a server-side outage. Please retry in 2-3 minutes."
        elif exc.status_code == 401:
            message = f"{provider} rejected our API key. Please contact an administrator."
        elif exc.status_code in (400, 402, 403) and body_message is not None:
            # Surface the provider's own actionable message verbatim
            # (e.g. "Your credit balance is too low to access the
            # Anthropic API. Please go to Plans & Billing to upgrade
            # or purchase credits."). The pre-2026-05-13 behavior
            # was to substitute a generic "HTTP 4xx" line and throw
            # away the diagnostic, leaving the user staring at a
            # nondescript "unexpected error" while the actual answer
            # ("top up your credits") was sitting in the response body.
            message = f"{provider}: {body_message}"
        else:
            message = f"{provider} returned an unexpected error (HTTP {exc.status_code}). Please retry in a minute."
    elif _HAS_ANTHROPIC and isinstance(exc, APITimeoutError):
        message = f"{provider} took too long to respond (request timed out). Please retry."
    elif _HAS_ANTHROPIC and isinstance(exc, APIConnectionError):
        message = f"Could not connect to {provider} (network issue). Check connectivity and retry."
    elif _is_openrouter_stream_error(exc):
        message = "OpenRouter returned an error. Please retry in 1-2 minutes."

    return message


def is_rate_limit(exc: BaseException) -> bool:
    """Whether a model call failed because one model's route is rate-limited, not because its provider is down.

    A :class:`ModelRateLimitError`, any SDK error carrying HTTP 429 (``status_code``),
    and OpenRouter's mid-stream error, which its chat model raises as a ``ValueError``
    ending ``(code: 429)``. A 429 belongs to one model on one route: OpenRouter
    limits per model and upstream host, so it says nothing about the provider's
    other models.

    :param exc: what the call raised
    :ptype exc: BaseException
    :return: ``True`` for a rate limit
    :rtype: bool
    """
    if isinstance(exc, ModelRateLimitError) or getattr(exc, "status_code", None) == 429:
        return True
    return _is_openrouter_stream_error(exc) and "(code: 429)" in str(exc)


#: HTTP statuses a provider answers a request it will not take with: the request is at fault (malformed,
#: too long, a model that does not exist), not the provider or the credential. 401, 402, 403 and 429 are
#: not here: those are about the credential or its limits, which a credential's breaker is for.
_REQUEST_REJECTED_STATUSES: Final = frozenset({400, 404, 413, 422})

#: The ``reason`` a :class:`ModelProviderError` carries when the provider rejected the request itself.
_REQUEST_REJECTED_REASONS: Final = frozenset({"invalid_request"})


def is_request_rejected(exc: BaseException) -> bool:
    """Whether the provider answered that this request is at fault: malformed, too long, an unknown model.

    The provider was reached and answered, so it is up; sending the same request again fails the same
    way. A circuit breaker counts it against neither the provider nor the credential: one conversation
    grown past the context window must not fast-fail every other call on its key.

    :param exc: what the call raised
    :ptype exc: BaseException
    :return: ``True`` when the request, not the provider, was at fault
    :rtype: bool
    """
    if isinstance(exc, ModelProviderError):
        return exc.reason in _REQUEST_REJECTED_REASONS or exc.status in _REQUEST_REJECTED_STATUSES
    return getattr(exc, "status_code", None) in _REQUEST_REJECTED_STATUSES


def is_provider_answer(exc: BaseException) -> bool:
    """Whether a provider error is the provider's own answer, rather than it not being heard from.

    An answer carries an HTTP status (an SDK's ``status_code``, httpx's ``response``) or is a
    failure the provider reported as data (:class:`ModelProviderError`, OpenRouter's mid-stream
    error). A connection that failed, or a call that ran past its deadline, carries none: the
    provider said nothing, so the error says nothing about, for instance, one model's rate limit.

    :param exc: what the call raised
    :ptype exc: BaseException
    :return: ``True`` when the provider answered
    :rtype: bool
    """
    return (
        isinstance(exc, ModelProviderError)
        or isinstance(getattr(exc, "status_code", None), int)
        or getattr(exc, "response", None) is not None
        or _is_openrouter_stream_error(exc)
    )


def _is_openrouter_stream_error(exc: BaseException) -> bool:
    """OpenRouter's mid-stream error, which its chat model raises as a ``ValueError`` naming the API."""
    return isinstance(exc, ValueError) and "OpenRouter API" in str(exc)


def is_provider_error(exc: BaseException) -> bool:
    """Whether a model call's provider failed, rather than the caller's code.

    A provider SDK's or its HTTP client's exception, a :class:`ModelCallTimeout`,
    a failure the provider reported as data (:class:`ModelProviderError`, a rate
    limit included), the circuit breaker refusing a provider that keeps failing
    (:class:`CircuitOpenError`), or the
    OpenRouter error the chat model raises as a ``ValueError``.

    :param exc: what the call raised
    :ptype exc: BaseException
    :return: ``True`` for a provider failure
    :rtype: bool
    """
    package = (type(exc).__module__ or "").split(".", 1)[0]
    return (
        package in _PROVIDER_PACKAGES
        or isinstance(exc, (ModelCallTimeout, ModelProviderError, CircuitOpenError))
        or _is_openrouter_stream_error(exc)
    )
