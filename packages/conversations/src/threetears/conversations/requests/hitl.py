"""
the seam to LangChain's stock human-in-the-loop middleware.

nothing here pauses, resumes or runs anything. a consumer builds its agent with
the stock ``HumanInTheLoopMiddleware``; this module only:

- builds the middleware's ``interrupt_on`` map from each tool's gate rule
  (:func:`interrupt_on_for`), using the middleware's own ``when`` predicate to
  let yolo skip a call and noting the skip on a :class:`YoloLedger`;
- after a turn ends paused, records one request per pending interrupt, keyed by
  the interrupt's id (:func:`record_pause`), so the answer resumes exactly that
  interrupt with ``Command(resume=...)`` on the consumer's own graph.
"""

from __future__ import annotations

from collections.abc import Callable, Mapping, Sequence
from datetime import datetime
from typing import Any, Final, cast
from uuid import UUID

from langchain.agents.middleware.human_in_the_loop import DecisionType, InterruptOnConfig
from langchain.agents.middleware.types import ToolCallRequest
from threetears.conversations.requests.broker import RequestBroker
from threetears.conversations.requests.model import (
    Address,
    AnswerShape,
    ConversationRequest,
    NewRequest,
    RequestKind,
)
from threetears.conversations.requests.yolo import (
    AskMode,
    ConfirmationRule,
    SkippedCall,
    YoloLedger,
    YoloSwitch,
    gated,
)
from threetears.langgraph.streaming import PendingInterrupt, detect_interrupts

__all__ = [
    "interrupt_on_for",
    "record_pause",
]

#: the HITL decision types a gate may offer.
_DECISIONS: Final[frozenset[str]] = frozenset({"approve", "edit", "reject", "respond"})

#: who a gate asks when its rule names nobody: the consumer's default for one tool.
DefaultAddresses = Callable[[str], Sequence[Address]]


def _when(name: str, rule: ConfirmationRule, yolo: YoloSwitch, ledger: YoloLedger) -> Callable[[ToolCallRequest], bool]:
    """
    the stock middleware's ``when`` predicate for one tool: ask, or note a yolo skip.

    :param name: the tool's name
    :ptype name: str
    :param rule: its gate rule
    :ptype rule: ConfirmationRule
    :param yolo: the conversation's switch
    :ptype yolo: YoloSwitch
    :param ledger: where skips are noted
    :ptype ledger: YoloLedger
    :return: the predicate
    :rtype: Callable[[ToolCallRequest], bool]
    """

    def when(request: ToolCallRequest) -> bool:
        """
        whether this call interrupts; a call yolo lets through is noted.

        :param request: the middleware's view of the call
        :ptype request: ToolCallRequest
        :return: ``True`` to interrupt
        :rtype: bool
        """
        asks = rule.asks(yolo_on=yolo.on)
        if not asks:
            call = request.tool_call
            ledger.note(
                SkippedCall(name=name, args=dict(call.get("args") or {}), tool_call_id=call.get("id"), rule=rule)
            )
        return asks

    return when


def interrupt_on_for(
    tools: Sequence[object],
    *,
    yolo: YoloSwitch,
    ledger: YoloLedger,
    description: str | Callable[..., str] | None = None,
) -> dict[str, bool | InterruptOnConfig]:
    """
    the stock ``HumanInTheLoopMiddleware(interrupt_on=...)`` map for an agent's tools.

    a tool is in the map when it has a gate rule whose ``ask`` is not ``never``
    (``requires_confirmation=True`` alone is ``always``). an ``always`` tool gets
    no predicate: it always interrupts. an ``unless_yolo`` tool gets the stock
    ``when`` predicate, which returns ``False`` while yolo is on (unless the rule
    is never-skippable) and notes the call on ``ledger``.

    :param tools: the agent's tools
    :ptype tools: Sequence[object]
    :param yolo: the conversation's switch, read when the turn starts
    :ptype yolo: YoloSwitch
    :param ledger: where skipped calls are noted, recorded by the consumer after the turn
    :ptype ledger: YoloLedger
    :param description: the middleware's description (a string or its callable), or ``None`` for its default
    :ptype description: str | Callable[..., str] | None
    :return: ``{tool name: InterruptOnConfig}``
    :rtype: dict[str, bool | InterruptOnConfig]
    """
    result: dict[str, bool | InterruptOnConfig] = {}
    for name, (_, rule) in gated(tools).items():
        decisions = [cast(DecisionType, item) for item in rule.allowed_decisions if item in _DECISIONS]
        config = InterruptOnConfig(allowed_decisions=decisions)
        if description is not None:
            config["description"] = description
        if rule.ask is AskMode.UNLESS_YOLO and not rule.never_skippable:
            config["when"] = _when(name, rule, yolo, ledger)
        result[name] = config
    return result


def _addresses(
    names: Sequence[str],
    rules: Mapping[str, ConfirmationRule],
    default_to: DefaultAddresses,
) -> tuple[Address, ...]:
    """
    who an interrupt over these tools asks: each rule's addresses, else the default; each once.

    :param names: the interrupt's action names
    :ptype names: Sequence[str]
    :param rules: each gated tool's rule
    :ptype rules: Mapping[str, ConfirmationRule]
    :param default_to: the consumer's default for a tool whose rule names nobody
    :ptype default_to: DefaultAddresses
    :return: the addresses, in the order first named
    :rtype: tuple[Address, ...]
    """
    found: dict[Address, None] = {}
    for name in names:
        rule = rules.get(name)
        named = [Address.parse(text) for text in rule.to] if rule is not None and rule.to else list(default_to(name))
        for address in named:
            found[address] = None
    return tuple(found)


async def record_pause(
    broker: RequestBroker,
    graph: Any,
    config: Mapping[str, Any],
    *,
    customer_id: UUID,
    asker: Address,
    tools: Sequence[object],
    default_to: DefaultAddresses,
    conversation_id: UUID | None = None,
    expires_at: datetime | None = None,
) -> list[ConversationRequest]:
    """
    record one request for each interrupt a paused turn waits on, keyed by its interrupt id.

    reads the pause through :func:`~threetears.langgraph.streaming.detect_interrupts` (the graph's
    own ``aget_state``). a stock HITL interrupt becomes an approval asked of its tools' addresses,
    under the first gated tool's policy; an interrupt carrying a ``request`` block (a question or a
    message) becomes that kind, asked of the block's ``to``. an interrupt already recorded (an open
    request with its id in this conversation) is not recorded twice.

    :param broker: the broker
    :ptype broker: RequestBroker
    :param graph: the consumer's compiled graph
    :ptype graph: Any
    :param config: the turn's LangGraph config (its thread id)
    :ptype config: Mapping[str, Any]
    :param customer_id: the tenant
    :ptype customer_id: UUID
    :param asker: the paused agent
    :ptype asker: Address
    :param tools: the agent's tools, for their gate rules
    :ptype tools: Sequence[object]
    :param default_to: who a tool is asked of when its rule names nobody
    :ptype default_to: DefaultAddresses
    :param conversation_id: the conversation
    :ptype conversation_id: UUID | None
    :param expires_at: when the requests time out
    :ptype expires_at: datetime | None
    :return: the requests recorded now
    :rtype: list[ConversationRequest]
    """
    rules = {name: rule for name, (_, rule) in gated(tools).items()}
    known: set[str] = set()
    if conversation_id is not None:
        known = {
            request.interrupt_id
            for request in await broker.open_requests(customer_id, conversation_id)
            if request.interrupt_id
        }
    recorded: list[ConversationRequest] = []
    for pending in await detect_interrupts(graph, config):
        if pending.id in known or not isinstance(pending.value, dict):
            continue
        new = _new_request(
            pending,
            customer_id=customer_id,
            asker=asker,
            rules=rules,
            default_to=default_to,
            conversation_id=conversation_id,
            expires_at=expires_at,
        )
        if new is not None:
            recorded.append(await broker.record(new))
    return recorded


def _new_request(
    pending: PendingInterrupt,
    *,
    customer_id: UUID,
    asker: Address,
    rules: Mapping[str, ConfirmationRule],
    default_to: DefaultAddresses,
    conversation_id: UUID | None,
    expires_at: datetime | None,
) -> NewRequest | None:
    """
    the request for one pending interrupt, or ``None`` for a payload that is neither shape.

    :param pending: the interrupt
    :ptype pending: PendingInterrupt
    :param customer_id: the tenant
    :ptype customer_id: UUID
    :param asker: the paused agent
    :ptype asker: Address
    :param rules: each gated tool's rule
    :ptype rules: Mapping[str, ConfirmationRule]
    :param default_to: who a tool is asked of when its rule names nobody
    :ptype default_to: DefaultAddresses
    :param conversation_id: the conversation
    :ptype conversation_id: UUID | None
    :param expires_at: when it times out
    :ptype expires_at: datetime | None
    :return: the request to record
    :rtype: NewRequest | None
    """
    payload: dict[str, Any] = dict(pending.value)
    block = payload.get("request")
    actions = payload.get("action_requests")
    names = [str(action.get("name")) for action in actions or () if isinstance(action, dict)]
    result: NewRequest | None = None
    if names:
        rule = next((rules[name] for name in names if name in rules), ConfirmationRule())
        result = NewRequest(
            customer_id=customer_id,
            kind=RequestKind.APPROVAL,
            asker=asker,
            to=_addresses(names, rules, default_to),
            payload=payload,
            conversation_id=conversation_id,
            interrupt_id=pending.id or None,
            policy=rule.policy,
            policy_args=dict(rule.policy_args),
            allow_agent_approvers=rule.allow_agent_approvers,
            never_skippable=rule.never_skippable,
            expires_at=expires_at,
        )
    elif isinstance(block, dict) and block.get("kind") in (RequestKind.QUESTION.value, RequestKind.MESSAGE.value):
        shape = block.get("answer_shape")
        result = NewRequest(
            customer_id=customer_id,
            kind=RequestKind(str(block["kind"])),
            asker=asker,
            to=tuple(Address.parse(str(text)) for text in block.get("to") or ()),
            payload={key: value for key, value in payload.items() if key != "request"},
            conversation_id=conversation_id,
            interrupt_id=pending.id or None,
            text=str(block.get("text") or "") or None,
            answer_shape=AnswerShape.from_json(shape) if isinstance(shape, dict) else None,
            policy=str(block.get("policy") or "any"),
            policy_args=dict(block.get("policy_args") or {}),
            expires_at=expires_at,
        )
    return result
