"""the one owner of every ``langchain-anthropic`` private member ``threetears.models`` touches.

``ChatAnthropic`` builds its ``anthropic`` SDK clients itself, from a private ``_client_params``
dict, and takes no middleware, transport or HTTP client from its caller. The SDK's client does
take ``middleware=`` (public: ``anthropic.Middleware``), which is the hook a model needs to see each
HTTP attempt's response inside the SDK's retry loop -- the key pool's unretried mode, which stops
the SDK retrying a response that is the key's (``providers/_key_errors_unretried.py``), and the request negotiation's
middleware (``providers/_request_negotiation.py``). This module is the only place in ``threetears.models`` that names a
``langchain-anthropic`` member with a leading underscore: it overrides ``_client_params`` to add the model's
``sdk_middleware``, and ``_get_request_payload`` to send the model's own output cap when its caller named none (the
one place a request's own ``max_tokens``, bound or passed per call, is told from the one ``ChatAnthropic`` defaulted),
and nothing else.

**Verified against langchain-anthropic 1.7.5 and anthropic 1.12.1** (``chat_models.py``:
``_client_params``, ``_client`` and ``_async_client``, which spread ``_client_params`` into
``anthropic.Client`` / ``anthropic.AsyncClient``; ``anthropic/_client.py`` and ``_middleware.py``:
the ``middleware`` argument, and a ``Middleware`` subclass passing both the sync and the async
client's validation when it implements ``handle`` and ``handle_async``). A release that renames
``_client_params`` fails ``tests/unit/models/test_key_errors_unretried.py``, which drives a quota
429 through a model built here and counts the requests. The override is recorded, with that version,
in ``tests/enforcement/_underscore_exemptions.txt``: the underscore gate's shape J reports a src class
that overrides or ``super()``-reads a third-party private member, which ruff's SLF001 can't see.
"""

from __future__ import annotations

from collections.abc import Callable
from functools import cached_property
from typing import Any

from langchain_anthropic import ChatAnthropic
from pydantic import Field

__all__ = ["SdkMiddlewareChatAnthropic"]


class SdkMiddlewareChatAnthropic(ChatAnthropic):
    """``ChatAnthropic`` whose SDK clients carry middleware.

    :ivar sdk_middleware: ``anthropic.Middleware`` instances the model's sync and async SDK clients
        run on every HTTP attempt, in order; each must implement both ``handle`` and ``handle_async``,
        since one list reaches both clients. Empty, the clients are built exactly as
        ``ChatAnthropic`` builds them.
    :ivar output_cap: For a model built with no ``max_tokens``: what the model's own cap is now, read at each request
        a caller named none for; ``None`` leaves ``ChatAnthropic``'s value.
    """

    sdk_middleware: list[Any] = Field(default_factory=list, exclude=True)
    output_cap: Callable[[], int | None] | None = Field(default=None, exclude=True)

    @cached_property
    def _client_params(self) -> dict[str, Any]:
        """``ChatAnthropic``'s client parameters, with :attr:`sdk_middleware` added when there is any.

        :return: the keyword arguments both SDK clients are built from
        :rtype: dict[str, Any]
        """
        params = dict(super()._client_params)
        if self.sdk_middleware:
            params["middleware"] = list(self.sdk_middleware)
        return params

    def _get_request_payload(self, input_: Any, *, stop: list[str] | None = None, **kwargs: Any) -> dict[str, Any]:
        """``ChatAnthropic``'s request body, its ``max_tokens`` the model's own cap when nobody named one.

        A ``max_tokens`` the model was built with, bound, or passed with the call is the caller's and is kept;
        :attr:`output_cap` is set only on a model built with none, which ``ChatAnthropic`` defaulted (4,096 for a
        model it has no profile of).

        :param input_: the request's input
        :ptype input_: Any
        :param stop: passthrough
        :ptype stop: list[str] | None
        :param kwargs: passthrough, a per-call ``max_tokens`` included
        :ptype kwargs: Any
        :return: the request body
        :rtype: dict[str, Any]
        """
        payload: dict[str, Any] = super()._get_request_payload(input_, stop=stop, **kwargs)
        if self.output_cap is not None and kwargs.get("max_tokens") is None:
            cap = self.output_cap()
            if cap is not None:
                payload["max_tokens"] = cap
        return payload
