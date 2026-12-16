"""per-call execution scope for remote tools served over NATS.

the design problem: workspace tools and any other conversation-aware
tool need a :class:`ToolContextManager` scoped to the caller's
conversation. that manager carries the conversation id, the user id,
and the pointer into the per-agent ``context_items`` table, so it must
be constructed from per-call metadata arriving in the NATS envelope of
each tool invocation.

the tool instance itself is long-lived inside the pod, so the context
cannot be baked into the tool at registration time. this module
provides a :class:`contextvars.ContextVar` the tool server sets before
each dispatch and clears after, plus a zero-arg provider callable tools
wire as their ``context_provider``.

per-call identity dimensions (conversation_id, user_id, customer_id,
correlation_id, agent_id, trace) ride as a single
:class:`~threetears.agent.tools.context_envelope.CallContext` value on
:attr:`ToolCallScope.context`. new dimensions land by adding a field
to :class:`CallContext` once; scope consumers read through ``scope.context``.

usage from the tool server::

    from threetears.agent.tools.call_scope import (
        ToolCallScope,
        enter_call_scope,
    )
    from threetears.agent.tools.context_envelope import CallContext

    async def handle_call(request):
        ctx = await factory(request.context.conversation_id, request.context.user_id)
        scope = ToolCallScope(
            context=request.context or CallContext(),
            context_manager=ctx,
        )
        async with enter_call_scope(scope):
            await tool.run(**request.arguments)

usage from a tool that needs the manager::

    from threetears.agent.tools.call_scope import tool_context_provider

    register_workspace_tools(..., context_provider=tool_context_provider)
"""

from __future__ import annotations

from contextlib import asynccontextmanager
from contextvars import ContextVar
from dataclasses import dataclass, field
from typing import TYPE_CHECKING, AsyncIterator, Awaitable, Callable, Iterator
from uuid import UUID

from threetears.core.security.door_request import DoorCredential
from threetears.interfaces.media import ObjectStore

from threetears.agent.tools.context_envelope import CallContext

__all__ = [
    "ContextFactory",
    "ToolCallScope",
    "build_call_scope",
    "current_scope",
    "enter_call_scope",
    "get_current_context",
    "no_call_scope_message",
    "owning_scope_label",
    "register_call_cleanup",
    "tool_context_provider",
]

if TYPE_CHECKING:
    from threetears.core.security.door_request import PopKey, RegistrationKey

    from threetears.agent.tools.context import ToolContextManager
    from threetears.agent.tools.engagement_resolver import EngagementScopeResolver
    from threetears.agent.tools.object_resolver import ObjectResolver


class _CallCleanupHooks:
    """the cleanup hooks one call registered, in registration order.

    The scope is frozen and reached by every coroutine (and ``to_thread`` worker) of its call, so its one changing
    field lives here: a small, bounded tuple replaced whole on each add, never changed in place (Pace, decision 45),
    so the dispatch task iterating it on a hard timeout never sees it change under it.
    """

    __slots__ = ("hooks",)

    def __init__(self) -> None:
        self.hooks: tuple[Callable[[], None], ...] = ()

    def add(self, hook: Callable[[], None]) -> None:
        """append ``hook``, replacing the tuple whole.

        :param hook: zero-arg synchronous callback
        :ptype hook: Callable[[], None]
        :return: nothing
        :rtype: None
        """
        self.hooks = (*self.hooks, hook)

    def __iter__(self) -> Iterator[Callable[[], None]]:
        """the hooks in registration order, from the snapshot held when iteration starts.

        :return: an iterator over the hooks
        :rtype: Iterator[Callable[[], None]]
        """
        return iter(self.hooks)


@dataclass(frozen=True)
class ToolCallScope:
    """metadata bound to a single tool invocation on the server side.

    the scope is constructed by the tool server from the incoming
    :class:`CallRequest` envelope, pushed onto the current asyncio task
    for the duration of :meth:`TearsTool.run`, and popped on exit. tools
    observe the scope through :func:`get_current_context` or by reading
    ``scope.context.<field>`` directly for identity dimensions.

    :param context: unified identity + trace envelope resolved from the
        wire; defaults to an empty :class:`CallContext` when the server
        was called without identity fields (stateless tools)
    :ptype context: CallContext
    :param context_manager: conversation-scoped context manager;
        ``None`` when the server has no factory wired or when the
        envelope did not carry conversation/user identifiers
    :ptype context_manager: ToolContextManager | None
    :param object_store: the pod's streaming object store, installed by
        the tool server from its single pod-level instance so producing
        tools reach it through :func:`current_scope` -- the same way they
        reach :attr:`context_manager` -- without per-tool constructor
        plumbing. ``None`` when the pod was not wired with an object store
        (no S3 configured); a producing tool that needs it fails closed at
        first use rather than running with no place to put bytes
    :ptype object_store: ObjectStore | None
    :param object_resolver: the pod's object-id resolver, installed by the tool
        server from its single self-provisioned instance so consuming tools
        reach it through :func:`current_scope` -- the same way they reach
        :attr:`object_store` -- to turn an object id into its stored key
        tenant-safely. ``None`` when the server was not wired with one (no NATS
        client, as in unit tests); a consuming tool that needs it fails closed
        at first use rather than resolving nothing
    :ptype object_resolver: ObjectResolver | None
    :param engagement_resolver: the pod's engagement-scope resolver, installed by
        the tool server from its single self-provisioned instance so tools reach
        it through :func:`current_scope` -- the same way they reach
        :attr:`object_resolver` -- to turn the call's ``engagement_id`` into its
        authorized target set tenant-safely. ``None`` when the server was not
        wired with one (no NATS client, as in unit tests); a tool that needs it
        fails closed at first use rather than authorizing against nothing
    :ptype engagement_resolver: EngagementScopeResolver | None
    :param principal_is_tool_pod: whether the caller the tool server VERIFIED is a
        tool pod -- a platform principal acting on nobody's behalf -- rather than an
        agent. set by the tool server from the one reading of a verified token,
        :func:`threetears.core.security.principal_from_claims`, and never from
        anything the envelope asserts. ``False`` on every scope the server did not
        build, so a tool that admits a caller with no user (a pod on its own grant)
        reads this rather than inferring a pod from a missing customer, which a
        hand-built scope can carry by accident
    :ptype principal_is_tool_pod: bool
    :param credential: what a tool presents at a platform door for this call
        (:mod:`threetears.core.security.door_request`): the call's delegated token proven with the
        pod's own key, an agent's own token proven with its key, or the caller's forwarded token
        alone for a server that holds no key. ``None`` when the call carries no token. A tool reads
        this rather than ``context.identity_token``, so it never chooses a token itself
    :ptype credential: DoorCredential | None
    :param cleanup_hooks: synchronous callbacks the tool server runs -- best
        effort, in registration order -- if it force-ends this call on its hard
        execution-time limit (``ToolServer(max_call_seconds=...)``). A tool
        registers one via :func:`register_call_cleanup` to reap work the awaiting
        coroutine cannot end by itself: a subprocess-spawning tool registers a
        process-group kill so a hard timeout REAPS the process instead of leaving
        an orphaned child holding memory. Empty on the normal path; never invoked
        when the tool returns on its own.
    :ptype cleanup_hooks: _CallCleanupHooks
    """

    context: CallContext = field(default_factory=CallContext)
    context_manager: "ToolContextManager | None" = None
    object_store: ObjectStore | None = None
    object_resolver: "ObjectResolver | None" = None
    engagement_resolver: "EngagementScopeResolver | None" = None
    principal_is_tool_pod: bool = False
    credential: DoorCredential | None = None
    cleanup_hooks: _CallCleanupHooks = field(default_factory=_CallCleanupHooks)

    def door_credential(self) -> DoorCredential | None:
        """what a tool presents at a platform door for this call.

        The scope's :attr:`credential`; for a scope built without one, the context's forwarded
        identity token alone.

        :return: the credential, or ``None`` when the call carries no token
        :rtype: DoorCredential | None
        """
        credential = self.credential
        if credential is None and self.context.identity_token:
            credential = DoorCredential(token=self.context.identity_token)
        return credential


#: resolves the per-conversation :class:`ToolContextManager` for ``(conversation_id, user_id)``.
#: a pod-level dependency: the ToolServer takes one at construction, and so does a tool wrapped for
#: LangGraph by :func:`~threetears.agent.tools.langchain_adapter.to_langchain_tool`.
ContextFactory = Callable[[UUID, UUID], "Awaitable[ToolContextManager]"]


async def build_call_scope(
    context: CallContext | None,
    *,
    principal_is_tool_pod: bool,
    context_factory: ContextFactory | None = None,
    object_store: ObjectStore | None = None,
    object_resolver: "ObjectResolver | None" = None,
    engagement_resolver: "EngagementScopeResolver | None" = None,
    door_key: "PopKey | RegistrationKey | None" = None,
) -> ToolCallScope:
    """the scope one tool call runs in: its identity, and the pod-level resources tools reach through it.

    The ONE construction, shared by the ToolServer (``context`` from the call's NATS envelope) and
    by a tool wrapped for LangGraph (``context`` from the graph config's ``call_context``), so a tool
    sees the same scope on either path. The conversation's :class:`ToolContextManager` is resolved
    through ``context_factory`` when the context names both a conversation and a user; otherwise the
    scope carries none, and a tool that needs one says so at first use.

    Exceptions from ``context_factory`` propagate: a call whose conversation could not be resolved
    fails, rather than running as if it had none.

    :param context: the call's identity; ``None`` builds a scope with an empty :class:`CallContext`,
        for a stateless call
    :ptype context: CallContext | None
    :param principal_is_tool_pod: whether the verified caller is a tool pod. REQUIRED rather than
        defaulted: it is an authorization input a tool reads to admit a caller with no user
    :ptype principal_is_tool_pod: bool
    :param context_factory: resolves the conversation's context manager
    :ptype context_factory: ContextFactory | None
    :param object_store: the pod's streaming object store
    :ptype object_store: ObjectStore | None
    :param object_resolver: the pod's object-id resolver
    :ptype object_resolver: ObjectResolver | None
    :param engagement_resolver: the pod's engagement-scope resolver
    :ptype engagement_resolver: EngagementScopeResolver | None
    :param door_key: the server's key -- a tool pod's registration key, which proves the call's
        delegated token, or an agent's pop key, which proves its own token
    :ptype door_key: PopKey | RegistrationKey | None
    :return: the scope
    :rtype: ToolCallScope
    """
    identity = context if context is not None else CallContext()
    context_manager: "ToolContextManager | None" = None
    if context_factory is not None and identity.conversation_id is not None and identity.user_id is not None:
        context_manager = await context_factory(identity.conversation_id, identity.user_id)
    return ToolCallScope(
        context=identity,
        context_manager=context_manager,
        object_store=object_store,
        object_resolver=object_resolver,
        engagement_resolver=engagement_resolver,
        principal_is_tool_pod=principal_is_tool_pod,
        credential=DoorCredential.for_tool_call(
            delegated_token=identity.delegated_token,
            identity_token=identity.identity_token,
            key=door_key,
        ),
    )


def no_call_scope_message(caller: str) -> str:
    """what a tool that needs its call's scope says when none is installed.

    One wording, naming both ways a scope is installed, so the reader is told what to supply
    whichever path they are on.

    :param caller: the tool or helper that needed the scope
    :ptype caller: str
    :return: the message
    :rtype: str
    """
    return (
        f"{caller} called outside a ToolServer call scope: no ToolCallScope is installed, so this call "
        "has no conversation, user or customer. The ToolServer installs one around every call it "
        "dispatches (enter_call_scope); in a LangGraph graph, a tool wrapped by to_langchain_tool "
        "installs one from config['configurable']['call_context'], which this call's config did not carry."
    )


def owning_scope_label(context: CallContext) -> str | None:
    """derive the owning-context key segment from a verified call context.

    Prefers the most specific verified owner present: the engagement (the authorized owning context when a call
    runs inside one), then the conversation, then the agent. The label lands as the ``scope`` segment of an object
    key, so objects of one engagement or conversation co-locate under a readable prefix.

    :param context: the verified per-call identity envelope
    :ptype context: CallContext
    :return: ``engagement-`` / ``conversation-`` / ``agent-`` plus the id, or ``None`` when the context carries none
        of the three
    :rtype: str | None
    """
    if context.engagement_id is not None:
        return f"engagement-{context.engagement_id}"
    if context.conversation_id is not None:
        return f"conversation-{context.conversation_id}"
    if context.agent_id is not None:
        return f"agent-{context.agent_id}"
    return None


_current_scope: ContextVar[ToolCallScope | None] = ContextVar(
    "threetears_tool_call_scope",
    default=None,
)


@asynccontextmanager
async def enter_call_scope(
    scope: ToolCallScope,
) -> AsyncIterator[ToolCallScope]:
    """push ``scope`` onto the current task, yield it, pop on exit.

    async-context-manager so callers can ``async with`` around the tool
    dispatch site; the :class:`contextvars.ContextVar` token is reset in
    a ``finally`` block so an exception inside the body never leaks a
    stale scope into the next call handled by the same task.

    :param scope: scope to install for the duration of the ``async with``
    :ptype scope: ToolCallScope
    :return: async iterator yielding ``scope`` once
    :rtype: AsyncIterator[ToolCallScope]
    """
    token = _current_scope.set(scope)
    try:
        yield scope
    finally:
        _current_scope.reset(token)


def current_scope() -> ToolCallScope | None:
    """return the scope for the currently-dispatching tool call, or ``None``.

    :return: current scope, or ``None`` when invoked outside a dispatch
    :rtype: ToolCallScope | None
    """
    return _current_scope.get()


def register_call_cleanup(hook: Callable[[], None]) -> None:
    """register a synchronous cleanup callback for the current tool call.

    The tool server invokes every registered hook -- best effort, in registration
    order -- if it force-ends this call on its hard execution-time limit
    (``ToolServer(max_call_seconds=...)``). This is how "time is up" reaches work
    the awaiting coroutine cannot end by itself: a tool that spawned an OS
    subprocess registers a process-group kill here, so a hard timeout REAPS the
    process rather than merely cancelling the Python coroutine and orphaning a
    child that keeps running and holding memory.

    Hooks must be non-blocking (they run inline on the dispatch task) and should
    not raise for their own reasons; a raising hook is caught and logged by the
    server so it cannot block the others. On the normal path -- the tool returns
    before the hard limit -- no hook is ever invoked.

    :param hook: zero-arg synchronous callback run on hard-timeout cleanup
    :ptype hook: Callable[[], None]
    :raises RuntimeError: called outside a ToolServer call scope (no
        :func:`enter_call_scope` block is active)
    """
    scope = _current_scope.get()
    if scope is None:
        raise RuntimeError(no_call_scope_message("register_call_cleanup"))
    scope.cleanup_hooks.add(hook)


def get_current_context() -> ToolContextManager:
    """return the active :class:`ToolContextManager` for this call.

    tools wire this function as their ``context_provider`` parameter at
    construction time. it resolves lazily on each invocation, so the
    same tool instance can serve many concurrent conversations without
    the context leaking across them.

    :return: context manager scoped to this call
    :rtype: ToolContextManager
    :raises RuntimeError: when no scope has been installed (tool invoked
        outside a :func:`enter_call_scope` block), or when the scope
        carries no context manager (server had no factory wired, or the
        envelope lacked conversation/user identifiers)
    """
    scope = _current_scope.get()
    if scope is None:
        raise RuntimeError(no_call_scope_message("tool_context_provider"))
    if scope.context_manager is None:
        raise RuntimeError(
            "tool_context_provider invoked but the current call scope "
            "carries no ToolContextManager; the server was not wired with "
            "a context factory, or the envelope did not include "
            "conversation_id / user_id"
        )
    return scope.context_manager


def tool_context_provider() -> ToolContextManager:
    """zero-arg alias of :func:`get_current_context` for tool factories.

    factories accept ``context_provider: Callable[[], ToolContextManager]``;
    passing this function gives every built tool a resolver that reads
    the server's :class:`contextvars.ContextVar` at invocation time.

    :return: context manager scoped to the current call
    :rtype: ToolContextManager
    :raises RuntimeError: propagated from :func:`get_current_context`
    """
    return get_current_context()
