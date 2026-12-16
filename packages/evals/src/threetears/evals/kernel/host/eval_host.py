"""The one value a product builds to adopt the eval engine: its vocabulary, its store and its services.

An :class:`EvalHost` is handed to every engine entrypoint that reads what a host supplies. There is
no installed or ambient host — nothing in the engine reads a module-level profile, a context
variable or a default — so two hosts in one process, even in one event loop, are two values and
never meet. That is the property the toy host and a second host prove side by side
(``tests/test_two_hosts_one_process.py``).

**What a function takes is what it reads.** A function that reads only the vocabulary takes the
:class:`~threetears.evals.kernel.host.profile.HostProfile` (an identity derivation, a declaration
gate, a bundle lens); one that reads only documents takes its storage; one that reads both, or a
service such as the trace sink or a completion client, takes the host. The narrow forms are not a
second route around the host: they are what a host's fields are, passed on by the entrypoint that
holds it.

**Launching runs needs more than this**, and the run package says what:
:class:`~threetears.evals.run.launch.LaunchHost` composes an ``EvalHost`` with the launch registry of
kinds, the host's launch settings and the job manager it builds over this host's storage. Those are
run-package types, and this package imports nothing of that one, so they cannot be fields here; a
product that launches builds a ``LaunchHost`` around its ``EvalHost`` and hands that ``EvalHost`` to
the analysis side.

Example — the smallest host, one that reads and analyses runs with no tracing and no timeout layer
of its own::

    from threetears.evals.kernel import EvalStorage, withhold_failure_detail
    from threetears.evals.kernel.host import EvalHost, default_cell_timeout

    host = EvalHost(
        profile=my_profile(),  # the product's levers, measures, bars and world
        storage=EvalStorage(MyDocumentStore()),
        failure_describer=withhold_failure_detail,
        trace_sink=None,  # nobody is watching this host's cells
        blocking_executor=None,  # nothing else queues on the loop's default executor
        cell_timeout=default_cell_timeout,  # no operation registry of its own
    )

The three fields a host might expect defaults for — ``trace_sink``, ``blocking_executor`` and
``cell_timeout`` — have none on purpose. Each has a value that is right for a bare host and silently
wrong for one with tracing, a shared executor or an operation registry: nothing raises and nothing
logs, a run just measures less than its operator believes. So each is named where the host is built,
and a host that takes the bare answer says so.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from dataclasses import dataclass
from typing import TYPE_CHECKING, Literal, Protocol, runtime_checkable

from threetears.evals.kernel.errors import RefusedInput

if TYPE_CHECKING:
    # Type-only: the storage module imports the stored models, which import this package for the
    # subject type, so a runtime import here would be a cycle. Nothing below needs them at runtime.
    from concurrent.futures import Executor

    from threetears.evals.kernel.host.profile import HostProfile
    from threetears.evals.kernel.host.timeouts import CellTimeoutFactory
    from threetears.evals.schema.traces import TraceSink
    from threetears.evals.schema.completion import BoundCompletionClient, ModelListing, ProviderFailureDescriber
    from threetears.evals.schema.models import EvalTemplate
    from threetears.evals.kernel.storage import EvalStorage
    from threetears.evals.schema.web_search import WebSearch

#: The apparatus roles the engine asks a host for a completion client in. ``judge`` scores a cell,
#: ``simulator`` plays the other side of a conversation, ``analysis`` was the retired memo writer's (the engine asks
#: for it no more; it stays so a host's resolver naming it still types), and ``variation`` writes the values of a template's ``llm`` variation axes when a launch generates its
#: cases (``n_variations``) — before any run starts, so outside every run's cost cap. A role of its
#: own because it is a different job from the simulator's: a host resolves or refuses each role on
#: its own, and a kind with no simulated user still generates. ``proposer`` drafts a rubric for operator
#: review (:func:`~threetears.evals.gen.propose_draft`), outside any run, with its own output cap
#: (``Ceilings().proposer_max_tokens``, :class:`~threetears.evals.run.Ceilings`) — a role of its own so a host does not borrow
#: another role's model, cap or budget for it. ``analyst`` writes a campaign's report document in
#: ``analysis_generate`` (:func:`~threetears.evals.ops.analysis_generate`): both the analyst and the report editor run
#: on its one client, which the host returns as a turn model (``model_name``, ``turn_session`` and
#: ``turn_pricing_refusal``; ``threetears.evals.providers.Model`` is one), so a wrapper the host puts around it forwards
#: those two methods as it forwards ``price_ceiling``.
CompletionRole = Literal["judge", "simulator", "analysis", "variation", "proposer", "analyst"]

#: Builds the host's web search port (:class:`~threetears.evals.schema.WebSearch`) for one unit of the engine's work
#: that searches the web after a run: a claims re-check calls it once per job, before it prices anything, and that one
#: port makes every search of the job and prices its worst case. A factory, not a port, because a port freezes what
#: it is built from (its search backend's settings, the rate it declares), which a host may reload while it runs: one
#: built at the host's boot would price every later job at the boot-time rate, and a job never mixes two.
WebSearchFactory = Callable[[], "WebSearch"]


class CompletionClients(Protocol):
    """The host's completion-client factory: one client per role, model and temperature.

    The engine never builds a client and never names a provider. It asks the host for one bound to
    a model, uses it, and releases it (:meth:`~threetears.evals.schema.completion.CompletionClient.aclose`)
    — so a client is built per unit of work, never cached here.

    **Optional: ``async model_listing(model, *, role)``.** A factory that can read its providers' lists of the models
    they serve also offers this method, declared by :class:`ModelListingReader`, and launch admission asks it of every
    model an arm names. It is not a member of this protocol, so a factory without it still is one: the engine checks
    ``isinstance(factory, ModelListingReader)`` and, when that is false, makes no served check; the method must be
    defined on the factory's class, since one reached only through ``__getattr__`` is not found.
    """

    def __call__(
        self, role: CompletionRole, model: str | None, *, temperature: float | None = None
    ) -> BoundCompletionClient:
        """Build a client for ``role`` bound to ``model``.

        :param role: Which apparatus role the client serves.
        :param model: The model to bind, or ``None`` for the role's default as the host resolves it.
            The built client names what it resolved to (``model_name``).
        :param temperature: The sampling temperature, or ``None`` for the provider default. The judge always
            names one (:data:`~threetears.evals.schema.models.DEFAULT_JUDGE_TEMPERATURE` unless a config
            says otherwise); a client whose model refuses a temperature sends none and says so on each
            completion (``CompletionResult.temperature`` is ``None``), because the score records what was
            sent, never what was asked.
        :return: The client, owned by the caller.
        """
        ...  # pragma: no cover — protocol


@runtime_checkable
class ModelListingReader(Protocol):
    """A completion-client factory that also reads its providers' lists of the models they serve: the optional half of
    :class:`CompletionClients`.

    Launch admission asks it of each model an arm names (its candidate, every judge, its simulator) before the arm is
    priced, and refuses an arm naming a model its provider no longer lists. The engine finds it by
    ``isinstance(factory, ModelListingReader)`` on :attr:`EvalHost.clients`, so a host opts in by defining the method
    and declares nothing else. The method must be defined on the factory's class (or set on the instance): since Python
    3.12 that check looks it up statically, so a ``model_listing`` reached only through ``__getattr__``, as a wrapper
    forwarding to another factory serves it, is not found, and that factory's models go unchecked. A factory without
    it is not asked, and its models are not checked. The shipped ``threetears.evals.providers.Clients`` is one.
    """

    async def model_listing(self, model: str, *, role: CompletionRole | None) -> ModelListing | None:
        """What the provider ``model`` goes to in ``role`` lists of it, read now.

        :param model: The model an arm names.
        :param role: The factory role it is called in, or ``None`` for a candidate the host calls through its own route,
            where only the factory can say which provider it goes to.
        :return: The listing (:class:`~threetears.evals.schema.ModelListing`), whose ``listed`` is ``None`` when no
            current list could be read; ``None`` for a model whose provider the factory reads no list of, which is not
            checked. Any other answer refuses the launch as a defect in the factory.
        """
        ...  # pragma: no cover — protocol


class IgnoresTemplateFields(Protocol):
    """What admitting a template reads of a kind's launch registry entry: the template fields the kind never acts on.

    Structural, so a host's registry entries (``threetears.evals.run.LaunchableKind``) are handed over as they are.
    """

    @property
    def ignored_template_fields(self) -> frozenset[str]:
        """The template fields the kind never acts on; a template stating one is refused, naming it."""
        ...  # pragma: no cover — protocol


class TemplateCaseFields(Protocol):
    """What a host's check over a template case reads of it: the fields of a seed corpus's
    ``threetears.evals.run.SeedTemplateCase``, which is what the check is handed.

    Structural, because this package imports nothing of the run package that defines the case; a host annotates its
    check's parameter with this protocol (a ``SeedTemplateCase`` is one) and reads ``host_payload`` as it wrote it.
    """

    @property
    def template(self) -> str:
        """The name of the template the case belongs to."""
        ...  # pragma: no cover — protocol

    @property
    def name(self) -> str:
        """The case's name, unique within its template."""
        ...  # pragma: no cover — protocol

    @property
    def variation_params(self) -> Mapping[str, str]:
        """The case's axis values."""
        ...  # pragma: no cover — protocol

    @property
    def host_payload(self) -> Mapping[str, object]:
        """The case's own stimulus in the host's vocabulary, as written."""
        ...  # pragma: no cover — protocol

    @property
    def stratum(self) -> str | None:
        """The kind of case it is, or ``None``."""
        ...  # pragma: no cover — protocol


#: The operations a host's person check is asked about: each is the catalogue action the caller called, by its name. The
#: one list of them; whatever names an operation is typed with it.
PersonOperation = Literal[
    "result_rate_person",
    "label_queue_rate",
    "blind_read_answer",
    "blind_read_sitting_answer",
    "claim_read_answer",
    "campaign_record",
    "campaign_disposition",
    "judge_case_author",
]


class AttestsPerson(Protocol):
    """The host's word that a rating relayed to it is a person's: the one thing the engine never decides itself.

    An action caller is whoever the host's surface let in, often an agent acting for an account. A rating it records
    as a person's would enter the judge's agreement with people, so a caller cannot make one by naming a person: the
    host, which knows its accounts and how the rating reached it, says whether this caller may record this person's
    rating, and under which name. Keyword-only, so the caller and the person cannot be swapped where the host writes
    the check.

    An authored judge case asks it too (``judge_case_author``): its verdict is its one label, read downstream as its
    author's rating, so a caller authors one only for a person the host attests it for, itself included. Attest a
    caller as itself only when its identity is a person's own account: a check that attests every caller as itself
    makes an agent's verdict a person's.

    Every call names the operation asking, one of :data:`PersonOperation`: the catalogue action the caller called. So a
    host vouches a person differently per operation: the label queue's ratings only for a person's own
    authenticated session, say, while it relays other person-tier writes in good faith.
    """

    def __call__(self, *, scope_id: str, caller: str, person: str, operation: PersonOperation) -> str | None:
        """The person's name as the host knows them, when it vouches that ``caller`` relays that person's rating.

        :param scope_id: The scope the rating is written in, as the host resolved it for the call.
        :param caller: The calling identity, as the host resolved it for the call (``Caller.identity``).
        :param person: Who the caller says gave the rating (or the judge case's verdict), in the caller's spelling.
        :param operation: The catalogue action asking. A check names those it vouches for and refuses any other, so an
            operation added later is refused until the host decides on it.
        :return: The host's own name for that person (one name however the caller spells them: the rating is stored
            under it, so an alias or a case-folded email is the same rater); ``None`` refuses, and nothing is written.
            A check that raises is a defect in the host: it propagates, and nothing is written.
        """
        ...  # pragma: no cover — protocol


@dataclass(frozen=True, kw_only=True)
class TemplateChecks:
    """The questions about a template, and about one of its own cases, that only the host can answer, and the kinds it
    launches, read wherever a template or a template case is admitted.

    ``create_template``, ``update_template``, the boot seed (``seed_eval_definitions``), a definition reset
    (``reset_definitions``) and the ``definitions_reset`` action all read them from the one host they are handed
    (:attr:`EvalHost.template_checks`), so no path admits a template under checks another path does not ask. Each check
    raises :class:`~threetears.evals.kernel.errors.ValidationFailedError` to refuse and returns ``None`` to admit. None
    has a default: a host with nothing to check passes a function that checks nothing, which is a decision its code
    states.

    :ivar require_known_tools_allowed: Whether each name in a template's ``tools_allowed`` is a tool type the host's
        catalog has; handed the list (``None`` when the template states none).
    :ivar refuse_undeclared_world_seed: Whether a template's ``world_seed`` names only paths the host's world can seed:
        the host's walk over its own namespaces.
    :ivar refuse_undeliverable_template: Whether the template declares only apparatus its candidate kind can honour: the
        host's kind capability table. The template fields a kind never acts on are not its to refuse: every path
        refuses those itself, from ``kinds``.
    :ivar kinds: The host's launch registry, by kind name, stated here and nowhere else: ``LaunchHost.kinds`` reads
        this mapping off the host's checks, so the registry a template is admitted against and the one a launch
        dispatches through cannot differ. Each entry is a ``threetears.evals.run.LaunchableKind``; typed here by the
        one thing admission reads of it (:class:`IgnoresTemplateFields`), because this package imports nothing of the
        run package, and a ``LaunchHost`` refuses, when it is built, a registry with an entry that is not one. Every path that admits a template refuses one stating a field its kind's
        entry ignores (``threetears.evals.run.authoring.refuse_ignored_template_fields``), as the launch dispatch
        does; a kind the registry does not carry is refused nothing here, and its launch is refused by name.
    :ivar refuse_inadmissible_template_case: Whether a template's own case (``SeedTemplateCase``, ``host_payload``
        included) is one the host admits: its label, the shape of its payload. Read by the seed, a definition reset and
        ``case_rename``, before any of them writes, so a host's validation of its cases lives in one place; a case it
        refuses is written by none of them, and each reports the refusal with the host's reason. The engine
        has already refused a case with no name.
    """

    require_known_tools_allowed: Callable[[Sequence[str] | None], None]
    refuse_undeclared_world_seed: Callable[[EvalTemplate], None]
    refuse_undeliverable_template: Callable[[EvalTemplate], None]
    kinds: Mapping[str, IgnoresTemplateFields]
    refuse_inadmissible_template_case: Callable[[TemplateCaseFields], None]


@dataclass(frozen=True, kw_only=True)
class EvalHost:
    """Everything the engine reads of one consuming product, as one frozen value.

    Built once by the product and handed to each entrypoint; see the module docstring for the
    example and for why three fields carry no default. Keyword-only, so every field is named where
    the host is built.

    A frozen dataclass rather than a Pydantic model, for the reason
    :class:`~threetears.evals.kernel.host.profile.HostProfile` is one: it holds live objects and
    callables, is a runtime registration, and is never stored or sent anywhere.

    :ivar profile: The product's vocabulary — what it sweeps, what it measures, its bars, its world
        and its presentation style. Every identity, gate and lens reads it from here.
    :ivar storage: Where every eval document is read and written, over the product's own
        :class:`~threetears.evals.schema.store_port.DocumentStore`.
    :ivar failure_describer: How a raised provider call reads — the only thing that can say a call
        was refused for the calling account, which stops a run rather than excluding its cells.
        :func:`~threetears.evals.kernel.provider.withhold_failure_detail` is the honest one
        for a product with no error types of its own.
    :ivar trace_sink: The product's tracing, or ``None`` when nobody watches its cells — which records
        no spans and no span-derived latency, and is a decision rather than a fault.
    :ivar blocking_executor: Where synchronous storage calls run off the event loop, or ``None`` for
        the loop's default executor.
    :ivar cell_timeout: What bounds each cell's wall clock;
        :func:`~threetears.evals.kernel.host.timeouts.default_cell_timeout` for a product with
        no timeout layer of its own.
    :ivar clients: Builds the completion clients the engine's own roles call — the judge on a
        re-judge, the analysis generator — and the client a kind's launcher asks for in the
        ``variation`` role to write generated cases. ``None`` for a product whose engine work calls no
        model, and an entrypoint that needs one refuses rather than guessing.
    :ivar template_checks: The host's checks on a template (:class:`TemplateChecks`), which every path that admits a
        template reads from here. ``None`` for a product that authors no template through the engine (a quick
        ``Eval`` stores its own), and an entrypoint that admits one refuses rather than admitting it unchecked.
    :ivar attests_person: The host's check that a caller relays a person's rating (:class:`AttestsPerson`), asked by
        every operation that records a person's verdict for a caller, which it names (:data:`PersonOperation`; an
        authored judge case's verdict is its author's label). ``None`` for a host that vouches for no
        one, and those operations then refuse every call: the engine never takes a verdict as a person's on a
        caller's word.
    :ivar web_search: Builds the host's web search port (:data:`WebSearchFactory`) for an engine operation searching
        the web after a run: a claims re-check (:func:`~threetears.evals.ops.claim_rechecks.claim_recheck`) calls it
        once per job. A run's own claims grading takes its port from the run's wiring, not from here. ``None`` for a
        host that offers no search, and those operations then refuse.
    """

    profile: HostProfile
    storage: EvalStorage
    failure_describer: ProviderFailureDescriber
    trace_sink: TraceSink | None
    blocking_executor: Executor | None
    cell_timeout: CellTimeoutFactory
    clients: CompletionClients | None = None
    template_checks: TemplateChecks | None = None
    attests_person: AttestsPerson | None = None
    web_search: WebSearchFactory | None = None

    def completion_clients(self, purpose: str) -> CompletionClients:
        """The host's client factory, or a refusal naming what needed one.

        :param purpose: What is asking, for the refusal — e.g. ``"a re-judge"``.
        :return: The factory.
        :raises RefusedInput: This host supplies no completion clients — a :class:`ValueError`, as every caller
            documents, that a surface reports as a refusal rather than as an unanticipated error.
        """
        if self.clients is None:
            raise RefusedInput(
                f"host {self.profile.host_id!r} supplies no completion clients, and {purpose} calls a model",
                remedy="build the host with clients=<its client factory>",
            )
        return self.clients

    def checks_for(self, purpose: str) -> TemplateChecks:
        """The host's template checks, or a refusal naming what needed them.

        :param purpose: What is admitting a template, for the refusal — e.g. ``"create_template"``.
        :return: The checks.
        :raises RefusedInput: This host supplies no template checks — a :class:`ValueError`, as every caller documents,
            that a surface reports as a refusal rather than as an unanticipated error.
        """
        if self.template_checks is None:
            raise RefusedInput(
                f"host {self.profile.host_id!r} supplies no template checks, and {purpose} admits a template",
                remedy="build the host with template_checks=<its template checks>",
            )
        return self.template_checks


__all__ = [
    "AttestsPerson",
    "PersonOperation",
    "CompletionClients",
    "CompletionRole",
    "EvalHost",
    "IgnoresTemplateFields",
    "TemplateCaseFields",
    "TemplateChecks",
    "WebSearchFactory",
]
