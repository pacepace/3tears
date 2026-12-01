"""the contract for a tool pod's own events: what a pod tells a consumer outside any call.

A call's answer and its updates go back to the caller that asked. Some events have no caller: a
pod's long-running work finished, a session it serves changed state. A pod publishes those on its
own subject family, :meth:`threetears.nats.Subjects.tool_pod_events` (``{ns}.tools.events.{pod}.{event}``),
and a consumer the operator granted that pod reads them.

**Kept for a consumer that is away.** An event must outlive a consumer that is offline or restarting,
so the family is captured by one JetStream stream, ``{ns}-tool-events``, with limits retention bounded
by age and by bytes (the oldest event goes first). The registry declares it at startup
(:class:`threetears.registry.RegistryServer`). It is on memory storage, like every stream the platform
declares, so it is only as durable as the servers holding it: a broker restart that takes every copy
takes the stored events with it, and the client re-creates the stream empty. A publisher that must not
lose an event keeps it until its consumer has acted on it.

- **Publishing.** The pod publishes with ``NatsClient.jetstream_publish`` and counts an event
  published only when the broker's ``PubAck`` arrives. It sets ``Nats-Msg-Id`` to its own id for
  the event, so a retried publish inside the stream's duplicate window is stored once. Its grant
  is its own subtree alone (``tool_pod_events_pod_wildcard(pod)``), so the broker refuses an event
  under another pod's id.
- **Consuming.** A consumer is an agent pod whose operator-declared grant names the pod
  (``build_permissions(..., tool_pod_event_grants=[pod])``). Its grant is one
  :attr:`~threetears.nats.subject_permissions.JsCapability.STREAM_CONSUMER` per granted pod: the
  ONE consumer named :func:`tool_events_consumer_name` (agent, pod), whose filter, in the create
  subject, is ``{ns}.tools.events.{pod}.*`` or one event of it. Made durable, it keeps its place
  across the consumer's restarts, and acknowledged events are not delivered again. The name is
  pinned so no other agent can re-create it, and no other principal may create a consumer on the
  stream.

This module owns only the names and the default bound. It imports nothing from the NATS client,
so the registry that declares the stream and the permission map that grants it share one value.
"""

from __future__ import annotations

from typing import Final
from uuid import UUID

from threetears.nats.subjects import get_default_namespace

__all__ = [
    "TOOL_EVENTS_MAX_BYTES",
    "TOOL_EVENTS_RETENTION_SECONDS",
    "TOOL_EVENTS_STREAM_SUFFIX",
    "tool_events_consumer_name",
    "tool_events_stream_name",
]

#: stream-name suffix of the stream that holds every tool pod's events (``NatsClient.ensure_jetstream_stream``
#: layers the ``{namespace}-`` prefix on).
TOOL_EVENTS_STREAM_SUFFIX: Final[str] = "tool-events"

#: how long the stream keeps an event when the operator sets no bound: seven days, so a consumer on a machine
#: that was off over a weekend still finds what it missed.
TOOL_EVENTS_RETENTION_SECONDS: Final[float] = 7 * 24 * 60 * 60.0

#: the most bytes the stream holds when the operator sets no bound; past it the oldest event is discarded. A
#: memory stream reserves its whole bound on every server holding it, and an unbounded one grows until the
#: server's memory store is full and every memory stream on it refuses writes -- one pod publishing without
#: limit must not be able to do that.
TOOL_EVENTS_MAX_BYTES: Final[int] = 128 * 1024 * 1024


def tool_events_stream_name(*, namespace: str | None = None) -> str:
    """the full JetStream stream name holding every tool pod's events.

    :param namespace: the subject namespace; the process's default when omitted, the one the subject
        factory reads, so the stream and the subjects it captures are always in one namespace
    :ptype namespace: str | None
    :return: the namespace-prefixed stream name, ``{ns}-tool-events``
    :rtype: str
    :raises NamespaceNotConfiguredError: when no namespace is given and none is configured for this process
    """
    ns = namespace if namespace is not None else get_default_namespace()
    return f"{ns}-{TOOL_EVENTS_STREAM_SUFFIX}"


def tool_events_consumer_name(agent_id: str | UUID, pod_id: str | UUID) -> str:
    """the one consumer name an agent's grant on one tool pod's events admits.

    The grant pins it (``$JS.API.CONSUMER.CREATE.{stream}.{name}.{filter}``): a durable consumer's name is
    predictable, and a create on an existing name updates that consumer, so a grant open to any name would let one
    agent re-create another's durable and take its events. Built from both ids' uuid hex, so it is one subject token
    and two (agent, pod) pairs never share it. Every replica of the agent shares the one consumer.

    :param agent_id: the consuming agent's id, as the auth callout authenticated it
    :ptype agent_id: str | UUID
    :param pod_id: the publishing tool pod's ``tool_pods.id``
    :ptype pod_id: str | UUID
    :return: ``tool-events-{agent hex}-{pod hex}``
    :rtype: str
    :raises ValueError: if either id is not a uuid
    """
    agent = agent_id if isinstance(agent_id, UUID) else UUID(str(agent_id))
    pod = pod_id if isinstance(pod_id, UUID) else UUID(str(pod_id))
    return f"tool-events-{agent.hex}-{pod.hex}"
