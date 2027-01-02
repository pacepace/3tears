"""The MCP revisions a hand-written stdio server may answer ``initialize`` with.

For a server small enough not to take the MCP SDK. ``2026-07-28`` is not one of them: it has no ``initialize``, and Claude Code's MCP
client runtime does not register a server that speaks it as a channel.
"""

from __future__ import annotations

from typing import Final

__all__ = ["HANDSHAKE_REVISIONS", "MODERN_META_KEY", "negotiate"]

#: the protocol revisions the initialize handshake reaches, newest first
HANDSHAKE_REVISIONS: Final[tuple[str, ...]] = ("2025-11-25", "2025-06-18", "2025-03-26", "2024-11-05")

#: the key a 2026-07-28 request envelope carries in its ``_meta``
MODERN_META_KEY: Final = "io.modelcontextprotocol/protocolVersion"


def negotiate(requested: str | None) -> str:
    """the revision to answer an initialize with: the client's, when the handshake reaches it, else the newest that does.

    :param requested: the client's ``protocolVersion``
    :ptype requested: str | None
    :return: the revision
    :rtype: str
    """
    return requested if requested in HANDSHAKE_REVISIONS else HANDSHAKE_REVISIONS[0]
