"""tables bounded by one partition of derived data: read whole by design, and printed every time they are.

Some tables never hold more than one partition's rows: a story's world-graph index, rebuilt from that one story's
markdown and holding nothing else (scriob's engine; derived, rebuildable, never source). A rebuild clears it, a
snapshot reads it, a count sums it, and each is bounded by the partition, not by the table's key. Such a table is
declared in ``NoWholeReadsConfig.partition_bounds``, the table onto :class:`PartitionBound`::

    partition_bounds={
        "entities": PartitionBound(partition="story", reason="one story's derived index, rebuilt from its markdown"),
    }

A whole read of a declared table then passes, each of :data:`_PARTITION_KINDS`: ``whole-select``,
``whole-aggregate``, ``whole-delete``, ``whole-update``, ``non-key-where``, ``unbound-where``, ``unknown-schema`` (a
filtered read of a declared table with no key) and ``unknown-predicate`` (a predicate interpolated at run time). So
does a call into a function whose every whole read is one, and a ``whole-call`` (``rebuild()``) whose every function
reached is. Each read the bound is what lets through is printed and warned on every run, naming the partition and the
reason (``partition-bound story <path>:<line> in <function>: <kind> <table> -- <reason>``), so it stays visible rather
than silently allowed; one an exemption or a declaration already accepts is printed by that, not again.

The bound is applied per relation, inside the SQL judge (``Reader.partitioned``): a declared table counts as read by
key, so the judge goes on to the statement's other relations, and a join of it to another table's whole read
(``FROM entities e JOIN accounts a ON a.owner = e.name``, or ``FROM entities, accounts``) is still reported, naming
that table. A join from a declared table by the other table's key reads one row per partition row, and passes with
it. A read of any other table is judged exactly as before.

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
from collections.abc import Collection, Mapping
from dataclasses import dataclass
from typing import Final

from threetears.enforcement.no_whole_reads.schema import MIN_REASON, SchemaCatalog

__all__ = ["PartitionBound", "bounded_table", "partition_bound_findings", "partition_bound_of"]

#: the whole reads of a declared table a partition bound lets through, each naming that one table (the SQL judge
#: reports each relation of a statement apart, :attr:`~threetears.enforcement.no_whole_reads.sql.Reader.partitioned`):
#: whatever its predicate, a read of the table reads at most its one partition. ``unknown-schema`` is a filtered read
#: of a declared table with no key (scriob's index is keyless, deleted by path), ``unknown-predicate`` one whose
#: predicate is interpolated at run time. Not ``unkeyed-sort``: that is a keyset listing whose declared sort column
#: has no index fitting it, a wrong declaration of the listing's pages rather than a whole read; nor ``truncate``,
#: ``whole-maintenance`` or ``whole-copy-out``, which are not reads of the partition but operations on the table
_PARTITION_KINDS: Final[frozenset[str]] = frozenset(
    {
        "whole-select",
        "whole-aggregate",
        "whole-delete",
        "whole-update",
        "non-key-where",
        "unbound-where",
        "unknown-schema",
        "unknown-predicate",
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
    table = bounded_table(relation, sound) if kind in _PARTITION_KINDS else None
    return (table, sound[table]) if table is not None else None


def bounded_table(relation: str, sound: Collection[str]) -> str | None:
    """the declared table a relation as written is, when a sound bound declares it, or None.

    :param relation: the relation as written (``entities``, ``public."Entities"``)
    :ptype relation: str
    :param sound: the soundly bounded tables, lower-case and bare
    :ptype sound: Collection[str]
    :return: the table, lower-case and bare; None for any other relation, and for a local copy's (``copy.<name>``), a
        declared producer's, another schema's or one named at run time (``{}``), none of which is the declared table
    :rtype: str | None
    """
    if not sound or "{" in relation:
        return None
    parts = [part.strip().strip('"').lower() for part in re.findall(r"\"[^\"]+\"|[^.\"]+", relation.strip())]
    named = parts and (len(parts) == 1 or parts[:-1] == ["public"])
    return parts[-1] if named and parts[-1] in sound else None
