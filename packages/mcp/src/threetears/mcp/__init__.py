"""3tears-mcp: shared Model Context Protocol framework.

per-product MCP servers compose this
framework instead of reimplementing stdio transport, JWT auth, error
mapping, and per-tool RBAC.

modules:

- :mod:`threetears.mcp.server` -- :class:`McpServer` (RBAC-gated
  wrapper over the official ``mcp.server.Server``; v1 stdio +
  v2 Streamable-HTTP entry points)
- :mod:`threetears.mcp.http_server` -- v2 Streamable-HTTP transport
  (:class:`McpHttpTransport`, :func:`build_mcp_http_app`, :func:`serve_mcp_http`,
  :func:`current_bearer_token`) running the SAME wired SDK server over
  HTTP
- :mod:`threetears.mcp.context` -- :class:`CallContext`, the per-call context a
  handler asks for by signature (progress, a client log channel, cancellation)
- :mod:`threetears.mcp.errors` -- the error model: :class:`ErrorCode`,
  :class:`ErrorCodes` (a server's closed code set and its exception mapping),
  :class:`McpToolError`, the built-in codes and :data:`ERROR_META_KEY`
- :mod:`threetears.mcp.resources` -- :class:`McpResource`,
  :class:`McpResourceTemplate`, :class:`ResourceRegistry`, :data:`ResourceProvider`,
  :class:`ResourceContent`: MCP resources, each with a required permission
- :mod:`threetears.mcp.tool` -- :class:`McpTool`, :class:`McpToolAnnotations`,
  :class:`ToolRegistry`, :data:`ToolProvider`, :data:`CallerToolProvider`, :func:`register_tool` decorator
- :mod:`threetears.mcp.http_client` -- :class:`PlatformHttpClient`
  (typed httpx with JWT login + refresh-on-401; used by both MCP
  servers and CLI scripts)
- :mod:`threetears.mcp.auth` -- :class:`Identity`,
  :class:`IdentityProvider` Protocol + :class:`EnvVarIdentityProvider`
  (v1 stdio) + :class:`BearerTokenIdentityProvider` (v2 HTTP),
  :class:`Authorizer` Protocol + :class:`LocalGrantAuthorizer`
- :mod:`threetears.mcp.rbac` -- :class:`McpToolGrantCollection` over
  the ``mcp_tool_grants`` table
- :mod:`threetears.mcp.migrations` -- platform-scope migration that
  creates ``mcp_tool_grants``

the grant store -- :class:`LocalGrantAuthorizer`, :mod:`~threetears.mcp.rbac`
and :mod:`~threetears.mcp.migrations` -- is the ``grants`` extra
(``3tears-mcp[grants]``), the one part of the package that needs core,
epoch, nats and sqlalchemy. a server that brings its own
:class:`Authorizer` installs and imports without them: the rbac names are
bound at import when the extra is installed, and reaching one without it
raises an ``ImportError`` naming the extra.
"""

from __future__ import annotations

# Version derived from pyproject.toml so the metadata is the single
# source of truth -- a future release that bumps pyproject without
# updating ``__init__.py`` can't drift the runtime ``__version__``.
# The except guard handles the rare case where the package isn't
# installed via importlib.metadata (e.g. running directly from a
# checked-out source tree without ``uv sync``); the fallback keeps
# imports working but reports ``unknown`` rather than crashing.
from importlib.metadata import PackageNotFoundError as _PackageNotFoundError
from importlib.metadata import version as _version

try:
    __version__ = _version("3tears-mcp")
except _PackageNotFoundError:  # pragma: no cover - dev fallback
    __version__ = "unknown"

from threetears.mcp.auth import (
    Authorizer,
    BearerTokenIdentityProvider,
    BearerTokenResolver,
    CallAuthorizer,
    EnvVarIdentityProvider,
    Identity,
    IdentityProvider,
    LocalGrantAuthorizer,
    PrincipalType,
    Refusal,
    ResourceAuthorizer,
    ResourceRequest,
    TokenSource,
    ToolCall,
)
from threetears.mcp.context import CallContext, CallObserver, CallRecord, LogLevel
from threetears.mcp.errors import ERROR_META_KEY, ErrorCode, ErrorCodes, McpToolError
from threetears.mcp.http_client import PlatformHttpClient, PlatformHttpError
from threetears.mcp.http_server import (
    McpHttpTransport,
    build_mcp_http_app,
    current_bearer_token,
    serve_mcp_http,
)
from threetears.mcp.resources import (
    McpResource,
    McpResourceTemplate,
    ResourceContent,
    ResourceProvider,
    ResourceReader,
    ResourceRegistry,
)
from threetears.mcp.server import McpServer, tool_error
from threetears.mcp.tool import (
    CallerToolProvider,
    McpTool,
    McpToolAnnotations,
    ToolHandler,
    ToolProvider,
    ToolRegistry,
    register_tool,
)

#: why the grant store's names are absent, when the ``grants`` extra is not installed
_GRANT_STORE_ERROR: ImportError | None = None
try:
    from threetears.mcp.rbac import (
        McpToolGrantCollection,
        McpToolGrantEntity,
        mcp_tool_grants_table,
    )
except ImportError as _exc:  # NOSILENT: the grants extra is optional; __getattr__ names it
    _GRANT_STORE_ERROR = _exc

#: names that live in :mod:`threetears.mcp.rbac`, which only the ``grants`` extra can import
_GRANT_STORE_NAMES = frozenset({"McpToolGrantCollection", "McpToolGrantEntity", "mcp_tool_grants_table"})

__all__ = [
    "ERROR_META_KEY",
    "Authorizer",
    "BearerTokenIdentityProvider",
    "BearerTokenResolver",
    "CallAuthorizer",
    "CallContext",
    "CallObserver",
    "CallRecord",
    "CallerToolProvider",
    "EnvVarIdentityProvider",
    "ErrorCode",
    "ErrorCodes",
    "Identity",
    "IdentityProvider",
    "LocalGrantAuthorizer",
    "LogLevel",
    "McpHttpTransport",
    "McpResource",
    "McpResourceTemplate",
    "McpServer",
    "McpTool",
    "McpToolAnnotations",
    "McpToolError",
    "McpToolGrantCollection",
    "McpToolGrantEntity",
    "PlatformHttpClient",
    "PlatformHttpError",
    "PrincipalType",
    "Refusal",
    "ResourceAuthorizer",
    "ResourceContent",
    "ResourceProvider",
    "ResourceReader",
    "ResourceRegistry",
    "ResourceRequest",
    "TokenSource",
    "ToolHandler",
    "ToolCall",
    "ToolProvider",
    "ToolRegistry",
    "build_mcp_http_app",
    "current_bearer_token",
    "mcp_tool_grants_table",
    "register_tool",
    "serve_mcp_http",
    "tool_error",
]


def __getattr__(name: str) -> object:
    """refuse a grant-store name the ``grants`` extra did not provide, naming the extra.

    only reached for a name not bound at import, so a grant-store name lands here only when
    :mod:`threetears.mcp.rbac` could not be imported.

    :param name: the attribute asked for
    :ptype name: str
    :return: never returns
    :rtype: object
    :raises ImportError: for a grant-store name, when the ``grants`` extra is not installed
    :raises AttributeError: for any other name
    """
    if name in _GRANT_STORE_NAMES and _GRANT_STORE_ERROR is not None:
        raise ImportError(
            f"threetears.mcp.{name} is part of the MCP grant store, which needs the grants extra: "
            "install 3tears-mcp[grants]",
        ) from _GRANT_STORE_ERROR
    raise AttributeError(f"module {__name__!r} has no attribute {name!r}")


def __dir__() -> list[str]:
    """the module's names, the grant store's included even when its extra is not installed.

    :return: sorted attribute names
    :rtype: list[str]
    """
    return sorted(set(globals()) | _GRANT_STORE_NAMES)
