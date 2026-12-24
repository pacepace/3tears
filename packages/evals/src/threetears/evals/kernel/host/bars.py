"""The bar a behavior has to clear — registered by the host, ratcheted by the engine.

A bar is the incumbent standard for one behavior on one measure: *field accuracy is at least
0.92*. Registering it makes "did this clear the bar" a question with an answer, rather than a
judgement each reader makes from the number.

**A bar is read by the interval, never the mean, and three ways.** Against the threshold less the
measure's declared margin (its materiality threshold), a cell clears when its whole interval is on the
good side, misses when its whole interval is on the bad side, and is undecided when the interval
straddles the line — neither a pass nor a failure. A proposal seeds the threshold at the incumbent's
mean moved by the share of its interval its own error accounts for — see
:func:`~threetears.evals.analysis.stats.interval_clears` and
:func:`~threetears.evals.analysis.stats.bar_seed`. A threshold at the incumbent's mean, read against a
cell's mean, failed an unchanged incumbent about half the time.

**The ratchet is the whole point, and it only tightens.** A campaign may declare a bar stricter
than the registry's; one looser is refused, quoting the registered value. A standard that can be
lowered by the run being measured against it is not a standard.

**One operation calls the ratchet.** :func:`~threetears.evals.analysis.bar_proposals.propose_bars`
measures a baseline campaign's incumbent the way an analysis does and asks :meth:`BarRegistry.propose`
for a bar on each measure with a better end, and on each judged dimension the incumbent was scored on. It
returns the proposals; it registers none, because this registry has no mutation API and a bar reaches it
only through a host's own registrations.

**A vacuous seed is flagged, never adopted.** :meth:`BarRegistry.propose` computes the incumbent
configuration's measured baseline and offers it as the bar; what it will not do is register it.
Where that baseline is one nothing could fail — bottomed out at the permissive end of the
measure's own range, or not tightening a bar already registered — the proposal says so, because a
standard every value clears records the current state instead of setting one. The engine cannot
tell a deliberate low bar from an accidental one, so it does not try: it marks the seed and leaves
adoption to a person, which is structural rather than promised since this registry has no
mutation API at all.

**The pass threshold is declared here too, per behavior.** pass^k passes an attempt only when every
goal-state check passed and every capability criterion cleared a threshold on its 1–5 scale (a pass/fail
criterion clears on its pass). That threshold is a standard of the same kind as a bar — what counts as
good enough for this behavior — so a host declares it beside its bars (:class:`PassThreshold`), and
:meth:`BarRegistry.pass_threshold` answers it, :data:`DEFAULT_PASS_THRESHOLD` where none is declared.
Every stored pass^k figure records the threshold it was computed at.

**A bar may stand on a judged dimension too** (:attr:`Bar.judged`): a rubric dimension a template declares, or
a reserved dual-score axis. No registry enumerates those — templates mint them — so registration checks only what
it can (the name is a dimension's name and no measure's, and clearing runs higher), and each campaign of the
behavior resolves the name against its own template through
:func:`~threetears.evals.kernel.declaration.resolve_bar_name`, the path a campaign's own bars take, refused in the
same words when the template does not declare the dimension. The bundle then adjudicates it as it does a
campaign's judged bar, with the judges' evidence tier on each verdict, and the ratchet holds a campaign's bar on
the same dimension to it. A baseline proposes one as it proposes a measure's (:meth:`BarRegistry.propose` with the
dimension's scale), seeded on the interval that adjudication reads, its vacuity read against the scale: 1 on 1–5, 0 on
pass/fail.

**A registry is built in code, or loaded from a declaration a host keeps as data.**
:func:`load_bar_registry` reads a mapping — what a host's JSON or YAML file parses to — into the same
registry, strictly: a field the declaration does not know is refused rather than ignored, because a
misspelt ``rationale`` or ``higher_is_better`` dropped silently would register a standard other than
the one its author wrote.
"""

from __future__ import annotations

from collections.abc import Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass, replace
from typing import TYPE_CHECKING, Any, Literal, assert_never

from pydantic import BaseModel, ConfigDict, Field, FiniteFloat, ValidationError

from threetears.evals.kernel.host.attribution import HostAttributed
from threetears.evals.kernel.metrics import describe_rubric_dim
from threetears.evals.schema.models import RubricScale, require_namespaced_dim_name

if TYPE_CHECKING:
    from threetears.evals.kernel.host.measures import MeasureRegistry
    from threetears.evals.kernel.metrics import MetricDescriptor


#: The 1–5 level a criterion must reach for pass^k where the behavior declares no threshold of its own.
DEFAULT_PASS_THRESHOLD = 3

#: The ordinal scale a pass threshold is a level on.
_SCALE_TOP = 5


#: What an attempt can be held to for pass^k: every goal-state check it carries (``goal_checks``), and every
#: capability criterion a judge scored at a level (``rubric``). pass^k conjoins whichever an attempt has.
PassCriterion = Literal["goal_checks", "rubric"]


def pass_threshold_label(
    k: int | None, threshold: int, *, criteria: Collection[PassCriterion], checks: Sequence[str] = (), declared: int = 0
) -> str:
    """How every surface names pass^k: its depth and what an attempt had to pass, e.g. ``pass^k (k=3, every goal
    check, Never topped up is false and criterion >= 4 of 5)``.

    One spelling, so no surface can print a pass^k without what it was computed against — and only that: a
    pass^k over attempts no judge scored is not stated under a rubric threshold they never met, which would read
    as a judged figure. Goal checks are summed up in two words, since a page names each of them in its glossary;
    every other check that fails a trial is named in ``checks``, so a rule held to one no reader sees on the page
    is never stated as if goal checks and a judge were all it asked.

    :param k: The depth the figure is read at, or None where no depth was reached.
    :param threshold: The 1–5 level a criterion had to reach.
    :param criteria: What the attempts behind the figure were held to (:data:`PassCriterion`); empty when nothing was.
    :param checks: Each other check an attempt was held to, as its rule names it: the measure and the value it must
        hold to pass, ``Never topped up is false``. Empty where none was.
    :param declared: How many checks the aspect's design declares a pass is made of
        (``AspectDesign.pass_checks``), which the label then counts in place of naming what was held; 0 for none
        declared.
    :return: The label: ``every goal check``, each of ``checks`` and ``criterion >= <threshold> of 5``, as many as
        hold, joined by commas and a last ``and``; or ``no criterion``.
    """
    depth = "k=?" if k is None else f"k={k}"
    if declared:
        return (
            f"pass^k ({depth}, the {declared} checks its pass is made of)"
            if declared > 1
            else (f"pass^k ({depth}, the one check its pass is made of)")
        )
    held = [
        *(["every goal check"] if "goal_checks" in criteria else []),
        *checks,
        *([f"criterion >= {threshold} of {_SCALE_TOP}"] if "rubric" in criteria else []),
    ]
    joined = f"{', '.join(held[:-1])} and {held[-1]}" if len(held) > 1 else "".join(held)
    return f"pass^k ({depth}, {joined or 'no criterion'})"


@dataclass(frozen=True)
class PassThreshold:
    """The 1–5 level a capability criterion must reach for an attempt to pass, for one behavior.

    pass^k conjoins every goal-state check with every capability criterion at this level (a pass/fail
    criterion's bar is its pass, whatever this says). A behavior whose quality only counts at "good" sets 4;
    one where "acceptable" is enough keeps the default 3.
    """

    behavior: str
    """The behavior this threshold governs — host vocabulary the engine never interprets."""

    threshold: int
    """The level a criterion must reach, from 2 to 5. 1 is refused: every score clears it, so it would drop
    every criterion from pass^k while the figure still read as a conjunction over them."""

    rationale: str
    """Why this is the level. A threshold with no reason can only be obeyed."""


class BarRegistrationError(ValueError):
    """A bar declaration contradicts what this registry promises."""


@dataclass(frozen=True)
class Bar:
    """The incumbent standard for one behavior on one measure."""

    behavior: str
    """The behavior this bar governs — host vocabulary the engine never interprets."""

    measure: str
    """The measure the bar is read on. Must be a measure the host's registry declares — or, on a :attr:`judged`
    bar, a judged dimension's name (``<context>.<dim>``, or a reserved dual-score axis)."""

    threshold: float
    """The value the measure must reach — read against a cell's interval and the measure's margin, never its mean."""

    higher_is_better: bool
    """Whether clearing means at-or-above the threshold.

    **Never trusted on a proposal.** This is a second copy of a fact the measure descriptor owns,
    and a ratchet that read it from the bar being checked could be defeated by flipping it: a
    proposal of 0.80 against a registered 0.92 computes ``0.80 < 0.92`` and registers as *tighter*.
    :meth:`BarRegistry.check_override` therefore takes the direction from the **incumbent**, and
    :meth:`BarRegistry.validate_against` refuses a bar that contradicts its measure's descriptor —
    so the two copies cannot disagree for long enough to matter.

    **A third enforcement site covers the case neither of these can.** Both of
    the above need a REGISTERED bar: ``check_override`` compares against an incumbent, and
    ``validate_against`` runs at registration. A host that registers none leaves a
    campaign's own ``BarOverride.direction`` as the only statement of which way clearing runs, and
    nothing above sees it. ``refuse_an_undeclarable_design`` in the analysis layer closes that at
    authoring time by reading the descriptor directly, which is why the rule fires here with an
    empty registry.
    """

    rationale: str
    """Why this is the standard. A threshold with no reason cannot be argued with, only obeyed."""

    vacuous_seed: bool = False
    """True when the incumbent was failing at the moment this was seeded — flagged, never silently adopted."""

    judged: bool = False
    """True when :attr:`measure` names a judged dimension rather than a registered measure: a rubric dimension a
    template declares, or a reserved dual-score axis, read on its judged mean (a pass rate on a pass/fail
    dimension, a 1-5 mean on an ordinal one), higher better. No registry declares one, so each campaign of the
    behavior resolves it against its template, as it resolves its own bars, and is refused when the template does
    not declare it."""

    def clears(self, value: float) -> bool:
        """Whether one value is at or beyond this bar — a point, for a value that is exactly known.

        Asked of a measure's declared range end, which is certain. A cell's verdict is never this: a
        measured mean is uncertain, and :func:`~threetears.evals.analysis.stats.interval_clears` decides
        it by the interval.

        :param value: The observed measure value.
        :return: True when the value is at or beyond the threshold in the better direction.
        """
        return value >= self.threshold if self.higher_is_better else value <= self.threshold

    def is_tighter_than(self, incumbent: Bar) -> bool:
        """Whether this bar demands strictly more than the standard already registered.

        **The incumbent's direction governs, not this bar's.** Reading ``self.higher_is_better``
        here is what let a looser proposal register as tighter by flipping one boolean — the
        proposal would be asserting both the threshold and the rule the threshold is judged by.

        :param incumbent: The registered bar this one is proposed against.
        :return: True when this threshold is strictly stricter in the incumbent's better direction.
        """
        if incumbent.higher_is_better:
            return self.threshold > incumbent.threshold
        return self.threshold < incumbent.threshold


@dataclass(frozen=True)
class BarProposal:
    """A bar the ratchet computed from a measurement, for a person to confirm or tighten.

    The ratchet is a **proposal** mechanism. The engine can compute what the incumbent
    configuration currently measures; it cannot know whether that number is a standard worth
    holding, and a registry that adopted it would encode "never ship worse than whatever we
    happen to be shipping" as policy on the strength of one run.

    Adoption is structural rather than promised: :class:`BarRegistry` has no mutation API, so a
    proposal reaches a registry only by a person putting it in a host's registrations.
    """

    bar: Bar
    """The bar being proposed. Carries ``vacuous_seed`` so the flag survives adoption."""

    reason: str
    """Why this seed is vacuous, or ``""`` when it discriminates. Rendered beside the proposal."""

    @property
    def vacuous(self) -> bool:
        """Whether adopting this seed would register a standard nothing can fail."""
        return self.bar.vacuous_seed


class BarRegistry(HostAttributed):
    """One host's registered bars, keyed by ``(behavior, measure)`` and validated at construction."""

    def __init__(self, bars: Iterable[Bar] = (), *, pass_thresholds: Iterable[PassThreshold] = ()) -> None:
        """Validate and store one host's bars and per-behavior pass thresholds.

        :param bars: The registered incumbents. A host with no standards yet registers none, which
            is a well-formed empty registry rather than an error.
        :param pass_thresholds: The behaviors whose pass^k threshold is not :data:`DEFAULT_PASS_THRESHOLD`.
        :raises BarRegistrationError: The declaration set is unsound.
        """
        self._init_attribution()
        self._bars: tuple[Bar, ...] = tuple(bars)
        self._pass_thresholds: tuple[PassThreshold, ...] = tuple(pass_thresholds)
        if defects := self._defects():
            raise BarRegistrationError("bar declaration is unsound: " + "; ".join(defects))
        self._by_key: dict[tuple[str, str], Bar] = {(b.behavior, b.measure): b for b in self._bars}
        self._threshold_by_behavior = {t.behavior: t.threshold for t in self._pass_thresholds}

    def _defects(self) -> list[str]:
        """Name every way the declaration set contradicts what this registry promises."""
        defects: list[str] = []
        seen: set[tuple[str, str]] = set()
        for bar in self._bars:
            key = (bar.behavior, bar.measure)
            if key in seen:
                defects.append(
                    f"{bar.behavior}/{bar.measure} is declared twice — lookups key by the pair, so one would shadow the other"
                )
            seen.add(key)
            if not bar.rationale.strip():
                defects.append(
                    f"{bar.behavior}/{bar.measure} states no rationale — a threshold with no reason can only be obeyed"
                )
        behaviors: set[str] = set()
        for declared in self._pass_thresholds:
            if declared.behavior in behaviors:
                defects.append(f"{declared.behavior}'s pass threshold is declared twice — one would shadow the other")
            behaviors.add(declared.behavior)
            if isinstance(declared.threshold, bool) or not isinstance(declared.threshold, int):
                defects.append(f"{declared.behavior}'s pass threshold must be a whole level of the 1-5 scale")
            elif not 2 <= declared.threshold <= _SCALE_TOP:
                defects.append(
                    f"{declared.behavior}'s pass threshold is {declared.threshold}, outside 2-{_SCALE_TOP} — at 1 every "
                    "score clears it, so pass^k would conjoin no criterion while reading as though it did"
                )
            if not declared.rationale.strip():
                defects.append(
                    f"{declared.behavior}'s pass threshold states no rationale — a threshold with no reason can only "
                    "be obeyed"
                )
        return defects

    @property
    def pass_thresholds(self) -> tuple[PassThreshold, ...]:
        """Every declared pass threshold, in declaration order."""
        return self._pass_thresholds

    def pass_threshold(self, behavior: str | None) -> int:
        """The 1–5 level a criterion must reach for pass^k on ``behavior``.

        :param behavior: The behavior a figure is computed for, or None where no behavior applies (a lens over a
            scope's runs, which belong to no one behavior).
        :return: The declared threshold, or :data:`DEFAULT_PASS_THRESHOLD` when none is declared.
        """
        if behavior is None:
            return DEFAULT_PASS_THRESHOLD
        return self._threshold_by_behavior.get(behavior, DEFAULT_PASS_THRESHOLD)

    @property
    def bars(self) -> tuple[Bar, ...]:
        """Every registered bar, in declaration order."""
        return self._bars

    def get(self, behavior: str, measure: str) -> Bar | None:
        """The registered bar for one behavior on one measure, or None when none is registered."""
        return self._by_key.get((behavior, measure))

    def check_override(self, proposed: Bar) -> None:
        """Refuse a campaign bar looser than the registered incumbent.

        :param proposed: The bar a campaign wants to be measured against.
        :raises BarRegistrationError: The proposal is looser than the registered bar, quoting the
            registered value so the refusal names what it is protecting.
        """
        incumbent = self.get(proposed.behavior, proposed.measure)
        if incumbent is None:
            return
        if proposed.higher_is_better != incumbent.higher_is_better:
            raise BarRegistrationError(
                f"{self._host}{proposed.behavior}/{proposed.measure} is registered as "
                f"{'higher' if incumbent.higher_is_better else 'lower'}-is-better and this campaign proposes the "
                "opposite — a proposal does not get to restate the rule its own threshold is judged by"
            )
        if not proposed.is_tighter_than(incumbent) and proposed.threshold != incumbent.threshold:
            raise BarRegistrationError(
                f"{self._host}{proposed.behavior}/{proposed.measure} is registered at {incumbent.threshold} and this campaign "
                f"proposes {proposed.threshold}, which is looser — a standard the run being measured can lower is not a standard"
            )

    def propose(
        self,
        *,
        behavior: str,
        measure: str,
        observed: float,
        measures: MeasureRegistry,
        rationale: str,
        scale: RubricScale | None = None,
    ) -> BarProposal:
        """Propose the incumbent's measured baseline as this behavior's bar — never adopt it.

        The standard a behavior is held to should start where the behavior already
        performs, so that shipping something worse is a visible regression rather than a matter
        of opinion. What the engine must not do is *set* it: the number is one measurement, and
        a registry that took it would turn an accident of the corpus into policy.

        **A vacuous seed is flagged.** Two shapes of vacuity, and both mean the same thing — the
        bar would be cleared by everything, so registering it buys nothing while looking like a
        standard:

        * the observation sits at (or past) the permissive end of the measure's declared range,
          so no in-range value can fail it. This is the "incumbent currently failing outright"
          case stated in terms the engine can actually check: a quality measure bottomed out at
          0.0 proposes ``>= 0.0``, which is *"never ship worse than something already broken"*;
        * a bar is already registered and the proposal would not tighten it. A ratchet that can
          turn the other way is not a ratchet, and the seed arriving from a measurement rather
          than from an author does not exempt it.

        **A judged dimension is proposed on through** ``scale``. The bar is then :attr:`Bar.judged`, held to what
        registration holds a judged bar to (a dimension's name, no measure's, clearing upward), and its range is the
        scale's: a seed at or below 1 on a 1–5 dimension, or 0 on a pass/fail one, is the first vacuity. The second is
        read exactly as on a measure, against a bar registered on the same behavior and dimension.

        :param behavior: The behavior the bar would govern.
        :param measure: The measure it is read on. Must be one this host declares — a proposal on a
            measure nobody can see is a standard nobody can check — or, with ``scale``, a judged dimension's name.
        :param observed: The incumbent configuration's measured baseline — its mean moved toward the
            permissive end of its interval (:func:`~threetears.evals.analysis.stats.bar_seed`), as
            :func:`~threetears.evals.analysis.propose_bars` passes it.
        :param measures: The host's measure registry, which owns the better-direction and the range.
        :param rationale: Why this is the standard. Required for the same reason
            :meth:`__init__` refuses a bar without one.
        :param scale: The scale ``measure`` is answered on when it names a judged dimension; None for a declared
            measure.
        :return: The proposal, with ``bar.vacuous_seed`` set and ``reason`` naming which vacuity it is.
        :raises BarRegistrationError: The measure is not declared by this host, it declares no better
            direction (so "clearing" has no meaning), or ``rationale`` is blank; or, with ``scale``, no judged bar
            could be registered on the name.
        """
        if scale is not None:
            return self._propose_judged(
                behavior=behavior,
                dimension=measure,
                observed=observed,
                measures=measures,
                rationale=rationale,
                scale=scale,
            )
        descriptor = measures.get(measure)
        if descriptor is None:
            raise BarRegistrationError(
                f"{self._host}cannot propose a bar on '{measure}' — this host does not declare it, so nothing could ever check it"
            )
        if (what := no_better_end(descriptor)) is not None:
            raise BarRegistrationError(
                f"{self._host}cannot propose a bar on '{measure}' — its descriptor declares no better direction "
                f"— {what} — so there is no such thing as clearing it"
            )
        if not rationale.strip():
            raise BarRegistrationError(
                f"{self._host}a proposed bar on {behavior}/{measure} states no rationale — a threshold with no "
                "reason can only be obeyed"
            )

        higher_is_better = descriptor.higher_is_better
        assert higher_is_better is not None, "no_better_end refused a directionless measure above"
        proposed = Bar(
            behavior=behavior,
            measure=measure,
            threshold=observed,
            higher_is_better=higher_is_better,
            rationale=rationale,
        )
        reason = self._vacuity(proposed, descriptor.value_range)
        return BarProposal(bar=replace(proposed, vacuous_seed=bool(reason)), reason=reason)

    def _propose_judged(
        self,
        *,
        behavior: str,
        dimension: str,
        observed: float,
        measures: MeasureRegistry,
        rationale: str,
        scale: RubricScale,
    ) -> BarProposal:
        """:meth:`propose` on a judged dimension: refused where registration would refuse the bar, vacuity on its scale."""
        proposed = Bar(
            behavior=behavior,
            measure=dimension,
            threshold=observed,
            higher_is_better=True,
            rationale=rationale,
            judged=True,
        )
        if defects := _judged_bar_defects(proposed, measures):
            raise BarRegistrationError(f"{self._host}cannot propose a judged bar: " + "; ".join(defects))
        if not rationale.strip():
            raise BarRegistrationError(
                f"{self._host}a proposed bar on {behavior}/{dimension} states no rationale — a threshold with no "
                "reason can only be obeyed"
            )
        reason = self._vacuity(proposed, describe_rubric_dim(dimension, scale=scale).value_range)
        return BarProposal(bar=replace(proposed, vacuous_seed=bool(reason)), reason=reason)

    def _vacuity(self, proposed: Bar, value_range: tuple[float, float] | None) -> str:
        """Why adopting ``proposed`` would register a standard nothing can fail, or ``""``.

        :param proposed: The bar the ratchet computed.
        :param value_range: The measure's declared inclusive bounds, or None when it has none.
        :return: The reason, ready to render, or the empty string when the seed discriminates.
        """
        if value_range is not None:
            floor, ceiling = value_range
            permissive = floor if proposed.higher_is_better else ceiling
            if proposed.clears(permissive):
                return (
                    f"the incumbent's measured baseline is {proposed.threshold} on {proposed.measure}, whose declared range is "
                    f"[{floor}, {ceiling}] — a bar there is cleared by every value the measure can take, so it "
                    "records the current state as the standard rather than setting one"
                )
        incumbent = self.get(proposed.behavior, proposed.measure)
        if incumbent is not None and not proposed.is_tighter_than(incumbent):
            return (
                f"{proposed.behavior}/{proposed.measure} is already registered at {incumbent.threshold} and the "
                f"measured baseline is {proposed.threshold}, which does not tighten it — a ratchet that can turn "
                "the other way is not a ratchet, whether the number came from an author or from a run"
            )
        return ""

    def validate_against(self, measures: MeasureRegistry) -> None:
        """Refuse a bar naming a measure this host cannot see, cannot clear, or contradicts.

        ``Bar.measure`` and ``Bar.higher_is_better`` both restate facts the measure descriptor
        owns. Two sources of truth for one discrete fact stay agreed only while somebody checks,
        so this is the check — called from :class:`~threetears.evals.kernel.host.profile.HostProfile` at
        construction, where both registries are in hand.

        A bar on a measure with no better end — a diagnostic, a raw count, a text measure — is refused here as
        :meth:`propose` refuses to seed one, through the same predicate (:func:`no_better_end`):
        nothing ever reads it, so registering it would only make a sentence look like a standard.

        A :attr:`~Bar.judged` bar names no registered measure, so it is held to what can be known without a
        template: its name is a judged dimension's (namespaced, or a reserved axis), no measure this host declares
        shares it — a bar's name resolves to the measure first, so it would never be read as the dimension — and it
        clears upward, as every judged dimension does. Whether a template declares it is each campaign's question
        (:func:`~threetears.evals.kernel.declaration.refuse_an_undeclarable_design`).

        :param measures: The host's measure registry.
        :raises BarRegistrationError: A bar names an undeclared measure or one with no better end, or
            declares the opposite better-direction from the descriptor; or a judged bar names
            something no judged dimension can be called, a measure this host declares, or runs
            lower-is-better. Every defect is reported at once.
        """
        defects: list[str] = []
        for bar in self._bars:
            if bar.judged:
                defects.extend(_judged_bar_defects(bar, measures))
                continue
            descriptor = measures.get(bar.measure)
            if descriptor is None:
                defects.append(f"{bar.behavior}/{bar.measure} names a measure this host does not declare")
                continue
            if (what := no_better_end(descriptor)) is not None:
                defects.append(
                    f"{bar.behavior}/{bar.measure} names a measure that declares no better direction — {what} — "
                    "so there is no such thing as clearing it, and the bar would never be read"
                )
                continue
            if contradicts_descriptor(descriptor, bar.higher_is_better):
                defects.append(
                    f"{bar.behavior}/{bar.measure} declares higher_is_better={bar.higher_is_better} but its measure "
                    f"declares {descriptor.higher_is_better} — one of the two is wrong and the descriptor owns the fact"
                )
        if defects:
            raise BarRegistrationError(f"{self._host}bar declaration is unsound: " + "; ".join(defects))


def _judged_bar_defects(bar: Bar, measures: MeasureRegistry) -> list[str]:
    """Every way a judged bar contradicts what can be known of a judged dimension before a template is read."""
    where = f"{bar.behavior}/{bar.measure}"
    if measures.get(bar.measure) is not None:
        return [
            f"{where} is declared judged, and this host declares a measure by that name — a bar's name resolves to "
            "the measure first, so the bar would be read on the measure and never on the judged dimension"
        ]
    try:
        require_namespaced_dim_name(bar.measure)
    except ValueError as unnamed:
        return [f"{where} is declared judged, and no judged dimension can carry its name: {unnamed}"]
    # The scale moves a judged dimension's range, never its direction, so any scale states the direction it owns.
    if contradicts_descriptor(describe_rubric_dim(bar.measure, scale="ordinal"), bar.higher_is_better):
        return [
            f"{where} declares higher_is_better={bar.higher_is_better} on a judged dimension, which the engine "
            "declares higher-is-better — the descriptor owns the fact"
        ]
    return []


def contradicts_descriptor(descriptor: MetricDescriptor | None, higher_is_better: bool) -> bool:
    """Whether a proposed better-direction contradicts the one its measure declares.

    The rule the descriptor owns, in one place because it is enforced in TWO: at registration
    (:meth:`BarRegistry.validate_against`) and at campaign authoring
    (``refuse_an_undeclarable_design``), the latter being the only one that fires on a host
    registering no bars. Two hand-written copies of one boolean is how they come to disagree.

    :meth:`BarRegistry.check_override` is deliberately NOT one of them and cannot call this: it
    compares a proposal's direction against the INCUMBENT BAR's, never against a descriptor, which
    is what lets it judge tighter-versus-looser at all. A maintainer tightening this predicate
    should not expect that method to follow.

    A missing descriptor and a directionless one both answer False, and for the same reason rather
    than by coincidence: there is nothing to contradict. Neither enforcement site hands it a missing
    one — registration refuses a bar on an undeclared measure first, and campaign authoring refuses
    a bar naming nothing a result carries first, resolving a template's rubric dimensions and
    goal-state checks to descriptors of their own — so that arm keeps the predicate total rather
    than carrying a case. A declared measure with no better direction has no notion of clearing at
    all, so neither site hands it one either: both refuse it first through :func:`no_better_end`, as
    :meth:`BarRegistry.propose` does before seeding.

    :param descriptor: The measure's descriptor, or None when this host declares no such measure.
    :param higher_is_better: The direction being proposed.
    :return: True only when the host declared a direction and it is the opposite one.
    """
    return (
        descriptor is not None
        and descriptor.higher_is_better is not None
        and descriptor.higher_is_better != higher_is_better
    )


def no_better_end(descriptor: MetricDescriptor) -> str | None:
    """Say what kind of directionless measure this is — ``"a raw count"``, ``"a text measure"``, … — or None.

    **The one predicate for "a bar on this can never be cleared".** A threshold means something only
    against a better end, so every place that admits a bar asks this: registration
    (:meth:`BarRegistry.validate_against`), the ratchet (:meth:`BarRegistry.propose`), the baseline
    proposer (:func:`~threetears.evals.analysis.propose_bars`) and the campaign gate
    (:func:`~threetears.evals.kernel.declaration.resolve_bar_name`). Each frames its own refusal
    around the answer; none restates the rule, so they cannot come to disagree about which measures it
    covers or what to call them.

    The name comes off the descriptor's own declaration, never off the values: its ``data_type`` says
    what the measure IS, and only a numeric one splits further, on
    :attr:`~threetears.evals.kernel.metrics.MetricDescriptor.diagnostic` — a declared diagnostic, or
    else a raw count (the same split the bundle makes when it decides which directionless measures it
    carries). A text, categorical or boolean measure is not a count of anything, and calling one that
    sends an operator looking for a number that was never recorded.

    :param descriptor: The measure's descriptor.
    :return: A noun phrase naming the measure's kind when it declares no better end, else None.
    """
    if descriptor.higher_is_better is not None:
        return None
    match descriptor.data_type:
        case "numeric":
            return "a diagnostic" if descriptor.diagnostic else "a raw count"
        case "text":
            return "a text measure"
        case "categorical":
            return "a categorical measure"
        case "boolean":
            return "a boolean condition"
        case None:
            return "an undescribed measure, whose type was never declared"
        case unreachable:
            assert_never(unreachable)


class _BarDeclaration(BaseModel):
    """One bar as a declaration states it: :class:`Bar`'s fields, strictly typed, and no others."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    behavior: str
    measure: str
    threshold: FiniteFloat
    higher_is_better: bool
    rationale: str
    vacuous_seed: bool = False
    judged: bool = False


class _PassThresholdDeclaration(BaseModel):
    """One pass threshold as a declaration states it: :class:`PassThreshold`'s fields, strictly typed, and no others."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    behavior: str
    threshold: int
    rationale: str


class _RegistryDeclaration(BaseModel):
    """A whole declaration: its bars and its pass thresholds, either absent for none."""

    model_config = ConfigDict(strict=True, extra="forbid", frozen=True)

    bars: list[_BarDeclaration] = Field(default_factory=list)
    pass_thresholds: list[_PassThresholdDeclaration] = Field(default_factory=list)


def load_bar_registry(declaration: Mapping[str, Any]) -> BarRegistry:
    """Build a host's bar registry from a declaration kept as data — refusing any field it does not know.

    The shape is :class:`BarRegistry`'s two arguments, each entry its type's fields::

        {
            "bars": [
                {"behavior": "extract", "measure": "field_accuracy", "threshold": 0.92,
                 "higher_is_better": True, "rationale": "the incumbent's lower bound, adopted 2026-09"},
            ],
            "pass_thresholds": [
                {"behavior": "extract", "threshold": 4, "rationale": "only a good extraction is usable"},
            ],
        }

    Either list may be left out for none. ``vacuous_seed`` is optional on a bar (``False``) and carries
    a ratchet proposal's flag across adoption. ``judged`` is optional too (``False``): ``True`` puts the bar on a
    judged dimension (:attr:`Bar.judged`), such as ``{"behavior": "answer", "measure": "answer.grounded",
    "threshold": 4.0, "higher_is_better": True, "judged": True, "rationale": "..."}``. Values are read
    strictly — a threshold written as a string, a pass threshold as ``4.0`` or a direction as ``"yes"`` is
    refused rather than coerced — and a bar's threshold must be finite. What is refused here is the
    declaration's SHAPE; the registry then refuses what it always refuses (a pair declared twice, a blank
    rationale, a pass threshold outside 2-5), and the profile checks each bar against the host's measures
    (:meth:`BarRegistry.validate_against`).

    :param declaration: The parsed declaration.
    :return: The registry.
    :raises BarRegistrationError: A field the declaration does not know, a field missing, a value of the
        wrong type, or anything :class:`BarRegistry` refuses. Every defect of the shape is named at
        once, by its place in the declaration.
    """
    try:
        parsed = _RegistryDeclaration.model_validate(dict(declaration))
    except ValidationError as refused:
        defects = [
            f"{'.'.join(str(part) for part in error['loc']) or 'the declaration'}: {_declaration_defect(error)}"
            for error in refused.errors(include_url=False)
        ]
        raise BarRegistrationError("bar declaration cannot be read: " + "; ".join(defects)) from refused
    return BarRegistry(
        (Bar(**bar.model_dump()) for bar in parsed.bars),
        pass_thresholds=(PassThreshold(**declared.model_dump()) for declared in parsed.pass_thresholds),
    )


def _declaration_defect(error: Any) -> str:
    """One validation error, in the declaration's words rather than the parser's."""
    if error["type"] == "extra_forbidden":
        return "is not a field a bar declaration has"
    if error["type"] == "missing":
        return "is required"
    return f"{error['msg'].lower()}, got {error['input']!r}"


__all__ = [
    "DEFAULT_PASS_THRESHOLD",
    "Bar",
    "BarProposal",
    "BarRegistrationError",
    "BarRegistry",
    "PassThreshold",
    "contradicts_descriptor",
    "load_bar_registry",
    "PassCriterion",
    "pass_threshold_label",
]
