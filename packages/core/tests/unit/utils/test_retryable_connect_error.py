"""the pool start's retry rule, published as ``threetears.core.utils.is_retryable_connect_error``.

a host that opens a single connection (a migration run's connect) pairs this predicate with
:func:`threetears.observe.retry_bounded`, so its connect and its pool start classify the same
failure the same way. these cases pin the rule; ``test_pg_pool_kwargs.py`` pins that the pool start
retries by it.
"""

from __future__ import annotations

import socket
import ssl

import asyncpg
import pytest

from threetears.core import utils
from threetears.core.utils import is_retryable_connect_error


class TestIsRetryableConnectError:
    """what a later attempt may not meet is retried; what it will meet again is not."""

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(TimeoutError(), id="connect-timed-out"),
            pytest.param(ConnectionRefusedError(), id="refused"),
            pytest.param(ConnectionResetError(), id="reset"),
            pytest.param(FileNotFoundError(), id="unix-socket-not-yet-created"),
            pytest.param(asyncpg.exceptions.ConnectionDoesNotExistError("dropped"), id="dropped-mid-handshake"),
            pytest.param(asyncpg.exceptions.CannotConnectNowError("starting up"), id="server-starting"),
            pytest.param(asyncpg.exceptions.TooManyConnectionsError("full"), id="out-of-connections"),
            pytest.param(asyncpg.exceptions.AdminShutdownError("shutting down"), id="server-shutting-down"),
            pytest.param(asyncpg.exceptions.OutOfMemoryError("out of memory"), id="out-of-memory"),
            pytest.param(socket.gaierror(socket.EAI_AGAIN, "temporary failure"), id="dns-not-ready"),
        ],
    )
    def test_a_transient_failure_is_retryable(self, error: Exception) -> None:
        """a failure a later attempt may not meet."""
        assert is_retryable_connect_error(error) is True

    @pytest.mark.parametrize(
        "error",
        [
            pytest.param(asyncpg.exceptions.InvalidPasswordError("wrong"), id="wrong-password"),
            pytest.param(asyncpg.exceptions.InvalidCatalogNameError("no such db"), id="missing-database"),
            pytest.param(ssl.SSLCertVerificationError("untrusted"), id="certificate-does-not-verify"),
            pytest.param(socket.gaierror(socket.EAI_NONAME, "unknown name"), id="name-does-not-exist"),
            pytest.param(ValueError("bad dsn"), id="client-side"),
        ],
    )
    def test_a_lasting_failure_is_not_retryable(self, error: Exception) -> None:
        """a failure the next attempt meets again fails on the attempt that met it."""
        assert is_retryable_connect_error(error) is False

    def test_it_is_published_from_threetears_core_utils(self) -> None:
        """the name is in the package's declared surface, beside the pool start it belongs to."""
        assert "is_retryable_connect_error" in utils.__all__
        assert "is_retryable_connect_error" in dir(utils)
