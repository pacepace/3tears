"""the service's commands.

- ``python -m threetears.messaging`` serves. It ends with 75 when it has to be started again.
- ``python -m threetears.messaging migrate`` makes its tables or brings them up to date. Run it before a pod of a new version.
- ``python -m threetears.messaging add-customer <id> --administrator <person's id>=<name>`` sets a customer up. Nobody can do
  that over HTTP.
- ``python -m threetears.messaging person-code <person's id or name>`` prints a code with which a machine of theirs signs in. It is
  for the first administrator, and for one who has no machine left.
"""

from __future__ import annotations

import argparse
import asyncio
import signal
import sys
from collections.abc import Awaitable, Callable, Mapping, Sequence
from types import FrameType
from typing import Final
from uuid import UUID

import asyncpg
import uvicorn
from starlette.applications import Starlette
from starlette.middleware import Middleware
from starlette.requests import Request
from starlette.responses import JSONResponse, Response
from starlette.routing import Route

from threetears.observe import cancel_and_wait, configure_logging, get_logger
from threetears.observe.health import HealthTier
from threetears.observe.middleware import CorrelationMiddleware

from threetears.messaging.model import DirectoryRefused, KeyPurpose
from threetears.messaging.service.api import CALLS
from threetears.messaging.service.pod import Pod, open_pod
from threetears.messaging.service.refusals import CallRefused
from threetears.messaging.service.schema import migrate
from threetears.messaging.service.settings import ServiceSettings, SettingRefused

__all__ = ["main"]

log = get_logger(__name__)


def _app(pod: Pod) -> Starlette:
    """the HTTP application of an open pod.

    :param pod: the pod
    :ptype pod: Pod
    :return: the application
    :rtype: Starlette
    """

    def healthy(tier: HealthTier) -> Callable[[Request], Awaitable[Response]]:
        async def answer(_request: Request) -> Response:
            status = await pod.health.get_status(tier)
            # which part is down, and never why: anybody can read this, and the reason may name a host
            parts = {part.name: part.healthy for part in status.components}
            return JSONResponse({"healthy": status.healthy, "parts": parts}, 200 if status.healthy else 503)

        return answer

    async def unknown(_request: Request, _exc: Exception) -> Response:
        refused = CallRefused("no_such_call", "there is no such call: see docs/messaging-api.md", 404)
        return JSONResponse(refused.body(), refused.status)

    return Starlette(
        routes=[
            *(endpoint.route(pod.api) for endpoint in CALLS),
            *(Route(path, healthy(HealthTier.LIVE)) for path in ("/healthz/live", "/healthz")),
            *(Route(path, healthy(HealthTier.READY)) for path in ("/healthz/ready", "/readyz")),
        ],
        exception_handlers={404: unknown, 405: unknown},
        # each call's own id is on every line logged for it, and goes back to the caller in a header
        middleware=[Middleware(CorrelationMiddleware)],
    )


#: how long a connection nobody uses stays open. Longer than a proxy keeps one, which is a minute as a rule: whoever closes
#: first may cut off a request the other is just sending
_IDLE_SECONDS: Final[int] = 75

#: what a pod ends with that has to be started again: not 0, so that whatever restarts what failed does it
_START_AGAIN: Final[int] = 75


class _Server(uvicorn.Server):
    """a server that closes its streams as soon as it is told to stop: it would else wait for each agent to leave."""

    def __init__(self, config: uvicorn.Config, stop: Callable[[], None]) -> None:
        """serve.

        :param config: how
        :ptype config: uvicorn.Config
        :param stop: what closes the streams
        :ptype stop: Callable[[], None]
        """
        super().__init__(config)
        self._stop = stop
        self._loop = asyncio.get_running_loop()

    def handle_exit(self, sig: int, frame: FrameType | None) -> None:
        """a signal to stop.

        :param sig: the signal
        :ptype sig: int
        :param frame: where it came in
        :ptype frame: FrameType | None
        :return: nothing
        :rtype: None
        """
        self._loop.call_soon_threadsafe(self._stop)
        super().handle_exit(sig, frame)

    def end(self) -> None:
        """stop as on a signal: the pod is not ready from here on, its streams close, and no call is taken.

        :return: nothing
        :rtype: None
        """
        self._stop()
        self.should_exit = True


async def _end_once_outdated(pod: Pod, server: _Server) -> None:
    """end a pod that may have missed a right taken away. It cannot name what it missed, and a new start reads it all.

    :param pod: the pod
    :ptype pod: Pod
    :param server: what serves it
    :ptype server: _Server
    :return: nothing
    :rtype: None
    """
    why = await pod.outdated()
    server.end()
    log.error(
        "this pod may have missed who may do what, so it ends and has to be started again",
        extra={"extra_data": {"why": why, "exit_code": _START_AGAIN}},
    )


async def _serve(settings: ServiceSettings) -> bool:
    """serve until a signal stops it, or it has to be started again.

    :param settings: the settings
    :ptype settings: ServiceSettings
    :return: whether it has to be started again
    :rtype: bool
    """
    async with open_pod(settings) as pod, pod.upkeep():
        # the server sends itself the signal again once it has stopped, which would end the process before the pod is closed
        for each in (signal.SIGTERM, signal.SIGINT):
            signal.signal(each, lambda _sig, _frame: None)
        config = uvicorn.Config(
            _app(pod),
            host=settings.host,
            port=settings.port,
            lifespan="off",
            ws="none",
            log_config=None,
            access_log=False,
            server_header=False,
            timeout_graceful_shutdown=settings.stops_within,
            timeout_keep_alive=_IDLE_SECONDS,
        )
        server = _Server(config, pod.api.streams.stop)
        ending = asyncio.create_task(_end_once_outdated(pod, server))
        try:
            await server.serve()
        finally:
            outdated = ending.done()
            await cancel_and_wait(ending)
    log.info("the messaging service is closed")
    return outdated


async def _add_customer(settings: ServiceSettings, customer_id: UUID, administrators: Mapping[UUID, str]) -> None:
    """set a customer up. One that is set up already is left as it is.

    :param settings: the settings
    :ptype settings: ServiceSettings
    :param customer_id: the customer
    :ptype customer_id: UUID
    :param administrators: who is in charge of its system agents, each with their readable name
    :ptype administrators: Mapping[UUID, str]
    :return: nothing
    :rtype: None
    """
    async with open_pod(settings) as pod:
        await pod.api.directory.set_up_customer(customer_id, administrators)
    log.info("the customer is set up", extra={"extra_data": {"customer_id": f"{customer_id}"}})


async def _person_code(settings: ServiceSettings, called: str, customer_id: UUID | None, purpose: KeyPurpose) -> str:
    """a code for a machine of a person.

    :param settings: the settings
    :ptype settings: ServiceSettings
    :param called: the person's id or readable name
    :ptype called: str
    :param customer_id: their customer; ``None`` for the only one there is
    :ptype customer_id: UUID | None
    :param purpose: what its key is for
    :ptype purpose: KeyPurpose
    :return: the code, which nothing else holds
    :rtype: str
    :raises SettingRefused: when it is not said which customer, and there is not exactly one
    """
    async with open_pod(settings) as pod:
        directory = pod.api.directory
        customer = customer_id or await directory.only_customer()
        if customer is None:
            raise SettingRefused("there is no customer yet, or more than one: say which with --customer <id>")
        return await pod.api.people.make_first_code(customer, await directory.person_called(customer, called), purpose)


def _administrator(text: str) -> tuple[UUID, str]:
    """an administrator on the command line.

    :param text: ``<id>=<name>``
    :ptype text: str
    :return: the person and their name
    :rtype: tuple[UUID, str]
    :raises ValueError: when it is not that
    """
    person, _, name = text.partition("=")
    return UUID(person), name


def _arguments(given: Sequence[str] | None) -> argparse.Namespace:
    """what was asked for on the command line.

    :param given: the arguments; ``None`` for the process's own
    :ptype given: Sequence[str] | None
    :return: them, read
    :rtype: argparse.Namespace
    """
    parser = argparse.ArgumentParser(prog="python -m threetears.messaging", description="the messaging service")
    commands = parser.add_subparsers(dest="command")
    commands.add_parser("serve", help="serve (what it does when nothing is said)")
    commands.add_parser("migrate", help="make the tables, or bring them up to date")
    adding = commands.add_parser("add-customer", help="set a customer up")
    adding.add_argument("customer", type=UUID, help="the customer's id, as its people's tokens have it")
    adding.add_argument("--administrator", type=_administrator, action="append", required=True, metavar="ID=NAME")
    coding = commands.add_parser("person-code", help="print a code with which a machine of a person signs in, once")
    coding.add_argument("person", help="the person's id or readable name")
    coding.add_argument("--customer", type=UUID, help="their customer's id, when there is more than one")
    coding.add_argument(
        "--may-approve", action="store_true", help="the machine may answer approvals too: one where no agent works"
    )
    return parser.parse_args(given)


def main(given: Sequence[str] | None = None) -> None:
    """run a command.

    :param given: the arguments; ``None`` for the process's own
    :ptype given: Sequence[str] | None
    :return: nothing
    :rtype: None
    """
    asked = _arguments(given)
    configure_logging()
    try:
        settings = ServiceSettings.read()
        if asked.command == "migrate":
            asyncio.run(migrate(settings))
        elif asked.command == "add-customer":
            asyncio.run(_add_customer(settings, asked.customer, dict(asked.administrator)))
        elif asked.command == "person-code":
            purpose = KeyPurpose.APPROVE if asked.may_approve else KeyPurpose.MANAGE
            code = asyncio.run(_person_code(settings, asked.person, asked.customer, purpose))
            # the code alone, and only here: the log goes to the other stream and never has it
            sys.stdout.write(f"{code}\n")
        else:
            if asyncio.run(_serve(settings)):
                sys.exit(_START_AGAIN)
    except (SettingRefused, DirectoryRefused) as refused:
        sys.exit(f"{refused}")
    except asyncpg.UndefinedTableError:
        sys.exit("the service's tables are not there: run `python -m threetears.messaging migrate` first")
