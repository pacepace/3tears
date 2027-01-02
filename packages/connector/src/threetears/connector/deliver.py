"""handing messages to a session through another program, for one that something else drives and that has a send queue of its own.

Named in the settings, and nothing here knows what it is:

- ``deliver_command``: a program and its arguments. It gets one JSON object on its standard input, and ends with 0 when it took it.
- ``deliver_url``: an address on this machine the same JSON is posted to. Any 2xx says that it took it.

The object: ``text`` (to be given to the session as its next prompt, unchanged), ``line`` (for people), ``agent``, ``session_id`` and
``message_ids``. A message has landed when the session's next prompt or its record holds it, as with the waiting hook.
"""

from __future__ import annotations

import asyncio
import json
from typing import Any

import httpx

from threetears.observe import get_logger

from threetears.connector.places import ConnectorError, Settings
from threetears.connector.session import Session
from threetears.connector.spool import State
from threetears.connector.words import line_of

__all__ = ["Deliverer"]

log = get_logger(__name__)


class Deliverer:
    """hands on what would wake the session."""

    def __init__(self, settings: Settings, session: Session) -> None:
        """hand on through what the settings name.

        :param settings: the settings
        :ptype settings: Settings
        :param session: the session
        :ptype session: Session
        :raises ConnectorError: when the address is not on this machine: messages would be sent elsewhere in the clear
        """
        self._command = settings.deliver_command
        self._url = settings.deliver_url
        self._session = session
        if self._url is not None and httpx.URL(self._url).host not in ("localhost", "127.0.0.1", "::1"):
            raise ConnectorError("deliver_url is an address on this machine: http://127.0.0.1:<port>/...")

    async def run(self) -> None:
        """hand on each message that would wake the session, as it comes.

        :return: nothing: it runs until it is cancelled
        :rtype: None
        """
        wait = 1.0
        while True:
            await asyncio.sleep(wait)
            wait = 1.0
            text = self._session.wake("deliver")
            if text is None:
                continue
            items = [item for item in self._session.spool.that(State.SHOWN) if item.shown_by == "deliver"]
            fresh = [item for item in items if f'id="{item.id}"' in text]
            said = {
                "text": text,
                "line": "; ".join(map(line_of, fresh)),
                "agent": self._session.name,
                "session_id": self._session.session_id,
                "message_ids": [item.message_id for item in fresh],
            }
            if not await self._hand(said):
                self._session.not_woken()
                wait = 10.0
            self._session.spool.save()

    async def _hand(self, said: dict[str, Any]) -> bool:
        """hand one over.

        :param said: the object
        :ptype said: dict[str, Any]
        :return: whether it was taken
        :rtype: bool
        """
        body = json.dumps(said, ensure_ascii=False).encode()
        try:
            async with asyncio.timeout(30):
                if self._command:
                    process = await asyncio.create_subprocess_exec(
                        *self._command,
                        stdin=asyncio.subprocess.PIPE,
                        stdout=asyncio.subprocess.DEVNULL,
                        stderr=asyncio.subprocess.DEVNULL,
                    )
                    await process.communicate(body)
                    taken = process.returncode == 0
                else:
                    async with httpx.AsyncClient(trust_env=False) as http:
                        answer = await http.post(
                            str(self._url), content=body, headers={"content-type": "application/json"}
                        )
                    taken = answer.is_success
        except (OSError, TimeoutError, httpx.HTTPError) as exc:
            log.warning("a message could not be handed on", extra={"extra_data": {"why": type(exc).__name__}})
            return False
        if not taken:
            log.warning("a message was not taken by the program that hands it on; it is tried again")
        return taken
