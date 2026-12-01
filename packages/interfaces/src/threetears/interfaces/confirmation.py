"""A gated tool's confirmation rule: whether a call asks, whom, and under which policy.

A tool declares the rule (``3tears-agent-tools``' ``TearsTool.confirmation``) and the gate
reads it (``3tears-conversations``' request broker and its stock HumanInTheLoopMiddleware
map). It lives here so a tool package declares a rule without taking the broker's
dependencies, and the broker reads it without taking the tool package's.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, field
from enum import StrEnum
from typing import Any

__all__ = ["AskMode", "ConfirmationRule"]


class AskMode(StrEnum):
    """Whether a tool's call is gated.

    :cvar ALWAYS: every call asks
    :cvar NEVER: no call asks
    :cvar UNLESS_YOLO: a call asks unless the conversation's yolo switch is on
    """

    ALWAYS = "always"
    NEVER = "never"
    UNLESS_YOLO = "unless_yolo"


@dataclass(frozen=True)
class ConfirmationRule:
    """A tool's gate: whether it asks, whom, and under which policy.

    :ivar ask: when a call asks
    :ivar to: who is asked, as address strings (``user:<id>``, ``agent:<id>``, ``group:<id>``,
        ``right:<action>@<namespace>``); empty means the consumer's default
        (``right:tool.approve@<the tool's namespace>`` for a tool gate)
    :ivar policy: the registered approval policy's name (``any``, ``all``, ``n_of`` ...)
    :ivar policy_args: the policy's arguments, e.g. ``{"n": 2}``
    :ivar allow_agent_approvers: whether agents may approve
    :ivar never_skippable: whether yolo may skip it, whatever ``ask`` says
    :ivar allowed_decisions: the LangChain HITL decisions the gate offers
    """

    ask: AskMode = AskMode.ALWAYS
    to: tuple[str, ...] = ()
    policy: str = "any"
    policy_args: Mapping[str, Any] = field(default_factory=dict)
    allow_agent_approvers: bool = False
    never_skippable: bool = False
    allowed_decisions: tuple[str, ...] = ("approve", "reject")

    def __post_init__(self) -> None:
        """Read ``ask`` written as its string (``"unless_yolo"``) as the enum, so a rule from config compares right.

        :raises ValueError: for an ``ask`` that is not one of the three modes
        """
        object.__setattr__(self, "ask", AskMode(self.ask))

    def asks(self, *, yolo_on: bool) -> bool:
        """Whether a call under this rule asks, given the conversation's yolo switch.

        :param yolo_on: whether the conversation's yolo switch is on
        :ptype yolo_on: bool
        :return: ``True`` when the call must wait for an answer
        :rtype: bool
        """
        if self.ask is AskMode.NEVER:
            result = False
        elif self.ask is AskMode.UNLESS_YOLO:
            result = self.never_skippable or not yolo_on
        else:
            result = True
        return result
