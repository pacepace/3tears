"""one setting picks the L3: a ``postgresql://`` DSN, a ``sqlite:///`` path, or a ``bigquery://`` dataset.

A deployment that runs on one machine and one that runs against Postgres build the same collections; which L3 they
hold is the URL in their configuration::

    async with l3_store(config.l3_url) as store:
        registry.configure(l1_backend=SQLiteBackend("app"), l3_pool=store)
        ...

``sqlite:////var/lib/app/state.sqlite`` opens a :class:`~threetears.core.backends.sqlite_file.SqliteL3Backend` on
that absolute path; ``sqlite:///state.sqlite`` names a path relative to the working directory (SQLAlchemy's reading:
what follows the third slash is the path as written). ``postgresql://`` or ``postgres://`` starts an asyncpg pool the platform's way
(:func:`~threetears.core.utils.pg_pool_kwargs.create_pool_with_startup_timeout`, every connection initialised with
the platform's codecs, :func:`~threetears.core.collections.asyncpg_init.init_connection`) and wraps it in
:class:`~threetears.core.backends.sql.SqlL3Backend`. ``bigquery://<project>/<dataset>`` (``?location=<location>``
when the dataset is not in the client's default location) opens a
:class:`~threetears.core.backends.bigquery.store.BigQueryL3Backend` over that dataset, with application default
credentials; it needs the ``bigquery`` extra. Leaving the block closes the file, the pool or the client.
"""

from __future__ import annotations

import asyncio
import contextlib
from collections.abc import AsyncIterator
from pathlib import Path
from typing import TYPE_CHECKING, Any
from urllib.parse import parse_qs, unquote, urlsplit

from threetears.core._extras import import_extras_module
from threetears.core.backends.sql import SqlL3Backend
from threetears.core.backends.sqlite_file import SqliteL3Backend
from threetears.core.collections.asyncpg_init import init_connection
from threetears.core.utils.pg_pool_kwargs import create_pool_with_startup_timeout

if TYPE_CHECKING:
    from threetears.core.backends.bigquery.store import BigQueryL3Backend

__all__ = ["l3_store"]

_POSTGRES_SCHEMES = frozenset({"postgresql", "postgres"})
_BIGQUERY_STORE = "threetears.core.backends.bigquery.store"
_BIGQUERY_OPTIONS = frozenset({"write_wait", "transaction_limit"})


def _sqlite_path(url: str) -> Path:
    """the file a ``sqlite:///`` URL names.

    :param url: the URL
    :ptype url: str
    :return: the path
    :rtype: Path
    :raises ValueError: when ``url`` is not a ``sqlite:///`` URL naming a path
    """
    parts = urlsplit(url)
    if parts.scheme != "sqlite" or parts.netloc or not parts.path or parts.path == "/":
        raise ValueError(f"an SQLite L3 is named sqlite:///<path>; got {url!r}")
    # what follows the third slash is the path as written: sqlite:///rel is relative, sqlite:////abs absolute
    return Path(unquote(parts.path)[1:])


def _bigquery_dataset(url: str) -> tuple[str, str, str | None]:
    """the dataset a ``bigquery://`` URL names.

    :param url: the URL
    :ptype url: str
    :return: the project, the dataset, and the location the URL gives or ``None``
    :rtype: tuple[str, str, str | None]
    :raises ValueError: when ``url`` is not ``bigquery://<project>/<dataset>``, or carries another option
    """
    refusal = f"a BigQuery L3 is named bigquery://<project>/<dataset>[?location=<location>]; got {url!r}"
    parts = urlsplit(url)
    dataset = unquote(parts.path).strip("/")
    try:
        options = parse_qs(parts.query, strict_parsing=True) if parts.query else {}
    except ValueError as exc:
        raise ValueError(refusal) from exc
    if parts.scheme != "bigquery" or not parts.netloc or not dataset or "/" in dataset or set(options) - {"location"}:
        raise ValueError(refusal)
    return unquote(parts.netloc), dataset, options["location"][-1] if "location" in options else None


@contextlib.asynccontextmanager
async def l3_store(
    url: str, *, pool_name: str = "l3", **pool_kwargs: Any
) -> AsyncIterator[SqlL3Backend | SqliteL3Backend | BigQueryL3Backend]:
    """the L3 ``url`` names, open for the block and closed after it.

    :param url: ``sqlite:///<path>``, a ``postgresql://`` DSN, or ``bigquery://<project>/<dataset>``
    :ptype url: str
    :param pool_name: the pool's name in logs and errors (Postgres)
    :ptype pool_name: str
    :param pool_kwargs: what else :func:`create_pool_with_startup_timeout` takes (``min_size``, ``server_settings``
        ...); refused for SQLite, which has no pool. For BigQuery, ``write_wait`` and ``transaction_limit`` alone
    :ptype pool_kwargs: Any
    :return: a :class:`SqliteL3Backend`, a :class:`SqlL3Backend` or a ``BigQueryL3Backend``
    :rtype: AsyncIterator[SqlL3Backend | SqliteL3Backend | BigQueryL3Backend]
    :raises ValueError: when the scheme is none of them, or options are given that the store does not take
    :raises ImportError: when the URL names BigQuery and the ``bigquery`` extra is not installed
    """
    scheme = urlsplit(url).scheme
    if scheme == "sqlite":
        if pool_kwargs:
            raise ValueError(f"an SQLite L3 has no pool; options {sorted(pool_kwargs)} do not apply")
        async with SqliteL3Backend(_sqlite_path(url)) as store:
            yield store
        return
    if scheme == "bigquery":
        project, dataset, location = _bigquery_dataset(url)
        if set(pool_kwargs) - _BIGQUERY_OPTIONS:
            raise ValueError(
                f"a BigQuery L3 has no pool; options {sorted(set(pool_kwargs) - _BIGQUERY_OPTIONS)} do not apply"
            )
        backend = import_extras_module(_BIGQUERY_STORE).BigQueryL3Backend
        # finding the credentials reads files and may ask the network
        async with await asyncio.to_thread(
            backend.connect, project, dataset, location=location, **pool_kwargs
        ) as warehouse:
            yield warehouse
        return
    if scheme not in _POSTGRES_SCHEMES:
        raise ValueError(
            f"an L3 URL is sqlite:///<path>, postgresql://... or bigquery://<project>/<dataset>; "
            f"got the scheme {scheme!r}"
        )
    pool_kwargs.setdefault("init", init_connection)
    pool = await create_pool_with_startup_timeout(url, pool_name=pool_name, **pool_kwargs)
    try:
        yield SqlL3Backend(pool)
    finally:
        await pool.close()
