"""The jobs conformance kit: no action's call makes a completion request, and every spend action's job makes some.

A transport serves calls under one fixed timeout, so no call may wait on a model: an action whose work calls one
starts that work as a job and returns :class:`~threetears.evals.ops.JobsStarted`. Nothing in an action's
declaration can show that it keeps the rule — the request is made, or not, deep inside its handler — so this kit
runs every action and watches the completion clients.

**The watch.** A host builds its :class:`~threetears.evals.ops.OpsHost` for the kit with its completion-client
factory wrapped by the kit's :class:`CompletionGuard` (``EvalHost(..., clients=guard.wrap(my_clients))``). A
request made through a wrapped client where :func:`~threetears.evals.kernel.job_context.running_job` is ``None`` — in a call,
not in a job's work — is counted and refused (:class:`CompletionOutsideJob`); one made in a job is counted and sent.
Clients a host builds outside that factory are not watched, so a host routes every client its actions use through it.

**The cases** (:func:`jobs_conformance_cases`), over a catalogue the host's actions included:

- **every action's call makes no completion request** — its handler run on its own ``example``, on a fresh host;
  what else the call does (a not-found refusal of the example's ids, most often) is not this kit's question;
- **every spend action's happy path reaches its work as a job** — the action's :data:`~threetears.evals.actions.HappyPath`
  arranges what its work needs and names the parameters; its call must make no request, must return
  ``JobsStarted``, and each job, polled through ``job_poll`` to its end, must have made at least one request. The
  last is the positive control: a happy path that never reaches the work passes the first two vacuously, and is
  refused here as vacuous. A happy path whose work needs an optional capability the host does not offer (a claims
  re-check's search port, ``EvalHost.web_search``) raises
  :class:`~threetears.evals.actions.HappyPathNotApplicable`: the case is not applicable to that host, and its check
  returns the reason instead of running, so a host that has not wired the capability is not failed for it. A host
  that has is held to the case in full.

**A call returns before its job's model work goes on.** A handler that starts its job and then awaits it makes no
request in its call — the request is the job's — and returns ``JobsStarted``, yet the transport call still waits
on the model. So while a call runs, every request a job makes waits in the guarded client until the call has
returned; a call that waits on its own job never returns, and the request gives up after
``call_return_timeout_s`` (10 seconds by default), refused (:class:`JobAwaitedByItsCall`) and
recorded, and the case fails naming it.

A spend action without a happy path is refused when it is declared (:class:`~threetears.evals.actions.Action`), so a
host's action cannot be forgotten. Under pytest::

    from threetears.evals.testing import jobs_conformance_cases

    @pytest.mark.parametrize("case", jobs_conformance_cases(my_catalogue()), ids=lambda case: case.name)
    async def test_my_actions_keep_the_job_rule(case) -> None:
        if (not_applicable := await case.check(build_my_conformance_host)) is not None:
            pytest.skip(not_applicable)

Plain Python: it imports no test runner.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable
from dataclasses import dataclass, field
from typing import Any

from threetears.evals.kernel.numbers import spell_declared
from threetears.evals.kernel.offload import run_blocking
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.actions import (
    Action,
    ActionCatalogue,
    Caller,
    ConformanceSample,
    ConformanceStage,
    HappyPathNotApplicable,
)
from threetears.evals.kernel import EvalServiceError
from threetears.evals.kernel.job_context import running_job
from threetears.evals.kernel.host import CompletionClients
from threetears.evals.ops import JobsStarted, OpsHost, job_poll

log = get_logger(__name__)


__all__ = [
    "BuildConformanceHost",
    "CompletionGuard",
    "CompletionOutsideJob",
    "JobAwaitedByItsCall",
    "JobsConformanceCase",
    "JobsConformanceFailure",
    "JobsConformanceHost",
    "jobs_conformance_cases",
]

#: How long a happy path's jobs are polled for before the case gives up on them, in seconds.
_DEFAULT_JOB_CONFORMANCE_TIMEOUT_S = 60.0

#: How long a job's request waits, while the call that started its job runs, for that call to return, in seconds.
#: A conforming call returns at once; one still running when this passes is waiting on its own job.
_DEFAULT_CALL_RETURN_TIMEOUT_S = 10.0


class JobsConformanceFailure(AssertionError):
    """An action broke the job rule, or its happy path proved nothing. The message names the action and the rule.

    An :class:`AssertionError`, so a test runner reports it as a failed assertion rather than an error in the test.
    """


class CompletionOutsideJob(AssertionError):
    """A completion request made outside any job's work, refused by the kit's guarded client before it was sent."""


class JobAwaitedByItsCall(AssertionError):
    """A job's completion request that waited for the call that started the job, and found it still waiting on it."""


class _GuardedClient:
    """A host's bound client, its requests counted — and refused outside a job — by a :class:`CompletionGuard`."""

    def __init__(self, inner: Any, guard: CompletionGuard, role: str) -> None:
        self._inner = inner
        self._guard = guard
        self._role = role

    def __getattr__(self, name: str) -> Any:
        found = getattr(self._inner, name)
        if name != "turn_session":
            return found
        # A turn model's (the ``analyst`` role's) session client, its every turn watched as a request. Forwarded only
        # where the host's client has one, so a client that is no turn model reads as none here too.
        model = getattr(self._inner, "model_name", "?")

        def turn_session(session: str, *, snapshot: str) -> _GuardedTurns:
            return _GuardedTurns(found(session, snapshot=snapshot), self._guard, f"{self._role} {session}", model)

        return turn_session

    def price_ceiling(self, *, system: str, user: str, response_format: dict[str, Any] | None = None) -> float | None:
        """What the host's client prices the call at, or ``None`` where it prices none.

        Declared, not forwarded through ``__getattr__``: a runtime protocol check reads a class's attributes
        statically, so a forwarded one would read as no price at all, and an action admitted on its price would be
        refused here when the host's client prices its calls.
        """
        price = getattr(self._inner, "price_ceiling", None)
        return None if price is None else price(system=system, user=user, response_format=response_format)

    async def generate(self, **request: Any) -> Any:
        """Count the request; refuse it outside a job; inside one, send it once no call is running."""
        await self._guard.counted(f"a {self._role} request to {getattr(self._inner, 'model_name', '?')}")
        return await self._inner.generate(**request)

    async def aclose(self) -> None:
        """Release the host's client."""
        await self._inner.aclose()

    async def __aenter__(self) -> _GuardedClient:
        """Enter the host's client, when it is a context manager of its own."""
        if hasattr(self._inner, "__aenter__"):
            await self._inner.__aenter__()
        return self

    async def __aexit__(self, exc_type: object, exc: object, tb: object) -> None:
        """Leave the host's client as it would be left: through its own exit, or released."""
        if hasattr(self._inner, "__aexit__"):
            await self._inner.__aexit__(exc_type, exc, tb)
        else:
            await self._inner.aclose()


class _GuardedTurns:
    """A turn model's session client, each turn counted — and refused outside a job — as a completion request is."""

    def __init__(self, inner: Any, guard: CompletionGuard, session: str, model: str) -> None:
        self._inner = inner
        self._guard = guard
        self._where = f"a turn of the {session} session on {model}"

    def __getattr__(self, name: str) -> Any:
        return getattr(self._inner, name)

    async def turn(self, **request: Any) -> Any:
        """Count the turn; refuse it outside a job; inside one, send it once no call is running."""
        await self._guard.counted(self._where)
        return await self._inner.turn(**request)


@dataclass
class CompletionGuard:
    """The kit's watch on a host's completion clients: what was asked outside a job, and how often inside one.

    While a call runs (:meth:`call_started` to :meth:`call_returned`), a job's request waits for it to return
    before it is sent, at most ``call_return_timeout_s``: a call that awaits its own job never returns, so its job's
    request is refused and recorded in :attr:`awaited_by_call` instead of the case hanging.

    :ivar outside: Each request made outside a job's work, described; every one was refused.
    :ivar inside: How many requests a job's work made.
    :ivar awaited_by_call: Each job's request that waited out ``call_return_timeout_s`` for the running call to return,
        described; every one was refused.
    :ivar call_return_timeout_s: How long a job's request waits for a running call to return.
    """

    outside: list[str] = field(default_factory=list)
    inside: int = 0
    awaited_by_call: list[str] = field(default_factory=list)
    call_return_timeout_s: float = _DEFAULT_CALL_RETURN_TIMEOUT_S
    _no_call_running: asyncio.Event = field(default_factory=asyncio.Event, init=False, repr=False, compare=False)

    def __post_init__(self) -> None:
        """No call is running until one starts."""
        self._no_call_running.set()

    def call_started(self) -> None:
        """A call is running: every job's request waits for it to return."""
        self._no_call_running.clear()

    def call_returned(self) -> None:
        """The call has returned: every job's request waiting on it goes on."""
        self._no_call_running.set()

    async def after_the_call(self, where: str) -> None:
        """Wait, for a job's request, until no call is running — or refuse it when the call does not return.

        :param where: The request, described.
        :raises JobAwaitedByItsCall: The running call did not return within ``call_return_timeout_s``.
        """
        try:
            await asyncio.wait_for(self._no_call_running.wait(), self.call_return_timeout_s)
        except TimeoutError:
            self.awaited_by_call.append(where)
            raise JobAwaitedByItsCall(
                f"{where}, made by a job, waited {spell_declared(self.call_return_timeout_s)}s for the call that started the job "
                "to return, and it had not: the call waits on its own job's model work"
            ) from None

    async def counted(self, where: str) -> None:
        """Count one request (a completion or a turn): refuse it outside a job; inside one, once no call is running.

        :param where: The request, described.
        :raises CompletionOutsideJob: It was made outside any job's work.
        :raises JobAwaitedByItsCall: The running call did not return in time (:meth:`after_the_call`).
        """
        if running_job() is None:
            self.outside.append(where)
            raise CompletionOutsideJob(f"{where} was made outside any job's work")
        await self.after_the_call(where)
        self.inside += 1

    def wrap(self, clients: CompletionClients) -> CompletionClients:
        """The host's client factory, every client it builds watched.

        :param clients: The host's own factory.
        :return: A factory the host builds its :class:`~threetears.evals.kernel.host.EvalHost` with for the kit.
        """

        def guarded(role: Any, model: str | None, *, temperature: float | None = None) -> Any:
            return _GuardedClient(clients(role, model, temperature=temperature), self, str(role))

        return guarded

    def reset(self) -> None:
        """Forget every request counted so far."""
        self.outside.clear()
        self.inside = 0
        self.awaited_by_call.clear()


@dataclass(frozen=True, kw_only=True)
class JobsConformanceHost:
    """What a host hands the kit for one case: its operations host, who calls, and its sample launch.

    :ivar host: The host the action runs in, built over a fresh store with its client factory wrapped by the
        case's :class:`CompletionGuard`.
    :ivar caller: Who the kit calls as.
    :ivar sample: A launch the host runs end to end (:class:`~threetears.evals.actions.ConformanceSample`).
    """

    host: OpsHost
    caller: Caller
    sample: ConformanceSample


#: Builds a fresh host for one case, its completion clients wrapped by the guard it is handed.
#: Builds a fresh host for one case. Called off the event loop, on a worker thread, since a build seeds its store.
BuildConformanceHost = Callable[[CompletionGuard], JobsConformanceHost]


@dataclass(frozen=True)
class JobsConformanceCase:
    """One action held to one rule.

    :ivar name: ``<action>.<rule>``, for a test id.
    :ivar rule: The rule, in a sentence.
    :ivar check: Runs the case against a host the builder makes; raises :class:`JobsConformanceFailure` when broken.
        Returns None when the case held, or why it does not apply to that host (a happy path's
        :class:`~threetears.evals.actions.HappyPathNotApplicable`), which a test reports as a skip.
    """

    name: str
    rule: str
    check: Callable[[BuildConformanceHost], Awaitable[str | None]]


def _fail(action: Action, rule: str, observed: str) -> JobsConformanceFailure:
    return JobsConformanceFailure(f"action {action.name!r} breaks '{rule}': {observed}")


async def _settled(host: OpsHost, job_id: str, scope_id: str, timeout_s: float) -> None:
    """Poll a job through ``job_poll`` until it reads done, as an agent would."""
    async with asyncio.timeout(timeout_s):
        while not (await job_poll(host, job_id, scope_id)).done:
            await asyncio.sleep(0.01)


def _awaited(action: Action, rule: str, guard: CompletionGuard) -> JobsConformanceFailure:
    return _fail(
        action,
        rule,
        f"its call waited on its own job's model work ({', '.join(guard.awaited_by_call)}); start the job and "
        "return JobsStarted — the caller polls it",
    )


def _call_case(action: Action, call_return_timeout_s: float) -> JobsConformanceCase:
    rule = "its call makes no completion request"

    async def check(build: BuildConformanceHost) -> None:
        guard = CompletionGuard(call_return_timeout_s=call_return_timeout_s)
        # A host's build seeds its store, and a store is never called on the loop.
        built = await run_blocking(None, build, guard)
        try:
            params = action.params.model_validate(dict(action.example))
            guard.call_started()
            ended = "it returned"
            try:
                await action.handler(built.host, built.caller, params)
            # prawduct:ok-broad-except — the example's ids name nothing; how the call ends is not this case's question
            except Exception as refused:
                # The example's ids name nothing in the conformance host, so the call may refuse; how it ends is not
                # this case's question -- only whether it made a completion request, read just below. How it ended
                # is kept, and named in that failure, so a request made on the way to a crash is not misread.
                contain(
                    refused, log=log, what=f"the example call of {action.name} then raised {type(refused).__name__}"
                )
                ended = f"it then raised {type(refused).__name__}: {refused}"
            finally:
                guard.call_returned()
            if guard.outside:
                raise _fail(action, rule, f"its example call made {', '.join(guard.outside)} ({ended})")
            if guard.awaited_by_call:
                raise _awaited(action, rule, guard)
        finally:
            await built.host.launch.job_manager.shutdown()

    return JobsConformanceCase(f"{action.name}.call", rule, check)


def _happy_path_case(action: Action, timeout_s: float, call_return_timeout_s: float) -> JobsConformanceCase:
    rule = "its happy path makes no request in its call, returns JobsStarted, and its job makes one"

    async def check(build: BuildConformanceHost) -> str | None:
        assert action.happy_path is not None  # a spend action declares one, or is refused when declared
        guard = CompletionGuard(call_return_timeout_s=call_return_timeout_s)
        # A host's build seeds its store, and a store is never called on the loop.
        built = await run_blocking(None, build, guard)
        host, caller = built.host, built.caller
        try:
            try:
                arranged = await action.happy_path(ConformanceStage(host=host, caller=caller, sample=built.sample))
            except HappyPathNotApplicable as absent:
                # Not a pass: the case never ran. The reason goes back to the caller, which reports it as a skip.
                log.info("eval.jobs_conformance case=%s.happy_path not_applicable=%s", action.name, absent)
                return f"{action.name}.happy_path is not applicable: {absent}"
            try:
                params = action.params.model_validate(dict(arranged))
            except ValueError as invalid:  # a pydantic ValidationError is one
                raise _fail(action, rule, f"its happy path names parameters that do not validate: {invalid}") from None
            guard.reset()
            guard.call_started()
            try:
                started = await action.handler(host, caller, params)
            except CompletionOutsideJob as refused:
                raise _fail(action, rule, f"its call made a completion request: {refused}") from None
            except EvalServiceError as refused:
                raise _fail(action, rule, f"its call refused its happy path: {refused}") from None
            finally:
                guard.call_returned()
            if guard.awaited_by_call:
                raise _awaited(action, rule, guard)
            if guard.outside:
                raise _fail(action, rule, f"its call made {', '.join(guard.outside)}")
            if not isinstance(started, JobsStarted):
                raise _fail(action, rule, f"its call returned {type(started).__name__}, not JobsStarted")
            for job in started.jobs:
                try:
                    await _settled(host, job.job_id, caller.scope_id, timeout_s)
                except TimeoutError:
                    raise _fail(
                        action, rule, f"its job {job.job_id} did not end within {spell_declared(timeout_s)}s"
                    ) from None
            if guard.outside:
                raise _fail(action, rule, f"a request was made outside its job: {', '.join(guard.outside)}")
            if guard.inside == 0:
                raise _fail(
                    action,
                    rule,
                    "its job ran to its end and made no completion request, so its happy path never reached the work "
                    "— the case is vacuous; make the happy path arrange what the work needs",
                )
            return None
        finally:
            await host.launch.job_manager.shutdown()

    return JobsConformanceCase(f"{action.name}.happy_path", rule, check)


def jobs_conformance_cases(
    catalogue: ActionCatalogue,
    *,
    job_timeout_s: float = _DEFAULT_JOB_CONFORMANCE_TIMEOUT_S,
    call_return_timeout_s: float = _DEFAULT_CALL_RETURN_TIMEOUT_S,
) -> tuple[JobsConformanceCase, ...]:
    """Every case the catalogue's actions are held to: each action's call, and each spend action's happy path.

    :param catalogue: The actions — the engine's and the host's (:func:`~threetears.evals.actions.eval_catalogue`).
    :param job_timeout_s: How long a happy path's jobs may run before the case fails.
    :param call_return_timeout_s: How long a job's request waits for the running call to return before the case
        fails it as a call that waits on its own job.
    :return: The cases, in catalogue order: an action's call case, then, for a spend action, its happy-path case.
    """
    cases: list[JobsConformanceCase] = []
    for action in catalogue.actions:
        cases.append(_call_case(action, call_return_timeout_s))
        if action.permission == "spend":
            cases.append(_happy_path_case(action, job_timeout_s, call_return_timeout_s))
    return tuple(cases)
