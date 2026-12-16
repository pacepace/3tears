"""The toy host's ``CandidateKind`` — an invoice extractor driven by a scripted client.

The candidate-kind seam is the one thing that varies between evaluable subjects, and every
``CandidateKind`` lives on the host side: the engine's runner prepares one per cell and invokes it,
and never learns what it is driving.

**Everything it is not.** No conversation, so no simulated other side. No subject minted from a
snapshot — the extractor's configuration IS the subject, and it arrives as the batch's own
recorded levers. No model grader: ``field_accuracy`` is computed here, against an adjudicated
key, which is why the extractor's kind contract seats none of the core's model-judge apparatus
dimensions. The standard matrix wires no judge service; ``judged=True`` is the variant that does.

**The scripted client is the only thing swapped out, and it reports usage.** A cell that spent
nothing observable would leave the run with no usage rows and no cost, and every claim about the
cost-vs-latency axis would then be a claim about zeros. The script is deterministic per
``(model, document)``, which has one consequence worth stating rather than hiding: **the two
``k`` repeats of one cell are exact duplicates**, so within-cell dispersion is zero and the
spread in an arm's numbers is the three documents' alone. That is the honest shape of a scripted
(or replayed) run, and it is what makes the twelve cells' values assertable to the digit.

The three spans and where each one opens
----------------------------------------

``prepare`` is handed this cell's :class:`~threetears.evals.kernel.CellSpanWindow` and carries it
on the instance, because the windows are the CELL's and one kind instance drives every cell of a
run. :meth:`ToyExtractorKind.invoke` opens both, and what falls inside each is a measurement
decision this kind owns:

* **identity** covers the whole of ``invoke`` — the document load, the world read, the grading.
  All of it is this cell's work even though none of it is the candidate's.
* **collecting** covers the extraction call and nothing else, so the buckets it fills are the
  candidate's own latency. Grading inside it would charge the candidate for the grader.

Inside the collection window the extractor emits its own turn-root span, so **a toy cell reports a
real ``total_ms`` and appears on the cost-vs-latency axis.**
"""

from __future__ import annotations

import asyncio
import json
import logging
from dataclasses import dataclass, field
from typing import Any, Literal, get_args

from threetears.evals.kernel import (
    failed_call_output,
    MeasureFamily,
    CandidateOutput,
    CandidatePreparationFailed,
    CandidateTelemetry,
    CellCassettes,
    CellSink,
    CellSpanWindow,
    WorldSession,
    VariantConfig,
)
from threetears.evals.schema import (
    CallLedger,
    ClaimEvidence,
    EvalTestCase,
    GoalStateOutcome,
    JudgedArtifact,
    JudgeEvidence,
    RoleUsage,
    Segment,
    WorldSeed,
)
from threetears.evals.kernel.host import ApparatusError, SeedRefused, WorldRegistry
from threetears.evals.providers import ProviderError
from threetears.evals.schema import SubjectSnapshot
from threetears.evals.quick import measure
from threetears.evals.run import GoalCheckUnevaluable, grade_goal_checks
from packages.evals.tests.fixtures.toyhost.product import ExtractionRequest, extraction_request
from packages.evals.tests.fixtures.toyhost.tracing import OP_HOST_GRADE, OP_MODEL_CALL, OP_TURN_ROOT, toy_span
from packages.evals.tests.fixtures.toyhost.world import toyhost_world

log = logging.getLogger(__name__)

#: The name a toy-host template carries on ``EvalTemplate.candidate_kind``, and the key the run
#: wires this kind under on ``RunnerOptions.candidate_kinds``. Opaque to the engine, which
#: dispatches on it at one site and never branches on its value.
TOY_EXTRACTOR_KIND = "toy-extractor"

#: The extractor's one action, as its call ledger records it: one call per field it emits.
EXTRACTOR_TOOL = "extractor"
EMIT_FIELD_ACTION = "emit_field"

#: The event trigger this kind fires once its extraction is posted, when the case's seed armed it.
PAYMENT_HOLD = "payment_hold"

#: The toy host's own measure family. Field accuracy is graded by code — a comparison rule against an
#: adjudicated key — but it is not "measured the same way everywhere", which is what the engine's
#: ``mechanical`` family says, so the host names the kind of number it is: an extraction grade.
TOYHOST_EXTRACTION_FAMILY = MeasureFamily(
    name="extraction_grade",
    graded_by="code",
    description="How an extraction compares with the adjudicated key, by the host's comparison rule.",
)


# The two measures this kind computes, each declared on the function that computes it (``@measure``): the
# profile registers ``field_accuracy.descriptor``, and ``invoke`` grades with ``field_accuracy(...)``.
@measure(
    reader_name="Field accuracy",
    family=TOYHOST_EXTRACTION_FAMILY.name,
    reader_prose="how often the extractor got a field exactly right",
    higher_is_better=True,
    value_range=(0.0, 1.0),
    merit_axis="quality",
    population="scored",
)
def field_accuracy(correct: list[str], graded: tuple[str, ...]) -> float:
    """Share of invoice fields extracted exactly right, against the adjudicated key."""
    return len(correct) / len(graded)


# A SIGNED DIAGNOSTIC: no better end (emitting more fields than the template grades is not better or worse, it is
# what happened), so it declares no direction — and declares itself a diagnostic, which is what carries it onto the
# bundle's measure surfaces instead of being kept out as a raw count. The host-side twin of the engine's own
# provider-rate diagnostic.
@measure(
    reader_name="Field count error",
    attribution_scope="subsystem",
    reader_prose="how far the extractor's field count was from the graded set",
    higher_is_better=None,
    diagnostic=True,
    unit="fields",
    population="all_observed",
)
def field_count_error(emitted: dict[str, str], graded: tuple[str, ...]) -> float:
    """Fields the extractor emitted minus the fields the template grades; negative when it emitted fewer."""
    return float(len(emitted) - len(graded))


#: The measure this kind takes, by the name its declaration gives it.
FIELD_ACCURACY = field_accuracy.descriptor.name

#: The host's signed diagnostic: fields emitted minus fields graded.
FIELD_COUNT_ERROR = field_count_error.descriptor.name

#: Which case a cell ran, as the stimulus names it. A test case's ``variation_params`` is the
#: only per-case channel the engine has — there is no per-case host payload — so the document is
#: named here and the batch's own settings ride on the run's ``host_payload``.
DOCUMENT_PARAM = "document_id"

#: The fields every invoice in the toy corpus is graded on. Four, so an accuracy is a quarter at
#: a time and the bar at 0.92 is not reachable by a cell that missed one — the bar has to be
#: crossable and missable by the fixture or it is decoration.
InvoiceField = Literal["invoice_number", "invoice_date", "total_amount", "vendor_name"]
INVOICE_FIELDS: tuple[InvoiceField, ...] = get_args(InvoiceField)


#: What heads the reader's returns in a cell's unit material, so a judge can tell them from the invoice above.
READER_HEADING = "What the reader returned for each field:"


@dataclass(frozen=True)
class ToyDocument:
    """One invoice the extractor is run over, with the key its fields are graded against."""

    document_id: str
    #: The adjudicated key — what a human pool decided each field actually is.
    key: dict[str, str]
    #: How much text the page carries, which is what makes one document dearer than another.
    prompt_tokens: int


#: The three documents this run's cases are drawn over. Three rather than one, because an arm's
#: dispersion has to come from somewhere and a scripted client gives it none across repeats.
TOY_DOCUMENTS: tuple[ToyDocument, ...] = (
    ToyDocument(
        document_id="doc-01",
        key={
            "invoice_number": "INV-1001",
            "invoice_date": "2026-01-14",
            "total_amount": "1420.00",
            "vendor_name": "Acme Paper",
        },
        prompt_tokens=900,
    ),
    ToyDocument(
        document_id="doc-02",
        key={
            "invoice_number": "INV-1002",
            "invoice_date": "2026-01-21",
            "total_amount": "88.50",
            "vendor_name": "Northwind Ink",
        },
        prompt_tokens=600,
    ),
    ToyDocument(
        document_id="doc-03",
        key={
            "invoice_number": "INV-1003",
            "invoice_date": "2026-02-02",
            "total_amount": "10450.75",
            "vendor_name": "Baltic Freight",
        },
        prompt_tokens=1500,
    ),
)


@dataclass(frozen=True)
class ExtractorScript:
    """What one extractor model does to the toy corpus, and what it costs to do it.

    A script rather than a model, and stated per document rather than as a rate: an accuracy
    that came out of a random draw would make the twelve cells' values unassertable, and a
    fixture whose own numbers cannot be quoted cannot exercise a gate that adjudicates numbers.
    """

    model: str
    #: Fields this model gets WRONG, per document. Everything not named here it gets right.
    misses: dict[str, tuple[str, ...]]
    #: Dollars per thousand prompt tokens — the better extractor is the dearer one, so the
    #: campaign's declared question is a trade rather than a foregone conclusion.
    usd_per_kilotoken: float
    #: How long one extraction takes, in seconds. Real wall-clock, deliberately: the span
    #: buckets are a MEASUREMENT, and a fixture that reported a scripted duration would be
    #: asserting its own arithmetic rather than the port's.
    latency_s: float

    def cost_of(self, document: ToyDocument) -> float:
        """What one extraction of ``document`` costs on this model — the figure every call reports.

        :param document: The document extracted.
        :ptype document: ToyDocument
        :return: The call's cost, in dollars.
        :rtype: float
        """
        completion_tokens = 20 * len(INVOICE_FIELDS)
        return round(self.usd_per_kilotoken * (document.prompt_tokens + completion_tokens) / 1000.0, 6)


#: The two contestants. ``extractor-v3`` is better on every document and dearer per token, which
#: is the shape a reader has to weigh; an arm that won on every axis would leave a report with
#: nothing to say that the table does not.
TOY_SCRIPTS: tuple[ExtractorScript, ...] = (
    ExtractorScript(
        model="extractor-v2",
        misses={"doc-01": ("total_amount",), "doc-02": (), "doc-03": ("total_amount", "vendor_name")},
        usd_per_kilotoken=0.004,
        latency_s=0.004,
    ),
    ExtractorScript(
        model="extractor-v3",
        misses={"doc-01": (), "doc-02": (), "doc-03": ("total_amount",)},
        usd_per_kilotoken=0.010,
        latency_s=0.012,
    ),
)


@dataclass
class ExtractionResult:
    """What one extraction call returned, and what the call reported about itself."""

    fields: dict[str, str]
    prompt_tokens: int
    completion_tokens: int
    cost_usd: float
    model: str
    #: The model the response named as having answered; ``None`` when it named none.
    served_model: str | None = None


class ScriptedExtractionClient:
    """The toy host's completion client: one scripted extraction per ``(model, document)``.

    A client rather than a patched function, because the kind's collaborators arrive as explicit
    typed arguments and a kind that reached a registry from inside ``invoke`` would be the shape
    the protocol forbids. It reports usage on every call, which is what puts rows on the cell.
    """

    def __init__(self, scripts: tuple[ExtractorScript, ...] = TOY_SCRIPTS) -> None:
        """Bind the client to its scripts.

        :param scripts: One per extractor model this client can serve.
        :ptype scripts: tuple[ExtractorScript, ...]
        """
        self._scripts = {script.model: script for script in scripts}
        #: Every call made, in order, as ``(model, document_id)``. The fixture's own record; the
        #: engine never sees it.
        self.calls: list[tuple[str, str]] = []
        #: Every request received, in order — what a boundary-equality test compares.
        self.requests: list[ExtractionRequest] = []

    @property
    def models(self) -> tuple[str, ...]:
        """The models this client is scripted for.

        :return: The model names, in declaration order.
        :rtype: tuple[str, ...]
        """
        return tuple(self._scripts)

    async def extract(self, request: ExtractionRequest) -> ExtractionResult:
        """Run one extraction, reporting what it cost.

        :param request: The request, as the product's one constructor
            (:func:`~packages.evals.tests.fixtures.toyhost.product.extraction_request`) built it.
        :ptype request: ExtractionRequest
        :return: The extracted fields and the call's own usage.
        :rtype: ExtractionResult
        :raises KeyError: No script covers ``model``. Deliberately unguarded — a run whose models and
            whose client disagree is misconfigured, and every cell of it would fail the same
            way, which is the condition the engine's own ``UnknownCandidateKind`` refuses to
            degrade into N identical excluded cells.
        """
        model, document = request.model, request.document
        script = self._scripts[model]
        self.calls.append((model, document.document_id))
        self.requests.append(request)
        # Real wall-clock, so the span buckets measure something. The whole matrix costs twelve
        # cells' worth of these — tens of milliseconds.
        await asyncio.sleep(script.latency_s)
        missed = set(script.misses.get(document.document_id, ()))
        fields = {name: ("" if name in missed else value) for name, value in document.key.items()}
        return ExtractionResult(
            fields=fields,
            prompt_tokens=document.prompt_tokens,
            completion_tokens=20 * len(INVOICE_FIELDS),
            cost_usd=script.cost_of(document),
            model=model,
            # The scripted provider resolves no alias: the model asked for is the one that answers.
            served_model=model,
        )


@dataclass
class ToyExtractorInstance:
    """One prepared extractor, ready to be run over one document.

    The opaque instance :meth:`ToyExtractorKind.prepare` hands back. The engine passes it
    straight to :meth:`ToyExtractorKind.invoke` and reads no field of it.
    """

    #: The model this cell bound the candidate to, off the variant config.
    model: str
    #: This cell's tracing windows, handed to ``prepare`` and opened in ``invoke``. Held per cell
    #: rather than on the kind because one kind instance drives every cell of a run — the
    #: property the protocol states and the reason ``span_window`` is an argument at all.
    span_window: CellSpanWindow
    #: This cell's handle on the host's world: seeded in ``prepare``, moved and read back in ``invoke``.
    world_session: WorldSession
    #: What this cell's world was seeded to, read back off the world's own read handles at the
    #: end of seeding. The extractor is shown some of it and never the rest.
    world: dict[str, Any] = field(default_factory=dict)


class ToyExtractorKind:
    """An invoice extractor, as the engine's candidate-kind seam sees one.

    Its collaborators — the scripted client and the world it seeds through — arrive as explicit
    typed keyword arguments. One instance serves a whole run, so it carries no state from one
    ``prepare``/``invoke`` pair to the next: the cell's own state lives on
    :class:`ToyExtractorInstance`.
    """

    #: The carriers this kind attaches, and therefore the ones a seed can reach through. **The
    #: kind declaring itself the carrier is what makes the run-time algebra answerable**: a seed
    #: writes through the thing that supplies a dimension, so a dimension whose carrier this kind
    #: never attaches is ``out_of_play`` for the run however the template names it, and recording
    #: it otherwise would assert an instantiation that never happened.
    CARRIERS: tuple[str, ...] = ("page_reader", "console")

    def __init__(
        self,
        *,
        client: ScriptedExtractionClient,
        world: WorldRegistry,
        documents: tuple[ToyDocument, ...] = TOY_DOCUMENTS,
        judged: bool = False,
        graded_fields: tuple[str, ...] = INVOICE_FIELDS,
        goal_checks: tuple[str, ...],
        max_concurrent_cells: int | None = None,
    ) -> None:
        """Wire the extractor's collaborators.

        :param client: The scripted extraction client.
        :ptype client: ScriptedExtractionClient
        :param world: The world this kind seeds and reads through. The registry rather than the
            state object: every write goes through a declared ``seed`` handle and every read
            through a declared ``read`` handle, so the path a run takes is the path the
            conformance kit proves.
        :ptype world: WorldRegistry
        :param documents: The corpus cases are drawn from.
        :ptype documents: tuple[ToyDocument, ...]
        :param judged: Whether each cell also hands a judge its evidence: the invoice as the material
            the extraction was produced from, and the extraction as the artifact. A host renders
            that evidence because only it knows its document's shape; the engine carries the two
            strings to the judge without reading either. ``False`` is the standard matrix, which
            wires no judge: the kind then declares itself unjudged, and the runner refuses a
            judge wired to it.
        :ptype judged: bool
        :param graded_fields: The invoice fields ``field_accuracy`` is computed over — what a template's
            ``kind_spec`` states (``contract.py``'s ``ExtractorSpec``). Every field, by default.
        :ptype graded_fields: tuple[str, ...]
        :param goal_checks: The template's goal checks (``template.goal_state_checks``), graded at each cell's
            end against the call ledger this kind fills and the world it read back — through the
            engine's :func:`~threetears.evals.run.grade_goal_checks`, the one evaluation every kind
            uses. Required, with no default: a kind that grades none of them completes cells the
            runner refuses, so the template's checks are a construction decision, never an omission.
        :ptype goal_checks: tuple[str, ...]
        :param max_concurrent_cells: The most cells this kind declares it drives at once; ``None`` (the default)
            declares no limit of its own — a cell's state is its prepared instance and the world it binds
            for itself, the scripted client is safe beside itself, and ``measures`` is keyed by the cell.
        :ptype max_concurrent_cells: int | None
        """
        self._client = client
        #: The extraction is a document, judged against the invoice it was read from — or, unjudged,
        #: graded by code alone. The one fact the evidence below is rendered from, so the kind
        #: cannot declare one thing and hand the runner another.
        self.judged_artifact = JudgedArtifact.DOCUMENT if judged else JudgedArtifact.UNJUDGED
        self.max_concurrent_cells = max_concurrent_cells
        self._world = world
        self._documents = {document.document_id: document for document in documents}
        self.graded_fields = graded_fields
        self.goal_checks = goal_checks
        #: What each cell measured, keyed by ``(model, document_id)``. Kept for the host's own
        #: assertions about what it graded — the number itself reaches the result through
        #: ``CandidateOutput.host_measures``, so nothing downstream depends on this. Keyed on the
        #: cell's coordinates rather than appended, so the two ``k`` repeats of one cell collapse
        #: onto one entry and this ledger cannot be mistaken for a per-observation record.
        self.measures: dict[tuple[str, str], dict[str, float]] = {}

    @staticmethod
    def seedable_dimensions(seed: WorldSeed) -> tuple[str, ...]:
        """Which declared dimensions a seed asks this kind to set.

        The run records this on ``EvalRun.world_placements`` through
        :meth:`~threetears.evals.kernel.host.world.WorldRegistry.place`, which needs the facts a run
        actually produced rather than a mode anybody declared.

        :param seed: The template's world seed.
        :ptype seed: WorldSeed
        :return: The dimension names, sorted, covering every namespace the seed names.
        :rtype: tuple[str, ...]
        """
        return tuple(sorted(name for namespace in seed.namespaces.values() for name in namespace))

    async def prepare(
        self,
        *,
        subject_snapshot: SubjectSnapshot | None,
        variant_config: VariantConfig,
        world_seed: WorldSeed,
        span_window: CellSpanWindow,
        cassettes: CellCassettes | None,
        world: WorldSession | None,
    ) -> ToyExtractorInstance:
        """Seed this cell's world through its world session and hand back the prepared extractor.

        The refusals are the engine's, not this kind's: the session runs
        :func:`~threetears.evals.kernel.host.check_seed`, the one seed walk every host calls — a
        carrier this kind does not attach, a key no dimension declares, a value under the wrong carrier, a dimension no
        run can set, and a value its dimension's schema refuses. Any of them would leave the grader reading state the
        extractor never received, which is the candidate/judge divergence the seeding step exists to
        prevent. What is this kind's is what a refusal costs here — one excluded cell under
        ``seed_failed`` — and the carriers it attaches. Everything is checked before anything is
        written, so a refused seed leaves the world as it was.

        :param subject_snapshot: The engine's view of the subject. Read only for the labels a
            diagnostic names; the extractor's substance is its batch's recorded levers.
        :ptype subject_snapshot: SubjectSnapshot | None
        :param variant_config: The A/B'd stack this cell runs; its candidate model is the extractor.
        :ptype variant_config: VariantConfig
        :param world_seed: The world state this scenario presumes, keyed by carrier.
        :ptype world_seed: WorldSeed
        :param span_window: This cell's tracing windows, carried out on the instance.
        :ptype span_window: CellSpanWindow
        :param cassettes: Unwired — the extractor calls no tool, so a cassette run of it is refused.
        :ptype cassettes: CellCassettes | None
        :param world: This cell's world session, over the same registry the kind was built with, which this
            binds to a fresh toy world of its own before seeding. The toy host always declares a world,
            so it is never ``None`` here.
        :ptype world: WorldSession | None
        :return: The prepared extractor.
        :rtype: ToyExtractorInstance
        :raises CandidatePreparationFailed: The seed named something this world cannot set, or set it
            to a value its schema refuses. Recorded by the runner as one cleanly-excluded cell
            under ``seed_failed``, which is the arm that sends an operator to the apparatus
            rather than to the subject factory.
        """
        assert world is not None and world.registry is self._world, "the cell's world is the one this kind seeds"
        # One world per cell: the profile's registry is the declaration, and its table is the conformance
        # kit's. Seeding it for every cell would leave whatever one cell fired — the payment hold — in force
        # for the next, whose end state would then record the previous cell's world. So each cell binds a
        # fresh toy world built in the profile's own shape (the toy registers its optional capabilities
        # together, so an ambient handle says which shape it was built in; ``bind`` refuses any other table).
        cell_world, _state = toyhost_world(optional_capabilities=self._world.perturb_ambient is not None)
        world.bind(cell_world.bindings)
        try:
            await world.seed(world_seed, attached=self.CARRIERS)
        except SeedRefused as refused:
            raise CandidatePreparationFailed(f"apparatus: {refused}", termination="seed_failed") from refused

        # Read back through the declared READ handles, not off the object the seeds wrote: a
        # seeder wired to nothing is the founding defect, and only a round trip catches it. Every
        # declared dimension, not just the seeded ones — the witnessed one is state this cell
        # observed and did not choose, and that is a fact about the cell.
        seeded_world = {
            declared.name: await world.registry.call(declared.read)
            for declared in world.registry.declarations
            if declared.read is not None
        }
        return ToyExtractorInstance(
            model=variant_config.candidate_model,
            span_window=span_window,
            world_session=world,
            world=seeded_world,
        )

    async def invoke(self, instance: ToyExtractorInstance, test_case: EvalTestCase, sink: CellSink) -> CandidateOutput:
        """Extract one document's fields, grade them against the key, and report both.

        :param instance: Whatever :meth:`prepare` returned.
        :ptype instance: ToyExtractorInstance
        :param test_case: The cell's stimulus. Its ``variation_params`` names the document.
        :ptype test_case: EvalTestCase
        :param sink: This cell's sink. No progress reading is registered: the cell makes one call,
            and a deadline that cuts it off cuts off the only spend there is to report.
        :ptype sink: CellSink
        :return: The extracted record as the judged artifact, the mechanical tier, and the cell's
            telemetry.
        :rtype: CandidateOutput
        :raises ApparatusError: The case names a document the corpus does not carry — the case bank
            is broken, not the extractor. The engine records it as this one cell excluded under
            ``apparatus_failed`` and goes on; any other exception out of ``invoke`` ends the run.
        """
        scopes = instance.span_window
        with scopes.identity():
            document_id = test_case.variation_params.get(DOCUMENT_PARAM, "")
            document = self._documents.get(document_id)
            if document is None:
                # The rig's fault, raised as one: ``ApparatusError`` is the engine's cell-level arm
                # for exactly this, and the cell is excluded rather than scored on a broken case.
                raise ApparatusError(f"no document {document_id!r} in the toy corpus for test case {test_case.id}")

            # The extractor's one turn is about to be taken: the world session applies whatever ambient
            # perturbation the case's seed scheduled for it.
            session = instance.world_session
            await session.at_turn(1)
            # COLLECTING covers the extraction and nothing else. The grading below is the host's
            # own grader, and time spent in it is not time the candidate spent.
            with scopes.collecting():
                with toy_span(f"extract:{document.document_id}", operation=OP_TURN_ROOT, model=instance.model):
                    with toy_span("extract.call", operation=OP_MODEL_CALL, model=instance.model):
                        # The product's own constructor, not a copy of it: the fidelity contract
                        # (``fidelity.py``) holds this call to it.
                        request = extraction_request(model=instance.model, document=document)
                        try:
                            extraction = await self._client.extract(request)
                        except ProviderError as declined:
                            if declined.owner not in ("provider", "unserved"):
                                raise
                            # The provider declined the call, as it would any request, or does not serve the model
                            # the call named: the cell measured the provider or the setup, not the extractor. It is
                            # routed the way a host's kind routes a failed model call, through the package's one
                            # routing, which excludes it, and for a model not served skips the judge and counts it
                            # toward the run's circuit.
                            described = str(declined)
                            return failed_call_output(
                                declined.owner,
                                described,
                                refused="the extractor call was refused for the calling account",
                                declined="the extractor call was declined by the provider",
                                failed="the extractor call failed",
                                unserved="the extractor call named a model the provider does not serve",
                                log=lambda what, level: log.log(level, "%s: %s", what, described),
                            )

            # What the candidate did, recorded through the engine's helper from what the call
            # actually returned: one call per field the extraction emitted, empty or not.
            ledger = CallLedger()
            for name in extraction.fields:
                ledger.record(EXTRACTOR_TOOL, EMIT_FIELD_ACTION, {"field": name})
            # Posting the extraction is the event trigger's condition. When the case's seed armed the
            # hold, the rig makes the condition happen through the host's fire handle, at run time, and
            # the session records the firing on the cell's world events.
            if PAYMENT_HOLD in session.seeded:
                await session.fire(PAYMENT_HOLD, turn=1)
            # The world the extraction LEFT — read once, through the session, so the runner stores the
            # same reading this grades against.
            end_state = await session.end_state()

            # Spanned, and OUTSIDE the collection window on purpose: grading is the host's own
            # grader, not the candidate's work, and the port's two extents differ for exactly
            # this reason. Recorded rather than argued — a test asserts no ``grade`` span reaches
            # any cell's collected record, which is what makes the difference between the two
            # windows a fact rather than a comment.
            with toy_span(f"grade:{document.document_id}", operation=OP_HOST_GRADE, model=instance.model):
                graded = self.graded_fields
                correct = [name for name in graded if extraction.fields.get(name) == document.key[name]]
                accuracy = field_accuracy(correct, graded)
                # One entry per cell coordinate, overwritten identically by the second k repeat.
                self.measures[instance.model, document.document_id] = {FIELD_ACCURACY: accuracy}
                # The template's goal checks, graded by the engine against the ledger, the world this
                # cell left and what fired in it. A check that cannot be evaluated is the rig's fault, not a
                # verdict on the extractor, so it excludes the cell rather than failing it.
                try:
                    goal_outcomes = grade_goal_checks(
                        self.goal_checks,
                        ledger=ledger,
                        end_state=end_state,
                        fired=session.fired,
                        variation=test_case.variation_params,
                        world=session.registry,
                    )
                except GoalCheckUnevaluable as unevaluable:
                    raise ApparatusError(str(unevaluable)) from unevaluable

        return CandidateOutput(
            # One JSON document: the extracted record. The engine never looks inside it.
            output=[
                {
                    "document_id": document.document_id,
                    "fields": extraction.fields,
                    "language": instance.world.get("document_language"),
                    "scan_quality": instance.world.get("scan_quality"),
                }
            ],
            mechanical_facts=[
                GoalStateOutcome(
                    expression=f"{FIELD_ACCURACY} >= 0.92",
                    passed=accuracy >= 0.92,
                    detail=f"{FIELD_ACCURACY}={accuracy:.2f} — {len(correct)} of {len(graded)} graded fields exact",
                ),
                *goal_outcomes,
            ],
            # Stored on the cell's trace, so a re-check re-grades the goal checks from exactly this.
            call_ledger=ledger,
            telemetry=CandidateTelemetry(
                usage=[
                    RoleUsage(
                        role="candidate",
                        model=extraction.model,
                        served_model=extraction.served_model,
                        prompt_tokens=extraction.prompt_tokens,
                        completion_tokens=extraction.completion_tokens,
                        cost_usd=extraction.cost_usd,
                        price_source="toyhost_script",
                    )
                ],
            ),
            # The mechanical grade, across the seam in the open: a registered measure name and
            # a float are engine vocabulary, so this needs no opaque carrier and gets none. The
            # engine lands it on ``EvalResult.host_measures`` and interprets nothing.
            host_measures={
                FIELD_ACCURACY: accuracy,
                "fields_correct": float(len(correct)),
                FIELD_COUNT_ERROR: field_count_error(extraction.fields, graded),
            },
            # Which fields were wrong is this kind's fact, not a measure: the engine has no word for
            # an invoice field, so it travels opaque, stored verbatim on the result for a reader of
            # this host to unpack. The count beside it is the measure; the names are the payload.
            kind_payload={"missed_fields": [name for name in graded if name not in correct]},
            judge_evidence=(
                JudgeEvidence(
                    case_material=render_invoice(document), artifact=json.dumps(extraction.fields, sort_keys=True)
                )
                if self.judged_artifact is JudgedArtifact.DOCUMENT
                else None
            ),
            # The same output, cut: one unit per field, for a template that judges each on its own.
            claim_evidence=cut_fields(extraction.fields) if self.judged_artifact is JudgedArtifact.DOCUMENT else None,
        )


def cut_fields(fields: dict[str, str]) -> ClaimEvidence:
    """The extraction cut into one unit per field, each tagged with the field it is of, and what its judge must know
    beside the invoice: what the reader returned for every field.

    The reader's returns are this cell's own, so they are no case material. They are handed whole rather than beside
    each field, because the fault worth catching is one field reported with another's value, which only a judge shown
    both can name. The heading is this host's: the engine adds none.

    :param fields: What the extraction emitted, blank where it read nothing.
    :ptype fields: dict[str, str]
    :return: The cut.
    :rtype: ClaimEvidence
    """
    return ClaimEvidence(
        segmentation="invoice-fields-v1",
        segments=tuple(
            Segment(text=fields.get(name) or "(blank)", unit=unit, tags={"field": name})
            for unit, name in enumerate(INVOICE_FIELDS)
        ),
        unit_material="\n".join([READER_HEADING, *(f"{name}: {fields.get(name, '')}" for name in INVOICE_FIELDS)]),
    )


def render_invoice(document: ToyDocument) -> str:
    """The invoice as a judge reads it: the page's fields, one per line, in declared order.

    The toy corpus carries no page image, so its adjudicated key stands in for the page — which
    makes a judge able to check an extraction against it, the one thing the evidence is for.

    :param document: The invoice.
    :ptype document: ToyDocument
    :return: The page, as text.
    :rtype: str
    """
    return "\n".join([f"Invoice {document.document_id}", *(f"{name}: {document.key[name]}" for name in INVOICE_FIELDS)])


__all__ = [
    "DOCUMENT_PARAM",
    "EMIT_FIELD_ACTION",
    "EXTRACTOR_TOOL",
    "FIELD_ACCURACY",
    "INVOICE_FIELDS",
    "PAYMENT_HOLD",
    "READER_HEADING",
    "TOY_DOCUMENTS",
    "TOY_EXTRACTOR_KIND",
    "TOY_SCRIPTS",
    "TOYHOST_EXTRACTION_FAMILY",
    "ExtractionResult",
    "ExtractorScript",
    "ScriptedExtractionClient",
    "ToyDocument",
    "ToyExtractorInstance",
    "ToyExtractorKind",
    "field_accuracy",
    "field_count_error",
    "render_invoice",
]
