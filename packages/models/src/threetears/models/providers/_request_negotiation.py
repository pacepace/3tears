"""Request-settings negotiation at each provider SDK's own seam, below LangChain: the JSON body each request carries.

Every chat model this package builds sends its body through the family's negotiation
(:class:`threetears.interfaces.negotiation.BodyNegotiation`): before the request, what is known of (provider, model)
is applied to the body (:func:`threetears.models.request_facts`); on a 400 the family's reader recognises, the
refusal is taught, the body rewritten from the original and sent again, at most once per setting; once a body is
served, what it proved is kept for every model in the process. Each SDK has one public hook that sees a request's
body and its response and may send again, and this module holds the hook for two of them:

* **Anthropic**: an ``anthropic.Middleware`` (:class:`NegotiatingMiddleware`), which the SDK runs once per HTTP
  attempt inside its retry loop and which may call the rest of the chain again with a copied request.
* **OpenAI**: an ``httpx`` client's auth flow (:class:`NegotiatingAuth`), which may yield a second request after
  reading the first one's response, and which the client's response hooks see each of.

OpenRouter's SDK takes the body as keyword arguments, so its hook is the model's wrapped ``chat.send``
(:mod:`threetears.models.providers.openrouter`). A streaming request is refused before its first chunk, so a resend
of one is as safe as any. A refused request generated nothing, so a resend is not a hidden retry.
"""

from __future__ import annotations

import json
from collections.abc import AsyncGenerator, Generator, Mapping
from typing import Any

import anthropic
import httpx

from threetears.interfaces.negotiation import BodyNegotiation, PreparedBody, ProviderFamily, shared_learned_settings
from threetears.models.request_facts import log_prepared_body, published_facts, request_facts

__all__ = ["NegotiatingAuth", "NegotiatingMiddleware", "negotiation_for"]

#: The one status a refusal of a setting comes back with; a router's "no endpoint" is its 404.
_REFUSED = frozenset({400, 404})

#: The header Anthropic reads its betas from.
_BETA_HEADER = "anthropic-beta"


def negotiation_for(family: ProviderFamily, provider: str, body: object) -> BodyNegotiation | None:
    """The negotiation of one request body, or ``None`` when the body names no model (it is sent untouched).

    :param family: The body's request shape.
    :ptype family: ProviderFamily
    :param provider: The provider as the store keys it.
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
    return BodyNegotiation(
        family,
        model,
        body,
        learned=shared_learned_settings(),
        provider=provider,
        declared=published_facts(provider, model),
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

    :ivar default_max_tokens: The output cap the model was built with when its caller named none (LangChain's
        fallback); a request carrying exactly it is sent the model's own cap instead, once one is known.
    """

    def __init__(self) -> None:
        self.default_max_tokens: int | None = None

    def _start(self, request: anthropic.APIRequest) -> tuple[BodyNegotiation, PreparedBody] | None:
        path = request.url.split("?", 1)[0]
        if request.method.lower() != "post" or not path.endswith("/messages"):
            return None
        body = request.json
        if not isinstance(body, Mapping):
            return None
        model = body.get("model")
        default = self.default_max_tokens
        if isinstance(model, str) and default is not None and body.get("max_tokens") == default:
            cap = request_facts("anthropic", model).max_output_tokens
            if cap is not None and cap > default:
                body = {**body, "max_tokens": cap}
        negotiation = negotiation_for("anthropic", "anthropic", body)
        if negotiation is None:
            return None
        prepared = negotiation.first()
        log_prepared_body("anthropic", str(model), prepared, resent=False)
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
            log_prepared_body("anthropic", str(prepared.body.get("model")), resend, resent=True)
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
            log_prepared_body("anthropic", str(prepared.body.get("model")), resend, resent=True)
            await response.http_response.aclose()
            prepared = resend


def _chat_body(method: str, path: str, content: bytes) -> dict[str, Any] | None:  # Any: a JSON body
    """A chat completions request's JSON body, or ``None`` for any other request."""
    if method.upper() != "POST" or not path.endswith("/chat/completions"):
        return None
    try:
        body = json.loads(content)
    except ValueError:
        # NOSILENT: a body that is not JSON is no request this negotiates; it is sent exactly as the SDK built it.
        return None
    return body if isinstance(body, dict) else None


def _content(prepared: PreparedBody) -> bytes:
    return json.dumps(prepared.body, separators=(",", ":")).encode()


def _headers(headers: Mapping[str, str]) -> dict[str, str]:
    """``headers`` without the content length, which the rebuilt request sets for its own body."""
    return {key: value for key, value in headers.items() if key.lower() != "content-length"}


class NegotiatingAuth(httpx.Auth):
    """An ``httpx`` client's auth flow that sends each chat completions request as the model takes it.

    It authenticates nothing: the OpenAI SDK sends its key as a header, and takes an ``httpx`` client as readily
    as its own kind. It reads a refused response's body (a 400, or a router's 404) and nothing else, so a
    streamed answer is never read here.

    :ivar provider: The provider as the request-facts store keys it.
    """

    def __init__(self, provider: str) -> None:
        self.provider = provider

    def _rebuilt(self, request: httpx.Request, prepared: PreparedBody, original: Mapping[str, Any]) -> httpx.Request:
        if prepared.body == original:
            return request
        return httpx.Request(
            request.method,
            request.url,
            headers=_headers(request.headers),
            content=_content(prepared),
            extensions=request.extensions,
        )

    def sync_auth_flow(self, request: httpx.Request) -> Generator[httpx.Request, httpx.Response]:
        """Send the request as the model takes it; answer a refusal with one resend per setting.

        :param request: the request the SDK built
        :ptype request: httpx.Request
        :return: the flow
        :rtype: Generator[httpx.Request, httpx.Response]
        """
        body = _chat_body(request.method, request.url.path, request.read())
        negotiation = negotiation_for("openai", self.provider, body)
        if body is None or negotiation is None:
            yield request
            return
        prepared = negotiation.first()
        log_prepared_body(self.provider, str(body.get("model")), prepared, resent=False)
        while True:
            response = yield self._rebuilt(request, prepared, body)
            if response.status_code not in _REFUSED:
                if response.is_success:
                    negotiation.served()
                return
            resend = negotiation.answer(response.status_code, response.read())
            if resend is None:
                return
            log_prepared_body(self.provider, str(body.get("model")), resend, resent=True)
            prepared = resend

    async def async_auth_flow(self, request: httpx.Request) -> AsyncGenerator[httpx.Request, httpx.Response]:
        """Send the request as the model takes it; answer a refusal with one resend per setting.

        :param request: the request the SDK built
        :ptype request: httpx.Request
        :return: the flow
        :rtype: AsyncGenerator[httpx.Request, httpx.Response]
        """
        body = _chat_body(request.method, request.url.path, await request.aread())
        negotiation = negotiation_for("openai", self.provider, body)
        if body is None or negotiation is None:
            yield request
            return
        prepared = negotiation.first()
        log_prepared_body(self.provider, str(body.get("model")), prepared, resent=False)
        while True:
            response = yield self._rebuilt(request, prepared, body)
            if response.status_code not in _REFUSED:
                if response.is_success:
                    negotiation.served()
                return
            resend = negotiation.answer(response.status_code, await response.aread())
            if resend is None:
                return
            log_prepared_body(self.provider, str(body.get("model")), resend, resent=True)
            prepared = resend
