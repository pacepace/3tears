"""the service on a NATS that lets in only what an operator signed: a credentials file, a small memory limit, no disk."""

from __future__ import annotations

from pathlib import Path

import pytest

from threetears.core.testing.fixtures import NATS_TEST_IMAGE
from threetears.core.testing.services import running_nats

from .nats_operator import Operator
from .service_pods import event, running_service

pytestmark = [pytest.mark.integration, pytest.mark.asyncio(loop_scope="module")]

#: what an operator who read the README gives: the five buckets fit in it, and little else would
_MEMORY = 16 * 1024 * 1024


async def test_a_credentials_file_and_what_the_readme_grants_are_enough(db_container: str, tmp_path: Path) -> None:
    """a message goes from one pod to another, and the server refuses the service nothing."""
    operator = Operator(_MEMORY)
    config = operator.config + "jetstream { store_dir: /tmp/messaging-credentials, max_mem: 64M, max_file: 64M }\n"
    with running_nats(config, image=NATS_TEST_IMAGE) as server:
        async with running_service(db_container, server.uri, tmp_path, login=operator.login(tmp_path)) as service:
            await service.start()
            other = await service.start()
            owner = await service.person()
            asks, helps = await owner.agent("asks"), await owner.agent("helps", pod=other)
            async with helps.stream() as events:
                await event(events, "hello")
                await asks.sends(helps.name, "over two pods")
                assert (await event(events, "delivery"))["text"] == "over two pods"
            assert "PERMISSIONS VIOLATION" not in service.said()
