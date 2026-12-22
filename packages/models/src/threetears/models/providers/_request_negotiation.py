"""Request-settings negotiation at each provider SDK's own seam, below LangChain: the JSON body each request carries.

Every chat model this package builds sends its body through the family's negotiation
(:class:`threetears.interfaces.negotiation.BodyNegotiation`): before the request, what is known of (provider, model)
is applied to the body (:func:`threetears.models.request_facts`); on a 400 the family's reader recognises, the
refusal is taught, the body rewritten from the original and sent again, at most once per setting; once a body is
served, what it proved is kept for every model in the process. Each SDK has one public hook that sees a request's
body and its response and may send again, and this module holds the hook for two of them:

* **Anthropic**: an ``anthropic.Middleware`` (:class:`NegotiatingMiddleware`), which the SDK runs once per HTTP
  attempt inside its retry loop and which may call the rest of the chain again with a copied request.
* **OpenAI**: an HTTP client's auth flow (:class:`NegotiatingAuth` for the ``httpx`` library the OpenAI SDK speaks,
  :class:`LegacyNegotiatingAuth` for a caller's plain ``httpx`` client), which may yield a second request after
  reading the first one's response, and which the client's response hooks see each of.

OpenRouter's SDK takes the body as keyword arguments, so its hook is the model's wrapped ``chat.send``
(:mod:`threetears.models.providers.openrouter`). A streaming request is refused before its first chunk, so a resend
of one is as safe as any. A refused request generated nothing, so a resend is not a hidden retry.

Each endpoint keeps its own facts: a model is keyed under its provider's plain name on the provider's own API, and
under ``<provider>@<host>`` anywhere else (:func:`endpoint_provider`), so a gateway's refusal never rewrites what is
sent to the provider, nor the reverse.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Generator, Mapping
from typing import Any
from urllib.parse import urlsplit

import anthropic
import httpx

from threetears.interfaces.negotiation import (
    BodyNegotiation,
    PreparedBody,
    ProviderFamily,
    declared_facts,
    shared_learned_settings,
)
from threetears.models.providers._langchain_openai_internals import SdkAuth
from threetears.models.request_facts import log_prepared_body

__all__ = ["LegacyNegotiatingAuth", "NegotiatingAuth", "NegotiatingMiddleware", "endpoint_provider", "negotiation_for"]

#: The statuses a refusal of a setting comes back with: a 400, and a router's "no endpoint" 404.
_REFUSED = frozenset({400, 404})

#: The header Anthropic reads its betas from.
_BETA_HEADER = "anthropic-beta"

#: Each provider's own API host, whose models are keyed under the provider's plain name.
_HOMES = {"anthropic": "api.anthropic.com", "openai": "api.openai.com"}


def endpoint_provider(provider: str, url: str | None) -> str:
    """The key an endpoint's facts are kept under: ``provider`` on the provider's own API (or with no URL, which is
    the SDK's default), else ``<provider>@<host>``.

    :param provider: ``anthropic`` or ``openai``
    :ptype provider: str
    :param url: the endpoint's base URL or a request's URL, or ``None``
    :ptype url: str | None
    :return: the key
    :rtype: str
    """
    host = urlsplit(url).hostname if url else None
    return provider if host in (None, _HOMES.get(provider)) else f"{provider}@{host}"


def negotiation_for(family: ProviderFamily, provider: str, body: object) -> BodyNegotiation | None:
    """The negotiation of one request body, or ``None`` when the body names no model (it is sent untouched).

    :param family: The body's request shape.
    :ptype family: ProviderFamily
    :param provider: The key the facts are kept under.
    :ptype provider: str
    :param body: The JSON body.
    :ptype body: object
    :return: The negotiation, or ``None``.
    :rtype: BodyNegotiation | None
    """
    if not isinstance(body, Mapping):
        return None
    model = body.get("model")
    if not isinstance(model, str) or not model:
        return None
    declared = declared_facts(provider, model)
    return BodyNegotiation(
        family,
        model,
        body,
        learned=shared_learned_settings(),
        provider=provider,
        declared=declared.published,
        override=declared.override,
    )


def _with_betas(headers: Mapping[str, Any], betas: tuple[str, ...]) -> dict[str, Any]:  # Any: a header or an Omit
    """``headers`` with each of ``betas`` in ``anthropic-beta``, once, after those already there; a header the SDK is
    told to omit stays as it is."""
    merged = dict(headers)
    present = merged.get(_BETA_HEADER)
    held = [value.strip() for value in present.split(",") if value.strip()] if isinstance(present, str) else []
    for beta in betas:
        if beta not in held:
            held.append(beta)
    if held:
        merged[_BETA_HEADER] = ",".join(held)
    return merged


class NegotiatingMiddleware(anthropic.Middleware):
    """The Anthropic SDK middleware that sends each Messages API request as the model takes it.

    One instance reaches a model's sync and async clients, so it implements both hooks. A request that is not a
    Messages API call (a token count, a model read) passes through untouched.

    :ivar provider: The key the endpoint's facts are kept under (:func:`endpoint_provider`).
    """

    def __init__(self, provider: str) -> None:
        self.provider = provider

    def _start(self, request: anthropic.APIRequest) -> tuple[BodyNegotiation, PreparedBody] | None:
        path = request.url.split("?", 1)[0]
        if request.method.lower() != "post" or not path.endswith("/messages"):
            return None
        negotiation = negotiation_for("anthropic", self.provider, request.json)
        if negotiation is None:
            return None
        prepared = negotiation.first()
        log_prepared_body(self.provider, str(prepared.body.get("model")), prepared, resent=False)
        return negotiation, prepared

    @staticmethod
    def _request(request: anthropic.APIRequest, prepared: PreparedBody) -> anthropic.APIRequest:
        if prepared.body == request.json and not prepared.betas:
            return request
        headers = _with_betas(request.headers, prepared.betas) if prepared.betas else dict(request.headers)
        return request.copy(body=prepared.body, headers=headers)

    def handle(self, request: anthropic.APIRequest, call_next: anthropic.CallNext) -> anthropic.APIResponse[Any]:
        """Send the attempt as the model takes it; answer a refusal with one resend per setting.

        :param request: the attempt
        :ptype request: anthropic.APIRequest
        :param call_next: the rest of the chain
        :ptype call_next: anthropic.CallNext
        :return: the served response, or the refusal nothing answers
        :rtype: anthropic.APIResponse[Any]
        """
        started = self._start(request)
        if started is None:
            return call_next(request)
        negotiation, prepared = started
        while True:
            response = call_next(self._request(request, prepared))
            status = response.http_response.status_code
            if status not in _REFUSED:
                if response.http_response.is_success:
                    negotiation.served()
                return response
            resend = negotiation.answer(status, response.http_response.read())
            if resend is None:
                return response
            log_prepared_body(self.provider, str(prepared.body.get("model")), resend, resent=True)
            response.http_response.close()
            prepared = resend

    async def handle_async(
        self, request: anthropic.APIRequest, call_next: anthropic.AsyncCallNext
    ) -> anthropic.AsyncAPIResponse[Any]:
        """Send the attempt as the model takes it; answer a refusal with one resend per setting.

        :param request: the attempt
        :ptype request: anthropic.APIRequest
        :param call_next: the rest of the chain
        :ptype call_next: anthropic.AsyncCallNext
        :return: the served response, or the refusal nothing answers
        :rtype: anthropic.AsyncAPIResponse[Any]
        """
        started = self._start(request)
        if started is None:
            return await call_next(request)
        negotiation, prepared = started
        while True:
            response = await call_next(self._request(request, prepared))
            status = response.http_response.status_code
            if status not in _REFUSED:
                if response.http_response.is_success:
                    negotiation.served()
                return response
            resend = negotiation.answer(status, await response.http_response.aread())
            if resend is None:
                return response
            log_prepared_body(self.provider, str(prepared.body.get("model")), resend, resent=True)
            await response.http_response.aclose()
            prepared = resend


def _chat_body(request: Any) -> dict[str, Any] | None:  # noqa: ANN401 -- an httpx or httpx2 request; Any: JSON
    """A chat completions request's JSON body, or ``None`` for any other request."""
    if request.method.upper() != "POST" or not request.url.path.endswith("/chat/completions"):
        return None
    try:
        body = json.loads(request.content)
    except ValueError:
        # NOSILENT: a body that is not JSON is no request this negotiates; it is sent exactly as the SDK built it.
        return None
    return body if isinstance(body, dict) else None


def _rebuilt(request: Any, prepared: PreparedBody, original: Mapping[str, Any]) -> Any:  # noqa: ANN401 -- per library
    """``request`` with ``prepared``'s body, built by the request's own ``httpx`` library; itself when unchanged."""
    if prepared.body == original:
        return request
    headers = {key: value for key, value in request.headers.items() if key.lower() != "content-length"}
    return type(request)(
        request.method,
        request.url,
        headers=headers,
        content=json.dumps(prepared.body, separators=(",", ":")).encode(),
        extensions=request.extensions,
    )


def _start(request: Any) -> tuple[str, BodyNegotiation, PreparedBody, dict[str, Any]] | None:  # noqa: ANN401
    """The negotiation of an OpenAI-shaped request, keyed by the endpoint it goes to, or ``None`` to send it as is."""
    body = _chat_body(request)
    provider = endpoint_provider("openai", str(request.url))
    negotiation = negotiation_for("openai", provider, body)
    if body is None or negotiation is None:
        return None
    prepared = negotiation.first()
    log_prepared_body(provider, str(body.get("model")), prepared, resent=False)
    return provider, negotiation, prepared, body


def _sync_flow(request: Any) -> Generator[Any, Any]:  # noqa: ANN401 -- an httpx or httpx2 request
    """The auth flow of a sync client, for either ``httpx`` library."""
    request.read()
    started = _start(request)
    if started is None:
        yield request
        return
    provider, negotiation, prepared, body = started
    while True:
        response = yield _rebuilt(request, prepared, body)
        if response.status_code not in _REFUSED:
            if response.is_success:
                negotiation.served()
            return
        resend = negotiation.answer(response.status_code, response.read())
        if resend is None:
            return
        log_prepared_body(provider, str(body.get("model")), resend, resent=True)
        prepared = resend


async def _async_flow(request: Any) -> AsyncGenerator[Any, Any]:  # noqa: ANN401 -- an httpx or httpx2 request
    """The auth flow of an async client, for either ``httpx`` library."""
    await request.aread()
    started = _start(request)
    if started is None:
        yield request
        return
    provider, negotiation, prepared, body = started
    while True:
        response = yield _rebuilt(request, prepared, body)
        if response.status_code not in _REFUSED:
            if response.is_success:
                negotiation.served()
            return
        resend = negotiation.answer(response.status_code, await response.aread())
        if resend is None:
            return
        log_prepared_body(provider, str(body.get("model")), resend, resent=True)
        prepared = resend


class NegotiatingAuth(SdkAuth):  # type: ignore[misc]  # the base is the SDK's httpx library's, chosen at import
    """The auth flow, on the ``httpx`` library the OpenAI SDK speaks, that sends each chat completions request as
    the model takes it.

    It authenticates nothing: the SDK sends its key as a header. It reads a refused response's body (a 400, or a
    router's 404) and nothing else, so a streamed answer is never read here. The endpoint is read off each request,
    so one client shared by models of two endpoints keeps each endpoint's facts apart.
    """

    def sync_auth_flow(self, request: Any) -> Generator[Any, Any]:  # noqa: ANN401 -- the library's Request
        """Send the request as the model takes it; answer a refusal with one resend per setting.

        :param request: the request the SDK built
        :ptype request: Any
        :return: the flow
        :rtype: Generator[Any, Any]
        """
        return _sync_flow(request)

    def async_auth_flow(self, request: Any) -> AsyncGenerator[Any, Any]:  # noqa: ANN401 -- the library's Request
        """Send the request as the model takes it; answer a refusal with one resend per setting.

        :param request: the request the SDK built
        :ptype request: Any
        :return: the flow
        :rtype: AsyncGenerator[Any, Any]
        """
        return _async_flow(request)


class LegacyNegotiatingAuth(httpx.Auth):
    """:class:`NegotiatingAuth` for a caller's own plain ``httpx`` client, which the OpenAI SDK takes too."""

    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        """Send the request as the model takes it; answer a refusal with one resend per setting.

        :param request: the request the SDK built
        :ptype request: httpx.Request
        :return: the flow
        :rtype: Generator[httpx.Request, httpx.Response]
        """
        return _sync_flow(request)

    def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        """Send the request as the model takes it; answer a refusal with one resend per setting.

        :param request: the request the SDK built
        :ptype request: httpx.Request
        :return: the flow
        :rtype: AsyncGenerator[httpx.Request, httpx.Response]
        """
        return _async_flow(request)
