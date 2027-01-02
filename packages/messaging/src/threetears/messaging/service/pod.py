"""one pod of the service: everything it is made of, opened in order and closed in the opposite one.

Nothing a pod holds is the only copy of anything, so one that is killed loses nothing. What it had handed over and nobody
confirmed is handed over again by another.
"""

from __future__ import annotations

import asyncio
from collections.abc import AsyncGenerator, Awaitable, Callable
from contextlib import AbstractAsyncContextManager, AsyncExitStack, asynccontextmanager
from dataclasses import dataclass
from datetime import timedelta
from functools import partial
from typing import Any, Final
from uuid import uuid7

import asyncpg
import httpx

from threetears.agent.acl import AclCache
from threetears.agent.acl.generation_follow import AccessTableFollowing, follow_access_tables
from threetears.agent.acl.loaders import CollectionGrantLoader, CollectionMembershipLoader
from threetears.agent.audit import AuditEvent, publish_audit
from threetears.conversations.requests import (
    CollectionRequestStore,
    ConversationRequestsCollection,
    DeliverySender,
    RequestAnswersCollection,
    RequestDeliveriesCollection,
    StreamChannel,
)
from threetears.core.collections.registry import CollectionRegistry
from threetears.core.config import DefaultCoreConfig
from threetears.core.coordination import ReplayGuard
from threetears.core.coordination.replay_anchor import CollectionReplayAnchor
from threetears.core.security import CLIENT_ISSUE_TIME_FUTURE_TOLERANCE
from threetears.epoch import EpochChangeRetention, EpochGenerationReader, EpochGenerationSource, TableFollower
from threetears.iam.stores.nats_kv import ticket_store
from threetears.iam.trusted_issuers import TrustedIssuers
from threetears.nats import NatsClient
from threetears.nats.subject_permissions import kv_key_scope_for_service
from threetears.observe import get_logger
from threetears.observe.health import HealthCheck, HealthServer, HealthTier
from threetears.scheduled_jobs import JobFireCollection, ScheduledJobCollection

from threetears.messaging.agent_keys import AgentKeys
from threetears.messaging.audit_record import AuditRecord
from threetears.messaging.claims import AgentClaims
from threetears.messaging.control import MessageControl
from threetears.messaging.directory import DirectoryTables, MessageDirectory
from threetears.messaging.messenger import Messenger
from threetears.messaging.model import Limits
from threetears.messaging.permissions import ensure_message_roles
from threetears.messaging.person_keys import PersonKeys
from threetears.messaging.rights import MessageRights
from threetears.messaging.service.api import CAPABILITIES, CODE_LASTS, MessagingApi
from threetears.messaging.service.buckets import BUCKETS, Bucket, declare_buckets
from threetears.messaging.service.door import AgentCaller, Door
from threetears.messaging.service.names import Names
from threetears.messaging.service.overview import Overview
from threetears.messaging.service.reading import Reading
from threetears.messaging.service.schema import open_nats, open_pool
from threetears.messaging.service.settings import ServiceSettings
from threetears.messaging.service.stream import AgentStreams
from threetears.messaging.upkeep import forget_runs, looking_after, upkeep_dispatch

__all__ = ["Pod", "open_pod"]

log = get_logger(__name__)

_SERVICE: Final[str] = "messaging"

#: how long a used proof is remembered: longer than one is accepted
_PROOF_SECONDS: Final[int] = 180

#: how often a pod asks itself whether it may have missed a change of who may do what. It reads only its own memory
_LOOK_SECONDS: Final[float] = 0.2

#: how long a code may wait at most: longer than any is good for
_CODES_KEPT: Final[timedelta] = CODE_LASTS + timedelta(minutes=5)


@dataclass(frozen=True, slots=True)
class Pod:
    """an open pod.

    :ivar api: what its calls are answered from
    :ivar health: whether it is alive and ready
    :ivar upkeep: what it does by itself while the block lasts, for a pod that serves
    :ivar outdated: returns once the pod may have missed who may do what, with the reason: only a new start mends that
    """

    api: MessagingApi
    health: HealthServer
    upkeep: Callable[[], AbstractAsyncContextManager[None]]
    outdated: Callable[[], Awaitable[str]]


class _NatsAudit:
    """publishes every event of the record as well, for a program that collects a deployment's."""

    def __init__(self, nats: NatsClient, namespace: str) -> None:
        """publish on a connection.

        :param nats: the connection
        :ptype nats: NatsClient
        :param namespace: what the deployment's subjects start with
        :ptype namespace: str
        """
        self._nats = nats
        self._namespace = namespace

    async def emit(self, event: AuditEvent) -> None:
        """publish one.

        :param event: the event
        :ptype event: AuditEvent
        :return: nothing
        :rtype: None
        """
        await publish_audit(event, nats_client=self._nats, namespace=self._namespace)


@asynccontextmanager
async def open_pod(settings: ServiceSettings) -> AsyncGenerator[Pod]:
    """open a pod: the database, NATS, the collections and what is made on them.

    :param settings: the settings
    :ptype settings: ServiceSettings
    :return: the pod, closed when the block ends
    :rtype: AsyncGenerator[Pod]
    """
    async with AsyncExitStack() as opened:
        pool = await open_pool(settings)
        opened.push_async_callback(pool.close)
        worker = f"{_SERVICE}-{uuid7()}"
        nats = await open_nats(settings, worker)
        opened.push_async_callback(nats.shutdown)
        kept = settings.nats.kept
        # this deployment's NATS namespace is the service's alone, so it declares the buckets its pods share
        await declare_buckets(nats, kept, codes_last=_CODES_KEPT)
        config = DefaultCoreConfig(collection_flush="ALWAYS", collection_flush_tables="")
        registry = CollectionRegistry()
        # one scope for every pod: what one wrote is what another reads
        registry.configure(l3_pool=pool, l2_client=nats, kv_key_scope=kv_key_scope_for_service(_SERVICE))
        changes = EpochChangeRetention(max_bytes=kept.max_bytes(Bucket.CHANGES), replicas=kept.replicas)
        written = EpochGenerationSource(nats, change_retention=changes)
        registry.set_generation_source(written)
        opened.push_async_callback(registry.close_collections)

        tables = DirectoryTables.over(registry, config, nats)
        roles = await ensure_message_roles(tables.roles)
        cache = AclCache(
            membership_loader=CollectionMembershipLoader(tables.members),
            grant_loader=CollectionGrantLoader(tables.assignments, tables.roles, tables.groups),
        )
        audit = AuditRecord(pool, also=_NatsAudit(nats, settings.nats.namespace) if settings.audit_stream else None)
        directory = MessageDirectory(tables, roles, cache, audit=audit)
        rights = MessageRights(tables, cache, limits=Limits(kept=settings.words_kept))

        proofs = ReplayGuard(
            nats,
            bucket_name=BUCKETS[Bucket.PROOFS].name,
            ttl_seconds=_PROOF_SECONDS,
            verifier_future_tolerance=CLIENT_ISSUE_TIME_FUTURE_TOLERANCE,
            anchor=CollectionReplayAnchor(registry, config=config),
            max_bytes=kept.max_bytes(Bucket.PROOFS),
            replicas=kept.replicas,
        )
        await proofs.bind()
        codes = await ticket_store(nats, name=BUCKETS[Bucket.CODES].name, ttl=_CODES_KEPT)
        people = PersonKeys(
            directory,
            tables,
            codes,
            proofs,
            secret=settings.token_secret.get_secret_value(),
            audience=settings.public_url,
            register_url=f"{settings.public_url}/v1/people/keys",
            token_url=f"{settings.public_url}/v1/people/token",
            code_lasts=CODE_LASTS,
            audit=audit,
        )
        keys = AgentKeys(
            directory,
            tables,
            codes,
            proofs,
            secret=settings.token_secret.get_secret_value(),
            audience=settings.public_url,
            register_url=f"{settings.public_url}/v1/agents/keys",
            token_url=f"{settings.public_url}/v1/agents/token",
            code_lasts=CODE_LASTS,
            audit=audit,
        )
        claims = AgentClaims(tables, lasts=settings.claim_lasts, audit=audit)

        deliveries = RequestDeliveriesCollection(registry, config, pool, nats_client=nats)
        store = CollectionRequestStore(
            requests=ConversationRequestsCollection(registry, config, pool, nats_client=nats),
            answers=RequestAnswersCollection(registry, config, pool, nats_client=nats),
            deliveries=deliveries,
        )
        messenger = Messenger.over(store, rights, audit=audit)
        channel = StreamChannel(heartbeat=settings.heartbeat, look_every=settings.look_every)
        sender = DeliverySender(
            broker=messenger.broker,
            store=store,
            routes={"agent": channel},
            worker=worker,
            confirm_within=settings.confirm_within,
            inbox_unread=settings.inbox_unread,
        )
        messenger.broker.add_listener(sender)

        await registry.start_invalidation_listener(nats)

        async def stop_listening() -> None:
            await registry.stop_invalidation_listener()

        opened.push_async_callback(stop_listening)
        # a right taken away on one pod is taken away on all. The log is made before it is followed, not by the first
        # write: a pod then knows where it follows from while nothing was ever written. And a pod that starts after NATS
        # lost everything makes the log again before it looks, so it never finds it lost and ends once more
        await written.start_log()
        following = follow_access_tables(registry, cache, EpochGenerationReader(nats))
        opened.push_async_callback(following.stop)
        sender.follow_rows(registry)

        keys_client = await opened.enter_async_context(httpx.AsyncClient(timeout=5.0))
        issuers = TrustedIssuers(settings.issuers, audience=settings.audience, client=keys_client)
        names = Names(tables)

        async def hello(caller: AgentCaller) -> dict[str, Any]:
            return {
                "agent_id": f"{caller.proven.agent.agent_id}",
                "claim": caller.generation,
                "capabilities": CAPABILITIES,
                "max_text": settings.max_text,
                "silent_for_at_most_seconds": settings.heartbeat,
                "confirm_within_seconds": settings.confirm_within.total_seconds(),
            }

        reading = Reading(tables, rights, messenger.broker, deliveries, names, directory)
        streams = AgentStreams(channel, sender, keys, claims, names, hello)
        opened.callback(streams.stop)
        api = MessagingApi(
            directory=directory,
            people=people,
            keys=keys,
            claims=claims,
            messenger=messenger,
            control=MessageControl(messenger, directory, audit=audit),
            reading=reading,
            overview=Overview(tables, rights, messenger, directory, reading, names),
            names=names,
            streams=streams,
            channel=channel,
            door=Door(issuers, people, keys, claims),
            max_text=settings.max_text,
        )
        fires = JobFireCollection(registry, config, nats_client=nats)
        sweeps = {
            "the record of who did what": partial(audit.forget, settings.audit_kept),
            "its own old runs": partial(forget_runs, fires),
        }
        upkeep = partial(
            looking_after,
            ScheduledJobCollection(registry, config, nats_client=nats),
            fires,
            upkeep_dispatch(messenger, sweeps=sweeps),
            nats,
            every=settings.upkeep_every,
        )
        log.info("the messaging service is open", extra={"extra_data": {"worker": worker}})
        yield Pod(api, _health(pool, nats, following, streams), upkeep, partial(_outdated, following.follower))


async def _outdated(follower: TableFollower) -> str:
    """wait until what this pod knows of who may do what can only be mended by a new start.

    :param follower: what follows the rights
    :ptype follower: TableFollower
    :return: why
    :rtype: str
    """
    while (why := follower.needs_restart) is None:
        await asyncio.sleep(_LOOK_SECONDS)
    return why


def _health(
    pool: asyncpg.Pool, nats: NatsClient, following: AccessTableFollowing, streams: AgentStreams
) -> HealthServer:
    """what makes a pod alive, and what makes it ready. It answers on the service's own port, and opens none.

    :param pool: the database
    :ptype pool: asyncpg.Pool
    :param nats: NATS
    :ptype nats: NatsClient
    :param following: whether rights taken away elsewhere are heard of
    :ptype following: AccessTableFollowing
    :param streams: whether the pod stops
    :ptype streams: AgentStreams
    :return: the checks
    :rtype: HealthServer
    """

    async def database() -> bool:
        return bool(await pool.fetchval("SELECT 1") == 1)

    return HealthServer(
        port=0,
        service_name=_SERVICE,
        checks=[
            # only what a restart mends
            HealthCheck(name="nats", probe=lambda: not nats.is_closed and nats.is_healthy, tier=HealthTier.LIVE),
            HealthCheck(name="nats_answers", probe=nats.ping, tier=HealthTier.READY, timeout_seconds=3),
            HealthCheck(name="database", probe=database, tier=HealthTier.READY, timeout_seconds=3),
            HealthCheck(name="rights_followed", probe=lambda: following.healthy, tier=HealthTier.READY),
            HealthCheck(name="not_stopping", probe=lambda: not streams.stopping, tier=HealthTier.READY),
        ],
    )
