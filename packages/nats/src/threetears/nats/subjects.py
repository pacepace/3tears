"""typed NATS subject builders.

every NATS subject produced by 3tears applications passes through this
module. callers never construct subject strings by ``f"..."`` —
:class:`Subjects` owns the format, the namespace prefix, and the
sanitization rules. this is the single point where a typo or
namespace-prefix omission gets caught.

design properties
-----------------

- :class:`Subject` is an opaque ``@dataclass(frozen=True, slots=True)``,
  not a ``str`` subclass. consumers that want the raw subject string
  call ``str(subject)``; everything else takes ``Subject`` by type.
  this means a function expecting ``Subject`` cannot accidentally be
  passed a bare interpolated string.
- :class:`Subjects` factory has one classmethod per subject family in
  the canonical 3tears topology
  (``docs/done/design-01-nats-topology.md``). adding a new family is
  one method; reformatting an existing family is one method.
- the namespace prefix (``3tears`` by default, env-driven by
  ``THREETEARS_NATS_SUBJECT_NAMESPACE``) is bound at
  :class:`NatsClient` connect time. :class:`Subjects` reads it from a
  ``ContextVar`` that the client populates; tests and library code can
  set it explicitly via :func:`set_default_namespace`.
- ``Subject.raw(...)`` is the diagnostics escape hatch — for one-off
  subjects in tests or migrations. production code that finds itself
  reaching for ``raw`` is missing a builder; add the builder.

separator sanitization
----------------------

raw segment values may contain ``.``; when interpolated they are
replaced with ``-`` so the dot separator is never overloaded.
mirror's :func:`threetears.core.namespaces.build_namespace_name`
rule.
"""

from __future__ import annotations

import hashlib
import os
import re
from dataclasses import dataclass
from typing import Final, Literal
from uuid import UUID

from threetears.nats.credential_refusal import CREDENTIAL_REFUSAL_SUBJECT_TOKEN
from threetears.nats.renewal_request import CREDENTIAL_RENEWAL_SUBJECT_TOKEN
from threetears.nats.errors import NamespaceNotConfiguredError

__all__ = [
    "DEAD_LETTER_ORIGINAL_SUBJECT_HEADER",
    "TOOL_POD_AUDIT_TOKEN",
    "PipeDirection",
    "Subject",
    "SubjectKind",
    "Subjects",
    "get_default_namespace",
    "parse_tool_pod_audit_subject",
    "sanitize_subject_segment",
    "set_default_namespace",
]

#: the header a durable consumer's dead letter carries naming the subject the message ARRIVED ON.
#: A dead letter is republished on one fixed subject, so without this the original subject -- the
#: part the broker authorised, and the only part a consumer can hold a payload's claims to -- is
#: gone. Written by the consumer wrapper from the delivered message, never from the payload, so it
#: is as trustworthy as the dead-letter subject's own publish grant.
DEAD_LETTER_ORIGINAL_SUBJECT_HEADER: Final[str] = "Threetears-Original-Subject"

#: the token after ``{ns}.audit`` that leads every audit subject a TOOL POD publishes about its
#: own work: ``{ns}.audit.tool_pod.<tool_pods.id>.<event_type>``. The hub records its own
#: ``tool_pod.create`` / ``tool_pod.update`` / ``tool_pod.delete`` events under the same token, and
#: the two never meet: a pod subject's next token is a canonical uuid, which no event verb is.
TOOL_POD_AUDIT_TOKEN: Final[str] = "tool_pod"

#: the pod token of a tool pod's own audit subject: the canonical uuid, exactly as ``str(UUID)``
#: renders it, so one pod has one spelling and the grant and the subject cannot disagree.
_POD_ID_TOKEN: Final[re.Pattern[str]] = re.compile(r"[0-9a-f]{8}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{4}-[0-9a-f]{12}")

#: what the event name of a tool pod's own event subject may be: ONE subject token, with no wildcard and no
#: separator. A consumer's grant on a pod's events filters on ``{pod}.*``, and a consumer filter may not end in
#: ``>`` (``threetears.nats.subject_permissions``), so an event of two tokens would be stored and never delivered.
_EVENT_TOKEN: Final[re.Pattern[str]] = re.compile(r"[-_a-zA-Z0-9]+")


PipeDirection = Literal["up", "down"]
"""which half of a byte-pipe stream a subject addresses.

``down`` is the direction the pod that owns the key publishes and the caller
subscribes; ``up`` is the reverse. the two are separate subjects rather than
one bidirectional subject so each side's publish grant reaches only its own
half -- see :meth:`Subjects.pipe_pod_wildcard`.
"""


SubjectKind = Literal["point", "pattern", "reply"]
"""subject category.

- ``point``: concrete fully-qualified subject (e.g.
  ``3tears.tools.heartbeat.pod-abc``). usable for both publish and
  subscribe.
- ``pattern``: contains nats wildcards (``*`` or ``>``); subscribe-only.
- ``reply``: opaque inbox returned by nats-py for request/reply paths;
  treated as opaque by every caller.
"""


# Process-wide default namespace prefix used by :class:`Subjects` when a caller
# builds a subject without threading a namespace explicitly. A plain module
# global -- deliberately NOT a ``ContextVar``: the namespace is a single
# process-wide deployment constant, and a ContextVar set at connect/startup time
# is invisible to the SIBLING task trees that serve later work (e.g. a web
# server's per-request handlers spawned by uvicorn). That invisibility silently
# broke subject resolution on those paths -- ``get_default_namespace()`` saw the
# var unset and raised even though the process had connected with a namespace.
# A module global is visible in every task/context in the process, which is what
# "process-wide" has always meant here.
_default_namespace: str | None = None


def set_default_namespace(namespace: str) -> None:
    """set the process-wide default namespace prefix used by :class:`Subjects`.

    :class:`NatsClient.connect` calls this with its configured
    ``nats_subject_namespace`` so every subject built afterwards -- in ANY task
    or async context in the process -- picks up the correct prefix without
    callers having to thread it through.

    :param namespace: subject namespace prefix; must be non-empty
    :ptype namespace: str
    :return: nothing
    :rtype: None
    :raises ValueError: if namespace is empty
    """
    if not namespace:
        raise ValueError("namespace must be non-empty")
    global _default_namespace
    _default_namespace = namespace


def _reset_default_namespace() -> None:
    """clear the process-wide default namespace back to unconfigured.

    test-isolation helper. the module global carries process-wide, so -- unlike
    the retired ContextVar, which reset itself as each test's task context went
    out of scope -- it does NOT clear between tests on its own. host test suites
    reach it through :func:`threetears.nats.testing.reset_default_namespace`,
    from autouse fixtures, to restore the unconfigured state so one test cannot
    leak a namespace into the next.

    :return: nothing
    :rtype: None
    """
    global _default_namespace
    _default_namespace = None


def get_default_namespace() -> str:
    """resolve current subject namespace prefix.

    the namespace has no default. it must be configured explicitly so two
    unconfigured deployments cannot silently collide on the same subjects
    when sharing a NATS cluster.

    resolution order:

    1. value previously set via :func:`set_default_namespace` (process-wide,
       visible in every task/context)
    2. env var ``THREETEARS_NATS_SUBJECT_NAMESPACE`` (read at call
       time, not import time, so changes during process lifetime are
       observed)

    :return: resolved namespace prefix
    :rtype: str
    :raises NamespaceNotConfiguredError: if neither source is set
    """
    if _default_namespace is not None:
        return _default_namespace
    env = os.environ.get("THREETEARS_NATS_SUBJECT_NAMESPACE")
    if env:
        return env
    raise NamespaceNotConfiguredError(
        "no NATS subject namespace configured; call set_default_namespace(), "
        "connect a NatsClient, or set THREETEARS_NATS_SUBJECT_NAMESPACE"
    )


def sanitize_subject_segment(segment: str | UUID) -> str:
    """coerce a raw segment value to a subject-safe token.

    replaces ``.`` with ``-`` so the dot separator is never
    overloaded. UUID values render as their 36-char canonical string.

    the ONE implementation of the dots-to-dash rule. it lives here rather
    than in :mod:`threetears.nats.subject_permissions` because that module
    already imports this one, so the reverse direction would be an import
    cycle at module load; and it is NOT named ``sanitize_segment`` because
    the media object-key builder's segment sanitizer
    (:func:`threetears.interfaces.media.build_object_key`) slugifies rather
    than dot-maps, and one name for two rules invites the wrong one.
    :func:`threetears.core.namespaces.sanitize_segment` delegates here.

    **not injective, and therefore never a security boundary.** ``a.b`` and
    ``a-b`` both render ``a-b``, so two distinct raw values can collapse onto
    one token. use it for display-ish segments; derive an isolation scope from
    a uuid hex (:func:`threetears.nats.subject_permissions.kv_key_scope_for`)
    instead.

    :param segment: raw segment value
    :ptype segment: str | UUID
    :return: subject-safe token
    :rtype: str
    """
    raw = str(segment)
    return raw.replace(".", "-")


def _digest_token(value: str) -> str:
    """hash a raw value into a subject-safe token.

    the SHA-256 hex digest of ``value``: ``[0-9a-f]`` only, so a value carrying
    ``.``, a space, ``*`` or ``>`` (all illegal or ambiguous in a NATS subject
    token) can neither overload the separator nor inject a wildcard.
    collision-resistant and deterministic, so two processes starting from the
    same raw value derive the same token; one-way, which costs nothing because
    both ends already hold the raw value.

    shared by :meth:`Subjects.room`, :meth:`Subjects.forward` and the
    family-scoped forward builders, so the token rule has one implementation
    rather than one per family.

    :param value: raw value to tokenize
    :ptype value: str
    :return: 64-character lowercase hex token
    :rtype: str
    """
    return hashlib.sha256(value.encode("utf-8")).hexdigest()


#: the leading component every tool namespace name carries, and the root of every
#: tool-provider node. DECLARED HERE rather than imported because
#: :mod:`threetears.core.namespaces` -- which owns the canonical
#: ``PLURAL_PREFIX_TOOL`` and every other plural prefix -- imports THIS module for
#: :func:`sanitize_subject_segment`, so the dependency runs core -> nats and cannot
#: run back. ``threetears.core.namespaces.build_tool_provider_node_name`` delegates
#: to :meth:`Subjects.tool_provider_node` for that reason, and
#: ``packages/core/tests/unit/test_tool_namespace_grammar.py`` pins this literal
#: against ``PLURAL_PREFIX_TOOL`` so the two cannot drift apart in silence.
_TOOL_PROVIDER_ROOT: Final[str] = "tools"


def _routing_token(pod_id: str | UUID) -> str:
    """render a pod-id into its tool-subject routing token(s), preserving structural dots.

    a Tool Pod's id is a single UUID token (no dots) -- :func:`sanitize_subject_segment` is a no-op for it. an
    agent's IN-PROCESS tool pod-id is the composite ``{agent_id}.{instance}`` (built by
    :meth:`Subjects.agent_inprocess_pod_id`) whose structural dot MUST survive so the subject nests
    as ``tools.internal.{agent_id}.{instance}`` under the authenticated-agent subtree the AGENT_POD
    JWT grants (``tools.internal.{agent_id}.>``). each dot-delimited token is sanitized
    independently (so a token's own characters never overload the separator) while the structural
    dot between tokens is preserved -- unlike :func:`sanitize_subject_segment`, which would collapse the composite
    to a single token and make the agent-id segment un-wildcard-matchable.

    :param pod_id: tool routing pod-id (single UUID token, or the agent composite)
    :ptype pod_id: str | UUID
    :return: dot-joined sanitized token(s)
    :rtype: str
    """
    # the pod_id is rendered into its NATS-subject routing token(s) here; a single UUID token or the
    # agent composite is split on its structural dots and each token is subject-sanitized.
    # convert at border: pod_id -> published NATS subject string
    return ".".join(sanitize_subject_segment(token) for token in str(pod_id).split("."))


@dataclass(frozen=True, slots=True)
class Subject:
    """opaque NATS subject token.

    consumers should treat instances as opaque; cast to ``str`` at the
    nats-py boundary. wrapper code in :class:`threetears.nats.NatsClient`
    is the only legitimate ``str(subject)`` call site outside of
    tests / diagnostics.

    :param path: full dotted subject (with namespace prefix already applied)
    :ptype path: str
    :param kind: subject category — point, wildcard pattern, or reply inbox
    :ptype kind: SubjectKind
    """

    path: str
    kind: SubjectKind

    def __str__(self) -> str:
        """return raw subject string for nats-py boundary.

        :return: dotted subject string
        :rtype: str
        """
        return self.path

    @classmethod
    def raw(cls, full_subject: str, *, kind: SubjectKind = "point") -> Subject:
        """construct a :class:`Subject` from an already-formatted string.

        diagnostics / migration escape hatch. production code should
        prefer a builder on :class:`Subjects`; reaching for ``raw`` is a
        signal that a new builder is missing.

        :param full_subject: pre-formatted subject string
        :ptype full_subject: str
        :param kind: subject category
        :ptype kind: SubjectKind
        :return: opaque subject token
        :rtype: Subject
        :raises ValueError: if subject string is empty
        """
        if not full_subject:
            raise ValueError("full_subject must be non-empty")
        return cls(path=full_subject, kind=kind)


def parse_tool_pod_audit_subject(subject: str, *, namespace: str) -> tuple[UUID, str] | None:
    """read the publishing pod and the event type off a tool pod's own audit subject.

    The inverse of :meth:`Subjects.tool_pod_audit_event`. Anything else -- another namespace, another
    audit family, a pod token that is not a canonical uuid, or no event type after it --
    answers ``None``, so a caller can tell "a tool pod published this" from every other subject.

    :param subject: the concrete subject a message arrived on
    :ptype subject: str
    :param namespace: the subject namespace the caller consumes under
    :ptype namespace: str
    :return: ``(pod_id, event_type)``, or ``None`` when ``subject`` is not a tool pod's own audit
        subject
    :rtype: tuple[UUID, str] | None
    """
    prefix = f"{namespace}.audit.{TOOL_POD_AUDIT_TOKEN}."
    result: tuple[UUID, str] | None = None
    if subject.startswith(prefix):
        pod_token, _, event_type = subject.removeprefix(prefix).partition(".")
        if _POD_ID_TOKEN.fullmatch(pod_token) and event_type:
            result = (UUID(pod_token), event_type)
    return result


def _ns() -> str:
    """resolve namespace prefix at builder-call time.

    :return: namespace prefix
    :rtype: str
    """
    return get_default_namespace()


def _ns_or(namespace: str | None) -> str:
    """the namespace a builder was given, or the process's default when it was given none.

    :param namespace: the caller's own namespace, or None
    :ptype namespace: str | None
    :return: namespace prefix
    :rtype: str
    """
    return namespace if namespace is not None else get_default_namespace()


class Subjects:
    """factory for every canonical 3tears / 3tears NATS subject family.

    classmethods are organized by area:

    - **agent**: hub <-> agent pod routing, registration, heartbeats
    - **tools**: tool registry, tool pod heartbeats, tool calls
    - **gateway**: AI model gateway request/reply + streaming
    - **hub**: handshake, secrets, user resolution, streaming bridge,
      usage tracking
    - **audit**: audit event publishing
    - **l3**: L3 broker query / batch / transactional
    - **acl**: ACL invalidation broadcasts
    - **namespace**: namespace catalog discovery
    - **datasource**: datasource query routing
    - **cache**: cross-pod cache invalidation
    - **config epochs**: per-domain generation-stamped reload signals
      (capabilities, catalog, MCP RBAC)
    - **deadletter**: catch-all for failed callbacks
    """

    # ------------------------------------------------------------------
    # agent (hub <-> agent pod)
    # ------------------------------------------------------------------

    @classmethod
    def agent_register(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent pod self-registration.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.agents.register``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.agents.register", kind="point")

    @classmethod
    def agent_deregister(cls, *, namespace: str | None = None) -> Subject:
        """fire-and-forget subject an agent pod publishes on graceful shutdown.

        lets a cleanly-stopping pod remove its endpoint from the router catalog
        IMMEDIATELY rather than waiting out the heartbeat timeout (the slow
        backstop that only catches ungraceful kills). every router replica
        subscribes WITHOUT a queue group so each replica's catalog drops the pod.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.agents.deregister``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.agents.deregister", kind="point")

    @classmethod
    def agent_heartbeat(cls, agent_id: str | UUID, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """publish subject for one agent pod's heartbeat.

        The ``agent_id`` leads the subject as the AUTHENTICATED segment
        (the connecting pod's token-verified agent identity); ``pod_id``
        comes from the spoofable connect name. Keying on ``agent_id``
        first means a pod can publish heartbeats only under its own
        authenticated agent and cannot forge a peer agent's heartbeat.

        :param agent_id: authenticated agent identity the pod serves
        :ptype agent_id: str | UUID
        :param pod_id: agent pod identifier
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.agents.heartbeat.{agent_id}.{pod_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns_or(namespace)}.agents.heartbeat.{sanitize_subject_segment(agent_id)}.{sanitize_subject_segment(pod_id)}",
            kind="point",
        )

    @classmethod
    def agent_heartbeat_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """wildcard subscribe pattern for all agent-pod heartbeats.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.agents.heartbeat.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.agents.heartbeat.>", kind="pattern")

    @classmethod
    def agent_reregister_request(
        cls, agent_id: str | UUID, pod_id: str | UUID, *, namespace: str | None = None
    ) -> Subject:
        """router -> agent pod nudge to re-register after deregistration.

        Published by :class:`AgentHeartbeatMonitor.handle_heartbeat` when a
        heartbeat arrives from a pod whose endpoint is missing from the
        catalog (typically because the heartbeat-timeout monitor
        deregistered the pod during a long host pause such as a laptop
        sleep, and the pod is now back alive and emitting heartbeats
        again). The agent pod subscribes to its own
        ``{agent_id}.{pod_id}``-tailed subject and runs the full
        registration handshake on receipt -- restoring the catalog
        endpoint without forcing a process restart.

        The ``agent_id`` leads the subject as the AUTHENTICATED segment so
        a pod subscribes (and the router targets) only its own agent's
        reregister channel; the spoofable ``pod_id`` can no longer stand
        alone to address a peer agent's pod.

        :param agent_id: authenticated agent identity the target pod serves
        :ptype agent_id: str | UUID
        :param pod_id: target agent pod identifier
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.agents.reregister_request.{agent_id}.{pod_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns_or(namespace)}.agents.reregister_request.{sanitize_subject_segment(agent_id)}.{sanitize_subject_segment(pod_id)}",
            kind="point",
        )

    @classmethod
    def agent_route(cls, agent_id: str | UUID) -> Subject:
        """request/reply subject for hub -> agent inbound user message.

        :param agent_id: target agent identifier
        :ptype agent_id: str | UUID
        :return: subject ``{ns}.agents.route.{agent_id}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.agents.route.{sanitize_subject_segment(agent_id)}", kind="point")

    @classmethod
    def agent_route_wildcard(cls) -> Subject:
        """wildcard subscribe pattern for all agent inbound traffic.

        :return: subject ``{ns}.agents.route.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.agents.route.>", kind="pattern")

    @classmethod
    def agent_internal(cls, agent_id: str | UUID, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """direct agent-pod inbox subject for routed traffic.

        :param agent_id: target agent identifier
        :ptype agent_id: str | UUID
        :param pod_id: target pod identifier
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.agents.internal.{agent_id}.{pod_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns_or(namespace)}.agents.internal.{sanitize_subject_segment(agent_id)}.{sanitize_subject_segment(pod_id)}",
            kind="point",
        )

    @classmethod
    def agent_turn(cls, agent_id: str | UUID) -> Subject:
        """durable JetStream subject for an inbound agent turn (resilience-task-07).

        the caller (hub) JetStream-publishes each inbound user turn here instead
        of the at-most-once ``agent_route`` request/reply; the agent-router is the
        durable consumer that forwards it to the sticky pod and acks only after
        the pod confirms completion. redelivery on pod crash / drain makes inbound
        delivery at-least-once. backed by the ``{ns}-agents-turn`` JetStream stream
        over ``{ns}.agents.turn.>`` (plus the sibling dead-letter subject from
        :meth:`agent_turn_deadletter`).

        :param agent_id: target agent identifier
        :ptype agent_id: str | UUID
        :return: subject ``{ns}.agents.turn.{agent_id}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.agents.turn.{sanitize_subject_segment(agent_id)}", kind="point")

    @classmethod
    def agent_turn_wildcard(cls) -> Subject:
        """wildcard consumer filter for every agent's inbound turns.

        the agent-router's durable consumer subscribes on this pattern to drain
        every agent's inbound turns. deliberately does NOT cover
        :meth:`agent_turn_deadletter` (a sibling token, not a ``.turn.`` child),
        so exhausted turns park in the stream WITHOUT being re-consumed
        (resilience-task-07).

        :return: subject ``{ns}.agents.turn.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.agents.turn.>", kind="pattern")

    @classmethod
    def agent_turn_deadletter(cls, *, namespace: str | None = None) -> Subject:
        """dead-letter subject for turns the router exhausted (resilience-task-07).

        a turn that stays undeliverable after the bounded redelivery budget is
        republished here. a SIBLING token of ``turn`` (not ``{ns}.agents.turn.*``)
        so :meth:`agent_turn_wildcard` does NOT match it -- the poisoned turn parks
        in the ``{ns}-agents-turn`` stream (which is declared over this subject too)
        with no consumer draining it: inspectable, not lost, not looping.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.agents.turn-deadletter``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.agents.turn-deadletter", kind="point")

    @classmethod
    def agent_complete(cls, correlation_id: str | UUID) -> Subject:
        """per-turn completion-confirmation subject the router awaits (resilience-task-07).

        the pod publishes here once the turn's result is durably produced (the
        answer is in the request/reply reply, streamed, or handed to the durable
        channel-delivery subject). the router awaits this before acking the
        durable turn message; its absence (pod crash / drain refusal / timeout)
        triggers a re-route. keyed on the per-turn ``correlation_id`` so the
        signal maps 1:1 to the turn.

        :param correlation_id: per-turn correlation identifier
        :ptype correlation_id: str | UUID
        :return: subject ``{ns}.agents.complete.{correlation_id}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.agents.complete.{sanitize_subject_segment(correlation_id)}", kind="point")

    @classmethod
    def agent_reply(cls, correlation_id: str | UUID) -> Subject:
        """per-turn caller reply inbox for the durable turn path (resilience-task-07).

        the caller subscribes here BEFORE JetStream-publishing the turn and awaits
        the synchronous answer; the router publishes the pod's reply (full answer
        for request/reply callers, ack envelope for streaming / channel callers)
        here once the turn confirms. keyed on the per-turn ``correlation_id`` so
        it is deterministic and unique per turn (no opaque inbox to thread).

        :param correlation_id: per-turn correlation identifier
        :ptype correlation_id: str | UUID
        :return: subject ``{ns}.agents.reply.{correlation_id}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.agents.reply.{sanitize_subject_segment(correlation_id)}", kind="point")

    # ------------------------------------------------------------------
    # tools (registry / tool pods)
    # ------------------------------------------------------------------

    @classmethod
    def tools_register(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for tool-pod registration with registry.

        :param namespace: the subject namespace; the process's default when omitted. explicit for a server that
            knows its own (:class:`threetears.agent.tools.ToolServer`), so two in one process never share one
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.register``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.register", kind="point")

    @classmethod
    def tools_heartbeat(cls, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """publish subject for one tool-pod's heartbeat.

        ``pod_id`` is a single UUID token for a Tool Pod, or the
        ``{agent_id}.{instance}`` composite for an agent's IN-PROCESS tool
        server (see :meth:`agent_inprocess_pod_id`); its structural dots are
        preserved (:func:`_routing_token`) so the composite nests under the
        authenticated-agent subtree the AGENT_POD JWT grants.

        :param pod_id: tool routing pod identifier (single token or composite)
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted. explicit for a server that
            knows its own (:class:`threetears.agent.tools.ToolServer`), so two in one process never share one
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.heartbeat.{pod_id}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.heartbeat.{_routing_token(pod_id)}", kind="point")

    @classmethod
    def tools_heartbeat_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """wildcard subscribe pattern for all tool-pod heartbeats.

        the ``>`` tail spans both single-token Tool Pod heartbeats
        (``tools.heartbeat.{pod_id}``) and two-token agent in-process
        heartbeats (``tools.heartbeat.{agent_id}.{instance}``), so the
        registry / health monitor sees every pod's heartbeat regardless of
        pod-id shape.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.heartbeat.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.heartbeat.>", kind="pattern")

    @classmethod
    def tools_heartbeat_agent_subtree(cls, agent_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """publish-grant pattern for an agent pod's OWN in-process tool heartbeats.

        the agent serves its in-process tools (workspace / knowledge_drafts /
        devx builtins) under the ``{agent_id}.{instance}`` composite pod-id, so
        its heartbeat publishes land on ``tools.heartbeat.{agent_id}.{instance}``.
        the auth-callout responder knows only the AUTHENTICATED ``agent_id`` (not
        the per-replica instance), so it grants this ``{agent_id}.>`` subtree:
        the pod may publish heartbeats only under its OWN authenticated agent and
        can never forge a peer agent's in-process heartbeat.

        :param agent_id: the authenticated agent identity to scope the subtree on
        :ptype agent_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.heartbeat.{agent_id}.>``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns_or(namespace)}.tools.heartbeat.{sanitize_subject_segment(agent_id)}.>", kind="pattern"
        )

    @classmethod
    def tools_discover(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent -> registry tool catalog discovery.

        :param namespace: the subject namespace; the process's default when omitted. explicit for a server that
            knows its own (:class:`threetears.agent.tools.ToolServer`), so two in one process never share one
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.discover``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.discover", kind="point")

    @classmethod
    def tools_call(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent -> registry tool invocation.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.call``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.call", kind="point")

    @classmethod
    def tools_internal(cls, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """request/reply subject for registry -> tool-pod proxied call.

        ``pod_id`` is a single UUID token for a Tool Pod, or the
        ``{agent_id}.{instance}`` composite for an agent's IN-PROCESS tool
        server; its structural dots are preserved (:func:`_routing_token`) so
        the composite renders as ``tools.internal.{agent_id}.{instance}`` --
        the registry forwards on the registered pod-id verbatim, and the
        agent's AGENT_POD JWT grants the ``tools.internal.{agent_id}.>``
        subtree, so only the authenticated agent can receive its own proxied
        in-process tool calls.

        :param pod_id: target tool routing pod identifier (single token or composite)
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted. explicit for a server that
            knows its own (:class:`threetears.agent.tools.ToolServer`), so two in one process never share one
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.internal.{pod_id}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.internal.{_routing_token(pod_id)}", kind="point")

    @classmethod
    def tools_internal_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """registry-side forward-grant pattern spanning EVERY tool pod's internal subject.

        the registry proxy forwards each agent call to the target pod's
        ``tools.internal.{pod_id}``; the ``>`` tail covers both single-token
        Tool Pods and two-token agent in-process pods
        (``tools.internal.{agent_id}.{instance}``). granted ONLY to the trusted
        registry router (never a pod), which legitimately reaches every pod.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.internal.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.internal.>", kind="pattern")

    @classmethod
    def tools_internal_agent_subtree(cls, agent_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """subscribe-grant pattern for an agent pod's OWN in-process tool calls.

        the agent's in-process tool server subscribes
        ``tools.internal.{agent_id}.{instance}``; the auth-callout responder
        knows only the AUTHENTICATED ``agent_id`` (not the per-replica
        instance), so it grants this ``{agent_id}.>`` subtree. a peer agent is
        granted only its OWN ``{peer_agent_id}.>`` subtree and can NEVER
        subscribe another agent's in-process tool-call traffic -- closing the
        wiretap a connect-name-scoped grant left open.

        :param agent_id: the authenticated agent identity to scope the subtree on
        :ptype agent_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.internal.{agent_id}.>``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns_or(namespace)}.tools.internal.{sanitize_subject_segment(agent_id)}.>", kind="pattern"
        )

    @classmethod
    def tools_probe(cls, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """request/reply subject for liveness probe against one tool pod.

        ``pod_id`` is a single UUID token for a Tool Pod, or the
        ``{agent_id}.{instance}`` composite for an agent's IN-PROCESS tool
        server; its structural dots are preserved (:func:`_routing_token`).

        :param pod_id: target tool routing pod identifier (single token or composite)
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted. explicit for a server that
            knows its own (:class:`threetears.agent.tools.ToolServer`), so two in one process never share one
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.probe.{pod_id}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.probe.{_routing_token(pod_id)}", kind="point")

    @classmethod
    def tools_probe_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """registry-side probe-grant pattern spanning EVERY tool pod's probe subject.

        the registry probes each registered pod's ``tools.probe.{pod_id}``
        during the registration reachability handshake; the ``>`` tail covers
        both single-token Tool Pods and two-token agent in-process pods. granted
        ONLY to the trusted registry router.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.probe.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.probe.>", kind="pattern")

    @classmethod
    def tools_probe_agent_subtree(cls, agent_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """subscribe-grant pattern for the registry's probe of an agent's OWN in-process pod.

        mirrors :meth:`tools_internal_agent_subtree`: the agent's in-process
        tool server subscribes ``tools.probe.{agent_id}.{instance}`` and the
        responder grants the ``{agent_id}.>`` subtree, so a pod answers
        reachability probes only for its OWN authenticated agent.

        :param agent_id: the authenticated agent identity to scope the subtree on
        :ptype agent_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.probe.{agent_id}.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.probe.{sanitize_subject_segment(agent_id)}.>", kind="pattern")

    @classmethod
    def agent_inprocess_pod_id(cls, agent_id: UUID, instance_id: str | UUID) -> str:
        """compose the NATS routing pod-id for an agent's IN-PROCESS tool server.

        Returns a plain routing-key STRING (not a :class:`Subject`):
        ``{agent_id}.{instance_id}`` with each token sanitized. This is the
        value the SDK hands :class:`ToolServer` as its ``pod_id`` when standing
        up an in-process tool server on the agent's OWN ``AGENT_POD`` connection
        (the devx ``DevInProcessStrategy`` builtins, and the prod
        ``ProdExternalPodsStrategy`` workspace + ``knowledge_drafts`` tools).

        Leading the routing-key with the AUTHENTICATED ``agent_id`` -- the same
        identity the auth-callout responder resolved from the bootstrap-token
        hash -- is what binds the in-process tool subjects
        (:meth:`tools_internal` / :meth:`tools_probe` / :meth:`tools_heartbeat`,
        which preserve the structural dot) to the authenticated agent rather
        than the spoofable connect-name pod id: they nest under the
        ``tools.internal.{agent_id}.>`` subtree the AGENT_POD JWT grants
        (:meth:`tools_internal_agent_subtree`). The ``instance_id`` tail keeps
        each replica of the same agent routable as a distinct endpoint without
        widening the grant. Tool Pods (separate ``TOOL_POD`` processes) keep
        their single-token UUID pod-id and are unaffected.

        ``agent_id`` is a :class:`UUID` and nothing else, checked at runtime too.
        The inverse, :meth:`agent_inprocess_owner_id`, accepts only a canonically
        spelled agent UUID as the first token -- the spelling every agent grant is
        keyed on -- so a composer that took a string would hand out ids the rest of
        the system refuses one step later, with an error about the pod-id rather
        than about the agent id that caused it.

        :param agent_id: the authenticated agent identity (leads the routing key)
        :ptype agent_id: UUID
        :param instance_id: this pod replica's unique instance id (the connect-name pod id)
        :ptype instance_id: str | UUID
        :return: routing pod-id string ``{agent_id}.{instance_id}``
        :rtype: str
        :raises TypeError: when ``agent_id`` is not a :class:`UUID`
        """
        if not isinstance(agent_id, UUID):
            raise TypeError(f"agent_id must be a UUID, got {type(agent_id).__name__} {agent_id!r}")
        return f"{agent_id}.{sanitize_subject_segment(instance_id)}"

    @classmethod
    def agent_inprocess_owner_id(cls, pod_id: str) -> UUID | None:
        """read the agent that owns a tool routing pod-id, or ``None`` for a Tool Pod.

        The inverse of :meth:`agent_inprocess_pod_id`, for the registry and the serving pod, which
        both have to answer "whose process is this endpoint?" from the pod-id alone.

        A Tool Pod's id is one token and it serves every caller, so it has no owner. A pod-id with
        a structural dot lives under the ``tools.{internal,probe}.{agent_id}.>`` subtree that only
        the agent named by its FIRST token is granted (:meth:`tools_probe_agent_subtree`). So an
        endpoint that passed the registry's reachability probe under a dotted id was answered by
        that agent's own connection, and the first token proves the owner without trusting
        anything the registering manifest claimed. The whole subtree belongs to that agent, so
        tokens past the second change nothing.

        A dotted id whose first token is not a canonically spelled agent UUID is refused rather
        than read as a Tool Pod. Every agent grant is keyed on ``str(agent_uuid)``, so such an id
        names no agent that could answer for it, and reading it as ownerless would make it
        callable by everyone -- the failure this method exists to prevent.

        :param pod_id: a tool routing pod-id, as registered in the catalog
        :ptype pod_id: str
        :return: the owning agent's id, or ``None`` when ``pod_id`` is a single-token Tool Pod id
        :rtype: UUID | None
        :raises ValueError: when ``pod_id`` is empty, has an empty token, or is dotted and does not
            lead with a canonically spelled UUID
        """
        tokens = pod_id.split(".")
        if not all(tokens):
            raise ValueError(f"tool routing pod-id {pod_id!r} has an empty token")
        if len(tokens) == 1:
            return None
        head = tokens[0]
        try:
            owner = UUID(head)
        except ValueError:
            raise ValueError(
                f"tool routing pod-id {pod_id!r} is dotted, so it is an agent's, but {head!r} is not an agent id"
            ) from None
        if str(owner) != head:
            # the grant is keyed on the canonical spelling; any other spelling of the same uuid is
            # a token no agent's subtree contains.
            raise ValueError(
                f"tool routing pod-id {pod_id!r} spells its agent id {head!r} non-canonically; expected {str(owner)!r}"
            )
        return owner

    # ------------------------------------------------------------------
    # tools -- asynchronous result delivery
    #
    # A request/reply answer may only be published by the connection that
    # RECEIVED the request (NATS ``allow_responses``), and a credential refresh
    # is a reconnect, so any responder whose work outlives one connection
    # lifetime loses the right to answer at the moment it finishes. The families
    # below replace that per-request right with a STANDING grant on a subject
    # the responder names with its OWN identity: derived from ids the
    # auth-callout already knows, so every refresh re-mints the identical grant
    # and reconnects stop mattering.
    #
    # Two families rather than one, because the two hops have different
    # responder shapes:
    #
    # - ``tools.result.{pod_id}.{call_id}`` -- pod -> registry. The responder is
    #   a NAMED pod, so the subject carries the responder's id and only that pod
    #   holds the publish grant. The caller subscribes the exact subject it
    #   dispatched, so it accepts a result only from the pod it called.
    # - ``tools.reply.{agent_id}.{call_id}`` -- registry -> agent. The responder
    #   is an ANONYMOUS member of the ``registry`` queue group; the caller cannot
    #   know which replica will take the call, so it cannot subscribe a
    #   responder-named subject in advance. The subject therefore carries the
    #   CALLER's authenticated agent id (the shape ``gateway.stream.{agent_id}.
    #   {correlation_id}`` already uses): the registry publishes ``*.*`` and each
    #   agent subscribes only its OWN ``{agent_id}.*``, so no pod can forge into
    #   it and no agent can read a peer's results. The registry additionally
    #   refuses a caller-supplied subject that does not name the caller's
    #   VERIFIED agent id, so the wildcard is never a way to redirect a result.
    #
    # ``call_id`` is per-CALL, not the per-turn ``correlation_id``: one turn can
    # dispatch several tool calls, so a correlation-keyed subject would collide
    # between them and hand a caller the wrong tool's result.
    # ------------------------------------------------------------------

    @classmethod
    def tools_result(cls, pod_id: str | UUID, call_id: str | UUID) -> Subject:
        """durable result subject one tool pod publishes ONE call's answer to.

        the pod holds a standing publish grant on its own
        :meth:`tools_result_pod_wildcard` subtree, so the right to deliver
        survives every credential refresh -- unlike the request/reply inbox,
        where the right dies with the connection that received the call.

        ``pod_id`` is a single UUID token for a Tool Pod, or the
        ``{agent_id}.{instance}`` composite for an agent's IN-PROCESS tool
        server; its structural dots are preserved (:func:`_routing_token`) so
        the composite nests under the ``tools.result.{agent_id}.>`` subtree the
        AGENT_POD JWT grants.

        :param pod_id: answering tool routing pod identifier (single token or composite)
        :ptype pod_id: str | UUID
        :param call_id: per-call identifier minted by the caller (never the per-turn
            correlation id, which is not unique across a turn's tool calls)
        :ptype call_id: str | UUID
        :return: subject ``{ns}.tools.result.{pod_id}.{call_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns()}.tools.result.{_routing_token(pod_id)}.{sanitize_subject_segment(call_id)}",
            kind="point",
        )

    @classmethod
    def tools_result_pod_wildcard(cls, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """standing publish-grant pattern for ONE tool pod's own results.

        minted from the pod's own id at every connect, so a reconnect re-mints
        the identical grant. only this pod holds it, so no pod can forge a
        result into another pod's in-flight call.

        :param pod_id: the connecting pod's own routing identifier
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted. explicit for a server that
            knows its own (:class:`threetears.agent.tools.ToolServer`), so two in one process never share one
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.result.{pod_id}.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.result.{_routing_token(pod_id)}.>", kind="pattern")

    @classmethod
    def tools_result_agent_subtree(cls, agent_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """standing publish-grant pattern for an agent pod's OWN in-process tool results.

        mirrors :meth:`tools_internal_agent_subtree`: an agent serving tools
        in-process answers under the ``{agent_id}.{instance}`` composite pod-id,
        and the auth-callout knows only the AUTHENTICATED ``agent_id``, so the
        grant is the ``{agent_id}.>`` subtree. a peer agent gets only its own
        subtree and can never publish a result under another agent's identity.

        :param agent_id: the authenticated agent identity to scope the subtree on
        :ptype agent_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.result.{agent_id}.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.result.{sanitize_subject_segment(agent_id)}.>", kind="pattern")

    @classmethod
    def tools_result_wildcard(cls) -> Subject:
        """pattern spanning EVERY pod's result subtree.

        the stream declaration's subject filter -- the registry declares one
        JetStream stream over this family so a result published while the caller
        is mid-reconnect is retained rather than dropped. NOT granted as a
        subscribe permission to anyone: the registry consumes each result
        through a JetStream pull consumer delivered on its own scoped inbox, so
        it needs no standing subscribe right on the family itself.

        :return: subject ``{ns}.tools.result.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.tools.result.>", kind="pattern")

    @classmethod
    def tools_reply(cls, agent_id: str | UUID, call_id: str | UUID) -> Subject:
        """durable reply subject the registry publishes ONE call's answer to.

        keyed on the CALLING agent rather than the answering registry replica:
        ``{ns}.tools.call`` is queue-grouped, so the caller cannot know which
        replica will serve it and cannot subscribe a responder-named subject
        before dispatching. the registry validates that a caller-supplied
        subject names the caller's VERIFIED agent id before publishing to it.

        :param agent_id: the calling agent's authenticated identity
        :ptype agent_id: str | UUID
        :param call_id: per-call identifier minted by the caller
        :ptype call_id: str | UUID
        :return: subject ``{ns}.tools.reply.{agent_id}.{call_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns()}.tools.reply.{sanitize_subject_segment(agent_id)}.{sanitize_subject_segment(call_id)}",
            kind="point",
        )

    @classmethod
    def tools_reply_agent_subtree(cls, agent_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """the tool-reply family belonging to ONE agent.

        the ownership prefix the registry validates a caller-supplied delivery subject against, built
        here rather than assembled by hand so the check can never drift from what
        :meth:`tools_reply` produces. a single ``*`` tail, not ``>``: the family is exactly two tokens
        deep, and widening it would match a future sibling family under the same prefix.

        :param agent_id: the authenticated agent identity to scope on
        :ptype agent_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.reply.{agent_id}.*``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.reply.{sanitize_subject_segment(agent_id)}.*", kind="pattern")

    @classmethod
    def tools_reply_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """registry-side publish-grant pattern spanning EVERY agent's reply subject.

        the mirror of :meth:`tools_internal_wildcard`: one registry connection
        fronts every agent, so there is no per-connection list of agent ids to
        mint exact literals from. the two-token ``*.*`` shape is deliberate --
        it names the family precisely and is granted ONLY to the trusted
        registry, which already reaches every pod. the containment that matters
        is at the registry itself, which refuses to publish to a subject not
        naming the call's VERIFIED agent id.

        also the second subject the results stream is declared over.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.reply.*.*``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.reply.*.*", kind="pattern")

    # ------------------------------------------------------------------
    # tool call updates: progress and log entries while a call runs
    #
    # The same two-hop shape as the durable result pair above, for the same
    # reasons: the reply inbox takes ONE response and dies with the connection
    # that received the request, so a stream of updates cannot ride it.
    #
    # - ``tools.progress.{pod_id}.{call_id}`` -- pod -> registry, named with the
    #   publishing pod's own id on a standing grant, so no pod can forge an update
    #   into another pod's call.
    # - ``tools.updates.{caller_id}.{call_id}`` -- registry -> caller, named with
    #   the caller's verified id; each caller subscribes only its own subtree, and
    #   the registry refuses a caller-supplied subject that names anyone else.
    #
    # Core NATS, not JetStream: an update is best effort and worth nothing once
    # its call has answered.
    # ------------------------------------------------------------------

    @classmethod
    def tools_progress(cls, pod_id: str | UUID, call_id: str | UUID) -> Subject:
        """the subject one tool pod publishes ONE call's updates to.

        ``pod_id`` is a single token for a Tool Pod or the ``{agent_id}.{instance}`` composite for an agent's
        in-process tool server, as in :meth:`tools_result`.

        :param pod_id: the publishing pod's routing identifier (single token or composite)
        :ptype pod_id: str | UUID
        :param call_id: per-forward identifier the registry mints
        :ptype call_id: str | UUID
        :return: subject ``{ns}.tools.progress.{pod_id}.{call_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns()}.tools.progress.{_routing_token(pod_id)}.{sanitize_subject_segment(call_id)}",
            kind="point",
        )

    @classmethod
    def tools_progress_pod_wildcard(cls, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """standing publish-grant pattern for ONE tool pod's own call updates.

        :param pod_id: the connecting pod's own routing identifier
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.progress.{pod_id}.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.progress.{_routing_token(pod_id)}.>", kind="pattern")

    @classmethod
    def tools_progress_agent_subtree(cls, agent_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """standing publish-grant pattern for an agent pod's OWN in-process tool updates.

        mirrors :meth:`tools_result_agent_subtree`: the in-process server runs under the ``{agent_id}.{instance}``
        composite, and the auth callout knows only the authenticated ``agent_id``.

        :param agent_id: the authenticated agent identity
        :ptype agent_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.progress.{agent_id}.>``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns_or(namespace)}.tools.progress.{sanitize_subject_segment(agent_id)}.>", kind="pattern"
        )

    @classmethod
    def tools_progress_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """pattern spanning EVERY pod's updates: the registry's subscribe grant.

        the registry subscribes one exact subject per forwarded call that asked for updates; the grant is the
        family because one registry connection fronts every pod.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.progress.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.progress.>", kind="pattern")

    @classmethod
    def tools_updates(cls, caller_id: str | UUID, call_id: str | UUID) -> Subject:
        """the subject the registry relays ONE call's updates to, named with the calling principal's id.

        :param caller_id: the calling principal's authenticated identity (an agent's id, a tool pod's id)
        :ptype caller_id: str | UUID
        :param call_id: per-call identifier the caller mints
        :ptype call_id: str | UUID
        :return: subject ``{ns}.tools.updates.{caller_id}.{call_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns()}.tools.updates.{sanitize_subject_segment(caller_id)}.{sanitize_subject_segment(call_id)}",
            kind="point",
        )

    @classmethod
    def tools_updates_caller_subtree(cls, caller_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """the updates family belonging to ONE caller: its subscribe grant, and the prefix the registry checks.

        a single ``*`` tail, as :meth:`tools_reply_agent_subtree` has.

        :param caller_id: the calling principal's authenticated identity
        :ptype caller_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.updates.{caller_id}.*``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns_or(namespace)}.tools.updates.{sanitize_subject_segment(caller_id)}.*", kind="pattern"
        )

    @classmethod
    def tools_updates_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """registry-side publish-grant pattern spanning EVERY caller's updates.

        the containment is the registry's: it relays only to a subject naming the call's verified caller.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.updates.*.*``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.updates.*.*", kind="pattern")

    # ------------------------------------------------------------------
    # a tool pod's own events: what it tells a consumer outside any call
    #
    # ``tools.events.{pod_id}.{event}`` -- named with the publishing pod's
    # own ``tool_pods.id`` on a standing grant, so no pod can publish under
    # another pod's id. JetStream, not core NATS: the family is captured by
    # the ``{ns}-tool-events`` stream (``threetears.nats.tool_events``), so an
    # event outlives a consumer that is offline. A consumer reads a pod's
    # events only when its grant names that pod.
    # ------------------------------------------------------------------

    @classmethod
    def tool_pod_events(cls, pod_id: str | UUID, event: str, *, namespace: str | None = None) -> Subject:
        """the subject one tool pod publishes one kind of its own events on.

        :param pod_id: the publishing tool pod's ``tool_pods.id``
        :ptype pod_id: str | UUID
        :param event: the event's name: one subject token of letters, digits, ``-`` and ``_``
        :ptype event: str
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.events.{pod_id}.{event}``
        :rtype: Subject
        :raises ValueError: if ``pod_id`` is not a uuid, or ``event`` is not one such token
        """
        if not _EVENT_TOKEN.fullmatch(event):
            raise ValueError(
                f"a tool pod's event name is one subject token matching {_EVENT_TOKEN.pattern}, got {event!r}; "
                f"a consumer's grant filters on one token after the pod id, so any other shape is never delivered"
            )
        prefix = cls.tool_pod_events_pod_wildcard(pod_id, namespace=namespace).path.removesuffix("*")
        return Subject(path=f"{prefix}{event}", kind="point")

    @classmethod
    def tool_pod_events_pod_wildcard(cls, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """every event subject of ONE tool pod: the pod's publish grant, and a granted consumer's filter.

        A single ``*`` tail, not ``>``, as :meth:`tools_reply_agent_subtree` has: a consumer grant's filter
        may not carry ``>``, and the pod's publish grant is kept to exactly what a consumer can be granted.

        :param pod_id: the tool pod's ``tool_pods.id``
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.events.{pod_id}.*``
        :rtype: Subject
        :raises ValueError: if ``pod_id`` is not a uuid -- a token rendered from anything else is not
            provably one pod's
        """
        # convert at border: the pod id becomes one subject token, canonicalised first so a pod given in upper
        # case or without hyphens still names its one granted subtree, as tool_pod_audit_wildcard does
        pod_token = str(pod_id if isinstance(pod_id, UUID) else UUID(str(pod_id)))
        return Subject(path=f"{_ns_or(namespace)}.tools.events.{pod_token}.*", kind="pattern")

    @classmethod
    def tool_pod_events_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """every tool pod's events: the subjects the ``{ns}-tool-events`` stream captures.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.tools.events.>``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.tools.events.>", kind="pattern")

    # ------------------------------------------------------------------
    # gateway (AI model gateway)
    # ------------------------------------------------------------------

    @classmethod
    def gateway_completion(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for completion request to AI gateway.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.gateway.completion``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.gateway.completion", kind="point")

    @classmethod
    def gateway_embedding(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for embedding request to AI gateway.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.gateway.embedding``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.gateway.embedding", kind="point")

    @classmethod
    def gateway_health(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for gateway health check.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.gateway.health``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.gateway.health", kind="point")

    @classmethod
    def gateway_stream(cls, agent_id: str | UUID, correlation_id: str | UUID) -> Subject:
        """publish subject for gateway -> agent token streaming.

        The ``agent_id`` leads the subject as the AUTHENTICATED segment so
        an agent subscribes only its OWN gateway token streams; a bare
        ``gateway.stream.*`` wildcard would let any agent sniff every
        customer's in-flight token stream.

        :param agent_id: authenticated agent the stream is destined for
        :ptype agent_id: str | UUID
        :param correlation_id: correlation identifier shared with originating request
        :ptype correlation_id: str | UUID
        :return: subject ``{ns}.gateway.stream.{agent_id}.{correlation_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns()}.gateway.stream.{sanitize_subject_segment(agent_id)}.{sanitize_subject_segment(correlation_id)}",
            kind="point",
        )

    # ------------------------------------------------------------------
    # hub (handshake, user resolve, secrets, streaming bridge, usage)
    # ------------------------------------------------------------------

    @classmethod
    def hub_handshake(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent / tool-pod handshake with hub.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.handshake``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.handshake", kind="point")

    @classmethod
    def hub_jwks(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for the Hub identity-token JWKS fetched by verifiers.

        The registry proxy + tool pods request this to fetch the public keys identity tokens are
        signed under, then verify tokens against it before RBAC (platform-auth Option B).

        :param namespace: the subject namespace; the process's default when omitted. explicit for a client that
            knows its own (the resolvers and JWKS provider a :class:`threetears.agent.tools.ToolServer` provisions)
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.jwks``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.jwks", kind="point")

    @classmethod
    def hub_secrets_request(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for encrypted secret delivery from hub.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.secrets.request``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.secrets.request", kind="point")

    @classmethod
    def hub_user_resolve(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for user identity lookup against hub.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.user.resolve``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.user.resolve", kind="point")

    @classmethod
    def hub_object_commit(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for committing a produced object to the hub catalog.

        The agent sends its produced-object handle here (Path-2); the hub verifies
        the agent's session, derives the owning customer server-side, asserts the
        object key is under that tenant, and writes the ``objects`` row.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.object.commit``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.object.commit", kind="point")

    @classmethod
    def hub_object_resolve(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for resolving an object id to its stored key.

        The consuming agent asks the hub to resolve an ``object_id`` to its
        ``s3_key`` (Path-2 S0 keystone); the hub verifies the agent's session,
        derives the owning customer, and returns the key only when the row is
        owned by that tenant (fail-closed).

        :param namespace: the subject namespace; the process's default when omitted. explicit for a client that
            knows its own (the resolvers and JWKS provider a :class:`threetears.agent.tools.ToolServer` provisions)
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.object.resolve``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.object.resolve", kind="point")

    @classmethod
    def hub_memory_namespace_ensure(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for materializing an agent's memory namespace row.

        The AGENT asks the hub to resolve-or-create the ``memory``-type row in
        the hub's ``namespaces`` table for its own ``(agent, customer)`` pair, so no
        agent process writes the platform control plane itself. The agent forwards
        its ``identity_token``; the hub verifies it, derives the owning agent +
        customer from the signed claims, REFUSES a body that states a different
        pair, and replies with the resolved row. Request/reply rather than publish
        because the caller cannot proceed without the resolved namespace: an
        authorization decision is made against it on the very next statement.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.memory.namespace.ensure``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.memory.namespace.ensure", kind="point")

    @classmethod
    def hub_engagement_scope(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for resolving an engagement's authorized target scope.

        A consuming TOOL POD asks the hub for the in-scope targets of the
        ``engagement_id`` on its call context (engagement scope, consumer A of
        the §2 keystone). The pod has no hub session of its own, so it forwards
        the invoking agent's ``identity_token``; the hub verifies it, derives the
        owning customer from the signed claim, and returns the active target set
        only when the engagement is owned by that tenant (fail-closed). The
        read-side twin of :meth:`hub_object_resolve`.

        :param namespace: the subject namespace; the process's default when omitted. explicit for a client that
            knows its own (the resolvers and JWKS provider a :class:`threetears.agent.tools.ToolServer` provisions)
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.engagement.scope``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.engagement.scope", kind="point")

    @classmethod
    def hub_audit_anonymize(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for anonymizing the audit rows an agent published.

        An AGENT pod erasing a person asks the hub to anonymize the platform audit rows
        that agent published about them (``threetears.agent.audit.request_audit_anonymization``).
        The agent forwards its ``identity_token``; the hub verifies it, derives the agent
        from the signed claims, refuses a body naming a different agent, and touches only
        rows whose agent is the verified caller.

        Under ``hub.`` and never under ``audit.``: the durable audit stream captures
        ``{ns}.audit.>``, so a request there would be persisted and consumed as an event.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.audit.anonymize``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.audit.anonymize", kind="point")

    @classmethod
    def hub_geo_layers_reloaded(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a tool pod reporting reloaded geography shapes.

        A tool pod that registered platform geography layers (``geo:`` in its
        ``tables.yaml``) loads a new generation of their shapes and then reports it
        (``threetears.datasources.geo_reload.report_geo_layers_reloaded``). The pod
        forwards its hub ``identity_token``; the hub verifies it, checks that the pod
        owns the provider namespace each layer is registered under, and moves each
        layer's tile version to the reported generation, so clients fetch new tiles.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.geo.layers.reloaded``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.geo.layers.reloaded", kind="point")

    @classmethod
    def hub_object_store_declare(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a tool pod asking the hub to declare its own Object Store.

        A pod holds no stream-management verb, so it cannot create the Object Store bucket and the
        pointer bucket its grant names (``{ns}-{pod scope}-objects`` and ``-pointers``). It asks
        here (``threetears.nats.object_store_requests.declare_pod_object_store``), forwarding its
        hub ``identity_token``; the hub verifies it and declares both, composed under the VERIFIED
        pod's scope -- the request names no bucket.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.object_store.declare``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.object_store.declare", kind="point")

    @classmethod
    def hub_object_store_retire(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a tool pod asking the hub to delete objects it no longer serves.

        Deleting an object purges stream subjects, a management verb only the hub holds. The pod
        names the objects (``threetears.nats.object_store_requests.retire_pod_objects``) and
        forwards its ``identity_token``; the hub deletes them from the VERIFIED pod's own bucket
        only, and sweeps chunks a failed write left behind.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.object_store.retire``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.object_store.retire", kind="point")

    @classmethod
    def hub_collection_keys_purge(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a tool pod asking the hub to purge keys it retired from the collections bucket.

        A KV delete leaves a marker message, and on the shared ``{ns}-collections`` bucket nothing
        else removes it; a filtered stream purge leaves nothing, but it is a management verb only the
        hub holds. The pod names the keys RELATIVE to its own scope
        (``threetears.nats.collection_key_requests.purge_pod_collection_keys``) and forwards its
        ``identity_token``; the hub composes each subject under the VERIFIED pod's scope, so the
        request buys reach and never authority.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.collection_keys.purge``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.collection_keys.purge", kind="point")

    @classmethod
    def hub_cache_index_moved(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a tool pod telling the hub that a customer's cached index moved.

        A pod that serves an index a CDN caches (a report's newest version, named per customer) moves it
        to a new version; the hub, which owns the CDN, purges that customer's cached index so viewers
        read the new one (``threetears.nats.cache_index_requests.report_cache_index_moved``). The pod
        forwards its ``identity_token``; the hub verifies it and purges only what the verified pod
        serves, so the request buys reach and never authority.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.cache.index.moved``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.cache.index.moved", kind="point")

    @classmethod
    def hub_owed_file_written(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a tool pod telling the hub it wrote an owed delta file.

        A bracket's owed ``keys`` file holds its table's quiet-time cleanup until its owner writes it
        (``threetears.core.collections.owed_holds``); the owning pod reports it written
        (``threetears.nats.owed_file_requests.report_owed_file_written``) and the hub removes the hold from
        the VERIFIED pod's own schema. The pod forwards its ``identity_token``; the request names no
        schema, so it buys reach and never authority.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.owed.file.written``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.owed.file.written", kind="point")

    @classmethod
    def hub_listed_records_remove(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a tool pod asking the hub to remove from the epoch change log the records of a
        table its durable list of delta files holds.

        A listed table's records are appended kept (``Nats-TTL: never``) until the list holds them (plan 2 T7b); the
        writing pod asks (``threetears.nats.listed_record_requests.ask_remove_listed_records``) and the hub removes the
        table's records under the keys the VERIFIED pod reads it by, up to how far the log has aged out
        (``threetears.epoch.EpochGenerationSource.remove_listed``). The pod forwards its ``identity_token``; the request
        names no key, so it buys reach and never authority, and no pod holds a purge of the shared log.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.epoch.listed.remove``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.epoch.listed.remove", kind="point")

    @classmethod
    def hub_channel_engagement_default_resolve(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for resolving a channel's default engagement.

        A consuming AGENT RUNTIME asks the hub, at the tool-call stamp seam,
        which engagement a conversation's channel is bound to, so a scan
        authorizes against an explicitly-selected engagement rather than the
        customer's unattributed default scope. The agent forwards its
        ``identity_token``; the hub verifies it, derives the owning customer,
        and returns the bound engagement id (or none) for that channel.
        READ ONLY: there is no NATS write twin. An operator binds or clears a
        channel's default over the hub's authenticated admin HTTP surface, so
        an agent reads the binding it can never write.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.channel.engagement.default.resolve``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.channel.engagement.default.resolve", kind="point")

    @classmethod
    def hub_approval_record(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for recording a pending human-approval marker.

        A consuming AGENT records a conversation request with the hub: an
        approval of the tool calls it PAUSED on (a ``requires_confirmation``
        gate), a question, or a message. The body is
        :class:`threetears.conversations.requests.wire._RequestRecordBody`, which still
        reads the approval-only body older agents send. The agent forwards its
        ``identity_token``; the hub verifies it, derives the owning customer and
        the asking agent, records the request through the conversation-requests
        broker, and audits it. Mirrors the auth path of
        :meth:`hub_engagement_scope`.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.approval.record``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.approval.record", kind="point")

    @classmethod
    def hub_approval_resolve(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for resolving an operator reply against a pending approval.

        The channel router (sandboxed, NATS-only) forwards an inbound reply for a
        conversation that may hold an open request. The body is
        :class:`threetears.conversations.requests.wire._RequestResolveBody`. The hub
        finds the request, reads the answer (typed approve/deny words, structured
        decisions, or a question's value), checks the replier fills one of the
        request's addresses (for a tool gate, ``tool.approve`` on each gated
        tool's namespace), audits it, lets the request's policy settle it, and
        returns the resume value to inject onto the agent's resume rail. Keeps DB
        + ACL + audit HUB-side, out of the adapter sandbox.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.approval.resolve``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.approval.resolve", kind="point")

    @classmethod
    def hub_request_withdraw(cls) -> Subject:
        """request/reply subject for an agent withdrawing its own conversation request.

        The asking agent takes back a request it recorded on
        :meth:`hub_approval_record` (the question is moot, the call no longer
        wanted). The body is
        :class:`threetears.conversations.requests.wire._RequestWithdrawBody`; the hub
        verifies the forwarded ``identity_token`` and withdraws only a request
        whose asker is that agent. Not granted to any principal until a
        consumer publishes on it.

        :return: subject ``{ns}.hub.request.withdraw``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.hub.request.withdraw", kind="point")

    @classmethod
    def hub_request_events(cls) -> Subject:
        """fan-out subject the hub publishes a conversation request's every state change on.

        A channel showing a request (an approval card, a question) follows it
        here to update or close the card. The body is
        :class:`threetears.conversations.requests.wire._RequestEventBody`. Not granted
        to any principal until a consumer subscribes to it.

        :return: subject ``{ns}.hub.request.events``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.hub.request.events", kind="point")

    @classmethod
    def hub_channel_installs(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a channel adapter to fetch its installs.

        the adapter is sandboxed (NATS-only, no DB credentials), so it
        asks the hub for the active bot installs of a channel type
        (bot token refs + the agent each routes to) instead of reading
        ``channel_configs`` directly.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.channel.installs``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.channel.installs", kind="point")

    @classmethod
    def channels_deliver(cls, channel_type: str, *, namespace: str | None = None) -> Subject:
        """durable JetStream subject for an agent answer awaiting channel delivery.

        the agent publishes a finished answer here (with the channel routing
        lifted off the inbound message) on completion; the channel adapter is a
        durable consumer that posts it to the destination thread. durable so an
        answer that completes while the adapter is restarting is redelivered,
        never lost. backed by the ``{ns}-channels-deliver`` JetStream stream
        over ``{ns}.channels.deliver.*``.

        :param channel_type: channel family (e.g. ``slack``, ``discord``)
        :ptype channel_type: str
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.channels.deliver.{channel_type}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns_or(namespace)}.channels.deliver.{sanitize_subject_segment(channel_type)}",
            kind="point",
        )

    @classmethod
    def channels_deliver_wildcard(cls) -> Subject:
        """wildcard subject covering every channel-delivery family.

        the JetStream ``{ns}-channels-deliver`` stream is declared over this
        pattern; durable consumers filter to one ``channel_type``.

        :return: subject ``{ns}.channels.deliver.*``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.channels.deliver.*", kind="pattern")

    @classmethod
    def hub_usage_track(cls, *, namespace: str | None = None) -> Subject:
        """publish subject for usage-tracking events posted to hub.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.usage.track``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.usage.track", kind="point")

    @classmethod
    def hub_endpoint_usage_track(cls, *, namespace: str | None = None) -> Subject:
        """publish subject for per-tool-call endpoint usage events posted to hub.

        distinct from :meth:`hub_usage_track` (the gateway model-usage stream) so
        the two usage streams / queue groups never collide: the registry usage
        emitter (gu-task-16) publishes here and the hub ``EndpointUsageConsumer``
        subscribes.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.hub.usage.endpoint``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.hub.usage.endpoint", kind="point")

    @classmethod
    def hub_stream(cls, agent_id: str | UUID, correlation_id: str | UUID) -> Subject:
        """publish subject for agent -> hub token streaming.

        The ``agent_id`` leads the subject as the AUTHENTICATED segment so
        an agent publishes tokens only under its OWN identity; a bare
        ``hub.stream.*`` publish grant would let a malicious agent forge
        or inject tokens onto a peer's in-flight request.

        :param agent_id: authenticated agent publishing the stream
        :ptype agent_id: str | UUID
        :param correlation_id: correlation identifier for client request
        :ptype correlation_id: str | UUID
        :return: subject ``{ns}.hub.stream.{agent_id}.{correlation_id}``
        :rtype: Subject
        """
        return Subject(
            path=f"{_ns()}.hub.stream.{sanitize_subject_segment(agent_id)}.{sanitize_subject_segment(correlation_id)}",
            kind="point",
        )

    # ------------------------------------------------------------------
    # audit
    # ------------------------------------------------------------------

    @classmethod
    def audit_event(cls, event_type: str, *, namespace: str | None = None) -> Subject:
        """publish subject for one audit event.

        :param event_type: dotted event type (e.g. ``workspace.doc_set``)
        :ptype event_type: str
        :param namespace: the subject namespace; the bound default when omitted. explicit for a
            publisher or consumer that routes audit on a per-call namespace, as ``publish_audit``
            and the hub's collector do
        :ptype namespace: str | None
        :return: subject ``{ns}.audit.{event_type}`` (event_type passed through verbatim — its dots are part of the addressable subject hierarchy)
        :rtype: Subject
        :raises ValueError: if event_type is empty
        """
        if not event_type:
            raise ValueError("event_type must be non-empty")
        # NOTE: event_type intentionally NOT sanitized — its dots are
        # the namespace separators audit consumers subscribe against
        # (e.g. wildcard `3tears.audit.workspace.>` for workspace events).
        ns = namespace if namespace is not None else _ns()
        return Subject(path=f"{ns}.audit.{event_type}", kind="point")

    @classmethod
    def audit_wildcard(cls, *, area: str | None = None, namespace: str | None = None) -> Subject:
        """wildcard subscribe pattern for audit events.

        :param area: optional sub-area filter; when ``None`` matches every audit event
        :ptype area: str | None
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.audit.>`` or ``{ns}.audit.{area}.>``
        :rtype: Subject
        """
        result: Subject
        if area is None:
            result = Subject(path=f"{_ns_or(namespace)}.audit.>", kind="pattern")
        else:
            result = Subject(path=f"{_ns_or(namespace)}.audit.{area}.>", kind="pattern")
        return result

    @classmethod
    def credential_refusal(cls, inbox_prefix: str) -> Subject:
        """the subject a principal is told on that the auth-callout refused its credential on purpose.

        Under the principal's own inbox prefix, which its grant always admits, and which no other
        principal may subscribe. Not namespaced: inboxes are not. See
        :mod:`threetears.nats.credential_refusal`.

        :param inbox_prefix: the principal's inbox prefix (:func:`threetears.nats.inbox_prefix_for`)
        :ptype inbox_prefix: str
        :return: subject ``{inbox_prefix}.credential-refused``
        :rtype: Subject
        :raises ValueError: if ``inbox_prefix`` is empty or carries a wildcard
        """
        if not inbox_prefix or any(char in inbox_prefix for char in "*> "):
            raise ValueError(f"credential_refusal needs a literal inbox prefix, got {inbox_prefix!r}")
        return Subject(path=f"{inbox_prefix}.{CREDENTIAL_REFUSAL_SUBJECT_TOKEN}", kind="point")

    @classmethod
    def credential_renewal_request(cls, inbox_prefix: str) -> Subject:
        """the subject a principal is asked on to renew its credential now.

        Under the principal's own inbox prefix, like :meth:`credential_refusal`. Not namespaced:
        inboxes are not. See :mod:`threetears.nats.renewal_request`.

        :param inbox_prefix: the principal's inbox prefix (:func:`threetears.nats.inbox_prefix_for`)
        :ptype inbox_prefix: str
        :return: subject ``{inbox_prefix}.credential-renew``
        :rtype: Subject
        :raises ValueError: if ``inbox_prefix`` is empty or carries a wildcard
        """
        if not inbox_prefix or any(char in inbox_prefix for char in "*> "):
            raise ValueError(f"credential_renewal_request needs a literal inbox prefix, got {inbox_prefix!r}")
        return Subject(path=f"{inbox_prefix}.{CREDENTIAL_RENEWAL_SUBJECT_TOKEN}", kind="point")

    @classmethod
    def tool_pod_audit_event(cls, pod_id: str | UUID, event_type: str, *, namespace: str | None = None) -> Subject:
        """publish subject for one audit event a tool pod records about its OWN work.

        The pod's id rides in the subject in canonical uuid form, so the broker -- which
        grants each tool pod only its own :meth:`tool_pod_audit_wildcard` -- is what vouches for
        the publisher, and the hub's collector reads the actor off the subject rather than off the
        envelope. The event type keeps its dots, as in :meth:`audit_event`.

        :param pod_id: the publishing tool pod's ``tool_pods.id``
        :ptype pod_id: str | UUID
        :param event_type: dotted event type (e.g. ``collector.promoted``)
        :ptype event_type: str
        :param namespace: the subject namespace; the bound default when omitted. explicit for a
            publisher that routes audit on a per-call namespace, as ``publish_audit`` does
        :ptype namespace: str | None
        :return: subject ``{ns}.audit.tool_pod.{pod_id}.{event_type}``
        :rtype: Subject
        :raises ValueError: if ``pod_id`` is not a uuid or ``event_type`` is empty
        """
        if not event_type:
            raise ValueError("event_type must be non-empty")
        prefix = cls.tool_pod_audit_wildcard(pod_id, namespace=namespace).path.removesuffix(">")
        return Subject(path=f"{prefix}{event_type}", kind="point")

    @classmethod
    def tool_pod_audit_wildcard(cls, pod_id: str | UUID, *, namespace: str | None = None) -> Subject:
        """every audit subject ONE tool pod may publish about its own work.

        :param pod_id: the tool pod's ``tool_pods.id``
        :ptype pod_id: str | UUID
        :param namespace: the subject namespace; the bound default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.audit.tool_pod.{pod_id}.>``
        :rtype: Subject
        :raises ValueError: if ``pod_id`` is not a uuid -- a token rendered from anything else is
            not provably one pod's
        """
        # convert at border: the pod id becomes one subject token, canonicalised first so a pod
        # given in upper case or without hyphens still names its one granted subtree
        pod_token = str(pod_id if isinstance(pod_id, UUID) else UUID(str(pod_id)))
        ns = namespace if namespace is not None else _ns()
        return Subject(path=f"{ns}.audit.{TOOL_POD_AUDIT_TOKEN}.{pod_token}.>", kind="pattern")

    @classmethod
    def audit_deadletter(cls, *, namespace: str | None = None) -> Subject:
        """dead-letter subject for audit envelopes the consumer exhausted.

        an audit envelope that stays un-persistable after the durable
        consumer's bounded redelivery budget is republished here. a SIBLING
        token of ``audit`` (``audit-deadletter``, NOT ``{ns}.audit.*``) so
        :meth:`audit_wildcard` does NOT match it -- the poisoned envelope parks
        in the ``{ns}-audit`` stream (which is declared over this subject too)
        with no consumer draining it: inspectable, not lost, not looping.

        :param namespace: the subject namespace; the bound default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.audit-deadletter``
        :rtype: Subject
        """
        ns = namespace if namespace is not None else _ns()
        return Subject(path=f"{ns}.audit-deadletter", kind="point")

    # ------------------------------------------------------------------
    # workspaces
    # ------------------------------------------------------------------

    @classmethod
    def workspaces_create(cls, *, namespace: str | None = None) -> Subject:
        """publish subject for workspace-create namespace emission.

        every successful agent-side ``threetears.workspace.create``
        publishes one event on this subject after the workspace + file
        rows commit in the per-agent schema. the hub-side
        :class:`3tears.hub.workspace.namespace_emitter
        .WorkspaceNamespaceEmitter` subscribes (no queue group, every
        replica observes) and upserts the paired ``namespaces``
        row of type ``workspace``.

        decoupling the namespace upsert from the agent is the canonical
        platform pattern -- the agent-side L3 proxy routes writes to
        the agent's own ``agent_<hex>`` schema, which has no
        ``namespaces`` table; the hub owns direct DB access via
        :class:`HubNamespaceCollection` and is the SOLE writer of
        platform-scoped catalog rows. mirrors :meth:`tools_register`.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.workspaces.create``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.workspaces.create", kind="point")

    # ------------------------------------------------------------------
    # op-log (durable write-path WAL)
    # ------------------------------------------------------------------

    @classmethod
    def oplog(cls, repo: str, branch: str) -> Subject:
        """publish/replay subject for one ``(repo, branch)`` op-log.

        the durable write path keeps one JetStream stream per
        ``(repo, branch)``; this is the single subject that stream is
        bound to. ``repo`` and ``branch`` are sanitized (``.`` -> ``-``)
        so a dotted ref name never overloads the subject separator.
        consumed by :class:`threetears.nats.OpLog`.

        :param repo: repository identifier
        :ptype repo: str
        :param branch: branch / ref name
        :ptype branch: str
        :return: subject ``{ns}.oplog.{repo}.{branch}``
        :rtype: Subject
        :raises ValueError: if repo or branch is empty
        """
        if not repo:
            raise ValueError("repo must be non-empty")
        if not branch:
            raise ValueError("branch must be non-empty")
        return Subject(
            path=f"{_ns()}.oplog.{sanitize_subject_segment(repo)}.{sanitize_subject_segment(branch)}",
            kind="point",
        )

    # ------------------------------------------------------------------
    # git-store (a git working tree as the durable tier)
    # ------------------------------------------------------------------

    @classmethod
    def git_store_advanced(cls) -> Subject:
        """broadcast subject a git-store writer announces a new commit of a repository on.

        one subject for every repository: the message names the repository and branch, and
        each process that keeps its own clone of it fetches and fast-forwards. the message is a
        trigger only -- what changed is read from git, never from the message. consumed by
        :mod:`threetears.core.backends.git.advanced`.

        :return: subject ``{ns}.git-store.advanced``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.git-store.advanced", kind="point")

    # ------------------------------------------------------------------
    # channels (cross-pod room fanout)
    # ------------------------------------------------------------------

    @classmethod
    def room(cls, room_id: str) -> Subject:
        """publish/subscribe subject for one room's cross-pod message fanout.

        the live room fanout (channels cross-pod design D1 / shard B)
        publishes one frame to this subject; every pod holding a local
        member of the room subscribes and delivers to its own sockets.

        the room id is ``{customer}:{story}:{branch}:{file}`` — arbitrary
        app-supplied segments may carry ``.``, spaces, ``*``, ``>`` (all
        illegal or ambiguous in a NATS subject token), so the room id is
        NOT :func:`sanitize_subject_segment`-mapped (a colon/space room id would still
        leave illegal characters or collide across distinct ids). instead
        the token is the **SHA-256 hex digest** of the room id: a
        subject-safe (``[0-9a-f]`` only), collision-resistant,
        deterministic token. the raw room id rides in the wire envelope
        (:class:`threetears.channels.presence.wire.RoomFrame`), so the
        one-way digest needs no reversibility — the same robustness move
        the presence KV key uses. consumed by
        :class:`threetears.channels.presence.fanout.RoomFanout`.

        :param room_id: ``{customer}:{story}:{branch}:{file}`` room key
        :ptype room_id: str
        :return: subject ``{ns}.channels.room.{sha256hex(room_id)}``
        :rtype: Subject
        :raises ValueError: if room_id is empty
        """
        if not room_id:
            raise ValueError("room_id must be non-empty")
        return Subject(path=f"{_ns()}.channels.room.{_digest_token(room_id)}", kind="point")

    # ------------------------------------------------------------------
    # owner-routed forward (request -> whichever pod serves a key)
    # ------------------------------------------------------------------

    @classmethod
    def forward(cls, key: str) -> Subject:
        """request/reply subject for owner-routed forwarding of one key.

        the owner-routed forward primitive
        (:func:`threetears.nats.forward` / :func:`serve_owner`) sends a
        request to whichever pod currently *serves* ``key`` and returns
        its reply. this is the single subject that request/reply rides.

        the ``key`` is arbitrary, app-supplied, and may carry ``.``,
        spaces, ``*`` or ``>`` — all illegal or ambiguous in a NATS
        subject token. as with :meth:`room`, the key is therefore NOT
        :func:`sanitize_subject_segment`-mapped (which only handles ``.``); instead the
        token is the **SHA-256 hex digest** of the key: subject-safe
        (``[0-9a-f]`` only), collision-resistant, and deterministic, so
        every pod derives the same subject for the same key. the digest
        is one-way and needs no reversibility — both ends start from the
        same ``key``. consumed by
        :func:`threetears.nats.serve_owner` (subscribe, queue-grouped on
        this subject's path) and :func:`threetears.nats.forward`
        (request).

        :param key: ownership key (arbitrary app-supplied string)
        :ptype key: str
        :return: subject ``{ns}.forward.{sha256hex(key)}``
        :rtype: Subject
        :raises ValueError: if key is empty
        """
        if not key:
            raise ValueError("key must be non-empty")
        return Subject(path=f"{_ns()}.forward.{_digest_token(key)}", kind="point")

    @classmethod
    def forward_scoped(cls, family: str, key: str) -> Subject:
        """request/reply subject for owner-routed forwarding of one key WITHIN a family.

        the family-scoped sibling of :meth:`forward`, which renders
        ``{ns}.forward.{sha256hex(key)}`` -- one variable segment, and it is a
        digest of an arbitrary application string. a permission grant over that
        shape can therefore only be the whole subtree, and any principal
        holding it may serve EVERY owner-routed key in the namespace. the
        family segment is what a grant can discriminate on: a principal is
        granted :meth:`forward_scoped_wildcard` for the families it serves and
        nothing else.

        BOTH segments are hashed here, and ``family`` is deliberately taken as
        its raw value rather than as a precomputed token. a family typically
        carries an identity that nothing upstream validates (a tool's
        registered name is a bare ``str`` with no pattern), so a caller allowed
        to supply the token ready-made could put a space, a ``*`` or a ``>``
        into the subject. this classmethod is the one place that property can
        be enforced for every caller at once, which is the reasoning that put
        the digest inside :meth:`forward` and :meth:`room` rather than at their
        call sites.

        :meth:`forward` is unaffected: its subject carries one segment after
        ``forward`` and this one carries two, so the two shapes never collide
        and no existing caller changes.

        :param family: raw family value (a deployment constant supplied by the
            calling module, e.g. :meth:`hitl_forward_family`; never user data)
        :ptype family: str
        :param key: ownership key (arbitrary app-supplied string)
        :ptype key: str
        :return: subject ``{ns}.forward.{sha256hex(family)}.{sha256hex(key)}``
        :rtype: Subject
        :raises ValueError: if family or key is empty
        """
        if not family:
            raise ValueError("family must be non-empty")
        if not key:
            raise ValueError("key must be non-empty")
        return Subject(
            path=f"{_ns()}.forward.{_digest_token(family)}.{_digest_token(key)}",
            kind="point",
        )

    @classmethod
    def forward_scoped_wildcard(cls, family: str, *, namespace: str | None = None) -> Subject:
        """grant pattern spanning every owner-routed key in ONE forward family.

        the shape :mod:`threetears.nats.subject_permissions` mints for a
        principal that serves or calls a single family: the family segment is
        an exact literal and only the key segment is wildcarded. exact rather
        than wildcarded on the family because the token is computable from the
        same row that authorizes the principal, so widening it buys nothing.

        there is no narrower form available for the family segment either: a
        NATS wildcard matches a WHOLE token, so ``{sha256hex(family)}`` and
        ``*`` are the only two options and a prefix such as ``hitl-*`` matches
        nothing but the literal token ``hitl-*``.

        :param family: raw family value (hashed here, exactly as
            :meth:`forward_scoped` hashes it)
        :ptype family: str
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.forward.{sha256hex(family)}.*``
        :rtype: Subject
        :raises ValueError: if family is empty
        """
        if not family:
            raise ValueError("family must be non-empty")
        return Subject(path=f"{_ns_or(namespace)}.forward.{_digest_token(family)}.*", kind="pattern")

    @classmethod
    def tool_provider_node(cls, owned_node: str) -> str:
        """root one tool-provider node at the ``tools.`` prefix, idempotently.

        **The one normalization that lets a grant and its consumer meet.** A tool pod's
        human-in-the-loop grants are minted at CONNECT from the provider nodes the host
        resolves it as owning, which are bare tool-name NODES
        (``pentest``, ``aibots.admin``). The pod itself learns the CANONICAL name of the
        provider namespace it owns -- ``tools.pentest`` -- on its registration reply. Both
        are the same node written two ways, and every family below is a digest, so without
        one normalization the two ends derive different subjects and the pod's subscription
        receives nothing at all, with no error anywhere.

        **Why a node and never a tool leaf.** A registered tool namespace name
        (``tools.pentest.sqlmap.1-0-0``) does not exist at connect time, and it cannot be
        reduced back to its node by any rule: a node may carry any number of components, so
        ``tools.aibots.admin.thing.1-0-0`` and ``tools.pentest.sqlmap.1-0-0`` are the same
        shape and split in different places. The node is the only value both ends hold.

        Idempotent by construction, because both spellings genuinely arrive here.

        :param owned_node: the tool-name node this principal owns, with or without the
            ``tools.`` prefix, written WITHOUT a trailing separator
        :ptype owned_node: str
        :return: the node's canonical namespace name (``tools.<node>``)
        :rtype: str
        :raises ValueError: if ``owned_node`` is empty, or is the bare ``tools`` prefix --
            which is the whole tool tree rather than a node anybody owns, and would hand
            every provider on the platform one shared family
        """
        if not owned_node:
            raise ValueError("owned_node must be non-empty")
        if owned_node == _TOOL_PROVIDER_ROOT:
            raise ValueError(
                f"owned_node {owned_node!r} names the whole tool tree rather than one provider "
                f"node; a family derived from it would be shared by every provider, and a pod "
                f"holding it would take a share of every other pod's session traffic"
            )
        prefix = f"{_TOOL_PROVIDER_ROOT}."
        if owned_node.startswith(prefix):
            return owned_node
        return f"{prefix}{owned_node}"

    @classmethod
    def hitl_pipe_family(cls, owned_node: str) -> str:
        """derive the forward family a session's DISPLAY STREAM attaches on.

        distinct from :meth:`hitl_forward_family`, and the distinctness is load-bearing rather
        than tidy. both a session's control plane and its display stream are owner-routed on the
        SAME key -- the session id -- so if they shared a family they would derive the same
        subject, and :func:`threetears.nats.serve_owner` subscribes with a queue group keyed on
        that subject. a pod serving both would then have the broker split its messages between
        the two handlers: roughly half its control messages delivered to the stream's attach
        handler and half its attaches to the control handler, each looking like a malformed
        request rather than a misrouted one.

        two families on one key is the fix because the key is what identifies the SESSION, and a
        session legitimately has two owner-routed surfaces. the alternative -- multiplexing both
        onto one subject behind a discriminator -- would put a routing decision inside a handler
        that the subject layer can make correctly on its own.

        keyed on the serving pod's OWNED NODE, exactly as :meth:`hitl_forward_family` is
        and for the same reason -- see :meth:`tool_provider_node`.

        :param owned_node: the tool-name node the serving pod owns, with or without the
            ``tools.`` prefix
        :ptype owned_node: str
        :return: the raw forward family for that node's display streams
        :rtype: str
        :raises ValueError: if owned_node is empty or is the bare ``tools`` prefix
        """
        return f"hitl-pipe-{cls.tool_provider_node(owned_node)}"

    @classmethod
    def forward_scoped_any_family(cls, *, namespace: str | None = None) -> Subject:
        """grant pattern spanning EVERY family's owner-routed keys, and no unscoped key.

        the shape a principal that fronts every family needs: a caller which cannot know at
        connect time which families it will address, because one connection serves them all.
        both segments are wildcards, which is as narrow as this case can be -- there is no
        per-family list to mint exact literals from.

        it deliberately does NOT reach the unscoped :meth:`forward` subject, which carries one
        segment after ``forward`` where this carries two. that family stays granted to nobody, so
        widening this pattern is not a route to it.

        exists so the grant and the tests that assert it are rendered by the same builder as the
        subjects they authorize; a hand-written literal drifts from the builder silently, and
        drifts in the test at the same moment it drifts in the grant.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject pattern ``{ns}.forward.*.*``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.forward.*.*", kind="pattern")

    @classmethod
    def hitl_forward_family(cls, owned_node: str) -> str:
        """derive the forward family for one PROVIDER NODE's human-in-the-loop session control plane.

        returns a plain family STRING (not a :class:`Subject`), for
        :meth:`forward_scoped` / :meth:`forward_scoped_wildcard` to hash into a
        subject token.

        **KEYED ON THE OWNED NODE, and it used to be keyed on the tool leaf.** It read the
        tool's REGISTERED namespace name (``tools.{mcp_name}.{version}``), which is minted
        at REGISTRATION -- while a pod's grants are minted at CONNECT, from the bare
        NODES the host resolves the pod as owning. The two are different
        strings and this is a digest, so the grant named one subject and the pod
        subscribed another. That failure is invisible: an ungranted subscription is
        created client-side and simply receives nothing, forever.
        :meth:`tool_provider_node` is what makes the row's spelling and the pod's spelling
        one value; the full reasoning, including why the leaf cannot be reduced to its
        node, is there.

        the node is carried RAW in the returned family because the subject
        builders hash it; nothing here needs it to be subject-safe, and it is
        not, since these values are operator-written.

        one family PER PROVIDER NODE rather than a flat ``hitl`` family, because
        :func:`threetears.nats.serve_owner` queue-groups on the subject: a pod
        serving one provider that could subscribe another provider's session-control
        subject would take a SHARE of its messages, not merely observe them.

        :param owned_node: the tool-name node the serving pod owns, with or without the
            ``tools.`` prefix -- the bare stem its own declaration holds, or the
            canonical provider namespace name its registration reply carried back
        :ptype owned_node: str
        :return: the raw forward family for that node's sessions
        :rtype: str
        :raises ValueError: if owned_node is empty or is the bare ``tools`` prefix
        """
        return f"hitl-{cls.tool_provider_node(owned_node)}"

    # ------------------------------------------------------------------
    # byte pipe (a stream between a caller and the pod that owns a key)
    # ------------------------------------------------------------------

    @classmethod
    def pipe(
        cls,
        owned_node: str,
        pod_id: str | UUID,
        nonce: str,
        direction: PipeDirection,
    ) -> Subject:
        """one direction of one byte-pipe stream.

        the stream :mod:`threetears.nats.pipe` moves bytes over, once a caller
        and the pod that owns a key have met on a forward subject and agreed
        the coordinates. ``down`` is what the owner publishes and the caller
        subscribes; ``up`` is the reverse.

        ``pod_id`` leads the variable segments as the AUTHENTICATED one, for
        the reason :meth:`gateway_stream` and :meth:`hub_stream` already state:
        an owner's publish grant names its own pod id exactly, so no pod can
        paint bytes onto a peer's live stream. keying on the application's own
        key instead would force the caller side to hold a wildcard publish
        grant, which is exactly that hazard.

        the ``nonce`` is minted by the owner per attach rather than being the
        application key. that keeps a stale reconnect from landing on a live
        stream, and keeps an application key (a session id, a tenant-bearing
        string) off a subject a wildcard subscriber could enumerate.

        ``owned_node`` is ROOTED through :meth:`tool_provider_node` and then hashed. Rooted
        because this subject's grant (:meth:`pipe_pod_wildcard`) is minted at connect from
        the pod's owned NODES while the owner renders the concrete subject
        from the provider namespace it owns, and the two spellings must land on one digest.
        Hashed for the reason :meth:`forward_scoped` hashes its family: these values are
        operator-written and unvalidated, so one carrying a space, a ``*`` or a ``>`` would
        otherwise reach the subject.

        ``pod_id`` takes :func:`sanitize_subject_segment` rather than :func:`_routing_token`
        because ``direction`` sits AFTER it: a composite pod-id would spend two
        tokens and shift every following segment, so this family requires the
        pod id to be exactly one token.

        :param owned_node: the tool-name node the serving pod owns, with or without the
            ``tools.`` prefix
        :ptype owned_node: str
        :param pod_id: the owning pod's identifier (a single token)
        :ptype pod_id: str | UUID
        :param nonce: per-attach nonce minted by the owner
        :ptype nonce: str
        :param direction: ``down`` (owner publishes) or ``up`` (caller publishes)
        :ptype direction: PipeDirection
        :return: subject ``{ns}.pipe.{sha256hex(node)}.{pod_id}.{nonce}.{direction}``
        :rtype: Subject
        :raises ValueError: if owned_node is empty or is the bare ``tools`` prefix, or if
            nonce is empty
        """
        node = cls.tool_provider_node(owned_node)
        if not nonce:
            raise ValueError("nonce must be non-empty")
        return Subject(
            path=(
                f"{_ns()}.pipe.{_digest_token(node)}.{sanitize_subject_segment(pod_id)}.{sanitize_subject_segment(nonce)}.{direction}"
            ),
            kind="point",
        )

    @classmethod
    def pipe_pod_wildcard(
        cls, owned_node: str, pod_id: str | UUID, direction: PipeDirection, *, namespace: str | None = None
    ) -> Subject:
        """grant pattern for ONE pod's streams of ONE tool, in one direction.

        the shape :mod:`threetears.nats.subject_permissions` mints for a tool
        pod: both the tool digest and the pod id are exact literals, and only
        the nonce is wildcarded -- it cannot be anything else, because the
        owner mints it per attach and the grant is issued at connect time.

        the direction segment is part of the pattern rather than a ``>`` tail
        so a pod's PUBLISH grant reaches only ``down`` and its SUBSCRIBE grant
        only ``up``. a ``>`` tail would collapse the two into one grant that
        also lets the owner publish onto the caller's half.

        :param owned_node: the tool-name node the serving pod owns, with or without the
            ``tools.`` prefix -- rooted through :meth:`tool_provider_node`, so the grant
            minted from the pod's row and the subject the owner renders agree
        :ptype owned_node: str
        :param pod_id: the owning pod's identifier (a single token)
        :ptype pod_id: str | UUID
        :param direction: ``down`` (owner publishes) or ``up`` (owner subscribes)
        :ptype direction: PipeDirection
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.pipe.{sha256hex(node)}.{pod_id}.*.{direction}``
        :rtype: Subject
        :raises ValueError: if owned_node is empty or is the bare ``tools`` prefix
        """
        node = cls.tool_provider_node(owned_node)
        return Subject(
            path=f"{_ns_or(namespace)}.pipe.{_digest_token(node)}.{sanitize_subject_segment(pod_id)}.*.{direction}",
            kind="pattern",
        )

    @classmethod
    def pipe_any_pod_wildcard(cls, direction: PipeDirection, *, namespace: str | None = None) -> Subject:
        """grant pattern spanning EVERY pod's streams, in one direction.

        the shape a principal that fronts every tool needs, for the reason
        :meth:`forward_scoped_any_family` records: one connection serves them
        all, so there is no per-connection list to mint exact literals from and
        a NATS wildcard matches a whole token. the direction segment stays
        exact, which is what keeps the caller side unable to publish onto the
        owner's half of any stream.

        :param direction: ``up`` (caller publishes) or ``down`` (caller subscribes)
        :ptype direction: PipeDirection
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.pipe.*.*.*.{direction}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.pipe.*.*.*.{direction}", kind="pattern")

    # knowledge (correction-harvest drafts)
    # ------------------------------------------------------------------

    @classmethod
    def knowledge_draft(cls, *, namespace: str | None = None) -> Subject:
        """publish subject for correction-harvest draft events + commands.

        every agent-side correction harvest (knowledge-task-06) publishes
        one :class:`threetears.knowledge.KnowledgeDraftEvent` (new draft)
        or :class:`threetears.knowledge.KnowledgeDraftCommand` (confirm /
        edit / discard of the author's own draft) on this subject. the
        hub-side ``KnowledgeDraftEmitter`` subscribes (no queue group,
        every replica observes) and materializes / mutates the
        ``status='draft'`` row through the hub's knowledge Collections.

        decoupling the knowledge write from the agent is the canonical
        platform pattern (mirrors :meth:`workspaces_create`): the
        agent-side L3 proxy is admitted only SELECT traffic against the
        hub's knowledge tables (the broker's read-only
        carve-out), so the hub — sole writer of platform-scoped rows —
        owns the write. the deterministic ``draft_id`` keying makes the
        upsert idempotent under at-least-once delivery.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.knowledge.draft``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.knowledge.draft", kind="point")

    # ------------------------------------------------------------------
    # l3 broker
    # ------------------------------------------------------------------

    @classmethod
    def l3_query(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent -> L3 broker single-statement query.

        :param namespace: the subject namespace, for a client built on an explicit one; the
            process default when ``None``
        :ptype namespace: str | None
        :return: subject ``{ns}.l3.query``
        :rtype: Subject
        """
        return Subject(path=f"{namespace or _ns()}.l3.query", kind="point")

    @classmethod
    def l3_batch(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent -> L3 broker transactional batch.

        :param namespace: the subject namespace, for a client built on an explicit one; the
            process default when ``None``
        :ptype namespace: str | None
        :return: subject ``{ns}.l3.batch``
        :rtype: Subject
        """
        return Subject(path=f"{namespace or _ns()}.l3.batch", kind="point")

    @classmethod
    def l3_truncate(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent -> L3 broker ``TRUNCATE`` of one of its own tables.

        outside any transaction: the broker runs the statement alone, under the database's DDL
        lock, and only for a declared table of the caller's own data space.

        :param namespace: the subject namespace, for a client built on an explicit one; the
            process default when ``None``
        :ptype namespace: str | None
        :return: subject ``{ns}.l3.truncate``
        :rtype: Subject
        """
        return Subject(path=f"{namespace or _ns()}.l3.truncate", kind="point")

    @classmethod
    def l3_noted_keys(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent -> L3 broker read of a page of the keys a commit's change notes name.

        For a copy follower holding a keys-unknown epoch record whose commit named too many rows to record: the
        broker reads the notes of one of the caller's own tables in the record's bracket, of the caller's own
        schema's tenant only, a page at a time.

        :param namespace: the subject namespace, for a client built on an explicit one; the
            process default when ``None``
        :ptype namespace: str | None
        :return: subject ``{ns}.l3.noted_keys``
        :rtype: Subject
        """
        return Subject(path=f"{namespace or _ns()}.l3.noted_keys", kind="point")

    @classmethod
    def l3_load_files(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent -> L3 broker bulk load of one of its own tables from files.

        outside any transaction: the broker fetches each presigned URL the pod hands it (a
        warehouse export's parquet files), and copies their rows with ``COPY`` into a declared table of the
        caller's own data space, committing every ``rows_per_transaction`` rows. the rows never
        cross the bus.

        :param namespace: the subject namespace, for a client built on an explicit one; the
            process default when ``None``
        :ptype namespace: str | None
        :return: subject ``{ns}.l3.load_files``
        :rtype: Subject
        """
        return Subject(path=f"{namespace or _ns()}.l3.load_files", kind="point")

    @classmethod
    def l3_load_lane_files(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for a bulk load of one of the caller's own tables under a ``ScopeEpochs`` writer lane:
        the :meth:`l3_load_files` request naming the lane and its write in progress, whose scope touch the broker
        writes on the lane's marks.

        WHY a subject of its own (the expand step): a hub built before lanes would take the lane field on
        ``l3.load_files`` as unknown, ignore it and stamp the scopes' own rows, a load its lane's commit never moves. No
        hub before it serves (or grants) this subject, so a lane load sent to one is refused at once (no responder,
        or the subject not granted), never mis-stamped; a default-lane load stays on ``l3.load_files``, as ever.

        :param namespace: the subject namespace, for a client built on an explicit one; the
            process default when ``None``
        :ptype namespace: str | None
        :return: subject ``{ns}.l3.load_lane_files``
        :rtype: Subject
        """
        return Subject(path=f"{namespace or _ns()}.l3.load_lane_files", kind="point")

    @classmethod
    def l3_tx(
        cls,
        op: Literal["begin", "execute", "fetchrow", "fetch", "copy", "delete_prefixes", "commit", "rollback"],
        *,
        namespace: str | None = None,
    ) -> Subject:
        """request/reply subject for L3 broker explicit-transaction operations.

        the platform broker exposes per-op subjects (versus the
        original four-method shape) so DML ``execute``, single-row
        ``fetchrow``, multi-row ``fetch`` and the bulk ``copy`` are
        addressable independently from a generic ``exec``. the asyncpg
        session on the broker side dispatches each op to the matching
        connection method without pre-classifying the SQL verb.
        ``delete_prefixes`` carries no SQL: a table and its key prefixes,
        whose rows the broker deletes in the session and whose commit it
        records by those prefixes (3tears ``SqlL3Backend.delete_prefixes``).

        :param op: transaction operation phase
        :ptype op: Literal["begin", "execute", "fetchrow", "fetch", "copy", "delete_prefixes", "commit", "rollback"]
        :param namespace: the subject namespace, for a client built on an explicit one; the
            process default when ``None``
        :ptype namespace: str | None
        :return: subject ``{ns}.l3.tx.{op}``
        :rtype: Subject
        """
        return Subject(path=f"{namespace or _ns()}.l3.tx.{op}", kind="point")

    # ------------------------------------------------------------------
    # acl
    # ------------------------------------------------------------------

    @classmethod
    def acl_invalidate(
        cls, kind: Literal["membership", "assignment", "role"], *, namespace: str | None = None
    ) -> Subject:
        """the retired ACL cache invalidation subjects; nothing publishes them.

        The access tables' row broadcasts and write generations replaced them (epoch-task-06,
        contract). Kept only so an agent pod one release back, which still subscribes, is granted the
        subscribe (``subject_permissions``); goes with that grant.

        :param kind: which ACL surface it named
        :ptype kind: Literal["membership", "assignment", "role"]
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.acl.{kind}.invalidate``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.acl.{kind}.invalidate", kind="point")

    # ------------------------------------------------------------------
    # namespace
    # ------------------------------------------------------------------

    @classmethod
    def namespace_discover(cls, *, namespace: str | None = None) -> Subject:
        """request/reply subject for agent -> hub namespace catalog discovery.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.namespace.discover``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.namespace.discover", kind="point")

    # ------------------------------------------------------------------
    # datasource
    # ------------------------------------------------------------------

    @classmethod
    def datasource_query(cls, name: str) -> Subject:
        """request/reply subject for datasource query routing.

        :param name: datasource name
        :ptype name: str
        :return: subject ``{ns}.datasource.{name}.query``
        :rtype: Subject
        :raises ValueError: if name is empty
        """
        if not name:
            raise ValueError("datasource name must be non-empty")
        return Subject(path=f"{_ns()}.datasource.{sanitize_subject_segment(name)}.query", kind="point")

    @classmethod
    def datasource_query_wildcard(cls, *, namespace: str | None = None) -> Subject:
        """pattern spanning every datasource's query subject.

        the hub subscribes it once and reads the datasource off the matched
        subject, so a datasource added or removed at runtime needs no
        subscribe or unsubscribe of its own. a tool pod is granted it as a
        publish pattern: the grant is minted at connect, before the pod knows
        which datasources an operator will declare for it, and it buys reach
        and never authority -- the hub verifies the forwarded token and
        evaluates the pod's grant on each datasource's namespace.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.datasource.*.query``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.datasource.*.query", kind="pattern")

    # ------------------------------------------------------------------
    # cache invalidation
    # ------------------------------------------------------------------

    @classmethod
    def cache_invalidate(cls) -> Subject:
        """publish subject for cross-pod cache invalidation broadcasts.

        the cache invalidation subject is NOT namespace-prefixed: it is
        a cross-platform constant (``threetears.cache.invalidate``) so
        that every 3tears collection in every consumer process listens
        on the same subject regardless of the env-specific 3tears
        prefix.

        :return: subject ``threetears.cache.invalidate``
        :rtype: Subject
        """
        return Subject(path="threetears.cache.invalidate", kind="point")

    # ------------------------------------------------------------------
    # config epochs (cross-pod cache reload coherence)
    # ------------------------------------------------------------------
    #
    # epoch subjects live in the publishing product's namespace --
    # subscribers are always sibling pods of the same product, never
    # cross-product, so the standard namespace-prefixed shape applies.
    # multi-env deployments on a shared NATS cluster get partitioned by
    # the prefix.
    #
    # the path shape is asymmetric between single-product builders and
    # 3tears-family builders BY DESIGN: a single-product namespace has
    # only one product per namespace, so its subjects have nothing after
    # the namespace to disambiguate against (``<ns>.capabilities.epoch``).
    # the 3tears namespace multiplexes the broker / catalog / agents /
    # tools / channels / MCP under one prefix, so 3tears subjects always
    # include a product segment as the second token
    # (``3tears.gateway.catalog.epoch``). the asymmetry mirrors the
    # underlying namespace shape; do not "normalize" it. consumed by
    # :class:`threetears.epoch.client.EpochClient` and
    # :class:`threetears.epoch.listener.EpochListener`.

    @classmethod
    def capabilities_epoch(cls) -> Subject:
        """publish + subscribe subject for the capabilities-registry epoch.

        bumped by an admin POST/PATCH on the ``models`` table
        after the in-process ``register_model_capabilities_bulk(...)``
        call. sibling pods subscribe to reload their local
        :class:`threetears.models.tracking.ModelCapabilities` registry
        from the row in the next read. intended call site: a
        process bound to a single-product namespace.

        constraint (single-product-per-namespace): the path has no
        product segment after ``{ns}`` because the namespace is
        single-product. if a second product ever joins the namespace,
        this subject must be renamed to add a product segment
        (``{ns}.<product>.capabilities.epoch``) and every subscriber
        must roll forward together -- a coordinated wire-protocol
        break, not a hot-deploy change. the constraint is documented
        here at the call site (not just in the section header) so
        the implication is visible from the builder's own docstring.

        :return: subject ``{ns}.capabilities.epoch``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.capabilities.epoch", kind="point")

    @classmethod
    def gateway_catalog_epoch(cls, *, namespace: str | None = None) -> Subject:
        """publish + subscribe subject for 3tears-gateway catalog epoch.

        bumped by hub admin endpoints that mutate ``gateway_models``,
        ``gateway_providers``, or ``gateway_credit_rates``. gateway
        sibling pods subscribe to re-run ``_load_catalog`` immediately
        rather than waiting for the next ``cache_ttl_seconds`` tick.
        intended call site: 3tears-bound process (hub or gateway).

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.gateway.catalog.epoch`` (3tears-bound:
            ``3tears.gateway.catalog.epoch``)
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.gateway.catalog.epoch", kind="point")

    @classmethod
    def datasource_tile_epoch(cls, datasource_id: str | UUID, layer: str) -> Subject:
        """publish + subscribe subject for one geo layer's tile version.

        bumped when a layer's tiles are rebuilt from a new source
        generation -- a reseed, a redistricting, a corrected boundary.
        sibling pods subscribe so every pod flips to the new version
        together rather than one serving new tiles while others serve
        old ones.

        the version this carries is the ``v{n}`` segment of a tile URL,
        so a bump changes every tile address for the layer and the
        superseded version ages out of browser and CDN caches on its
        own. that is why the versioning is per (datasource, layer) and
        not global: a single global version would discard every
        layer's edge cache worldwide whenever one of them was reseeded.

        **this subject's SHAPE is load-bearing.** ``EpochClient`` routes on it:
        a tile epoch keeps a durable Postgres row while every other epoch
        counts in a memory-backed NATS KV bucket that resets with the broker.
        Restructuring this path without updating that predicate would move tile
        versions onto a resettable counter, and the version is baked into edge
        cache keys nothing here can reach.

        higher cardinality than this family's other members, which are
        parameterless platform-wide config domains -- there is one row
        in the hub's ``config_epochs`` per registered geo layer, and one
        subscription per layer per pod. that is the cost of not sharing
        a version across layers, and it is the point.

        :param datasource_id: owning datasource's id
        :ptype datasource_id: str | UUID
        :param layer: geo layer name within that datasource
        :ptype layer: str
        :return: subject ``{ns}.datasource.{id}.tiles.{layer}.epoch``
        :rtype: Subject
        :raises ValueError: if datasource_id or layer is empty
        """
        if not datasource_id:
            raise ValueError("datasource_id must be non-empty")
        if not layer:
            raise ValueError("layer must be non-empty")
        return Subject(
            path=f"{_ns()}.datasource.{sanitize_subject_segment(datasource_id)}.tiles.{sanitize_subject_segment(layer)}.epoch",
            kind="point",
        )

    @classmethod
    def collection_generation_epoch(cls, table_name: str) -> Subject:
        """the key naming one collection table's write generation.

        advanced by every committed write to a collection that caches absences, and read before
        the L3 lookup whose miss it stamps. Read and written directly, never broadcast: a reader
        compares the value it recorded an absence under against the current one on each lookup,
        so no subscriber has to hear anything.

        :param table_name: the collection's table, an ``[a-z_]`` identifier
        :ptype table_name: str
        :return: subject ``{ns}.collections.{table_name}.epoch``
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.collections.{table_name}.epoch", kind="point")

    @classmethod
    def mcp_rbac_epoch(cls, *, namespace: str | None = None) -> Subject:
        """publish + subscribe subject for MCP per-tool RBAC epoch.

        bumped by MCP admin endpoints that grant or revoke per-tool
        access. MCP-host sibling pods subscribe to reload their RBAC
        view from the row before the next tool-call authorization
        check, so a revoked grant cannot ride a stale cache forward.
        intended call site: 3tears-bound MCP-host process.

        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.mcp.rbac.epoch`` (3tears-bound:
            ``3tears.mcp.rbac.epoch``)
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.mcp.rbac.epoch", kind="point")

    @classmethod
    def identity_epoch(cls) -> Subject:
        """publish + subscribe subject for the principal-status epoch.

        bumped when a principal's ability to act changes in a way an
        already-issued access token cannot express -- the canonical case
        being an account disabled mid-session. An identity token is
        deliberately claims-only and self-contained, so nothing in it
        goes stale on its own: without this, a disabled account keeps
        authorizing until its token expires, which is the whole window
        the ``IDN-9``-style "a disabled account never authenticates"
        rule is supposed to close.

        Sibling pods subscribe and drop their cached principal status,
        so the next request re-reads it rather than trusting a token
        minted before the change. Same write -> bump -> broadcast ->
        reload shape as :meth:`mcp_rbac_epoch`, and it recovers a missed
        broadcast the same way (periodic catch-up + per-message echo).

        payload convention: publishers SHOULD send
        ``{"user_id": "<uuid>"}`` naming the affected principal, so a
        subscriber can also close that user's live sockets -- which a
        cache drop alone never reaches. It is a hint, not a contract:
        the catch-up path carries no payload at all, so a subscriber
        must stay correct without one.

        :return: subject ``{ns}.identity.epoch`` (3tears-bound:
            ``3tears.identity.epoch``)
        :rtype: Subject
        """
        return Subject(path=f"{_ns()}.identity.epoch", kind="point")

    # ------------------------------------------------------------------
    # deadletter
    # ------------------------------------------------------------------

    @classmethod
    def deadletter(cls, original_path: str, *, namespace: str | None = None) -> Subject:
        """publish subject for deadlettering a failed callback's message.

        produced by :class:`NatsClient` when a subscribe callback raises
        and the subscription has ``deadletter_on_failure=True`` (default).

        :param original_path: dotted path of subject the failed message arrived on
        :ptype original_path: str
        :param namespace: the subject namespace; the process's default when omitted
        :ptype namespace: str | None
        :return: subject ``{ns}.deadletter.{original_path}``
        :rtype: Subject
        """
        return Subject(path=f"{_ns_or(namespace)}.deadletter.{original_path}", kind="point")
