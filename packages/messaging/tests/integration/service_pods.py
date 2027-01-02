"""the messaging service as it is deployed: processes of their own, called over HTTP by people and agents.

Each pod is ``python -m threetears.messaging`` with its settings in its environment. It shares nothing with the test, or with
another pod, but the database and NATS. People's tokens are signed by an issuer the test runs over HTTPS.
"""

from __future__ import annotations

import asyncio
import json
import os
import signal
import socket
import ssl
import sys
import threading
import time
from collections.abc import AsyncIterator, Awaitable, Callable, Iterator, Mapping
from contextlib import asynccontextmanager, contextmanager
from dataclasses import dataclass, field
from datetime import timedelta
from http.server import BaseHTTPRequestHandler, ThreadingHTTPServer
from ipaddress import ip_address
from pathlib import Path
from typing import Any
from uuid import UUID, uuid7

import asyncpg
import httpx
from cryptography import x509
from cryptography.hazmat.primitives import hashes, serialization
from cryptography.hazmat.primitives.asymmetric import ec, ed25519
from cryptography.x509.oid import NameOID
from jwt.algorithms import OKPAlgorithm

from threetears.iam.dpop_client import new_holder_key, sign_dpop_proof
from threetears.iam.tokens import (
    Ed25519Signer,
    SessionClaims,
    TokenType,
    mint_session_token,
    new_session_id,
    new_token_id,
)
from threetears.observe import cancel_and_wait

from .world import new_id, now

PUBLIC = "https://messages.test"
SECRET = "the-secret-of-this-test-and-of-nothing-else"

__all__ = [
    "PUBLIC",
    "SECRET",
    "AgentSession",
    "Issuer",
    "Machine",
    "Person",
    "Pod",
    "Service",
    "drop_schema",
    "event",
    "running_service",
]


class Issuer:
    """who signs people in: a key, and its public half over HTTPS."""

    def __init__(self, url: str, name: str = "https://sign-in.test") -> None:
        self.name = name
        self.url = url
        self.key = ed25519.Ed25519PrivateKey.generate()
        self.signer = Ed25519Signer(self.key, kid="one")

    def jwks(self) -> bytes:
        return json.dumps(
            {"keys": [OKPAlgorithm.to_jwk(self.key.public_key(), as_dict=True) | {"kid": "one"}]}
        ).encode()

    def token(self, customer: UUID, user: UUID, **changed: Any) -> str:
        """a person's token."""
        at = int(now().timestamp())
        said: dict[str, Any] = {
            "sub": f"{user}",
            "sid": new_session_id(),
            "jti": new_token_id(),
            "iss": self.name,
            "aud": (PUBLIC,),
            "iat": at,
            "exp": at + 3600,
            "type": TokenType.ACCESS,
            "auth_time": at,
            "step_up_window": 0,
            "session_started_at": at,
            "customer_id": f"{customer}",
        }
        return mint_session_token(SessionClaims(**(said | changed)), signer=self.signer)


@contextmanager
def _over_https(directory: Path) -> Iterator[tuple[Issuer, Path]]:
    """an issuer whose keys are served over HTTPS, and the certificate to trust it by."""
    key = ec.generate_private_key(ec.SECP256R1())
    name = x509.Name([x509.NameAttribute(NameOID.COMMON_NAME, "127.0.0.1")])
    at = now()
    certificate = (
        x509.CertificateBuilder()
        .subject_name(name)
        .issuer_name(name)
        .public_key(key.public_key())
        .serial_number(x509.random_serial_number())
        .not_valid_before(at - timedelta(hours=1))
        .not_valid_after(at + timedelta(days=1))
        .add_extension(x509.SubjectAlternativeName([x509.IPAddress(ip_address("127.0.0.1"))]), critical=False)
        .add_extension(x509.BasicConstraints(ca=True, path_length=None), critical=True)
        .sign(key, hashes.SHA256())
    )
    pem, secret = directory / "issuer.pem", directory / "issuer.key"
    pem.write_bytes(certificate.public_bytes(serialization.Encoding.PEM))
    secret.write_bytes(
        key.private_bytes(serialization.Encoding.PEM, serialization.PrivateFormat.PKCS8, serialization.NoEncryption())
    )
    held: list[Issuer] = []

    class Keys(BaseHTTPRequestHandler):
        def do_GET(self) -> None:
            body = held[0].jwks()
            self.send_response(200)
            self.send_header("content-length", str(len(body)))
            self.end_headers()
            self.wfile.write(body)

        def log_message(self, format: str, *args: Any) -> None:
            return

    server = ThreadingHTTPServer(("127.0.0.1", 0), Keys)
    context = ssl.SSLContext(ssl.PROTOCOL_TLS_SERVER)
    context.load_cert_chain(pem, secret)
    server.socket = context.wrap_socket(server.socket, server_side=True)
    held.append(Issuer(f"https://127.0.0.1:{server.server_address[1]}/keys"))
    thread = threading.Thread(target=server.serve_forever, daemon=True)
    thread.start()
    try:
        yield held[0], pem
    finally:
        server.shutdown()
        server.server_close()
        thread.join()


@dataclass
class Pod:
    """a running pod and how to call it."""

    process: asyncio.subprocess.Process
    base: str
    http: httpx.AsyncClient
    log: Path
    #: what it ended with each time, for one that is started again as a container is
    ended: list[int] = field(default_factory=list)
    keeper: asyncio.Task[None] | None = None

    async def call(
        self, method: str, path: str, headers: Mapping[str, str] | None = None, body: Any = None
    ) -> httpx.Response:
        return await self.http.request(method, f"{self.base}{path}", headers=dict(headers or {}), json=body)

    async def ready(self) -> None:
        async with asyncio.timeout(60):
            while True:
                assert self.keeper is not None or self.process.returncode is None, self.log.read_text()
                try:
                    if (await self.call("GET", "/healthz/ready")).status_code == 200:
                        return
                except httpx.TransportError:
                    pass  # it does not listen yet
                await asyncio.sleep(0.05)

    @property
    def outdated(self) -> int:
        """how often it ended because it may have missed something. A start that failed, as while NATS has no leader for a
        bucket yet, is not one: it ends with another code and is tried again."""
        return self.ended.count(75)

    async def ended_and_back(self, times: int, *, within: float) -> None:
        """wait until it ended by itself that often, the last time within so many seconds, and is ready again."""
        async with asyncio.timeout(within):
            while self.outdated < times:
                await asyncio.sleep(0.05)
        await self.ready()

    async def kept(self, launch: Callable[[], Awaitable[asyncio.subprocess.Process]]) -> None:
        """start it again whenever it ends, as a container's restart policy does."""
        while True:
            self.ended.append(await self.process.wait())
            self.process = await launch()

    async def kill(self) -> None:
        """end it as a crash does: no handler runs."""
        if self.keeper is not None:
            await cancel_and_wait(self.keeper)
        if self.process.returncode is None:
            self.process.send_signal(signal.SIGKILL)
            await self.process.wait()

    async def stop(self) -> float:
        """end it as a deployment does, and say how long that took."""
        began = time.monotonic()
        self.process.send_signal(signal.SIGTERM)
        await self.process.wait()
        return time.monotonic() - began


@dataclass
class Person:
    """somebody signed in."""

    service: Service
    user: UUID
    name: str

    @property
    def headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.service.issuer.token(self.service.customer, self.user)}"}

    async def call(self, method: str, path: str, body: Any = None, *, pod: Pod | None = None) -> httpx.Response:
        return await (pod or self.service.pods[0]).call(method, path, self.headers, body)

    async def does(self, method: str, path: str, body: Any = None, *, pod: Pod | None = None) -> dict[str, Any]:
        """a call that must work."""
        answer = await self.call(method, path, body, pod=pod)
        assert answer.status_code == 200, answer.text
        said: dict[str, Any] = answer.json()
        return said

    async def agent(self, name: str, *, pod: Pod | None = None, system: bool = False) -> AgentSession:
        """a new agent of theirs: its key registered, a token got, its claim made."""
        added = await self.does("POST", "/v1/agents", {"name": name, "system": system})
        session = AgentSession(pod or self.service.pods[0], added, self)
        code = (await self.does("POST", f"/v1/agents/{session.id}/codes"))["code"]
        await session.register(code)
        await session.sign_in()
        await session.claim()
        return session


@dataclass
class Machine:
    """a machine of somebody who signs in by its key."""

    service: Service
    pod: Pod
    key: ec.EllipticCurvePrivateKey
    person: str = ""
    name: str = ""
    token: str = ""

    @classmethod
    async def registered(cls, service: Service, code: str, name: str) -> Machine:
        """a new one, by a code, with its token."""
        made = cls(service, service.pods[0], new_holder_key())
        said = await made.proves("/v1/people/keys", {"code": code, "name": name})
        made.person, made.name = said["person_id"], said["name"]
        who = {"customer_id": said["customer_id"], "person_id": said["person_id"]}
        made.token = (await made.proves("/v1/people/token", who))["token"]
        return made

    async def proves(self, path: str, body: Any) -> dict[str, Any]:
        """a call that brings a proof of the key, and must work."""
        proof = {"dpop": sign_dpop_proof(self.key, htm="POST", htu=f"{PUBLIC}{path}")}
        answer = await self.pod.call("POST", path, proof, body)
        assert answer.status_code == 200, answer.text
        said: dict[str, Any] = answer.json()
        return said

    def as_person(self) -> Person:
        """the same person, for what only asks who owns an agent."""
        return Person(self.service, UUID(self.person), self.name)

    async def call(self, method: str, path: str, body: Any = None) -> httpx.Response:
        return await self.pod.call(method, path, {"authorization": f"Bearer {self.token}"}, body)

    async def does(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        """a call that must work."""
        answer = await self.call(method, path, body)
        assert answer.status_code == 200, answer.text
        said: dict[str, Any] = answer.json()
        return said


@dataclass
class AgentSession:
    """an agent's connector: its key, its token, its claim and what its stream gave it."""

    pod: Pod
    added: dict[str, Any]
    owner: Person
    key: ec.EllipticCurvePrivateKey = field(default_factory=new_holder_key)
    token: str = ""
    number: int = 0

    @property
    def id(self) -> str:
        return str(self.added["agent_id"])

    @property
    def inbox(self) -> str:
        return str(self.added["inbox"])

    @property
    def name(self) -> str:
        return str(self.added["name"])

    @property
    def headers(self) -> dict[str, str]:
        return {"authorization": f"Bearer {self.token}", "x-agent-claim": f"{self.number}"}

    def proof(self, path: str) -> dict[str, str]:
        return {"dpop": sign_dpop_proof(self.key, htm="POST", htu=f"{PUBLIC}{path}")}

    async def register(self, code: str) -> None:
        answer = await self.pod.call("POST", "/v1/agents/keys", self.proof("/v1/agents/keys"), {"code": code})
        assert answer.status_code == 200, answer.text

    async def sign_in(self) -> None:
        who = {"customer_id": self.added["customer_id"], "agent_id": self.id}
        answer = await self.pod.call("POST", "/v1/agents/token", self.proof("/v1/agents/token"), who)
        assert answer.status_code == 200, answer.text
        self.token = answer.json()["token"]

    async def claim(self, *, take_over: bool = False) -> None:
        said = {"take_over": take_over, "session": {"machine": "one"}, "capabilities": ["confirms"]}
        answer = await self.pod.call("POST", "/v1/claim", {"authorization": f"Bearer {self.token}"}, said)
        assert answer.status_code == 200, answer.text
        self.number = answer.json()["claim"]

    async def call(self, method: str, path: str, body: Any = None) -> httpx.Response:
        return await self.pod.call(method, path, self.headers, body)

    async def does(self, method: str, path: str, body: Any = None) -> dict[str, Any]:
        """a call that must work."""
        answer = await self.call(method, path, body)
        assert answer.status_code == 200, answer.text
        said: dict[str, Any] = answer.json()
        return said

    async def sends_however(self, to: str, text: str, *, within: float = 60, **more: Any) -> str:
        """send something as a connector does: again under the same id while the service is away."""
        said = {"from": self.name, "to": to, "text": text, "message_id": f"{uuid7()}", **more}
        async with asyncio.timeout(within):
            while True:
                try:
                    answer = await self.call("POST", "/v1/messages", said)
                    if answer.status_code != 503:
                        assert answer.status_code == 200, answer.text
                        return str(answer.json()["message_id"])
                except httpx.TransportError:
                    pass  # the pod ended, and is being started again
                await asyncio.sleep(0.2)

    async def sends(self, to: str, text: str, **more: Any) -> str:
        """send something, and its id."""
        sent = await self.does("POST", "/v1/messages", {"from": self.name, "to": to, "text": text, **more})
        return str(sent["message_id"])

    @asynccontextmanager
    async def stream(self) -> AsyncIterator[AsyncIterator[tuple[str, dict[str, Any]]]]:
        """its events, as they come: the name and the JSON of each."""
        headers = self.headers | {"x-confirm-receipt": "yes"}
        async with self.pod.http.stream("GET", f"{self.pod.base}/v1/stream", headers=headers) as answer:
            if answer.status_code != 200:
                raise AssertionError((await answer.aread()).decode())
            yield _events(answer)

    def of(self, event: Mapping[str, Any]) -> dict[str, Any]:
        """what says which event is meant."""
        return {"delivery_id": event["delivery_id"], "handover": event["handover"], "to": event["to"]}


async def _events(answer: httpx.Response) -> AsyncIterator[tuple[str, dict[str, Any]]]:
    name = ""
    async for line in answer.aiter_lines():
        if line.startswith("event: "):
            name = line.removeprefix("event: ")
        elif line.startswith("data: "):
            yield name, json.loads(line.removeprefix("data: "))


async def event(events: AsyncIterator[tuple[str, dict[str, Any]]], name: str, *, within: float = 20) -> dict[str, Any]:
    """the next event of a name; one of another name fails the test."""
    async with asyncio.timeout(within):
        found, body = await anext(events)
    assert found == name, (found, body)
    return body


@dataclass
class Service:
    """a running service: its pods, its customer and who signs its people in."""

    environ: dict[str, str]
    issuer: Issuer
    customer: UUID
    administrator: UUID
    http: httpx.AsyncClient
    logs: Path
    pods: list[Pod] = field(default_factory=list)

    @property
    def admin(self) -> Person:
        return Person(self, self.administrator, "root")

    async def start(self, *, port: int | None = None, restarts: bool = False, **changed: str) -> Pod:
        """one more pod. With ``restarts`` it is started again each time it ends."""
        if port is None:
            with socket.create_server(("127.0.0.1", 0)) as free:
                port = free.getsockname()[1]
        log = self.logs / f"pod-{len(self.pods)}.log"
        own = {"THREETEARS_MESSAGING_PORT": str(port), "THREETEARS_MESSAGING_HOST": "127.0.0.1", **changed}
        environ = self.environ | own

        async def launch() -> asyncio.subprocess.Process:
            with log.open("ab") as out:
                return await asyncio.create_subprocess_exec(
                    sys.executable, "-m", "threetears.messaging", env=environ, stdout=out, stderr=out
                )

        pod = Pod(await launch(), f"http://127.0.0.1:{port}", self.http, log)
        if restarts:
            pod.keeper = asyncio.create_task(pod.kept(launch))
        self.pods.append(pod)
        await pod.ready()
        return pod

    async def add_customer(self) -> None:
        """set up its customer, by the command an operator runs."""
        await self.run("add-customer", f"{self.customer}", "--administrator", f"{self.administrator}=root")

    async def run(self, *command: str) -> None:
        """a command of the service's that ends."""
        await self.says(*command)

    async def says(self, *command: str, **changed: str) -> str:
        """what a command of the service's prints. Its log is not part of it."""
        process = await asyncio.create_subprocess_exec(
            sys.executable,
            "-m",
            "threetears.messaging",
            *command,
            env=self.environ | changed,
            stdout=asyncio.subprocess.PIPE,
            stderr=asyncio.subprocess.PIPE,
        )
        said, logged = await process.communicate()
        assert process.returncode == 0, logged.decode()
        assert not said or said.decode().strip() not in logged.decode()
        return said.decode().strip()

    async def person(self) -> Person:
        """somebody new, added by themselves."""
        who = Person(self, uuid7(), f"p{new_id().hex[-10:]}")
        await who.does("POST", "/v1/people", {"name": who.name})
        return who

    def said(self) -> str:
        """everything the pods logged."""
        return "".join(pod.log.read_text() for pod in self.pods)


@asynccontextmanager
async def running_service(
    database: str,
    nats: str,
    logs: Path,
    *,
    login: Callable[[str], dict[str, str]] = lambda namespace: {},
    customer_added: bool = True,
) -> AsyncIterator[Service]:
    """a service with its tables made, a customer set up and no pod yet; ended with everything it made.

    ``login`` gives the settings its NATS asks for, for the namespace it has. Without ``customer_added`` nothing was ever
    written, until :meth:`Service.add_customer`.
    """
    tag = new_id().hex[-12:]
    customer, administrator = uuid7(), uuid7()
    with _over_https(logs) as (issuer, trusted):
        environ = {name: value for name, value in os.environ.items() if not name.startswith("THREETEARS_")} | {
            "SSL_CERT_FILE": str(trusted),
            "THREETEARS_TEST_MESSAGING_DATABASE": database,
            "TEST_SECRET": SECRET,
            "THREETEARS_MESSAGING_DATABASE_REF": "env://THREETEARS_TEST_MESSAGING_DATABASE",
            "THREETEARS_MESSAGING_DATABASE_SCHEMA": f"msgsvc_{tag}",
            "THREETEARS_MESSAGING_TOKEN_SECRET_REF": "env://TEST_SECRET",
            "THREETEARS_MESSAGING_PUBLIC_URL": PUBLIC,
            "THREETEARS_MESSAGING_TRUSTED_ISSUERS": json.dumps(
                [{"issuer": issuer.name, "jwks_url": issuer.url, "customers": [f"{customer}"]}]
            ),
            "THREETEARS_MESSAGING_MAX_TEXT": "9000",
            "THREETEARS_MESSAGING_LOOK_SECONDS": "1",
            "THREETEARS_MESSAGING_CONFIRM_SECONDS": "2",
            "THREETEARS_NATS_URL": nats,
            "THREETEARS_NATS_SUBJECT_NAMESPACE": f"ms{tag}",
            **login(f"ms{tag}"),
        }
        async with httpx.AsyncClient(timeout=30, trust_env=False) as http:
            service = Service(environ, issuer, customer, administrator, http, logs)
            try:
                await service.run("migrate")
                if customer_added:
                    await service.add_customer()
                yield service
            finally:
                for pod in service.pods:
                    await pod.kill()
                await drop_schema(database, f"msgsvc_{tag}")


async def drop_schema(database: str, schema: str) -> None:
    """take a schema away with all that is in it. YugabyteDB may refuse that while pods still write beside it."""
    conn = await asyncpg.connect(database)
    try:
        for tried in range(10):
            try:
                await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
                return
            except asyncpg.SerializationError:
                if tried == 9:
                    raise
                await asyncio.sleep(0.2)
    finally:
        await conn.close()
