"""the page size and grant order the access reads share when they page under the L3 rail's row cap.

The NATS proxy an agent pod or the registry reads L3 through answers at most
:data:`~threetears.core.backends.protocol.L3_RAIL_ROW_CAP` rows a statement and refuses an answer cut at it
(``L3AnswerCutError``). The evaluator's reads (:mod:`threetears.agent.acl.collections`) and the caller-visibility walk
(:mod:`threetears.agent.acl.visible_customers`) page by the same two values, defined once here.
"""

from __future__ import annotations

from typing import Final

from threetears.core.backends.protocol import L3_RAIL_ROW_CAP
from threetears.core.keyed import Sort

__all__ = ["GRANTS_OF_GROUP_ORDER", "RAIL_PAGE"]

#: rows each statement of a paged access read keeps: a read that takes every row a prefix names
#: (:func:`~threetears.core.keyed.keyset_rows`, ``page``) asks one more, and a one-statement read asks ``RAIL_PAGE + 1``
#: to tell a cut answer, so each answer stays under the cap. WHY: a group set's grants read in one statement were cut
#: at the cap and refused, so every tool call of a caller whose groups hold more than 1,000 grants was denied, and every
#: agent knowledge listing of a caller reaching more than 1,000 grants through nested groups failed (3tears 0.95.0,
#: cobalt prod 2026-11-30). A read of fewer rows is still one statement
RAIL_PAGE: Final[int] = L3_RAIL_ROW_CAP - 2

#: the order a group set's grants are paged in: idx_role_assignments_group_scope's (group_id, scope_type), the grant
#: id the tiebreak (row_scope, the key's partition column, places a row and never tells two apart)
GRANTS_OF_GROUP_ORDER: Final[tuple[Sort, ...]] = (
    Sort("group_id", "uuid"),
    Sort("scope_type"),
    Sort("assignment_id", "uuid"),
)
