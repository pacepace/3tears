"""
yolo: when a gated tool may skip asking.

two settings decide it together:

- **the tool's rule**, :class:`~threetears.interfaces.confirmation.ConfirmationRule`
  (declared in ``3tears-interfaces`` so a tool package names it without taking this
  one's dependencies): ``always`` ask, ``never`` ask,
  or ask ``unless_yolo``. a tool declaring ``requires_confirmation=True`` and no
  rule is ``always``, as before this existed.
- **the conversation's switch**, :class:`YoloSwitch`, stored with the
  conversation (``conversations.yolo_by`` / ``yolo_since``): on, and who turned
  it on.

a skip is not silent. the gate notes each skipped call on a :class:`YoloLedger`,
and the consumer records the ledger after the turn
(:meth:`~threetears.conversations.requests.broker.RequestBroker.record_auto_approved`):
each skipped call becomes an approval stored ``approved``, marked auto-approved
by yolo, naming who turned yolo on, and audited. an app marks a gate it never
lets yolo skip with ``never_skippable``.
"""

from __future__ import annotations

from collections.abc import Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import Any

from threetears.conversations.requests.model import Address
from threetears.interfaces.confirmation import AskMode, ConfirmationRule

__all__ = [
    "AskMode",
    "ConfirmationRule",
    "SkippedCall",
    "YoloLedger",
    "YoloSwitch",
    "confirmation_rule_for",
]


@dataclass(frozen=True)
class YoloSwitch:
    """a conversation's yolo switch: on when ``by`` is set.

    :ivar by: who turned it on, or ``None`` when it is off
    :ivar since: when it was turned on
    """

    by: Address | None = None
    since: datetime | None = None

    @property
    def on(self) -> bool:
        """
        whether yolo is on.

        :return: ``True`` when someone turned it on
        :rtype: bool
        """
        return self.by is not None


@dataclass(frozen=True)
class SkippedCall:
    """one gated call yolo let through without asking.

    :ivar name: the tool's name
    :ivar args: the call's arguments
    :ivar tool_call_id: the model's id for the call
    :ivar rule: the rule it was skipped under
    """

    name: str
    args: Mapping[str, Any]
    tool_call_id: str | None
    rule: ConfirmationRule


class YoloLedger:
    """the calls yolo skipped in one turn, waiting to be recorded.

    the stock middleware's ``when`` predicate is synchronous, so it notes skips
    here and the consumer records them after the turn. :meth:`take` hands the
    notes over once and empties the ledger.
    """

    def __init__(self) -> None:
        """start empty."""
        # replaced whole: a caller holding the ledger's notes never sees them change
        self._skipped: tuple[SkippedCall, ...] = ()

    def note(self, call: SkippedCall) -> None:
        """
        add one skipped call to the ledger.

        :param call: the call
        :ptype call: SkippedCall
        :return: nothing
        :rtype: None
        """
        self._skipped = (*self._skipped, call)

    def take(self) -> tuple[SkippedCall, ...]:
        """
        hand over every note and empty the ledger.

        :return: the skipped calls, in the order noted
        :rtype: tuple[SkippedCall, ...]
        """
        taken = self._skipped
        self._skipped = ()
        return taken

    def __len__(self) -> int:
        """
        how many calls wait to be recorded.

        :return: the count
        :rtype: int
        """
        return len(self._skipped)


def confirmation_rule_for(tool: object) -> ConfirmationRule | None:
    """
    a tool's gate rule, read from its ``confirmation`` and ``requires_confirmation``.

    a tool with a :class:`ConfirmationRule` on ``confirmation`` uses it. a tool
    with only ``requires_confirmation=True`` asks always, as it did before rules
    existed. any other tool is not gated.

    :param tool: a 3tears tool, or a LangChain tool carrying the same attributes
    :ptype tool: object
    :return: the rule, or ``None`` for an ungated tool
    :rtype: ConfirmationRule | None
    """
    rule = getattr(tool, "confirmation", None)
    result: ConfirmationRule | None = None
    if isinstance(rule, ConfirmationRule):
        result = rule
    elif bool(getattr(tool, "requires_confirmation", False)):
        result = ConfirmationRule()
    return result


def gated(tools: Sequence[object]) -> dict[str, tuple[object, ConfirmationRule]]:
    """
    every tool that has a gate rule, by name.

    :param tools: the agent's tools
    :ptype tools: Sequence[object]
    :return: ``{name: (tool, rule)}`` for each tool with a rule whose ``ask`` is not ``never``
    :rtype: dict[str, tuple[object, ConfirmationRule]]
    """
    result: dict[str, tuple[object, ConfirmationRule]] = {}
    for tool in tools:
        rule = confirmation_rule_for(tool)
        if rule is not None and rule.ask is not AskMode.NEVER:
            result[str(getattr(tool, "name", ""))] = (tool, rule)
    return result
