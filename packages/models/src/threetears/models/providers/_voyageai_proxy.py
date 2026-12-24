"""the HTTP proxy an async VoyageAI call goes through: the one the environment names.

voyageai's async client opens a bare ``aiohttp.ClientSession()`` for every request unless the
``voyageai.aiosession`` context variable holds one, and a bare session reads no proxy setting.
Behind a mandatory egress proxy every ``aembed_documents`` and ``aembed_query`` then fails with
``APIConnectionError: Error communicating with Voyage``, while the sync calls, which go through
``requests``, use the proxy. So each async call here runs with a session of its own, whose proxy
is the one ``HTTPS_PROXY`` / ``HTTP_PROXY`` name for the API's host, unless ``NO_PROXY`` covers
that host. With no proxy set, the call connects directly, as before. The session lives for
the one call and is closed after it, as voyageai's own per-request session is.

The session does not use ``trust_env``. That would also read ``~/.netrc`` for the API host, and
a netrc entry for it collides with the Authorization header voyageai sends: aiohttp then refuses
the request. A session the caller already put in ``voyageai.aiosession`` is used as it is.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncIterator
from contextlib import asynccontextmanager
from urllib.parse import urlsplit
from urllib.request import getproxies, proxy_bypass

import aiohttp
import voyageai
from langchain_voyageai import VoyageAIEmbeddings
from voyageai.util import get_default_base_url

__all__ = [
    "EnvProxiedVoyageAIEmbeddings",
    "env_proxy_for",
]


def env_proxy_for(url: str) -> str | None:
    """the proxy the environment names for ``url``, or None to connect directly.

    The scheme's proxy (``HTTPS_PROXY`` for an https URL, ``HTTP_PROXY`` for http, either case),
    unless ``NO_PROXY`` covers the URL's host: the stdlib's reading, which ``requests`` shares.

    :param url: the URL a request goes to
    :ptype url: str
    :return: the proxy URL, credentials included where the variable carries them, or None
    :rtype: str | None
    """
    parts = urlsplit(url)
    if parts.hostname and proxy_bypass(parts.hostname):
        return None
    return getproxies().get(parts.scheme)


@asynccontextmanager
async def _env_proxied_session(url: str) -> AsyncIterator[None]:
    """run the block with a voyageai session that goes through the proxy the environment names for ``url``.

    :param url: the API URL the block's requests go to
    :ptype url: str
    :return: nothing; the session is in ``voyageai.aiosession`` for the block
    :rtype: AsyncIterator[None]
    """
    if voyageai.aiosession.get() is not None:
        yield
        return
    # the proxy lookup reads the environment and, on some platforms, the system's proxy settings: off the loop
    proxy = await asyncio.to_thread(env_proxy_for, url)
    async with aiohttp.ClientSession(proxy=proxy) as session:
        token = voyageai.aiosession.set(session)
        try:
            yield
        finally:
            voyageai.aiosession.reset(token)


class EnvProxiedVoyageAIEmbeddings(VoyageAIEmbeddings):
    """``VoyageAIEmbeddings`` whose async calls go through the proxy the environment names."""

    async def aembed_documents(self, texts: list[str]) -> list[list[float]]:
        """embed documents, through the environment's proxy for the API host.

        :param texts: the documents
        :ptype texts: list[str]
        :return: one vector per document
        :rtype: list[list[float]]
        """
        async with _env_proxied_session(self._api_url()):
            return await super().aembed_documents(texts)

    async def aembed_query(self, text: str) -> list[float]:
        """embed a query, through the environment's proxy for the API host.

        :param text: the query
        :ptype text: str
        :return: its vector
        :rtype: list[float]
        """
        async with _env_proxied_session(self._api_url()):
            return await super().aembed_query(text)

    def _api_url(self) -> str:
        """the URL the client sends to: the configured base URL, else voyageai's default for the key.

        :return: the API base URL
        :rtype: str
        """
        return self.base_url or get_default_base_url(self.voyage_api_key.get_secret_value())
