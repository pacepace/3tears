"""the models unit tests' shared setup: the subscription model class is built before any test's event loop runs."""

from __future__ import annotations

import importlib.util
from collections.abc import Iterator

import pytest

#: whether the claude-cli extra is installed (the MCP floor and the workspace have it; a bare install may not)
_HAS_CLAUDE_CLI = all(
    importlib.util.find_spec(name) is not None for name in ("claude_agent_sdk", "langchain_claude_code")
)


@pytest.fixture(scope="session", autouse=True)
def _subscription_model_built() -> Iterator[None]:
    """Build the subscription chat model class once, here, outside any event loop.

    A process builds it once, on its first subscription model, and the build is about 0.3 s of CPU: inside an async
    test it held that test's loop past the loop-stall guard's limit on a loaded host, failing whichever test of a
    batch came first (#1548). A sync session fixture is where one-time setup belongs (the guard's own advice).

    :return: nothing; the session
    :rtype: Iterator[None]
    """
    if _HAS_CLAUDE_CLI:
        from threetears.models import DEFAULT_CHAT_MODEL
        from threetears.models.providers.claude_cli import create_subscription_chat

        create_subscription_chat(DEFAULT_CHAT_MODEL, "sk-ant-oat01-builtbeforeanyloop")
    yield
