"""A case's reference key: the entities an answer is graded against, which a host fills."""

from __future__ import annotations
import unicodedata
from typing import Literal, Self
from pydantic import Field, ValidationInfo, field_validator, model_validator
from threetears.evals.schema.base import CoreShapeModel, EvalDocumentModel
from threetears.evals.schema.hashing import canonical_json

__all__ = ["ReferenceEntity", "ReferenceFact", "ReferenceKey", "fold_name"]


def fold_name(text: str) -> str:
    """The name folded for matching: Unicode NFKC, case folded, whitespace runs as one space, ends stripped."""
    return " ".join(unicodedata.normalize("NFKC", text).casefold().split())


class ReferenceFact(EvalDocumentModel, CoreShapeModel):
    """One checkable fact about an entity, with where it is stated."""

    claim: str = Field(min_length=1)
    source_url: str = Field(min_length=1)


class ReferenceEntity(EvalDocumentModel, CoreShapeModel):
    """One entity of a key: its name, the other names it goes by, and facts about it."""

    name: str = Field(min_length=1)
    aliases: tuple[str, ...] = ()
    facts: tuple[ReferenceFact, ...] = ()

    @field_validator("aliases", mode="after")
    @classmethod
    def _aliases_in_one_order(cls, aliases: tuple[str, ...], info: ValidationInfo) -> tuple[str, ...]:
        """Aliases are a set: kept in one order, once per folded name and never the entity's own, so writing them in
        another order, twice, or with the name itself is the same key."""
        own = fold_name(info.data["name"]) if "name" in info.data else None
        kept: dict[str, str] = {}
        for alias in sorted(aliases, key=lambda alias: (fold_name(alias), alias)):
            kept.setdefault(fold_name(alias), alias)
        return tuple(alias for folded, alias in kept.items() if folded != own)

    @field_validator("facts", mode="after")
    @classmethod
    def _facts_in_one_order(cls, facts: tuple[ReferenceFact, ...]) -> tuple[ReferenceFact, ...]:
        """Facts are a set: kept in one order and once each, so another order or a repeat is the same key.

        Two are a repeat only when their whole content is equal, so a field a fact gains later keeps them apart. They
        are ordered by claim, then source, then the rest of the content, which is the order stored keys were digested
        in while a fact holds those two fields alone.
        """
        whole = {canonical_json(fact.model_dump(mode="json")): fact for fact in facts}
        ordered = sorted(whole.items(), key=lambda item: (item[1].claim, item[1].source_url, item[0]))
        return tuple(fact for _content, fact in ordered)


class ReferenceKey(EvalDocumentModel, CoreShapeModel):
    """The entities a case's answer is graded against, a required core and the others that also count, and the context
    entities a reply may state facts about that are never part of the answer."""

    type: Literal["entity_set"] = "entity_set"
    core: tuple[ReferenceEntity, ...] = ()
    acceptable: tuple[ReferenceEntity, ...] = ()
    #: Entities outside the answer set whose facts a grader may check a reply against: a set grade never counts one,
    #: found or missed. Left out of the document while empty, so a key without context is stored, digested and
    #: identified exactly as before the tier existed.
    context: tuple[ReferenceEntity, ...] = Field(default=(), exclude_if=lambda value: not value)

    @field_validator("core", "acceptable", "context", mode="after")
    @classmethod
    def _entities_in_one_order(cls, entities: tuple[ReferenceEntity, ...]) -> tuple[ReferenceEntity, ...]:
        """Each part is a set: kept in one order, so writing it in another is the same key and the same case."""
        return tuple(sorted(entities, key=lambda entity: (fold_name(entity.name), entity.name)))

    @property
    def entities(self) -> tuple[ReferenceEntity, ...]:
        """The answer set: every core and acceptable entity, core first. Never a context entity."""
        return (*self.core, *self.acceptable)

    @property
    def fact_entities(self) -> tuple[ReferenceEntity, ...]:
        """Every entity whose facts the key states, in all three tiers: core, then acceptable, then context.

        What a grader checking a reply's statements reads; a set grade reads :attr:`entities`, the answer set, alone.
        """
        return (*self.core, *self.acceptable, *self.context)

    @model_validator(mode="after")
    def _one_entity_per_name(self) -> Self:
        """Refuse a key with no entity in its answer set, or a name or alias that folds alike for two entities in any
        tier."""
        if not self.entities:
            raise ValueError("a reference key names at least one entity, in core or acceptable")
        owner: dict[str, str] = {}
        for entity in self.fact_entities:
            for said in {fold_name(n) for n in (entity.name, *entity.aliases)}:
                if said in owner:
                    raise ValueError(f"{said!r} names both {owner[said]!r} and {entity.name!r}")
                owner[said] = entity.name
        return self
