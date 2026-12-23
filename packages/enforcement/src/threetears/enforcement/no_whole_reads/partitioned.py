"""tables bounded by one partition of derived data: read whole by design, and printed every time they are.

Some tables never hold more than one partition's rows: a story's world-graph index, rebuilt from that one story's
markdown and holding nothing else (scriob's engine; derived, rebuildable, never source). A rebuild clears it, a
snapshot reads it, a count sums it, and each is bounded by the partition, not by the table's key. Such a table is
declared in ``NoWholeReadsConfig.partition_bounds``, the table onto :class:`PartitionBound`::

    partition_bounds={
        "entities": PartitionBound(partition="story", reason="one story's derived index, rebuilt from its markdown"),
    }

A whole read of a declared table (:data:`PARTITION_KINDS`: a whole select, count, delete or update, a filter on no key,
a read of a table with no key) then passes, and so does a call into a function whose every whole read is one, and a
``whole-call`` (``rebuild()``) whose every function reached is. Each read let through is printed and warned on every
run, naming the partition and the reason (``partition-bound story <path>:<line> in <function>: <kind> <table> --
<reason>``), so it stays visible rather than silently allowed. A read of any other table is judged exactly as before.

Each declaration is checked, never trusted; a refused one lets nothing through:

- ``partition-bound-no-reason``: the reason is under :data:`~threetears.enforcement.no_whole_reads.schema.MIN_REASON`
  characters: say what the partition is and that the table is rebuilt from its source;
- ``partition-bound-no-partition``: the partition is not named (one word: ``story``);
- ``partition-bound-unknown-table``: no declaration the gate reads (a ``CREATE TABLE``, a ``TableSchema``, a table
  list, 3tears' own) creates the table, so a typo or a dropped table cannot sit in the config unnoticed;
- ``partition-bound-unused``: no whole read of the walk is of the table: delete the line, or the next whole read of it
  goes through unjudged.

The bound is per table, never per statement: a read of a declared table through a local copy (``copy.<name>``) or a
relation named at run time (``{}``) is not of the declared table, and is judged as written.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Final

from threetears.enforcement.no_whole_reads.schema import MIN_REASON, SchemaCatalog

__all__ = ["PARTITION_KINDS", "PartitionBound", "partition_bound_findings", "partition_bound_of"]

#: the whole reads a partition bound lets through: each one statement over the declared table itself
PARTITION_KINDS: Final[frozenset[str]] = frozenset(
    {
        "whole-select",
        "whole-aggregate",
        "whole-delete",
        "whole-update",
        "non-key-where",
        "unbound-where",
        "unknown-schema",
        "unknown-predicate",
        "unkeyed-sort",
    }
)

#: a partition's name: one word
_PARTITION: Final = re.compile(r"^[a-z][a-z0-9_]*$")


@dataclass(frozen=True)
class PartitionBound:
    """a table that holds one partition's derived rows, rebuilt from that partition's source.

    :ivar partition: what one partition is, one lower-case word (``story``)
    :ivar reason: why the table holds that one partition alone and is rebuilt from its source (30+ characters)
    """

    partition: str
    reason: str


def partition_bound_findings(
    bounds: Mapping[str, PartitionBound], schema: SchemaCatalog
) -> tuple[dict[str, PartitionBound], list[str]]:
    """judge each declaration: the sound ones by bare table, and what refuses each of the rest.

    :param bounds: the repo's declarations, table onto bound
    :ptype bounds: Mapping[str, PartitionBound]
    :param schema: the tables the gate's declarations create
    :ptype schema: SchemaCatalog
    :return: the sound bounds (lower-case table onto bound), and the findings
    :rtype: tuple[dict[str, PartitionBound], list[str]]
    """
    sound: dict[str, PartitionBound] = {}
    findings: list[str] = []
    for written, bound in sorted(bounds.items()):
        table = written.strip().strip('"').lower()
        where = f"partition_bounds {written}"
        if len(bound.reason.strip()) < MIN_REASON:
            findings.append(
                f"{where}: partition-bound-no-reason -- give the reason the table holds one {bound.partition or '?'}'s "
                f"rows alone, rebuilt from its source ({MIN_REASON}+ characters)"
            )
        elif _PARTITION.match(bound.partition) is None:
            findings.append(
                f"{where}: partition-bound-no-partition -- name the partition the table is bounded by, one lower-case "
                "word (partition='story')"
            )
        elif table.startswith(("copy.", "produced.")) or table not in schema.tables:
            findings.append(
                f"{where}: partition-bound-unknown-table -- no declaration the gate reads creates {table}: correct "
                "the name, or delete the line for a table that is gone"
            )
        else:
            sound[table] = bound
    return sound, findings


def partition_bound_of(
    relation: str, kind: str, sound: Mapping[str, PartitionBound]
) -> tuple[str, PartitionBound] | None:
    """the declared table a hit reads and the bound it is let through by, or None.

    :param relation: the relation the hit names, as written (``entities``, ``public."Entities"``)
    :ptype relation: str
    :param kind: the hit's kind
    :ptype kind: str
    :param sound: the sound bounds, by lower-case bare table
    :ptype sound: Mapping[str, PartitionBound]
    :return: the table (lower-case, bare) and its bound, when the hit is one statement over a declared table
    :rtype: tuple[str, PartitionBound] | None
    """
    found: tuple[str, PartitionBound] | None = None
    if kind in PARTITION_KINDS and "{" not in relation:
        parts = [part.strip().strip('"').lower() for part in re.findall(r"\"[^\"]+\"|[^.\"]+", relation.strip())]
        # a local copy's, a declared producer's or another schema's relation is not the declared table
        bound = sound.get(parts[-1]) if parts and (len(parts) == 1 or parts[:-1] == ["public"]) else None
        found = (parts[-1], bound) if bound is not None else None
    return found
