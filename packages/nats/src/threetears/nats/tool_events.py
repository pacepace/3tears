"""the contract for a tool pod's own events: what a pod tells a consumer outside any call.

A call's answer and its updates go back to the caller that asked. Some events have no caller: a
pod's long-running work finished, a session it serves changed state. A pod publishes those on its
own subject family, :meth:`threetears.nats.Subjects.tool_pod_events` (``{ns}.tools.events.{pod}.{event}``),
and a consumer the operator granted that pod reads them.

**Durable, not best effort.** An event must outlive a consumer that is offline or restarting, so
the family is captured by one JetStream stream, ``{ns}-tool-events``, with limits retention and an
age bound. The registry declares it at startup (:class:`threetears.registry.RegistryServer`), and
the client re-creates it after a broker restart as it does every declared stream.

- **Publishing.** The pod publishes with ``NatsClient.jetstream_publish`` and counts an event
  published only when the broker's ``PubAck`` arrives. It sets ``Nats-Msg-Id`` to its own id for
  the event, so a retried publish inside the stream's duplicate window is stored once. Its grant
  is its own subtree alone (``tool_pod_events_pod_wildcard(pod)``), so the broker refuses an event
  under another pod's id.
- **Consuming.** A consumer is an agent pod whose operator-declared grant names the pod
  (``build_permissions(..., tool_pod_event_grants=[pod])``). Its grant is one
  :attr:`~threetears.nats.subject_permissions.JsCapability.STREAM_CONSUMER` per granted pod: a
  NAMED consumer whose filter, in the create subject, is ``{ns}.tools.events.{pod}.*`` or one
  event of it. A durable consumer keeps its place across the consumer's restarts; acknowledged
  events are not delivered again. No other principal may create a consumer on the stream.

This module owns only the names and the default bound. It imports nothing from the NATS client,
so the registry that declares the stream and the permission map that grants it share one value.
"""

from __future__ import annotations

from typing import Final

from threetears.nats.subjects import get_default_namespace

__all__ = [
    "TOOL_EVENTS_RETENTION_SECONDS",
    "TOOL_EVENTS_STREAM_SUFFIX",
    "tool_events_stream_name",
]

#: stream-name suffix of the stream that holds every tool pod's events (``NatsClient.ensure_jetstream_stream``
#: layers the ``{namespace}-`` prefix on).
TOOL_EVENTS_STREAM_SUFFIX: Final[str] = "tool-events"

#: how long the stream keeps an event when the operator sets no bound: seven days, so a consumer on a machine
#: that was off over a weekend still finds what it missed.
TOOL_EVENTS_RETENTION_SECONDS: Final[float] = 7 * 24 * 60 * 60.0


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
