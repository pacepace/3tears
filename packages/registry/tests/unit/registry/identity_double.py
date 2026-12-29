"""the host identity the registry's tests hand its factories: a token, and the key the token names."""

from __future__ import annotations

from threetears.core.security import PopKey, generate_signing_keypair


# parity-with: threetears.registry.auth.RegistryIdentity
class HostIdentity:
    """a host identity whose two halves a test can change in place, as the host's refresh loop does.

    :param token: the token it holds; ``None`` is the state before the handshake completed
    :ptype token: str | None
    :param key: the key it holds; ``None`` is an identity that cannot prove its token
    :ptype key: PopKey | None
    """

    def __init__(
        self, token: str | None = "registry.identity.token", key: PopKey | None = PopKey(generate_signing_keypair()[0])
    ) -> None:
        self.held_token = token
        self.held_key = key
        self.closed = 0

    def token(self) -> str | None:
        """the current token."""
        return self.held_token

    def pop_key(self) -> PopKey | None:
        """the current key."""
        return self.held_key

    async def close(self) -> None:
        """count the close."""
        self.closed += 1
