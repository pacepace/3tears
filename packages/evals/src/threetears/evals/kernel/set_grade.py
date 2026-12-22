"""Grading a named set against a case's reference key: how much of the key an output found, and how much of what it
named the key holds.

An output names entities: a list a host tool returned, or the names a model step lists from prose
(:class:`~threetears.evals.kernel.entity_extraction.EntityExtractor`). A :class:`SetGrader` matches each against the
case's :class:`~threetears.evals.schema.reference.ReferenceKey` and counts both directions at once: recall over the
full key and over its core, and the share of what was named that the key holds. A named entity the key lacks is
**unverified, never wrong**: a key is allowed to be non-exhaustive, so an entity outside it may be a good answer the
key's author did not list. Only recall and core recall judge quality. The verified share, the named count and the
unverified count are diagnostics with no better direction, so no ranking or bar reads them and an unlisted pick never
counts against an output; :attr:`SetGrade.unverified_names` lists those picks for a reader to check.

**A grade shows how each credit was earned.** A matcher answers a key entity's name, or an :class:`EntityMatch`
carrying its reason (the rule that matched, such as a host's tier label), or a :class:`MatchRefusal` carrying why it
declined a name it could have read as a key entity (``ambiguous``, ``context``), or None. :attr:`SetGrade.credits`
records which written name earned which key entity and why, and :attr:`SetGrade.refusals` the unverified picks a
matcher refused and why, apart from the names the key does not hold (:attr:`SetGrade.unlisted_names`). A refusal is
still an unverified pick, so no count, reading or measure definition depends on whether a matcher gives reasons.

**A declined name is no pick.** An entity the output named only to decline it (:attr:`NamedEntity.declined`, which an
:class:`~threetears.evals.kernel.entity_extraction.EntityExtractor` built with ``mark_declined`` sets) is listed in
:attr:`SetGrade.declined_names`, never matched, and in no count: it earns no recall and is neither verified nor
unverified. A name the output offers too is a pick, as any other.

**Matching is the host's to replace.** :class:`FoldingMatcher` is the default: a name or alias equal after
:func:`~threetears.evals.schema.reference.fold_name` (Unicode NFKC, case folded, whitespace runs as one space). It
uses no word list and strips no accent, since both are language-specific. A host with its own normaliser plugs it in
as an :class:`EntityMatcher`, which sees the whole key, and names it by its ``identity``.

**One grader declares and grades.** A :class:`SetGrader` is bound to its measure prefix, its matcher and its
extractor. It declares the five measures (:meth:`SetGrader.descriptors`), whose ``formula`` names the matcher and the
extractor, and it grades with exactly those (:meth:`SetGrader.grade`, :meth:`SetGrader.grade_text`). Each
:class:`SetGrade` records the identities it was graded with and states the same formula, so a cell can never be
graded one way while its measures are declared another, and runs graded two ways never pool.

**The measures state their population by absence.** :meth:`SetGrade.host_measures` lands each reading on a kind's
``CandidateOutput.host_measures`` under ``<prefix>_<measure>``. A reading with no value on a cell (core recall where the
key has no core, the verified share where nothing was named) is left off it, so that cell is outside that measure's
n, and an empty output reads differently from a perfect one.
"""

from __future__ import annotations

import re
from collections.abc import Sequence
from typing import TYPE_CHECKING, Protocol

from pydantic import ConfigDict, Field, model_validator

from threetears.evals.kernel.metrics import MeasureFamily, MetricDescriptor
from threetears.evals.schema.base import EvalBaseModel
from threetears.evals.schema.reference import ReferenceKey, fold_name

if TYPE_CHECKING:
    from threetears.evals.kernel.entity_extraction import EntityExtractor
    from threetears.evals.kernel.usage_capture import RoleUsageLedger

#: The family a set grade's measures carry when a model step listed the entities: the numbers are code's, over names
#: a judge read off prose, so they are a judge's in the sense that decides ranking (``graded_by``). A host that grades
#: an extracted set declares it on its measure registry; a structured set's measures are the engine's ``mechanical``.
EXTRACTED_SET_FAMILY = MeasureFamily(
    name="extracted_set",
    graded_by="judge",
    description="A named set graded by code against a case's reference key, over the names a judge listed from prose.",
)

#: What the default matcher is called in a measure's formula. Raise it with any change to how it matches.
_FOLDING_IDENTITY = "fold-v1"

#: The default matcher's one reason for every name it credits: equal after folding.
_FOLDED = "folded"

#: The default matcher's reason for refusing a name that is one of the key's context entities, never an answer.
_CONTEXT = "context"

#: The revision of the grading rule itself, as a measure's formula names it.
_GRADE_REVISION = "set grade v1"

#: What a measure's formula names in place of an extractor when the host supplied the named set itself.
_STRUCTURED = "structured"

#: A measure-name prefix: the shape a measure key is written in.
_PREFIX_PATTERN = re.compile(r"[a-z][a-z0-9_]*")

_RECALL = "recall"
_CORE_RECALL = "core_recall"
_VERIFIED_SHARE = "verified_share"
_NAMED = "named"
_UNVERIFIED = "unverified"


def _measure_name(prefix: str, measure: str) -> str:
    """The key one reading is stored under: ``<prefix>_<measure>``.

    :param prefix: The host's prefix for this set.
    :param measure: The reading.
    :return: The measure key.
    :raises ValueError: The prefix is not a measure key's shape (lower case, digits and ``_``, starting with a letter).
    """
    if _PREFIX_PATTERN.fullmatch(prefix) is None:
        raise ValueError(
            f"a set grade's prefix is the start of a measure key: lower case letters, digits and '_', starting with "
            f"a letter, and {prefix!r} is not"
        )
    return f"{prefix}_{measure}"


class NamedEntity(EvalBaseModel):
    """One entity an output named: what it was called, and any fields that came with it (a host tool's pick)."""

    model_config = ConfigDict(frozen=True)

    name: str = Field(min_length=1, description="What the output called the entity.")
    fields: dict[str, str] = Field(
        default_factory=dict,
        description="Other values the output gave for the entity, by field name. A matcher may read them; the default "
        "reads none.",
    )
    declined: bool = Field(
        default=False,
        # Written only when true, so an entity not marked reads as it did before the mark.
        exclude_if=lambda declined: not declined,
        description="Whether the output named the entity only to decline it: a grade lists it apart and credits nothing "
        "for it.",
    )


class EntityMatch(EvalBaseModel):
    """A matcher's credit with its reason: the key entity a named entity is, and the rule that found it."""

    model_config = ConfigDict(frozen=True)

    entity: str = Field(min_length=1, description="The key entity's name, exactly as the key spells it.")
    reason: str = Field(
        min_length=1,
        description="How the matcher found it, in the matcher's own words: a tier label such as `exact` or `partial`.",
    )


class MatchRefusal(EvalBaseModel):
    """A matcher's refusal with its reason: a name it declined to credit although it could read it as a key entity.

    The name is an unverified pick, exactly as one the key does not hold, and the grade lists it apart, with why.
    """

    model_config = ConfigDict(frozen=True)

    reason: str = Field(
        min_length=1,
        description="Why the matcher refused the name: `ambiguous` where it reads as more than one key entity, "
        "`context` where it is one of the key's context entities, or the matcher's own label.",
    )


class SetCredit(EvalBaseModel):
    """One written name a grade credited: the key entity it earned, and how."""

    model_config = ConfigDict(frozen=True)

    written: str = Field(min_length=1, description="The name as the output wrote it.")
    entity: str = Field(min_length=1, description="The key entity it earned, by key name.")
    reason: str | None = Field(
        default=None,
        description="The matcher's reason (`EntityMatch.reason`), or None where the matcher answered a bare name.",
    )


class SetRefusal(EvalBaseModel):
    """One unverified pick the matcher refused, as the output first wrote it, and why."""

    model_config = ConfigDict(frozen=True)

    written: str = Field(min_length=1, description="The pick as the output first wrote it, one of `unverified_names`.")
    reason: str = Field(min_length=1, description="The matcher's reason (`MatchRefusal.reason`).")


class EntityMatcher(Protocol):
    """How a named entity is found in a key: the host's normaliser, or :class:`FoldingMatcher`."""

    @property
    def identity(self) -> str:
        """What this matching is called. A host changes it whenever its matching changes, since it enters the
        measures' definition and a changed definition never pools with the old one."""
        ...

    def match(self, named: NamedEntity, key: ReferenceKey) -> str | EntityMatch | MatchRefusal | None:
        """The key entity ``named`` is, with or without the reason; a refusal with its reason; or None.

        A matcher that gives no reasons answers a bare name or None, exactly as before reasons existed. A refusal and
        None count alike, as one unverified pick; a refusal is listed on the grade with its reason.

        :param named: One entity the output named.
        :param key: The case's whole key, so a matcher may read every entity, alias and fact of it.
        :return: A key entity's ``name`` exactly as the key spells it, or an :class:`EntityMatch` carrying it and the
            reason; a :class:`MatchRefusal` for a name the matcher declines to credit; or None when the key holds no
            entity it is.
        """
        ...


class FoldingMatcher:
    """The default matcher: a named entity is a key entity when its folded name equals that entity's folded name or
    one of its folded aliases (:func:`~threetears.evals.schema.reference.fold_name`).

    It folds case and Unicode compatibility forms only: ``É`` matches ``é`` and ``ﬁ`` matches ``fi``, while ``é`` does
    not match ``e``, since which accents a language may drop is that language's rule, and no word list is read. Every
    credit's reason is ``folded``. A name that folds to one of the key's context entities is refused with the reason
    ``context``: the key states facts about it, and it is never an answer.
    """

    @property
    def identity(self) -> str:
        """``fold-v1``."""
        return _FOLDING_IDENTITY

    def match(self, named: NamedEntity, key: ReferenceKey) -> EntityMatch | MatchRefusal | None:
        """The key entity whose folded name or alias equals ``named``'s folded name, a refusal where that entity is
        context, or None.

        :param named: One entity the output named.
        :param key: The case's key. Its validation guarantees no folded name or alias belongs to two entities in any
            tier.
        :return: The answer-set entity's name with the reason ``folded``, a refusal with the reason ``context``, or
            None.
        """
        said = fold_name(named.name)
        for entity in key.fact_entities:
            if said in {fold_name(name) for name in (entity.name, *entity.aliases)}:
                if entity in key.context:
                    return MatchRefusal(reason=_CONTEXT)
                return EntityMatch(entity=entity.name, reason=_FOLDED)
        return None


def _formula(matcher_identity: str, extractor_identity: str) -> str:
    """The one formula a grade states and its measures declare: the grading rule, the matcher and the extractor.

    :param matcher_identity: The matcher's identity.
    :param extractor_identity: The extractor's identity, or ``structured`` for a set the host supplied.
    :return: ``set grade v1 | matcher <identity> | extractor <identity>``.
    """
    return f"{_GRADE_REVISION} | matcher {matcher_identity} | extractor {extractor_identity}"


class SetGrade(EvalBaseModel):
    """One output's named set graded against one key: the counts, the names behind them, the readings, and what it was
    graded with.

    ``named`` counts distinct picks: every spelling the matcher finds as one key entity is one pick, and unmatched
    names whose folded names are equal are one pick. ``verified`` counts the picks the matcher found in the key, one
    per key entity found, and the rest are unverified: outside a key that may be non-exhaustive, so never counted
    wrong. Made by :class:`SetGrader`, which records its own prefix, matcher and extractor here.

    ``credits`` and ``refusals`` are the provenance behind the counts, and no count reads them: a grade made before
    they existed carries neither.
    """

    model_config = ConfigDict(frozen=True)

    prefix: str = Field(description="The measure prefix of the grader that made this grade.")
    matcher_identity: str = Field(min_length=1, description="The identity of the matcher this set was graded with.")
    extractor_identity: str = Field(
        min_length=1,
        description="The identity of the extractor that listed the set, or `structured` for a set the host supplied.",
    )
    named: int = Field(
        ge=0, description="Distinct picks the output made: one per key entity found, one per unmatched name."
    )
    verified: int = Field(ge=0, description="How many of them the matcher found in the key: one per key entity found.")
    core_size: int = Field(ge=0, description="Entities in the key's core.")
    key_size: int = Field(ge=1, description="Entities in the whole key, core and acceptable.")
    found: tuple[str, ...] = Field(description="The key entities the output named, by key name, core first.")
    core_missed: tuple[str, ...] = Field(description="The core entities the output did not name, in key order.")
    unverified_names: tuple[str, ...] = Field(
        description="Every unverified pick, as the output first spelled it, in its order: the names the key does not "
        "hold and the picks the matcher refused, which `refusals` lists with their reasons."
    )
    credits: tuple[SetCredit, ...] = Field(
        default=(),
        description="Each written name the matcher credited, the key entity it earned and why, in the output's order: "
        "every distinct spelling of a key entity, so one entity found may have several.",
    )
    refusals: tuple[SetRefusal, ...] = Field(
        default=(),
        description="The unverified picks the matcher refused, and why, in the output's order: each one of "
        "`unverified_names`, and still counted as unverified.",
    )
    declined_names: tuple[str, ...] = Field(
        default=(),
        # Written only when some name was declined, so a grade with none is the document it was before the field.
        exclude_if=lambda names: not names,
        description="The entities the output named only to decline, once each as first written: no picks, so in no "
        "count, and never matched. A name the output also offers is not among them.",
    )

    @model_validator(mode="after")
    def _counts_agree(self) -> SetGrade:
        """Refuse a prefix that is no measure key's start, and counts that contradict each other or the names listed
        beside them."""
        _measure_name(self.prefix, _RECALL)
        if self.verified > self.named:
            raise ValueError(f"{self.verified} verified of {self.named} named: a verified entity is a named one")
        if self.verified != len(self.found):
            raise ValueError(f"{self.verified} verified for {len(self.found)} key entities found: one pick each")
        if len(self.unverified_names) != self.named - self.verified:
            raise ValueError(
                f"{len(self.unverified_names)} unverified names listed for {self.named - self.verified} unverified "
                "entities"
            )
        if self.core_size > self.key_size or len(self.found) > self.key_size:
            raise ValueError(
                f"a key of {self.key_size} entities holds a core of {self.core_size} and {len(self.found)} found"
            )
        if len(self.core_missed) > self.core_size:
            raise ValueError(f"{len(self.core_missed)} core entities missed of a core of {self.core_size}")
        credited = {credit.entity for credit in self.credits}
        if self.credits and credited != set(self.found):
            raise ValueError(
                f"credits for {sorted(credited)} beside {sorted(self.found)} found: each entity found is credited"
            )
        refused = [refusal.written for refusal in self.refusals]
        if len(set(refused)) != len(refused) or not set(refused) <= set(self.unverified_names):
            raise ValueError(f"refusals {refused} are not distinct unverified names of {list(self.unverified_names)}")
        return self

    @property
    def formula(self) -> str:
        """The formula this grade's measures are declared under: the grading rule, its matcher and its extractor."""
        return _formula(self.matcher_identity, self.extractor_identity)

    @property
    def unlisted_names(self) -> tuple[str, ...]:
        """Only the names the key does not hold: the unverified picks less the ones the matcher refused, in the
        output's order."""
        refused = {refusal.written for refusal in self.refusals}
        return tuple(name for name in self.unverified_names if name not in refused)

    @property
    def unverified(self) -> int:
        """Every unverified pick, never counted wrong: the names the key does not hold plus the picks the matcher
        refused (:attr:`refusals`)."""
        return self.named - self.verified

    @property
    def recall(self) -> float:
        """The share of the whole key the output named; 0 when it named nothing."""
        return len(self.found) / self.key_size

    @property
    def core_recall(self) -> float | None:
        """The share of the key's core the output named, or None when the key has no core."""
        if self.core_size == 0:
            return None
        return (self.core_size - len(self.core_missed)) / self.core_size

    @property
    def verified_share(self) -> float | None:
        """The share of what the output named that the key holds, or None when it named nothing. A diagnostic: a
        pick outside the key lowers it and may still be a good one."""
        if self.named == 0:
            return None
        return self.verified / self.named

    def host_measures(self) -> dict[str, float]:
        """The readings as a kind lands them on ``CandidateOutput.host_measures``, under the grader's prefix.

        A reading with no value is left out, so the cell is outside that measure's n: core recall where the key has
        no core, the verified share where nothing was named.

        :return: Measure key to value, each key ``<prefix>_<measure>``.
        """
        readings: dict[str, float | None] = {
            _RECALL: self.recall,
            _CORE_RECALL: self.core_recall,
            _VERIFIED_SHARE: self.verified_share,
            _NAMED: float(self.named),
            _UNVERIFIED: float(self.unverified),
        }
        return {_measure_name(self.prefix, measure): value for measure, value in readings.items() if value is not None}


class SetGrader:
    """One named set's grader: bound to its measure prefix, its matcher and its extractor, it declares the measures and
    grades with exactly what they name.

    A structured set (a host tool's picks) is graded with :meth:`grade`; prose is graded with :meth:`grade_text`,
    which lists its entities with the bound extractor first. A grader bound to an extractor refuses a set listed any
    other way, since its measures name that extractor.
    """

    def __init__(
        self,
        prefix: str,
        *,
        reader_label: str,
        matcher: EntityMatcher | None = None,
        extractor: EntityExtractor | None = None,
    ) -> None:
        """Bind the grader.

        :param prefix: The start of each measure key: lower case letters, digits and ``_``, starting with a letter.
        :param reader_label: What a reader calls the set ("Picks"), which starts each measure's reader name.
        :param matcher: How a named entity is found in the key; None is :class:`FoldingMatcher`.
        :param extractor: The extractor that lists the set from prose, or None for a set the host supplies.
        :raises ValueError: The prefix is not a measure key's shape, or the reader label is blank.
        """
        _measure_name(prefix, _RECALL)
        label = reader_label.strip()
        if not label:
            raise ValueError("a set grader's reader label is what a reader calls the set, and it is blank")
        self._prefix = prefix
        self._label = label
        self._matcher: EntityMatcher = matcher if matcher is not None else FoldingMatcher()
        self._extractor = extractor

    @property
    def prefix(self) -> str:
        """The start of each measure key."""
        return self._prefix

    @property
    def matcher(self) -> EntityMatcher:
        """The matcher every grade is made with."""
        return self._matcher

    @property
    def extractor(self) -> EntityExtractor | None:
        """The extractor that lists a prose answer's entities, or None for a grader of structured sets."""
        return self._extractor

    @property
    def formula(self) -> str:
        """The formula every measure declares and every grade states."""
        return _formula(self._matcher.identity, self._extractor_identity())

    def _extractor_identity(self) -> str:
        return self._extractor.identity if self._extractor is not None else _STRUCTURED

    def descriptors(self) -> tuple[MetricDescriptor, ...]:
        """The five measures :meth:`SetGrade.host_measures` lands, for the host's measure registry.

        Each description states its population. Recall and core recall are quality measures with a better end; the
        verified share, the named count and the unverified count are diagnostics with none, so no ranking or bar reads
        them and a pick outside a non-exhaustive key never counts against an output. Without an extractor the family
        is ``mechanical``; with one it is :data:`EXTRACTED_SET_FAMILY`, which the host then declares on its registry.

        :return: Recall, core recall, verified share, named and unverified, in that order.
        """
        extracted = self._extractor is not None
        common: dict[str, object] = {
            "data_type": "numeric",
            "family": EXTRACTED_SET_FAMILY.name if extracted else "mechanical",
            "transferability_class": "judge_mediated" if extracted else "mechanical",
            "attribution_scope": "end_to_end",
            "formula": self.formula,
            "population": "scored",
        }
        share: dict[str, object] = {**common, "value_range": (0.0, 1.0), "scale": "ratio"}
        quality: dict[str, object] = {**share, "higher_is_better": True, "merit_axis": "quality"}
        count: dict[str, object] = {**common, "diagnostic": True, "nonnegative": True, "unit": "entities"}
        label = self._label
        return tuple(
            MetricDescriptor.model_validate(fields)
            for fields in (
                {
                    **quality,
                    "name": _measure_name(self._prefix, _RECALL),
                    "reader_name": f"{label} found, of the key",
                    "description": "The share of the case's whole key the output named, on every graded cell.",
                },
                {
                    **quality,
                    "name": _measure_name(self._prefix, _CORE_RECALL),
                    "reader_name": f"{label} found, of the core",
                    "description": "The share of the key's core the output named, on the cells whose key has a core.",
                },
                {
                    **share,
                    "diagnostic": True,
                    "name": _measure_name(self._prefix, _VERIFIED_SHARE),
                    "reader_name": f"{label} named, found in the key",
                    "description": "The share of what the output named that the key holds, on the cells that named "
                    "at least one; a diagnostic, since a pick outside a non-exhaustive key may be a good one.",
                },
                {
                    **count,
                    "name": _measure_name(self._prefix, _NAMED),
                    "reader_name": f"{label} named",
                    "description": "How many distinct picks the output made, one per key entity found and one per "
                    "unmatched name, on every graded cell.",
                },
                {
                    **count,
                    "name": _measure_name(self._prefix, _UNVERIFIED),
                    "reader_name": f"{label} named, not in the key",
                    "description": "How many named entities the key does not hold, on every graded cell; a key may be "
                    "non-exhaustive, so these are unverified, never wrong.",
                },
            )
        )

    def grade(self, named: Sequence[NamedEntity], key: ReferenceKey) -> SetGrade:
        """Grade a structured set, the entities a host built from the output, against a case's key, in both directions.

        Every named entity not marked declined is matched, so a host matcher sees each spelling and its fields; a
        declined one is listed on the grade and counts nowhere. One the matcher finds is
        verified and the key entity it names is found, and every spelling found as the same key entity is one pick: a
        name repeated or written two ways does not count twice. One it does not find is unverified, and unmatched
        names whose folded names are equal are one pick, the first spelling kept.

        :param named: What the output named, in its order.
        :param key: The case's reference key.
        :return: The grade, recording this grader's prefix, matcher and extractor.
        :raises ValueError: This grader is bound to an extractor, so its measures name a set listed by it
            (:meth:`grade_text`); or the matcher named an entity the key does not hold, which is the matcher's defect.
        """
        if self._extractor is not None:
            raise ValueError(
                f"this grader's measures name the extractor {self._extractor.identity!r}, so it grades the sets that "
                "extractor lists (grade_text); a structured set is graded by a grader with no extractor"
            )
        return self._graded(named, key)

    async def grade_text(self, text: str, key: ReferenceKey, *, ledger: RoleUsageLedger) -> SetGrade:
        """List the entities prose names with the bound extractor, then grade them against a case's key.

        The extractor never sees the key. Blank text names nothing, makes no call and grades as an empty set.

        :param text: The output's prose.
        :param key: The case's reference key.
        :param ledger: The cell's ``judge`` ledger, which every extraction call is billed to.
        :return: The grade, recording this grader's prefix, matcher and extractor.
        :raises ValueError: This grader has no extractor; the ledger is not the ``judge`` role's; or the matcher named
            an entity the key does not hold.
        :raises EntityExtractionFailed: The extractor's reply was cut short, or would not parse after retries.
        """
        if self._extractor is None:
            raise ValueError(
                "this grader has no extractor, so its measures name a structured set; grade the host's picks with "
                "grade, or bind an extractor to grade prose"
            )
        named = await self._extractor.extract(text, ledger=ledger)
        return self._graded(named, key)

    def _graded(self, named: Sequence[NamedEntity], key: ReferenceKey) -> SetGrade:
        names = {entity.name for entity in key.entities}
        found: set[str] = set()
        credits: dict[tuple[str, str, str | None], None] = {}
        unmatched: set[str] = set()
        unverified: list[str] = []
        refusals: list[SetRefusal] = []
        offered = [entity for entity in named if not entity.declined]
        offered_names = {fold_name(entity.name) for entity in offered}
        declined: dict[str, str] = {}
        for entity in named:
            if entity.declined and (said := fold_name(entity.name)) not in offered_names:
                declined.setdefault(said, entity.name)
        for entity in offered:
            outcome = self._matcher.match(entity, key)
            if outcome is None or isinstance(outcome, MatchRefusal):
                said = fold_name(entity.name)
                if said not in unmatched:
                    unmatched.add(said)
                    unverified.append(entity.name)
                    if outcome is not None:
                        refusals.append(SetRefusal(written=entity.name, reason=outcome.reason))
                continue
            hit, reason = (outcome, None) if isinstance(outcome, str) else (outcome.entity, outcome.reason)
            if hit not in names:
                raise ValueError(
                    f"the matcher {self._matcher.identity!r} matched {entity.name!r} to {hit!r}, which the key does "
                    "not hold; a matcher answers a key entity's name, a match or a refusal, or None"
                )
            found.add(hit)
            credits[(entity.name, hit, reason)] = None
        return SetGrade(
            prefix=self._prefix,
            matcher_identity=self._matcher.identity,
            extractor_identity=self._extractor_identity(),
            named=len(found) + len(unverified),
            verified=len(found),
            core_size=len(key.core),
            key_size=len(key.entities),
            found=tuple(entity.name for entity in key.entities if entity.name in found),
            core_missed=tuple(entity.name for entity in key.core if entity.name not in found),
            unverified_names=tuple(unverified),
            credits=tuple(SetCredit(written=written, entity=hit, reason=reason) for written, hit, reason in credits),
            refusals=tuple(refusals),
            declined_names=tuple(declined.values()),
        )


__all__ = [
    "EXTRACTED_SET_FAMILY",
    "EntityMatch",
    "EntityMatcher",
    "FoldingMatcher",
    "MatchRefusal",
    "NamedEntity",
    "SetCredit",
    "SetGrade",
    "SetGrader",
    "SetRefusal",
]
