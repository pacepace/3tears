"""the one owner of the ``langchain-openai`` private members the request negotiation touches.

The negotiation of an OpenAI model rides its HTTP clients' auth flow, so the factory hands ``ChatOpenAI`` clients it
built instead of letting LangChain build its own. Those must be LangChain's own clients, built by LangChain's own
rules: the TCP keepalive socket options (``LANGCHAIN_OPENAI_TCP_*``, ``http_socket_options``), the proxy-environment
bypass, the proxied client for ``openai_proxy``, the SDK's timeout and connection limits, and the ``httpx`` library
the installed ``openai`` SDK speaks (``httpx2`` for ``openai`` 3). LangChain builds them in private functions of
``langchain_openai.chat_models._client_utils`` and picks the library in ``langchain_openai._compat``, with no public
hook, so this module calls them, in the order ``ChatOpenAI.validate_environment`` does, and nothing else in
``threetears.models`` names them.

**Verified against langchain-openai 1.6.7 and openai 3.26.1.** A release that renames or reshapes one of them fails
``tests/unit/models/test_request_negotiation.py``, which builds a model with no client, with ``openai_proxy`` and
with ``OPENAI_PROXY``, and asserts the transports' socket options and a negotiated request. The accesses are recorded,
with that version, in ``tests/enforcement/_underscore_exemptions.txt``.
"""

from __future__ import annotations

from collections.abc import Sequence
from typing import Any

from langchain_openai import _compat as langchain_openai_compat
from langchain_openai.chat_models import _client_utils as langchain_client_utils
from langchain_openai.chat_models.base import global_ssl_context

__all__ = ["SdkAuth", "langchain_clients", "langchain_socket_options"]

#: The ``Auth`` base of the ``httpx`` library LangChain builds the OpenAI SDK's clients from.
SdkAuth: type[Any] = langchain_openai_compat.httpx.Auth


def langchain_socket_options(
    asked: Sequence[tuple[int, int, int]] | None, proxy: str | None
) -> tuple[tuple[int, int, int], ...]:
    """the socket options ``ChatOpenAI`` would build its clients with, by LangChain's own rule.

    :param asked: the caller's ``http_socket_options``, or ``None`` for LangChain's defaults
    :ptype asked: Sequence[tuple[int, int, int]] | None
    :param proxy: the model's ``openai_proxy`` (the caller's, or ``OPENAI_PROXY``), or ``None``
    :ptype proxy: str | None
    :return: the options; ``()`` for none
    :rtype: tuple[tuple[int, int, int], ...]
    """
    utils = langchain_client_utils
    if utils._should_bypass_socket_options_for_proxy_env(
        http_socket_options=asked, http_client=None, http_async_client=None, openai_proxy=proxy
    ):
        utils._log_proxy_env_bypass_once()
        return ()
    resolved: tuple[tuple[int, int, int], ...] = utils._resolve_socket_options(asked)
    utils._warn_if_proxy_env_shadowed(resolved, openai_proxy=proxy)
    return resolved


def langchain_clients(
    *,
    base_url: str | None,
    timeout: Any,  # noqa: ANN401 -- what ChatOpenAI's request_timeout takes: a number, a pair or an httpx Timeout
    resolved: tuple[tuple[int, int, int], ...],
    proxy: str | None,
) -> tuple[Any, Any]:
    """the sync and async clients ``ChatOpenAI`` would build for these settings, built by LangChain itself.

    :param base_url: the model's ``base_url``, or ``None``
    :ptype base_url: str | None
    :param timeout: the model's request timeout
    :ptype timeout: Any
    :param resolved: the socket options (:func:`langchain_socket_options`)
    :ptype resolved: tuple[tuple[int, int, int], ...]
    :param proxy: the model's ``openai_proxy`` (the caller's, or ``OPENAI_PROXY``), or ``None``
    :ptype proxy: str | None
    :return: the sync and the async client
    :rtype: tuple[Any, Any]
    """
    utils = langchain_client_utils
    if proxy:
        return (
            utils._build_proxied_sync_httpx_client(proxy=proxy, verify=global_ssl_context, socket_options=resolved),
            utils._build_proxied_async_httpx_client(proxy=proxy, verify=global_ssl_context, socket_options=resolved),
        )
    return (
        utils._build_sync_httpx_client(base_url, timeout, resolved),
        utils._build_async_httpx_client(base_url, timeout, resolved),
    )
