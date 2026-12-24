"""enforcement: an eval action's parameters refuse the call its handler refuses on the call's arguments alone.

The evals analogue of ``test_tool_inputs_hold_their_argument_rules.py``. An action whose parameter model admits a call
that its handler (or the operation the handler calls) then refuses from the arguments alone, before reading anything
("neither campaign_id nor schedule was named"), tells the agent a call is valid that is not: the agent reads the
tool's schema, sends the call, and spends a turn learning the rule from the refusal. The rule belongs in the
parameter model, as a validator calling the operation's own rule
(:func:`~threetears.evals.actions.params.refused_as_input`), so the action refuses the call before it runs, with the
operation's reason and remedy.

**What is held.** Every action of the engine's catalogue (:func:`~threetears.evals.actions.eval_catalogue`) and of
the definitions factory a host adds (:func:`~threetears.evals.actions.definition_drift_actions`), read from them, not
listed by hand. Each is called with the parameters it requires alone (their values from its own example) and with its
example, through its handler, on a host every use of which trips (:class:`_Tripwire`). A call its parameters admit
must reach the host before anything refuses it as invalid: a ``validation_failed`` refusal raised first was decided
by the arguments alone, which the parameter model should have refused.

**What it cannot see.** A refused combination of parameters neither call gives (two sources at once, a parameter
that needs another): each such rule is held by the action's own tests (``packages/evals/tests/
test_action_argument_rules.py``). A refusal its handler makes only after reading the host.
"""

from __future__ import annotations

import asyncio
from collections.abc import Awaitable, Callable, Mapping
from typing import Any, NoReturn, cast

import pytest
from pydantic import BaseModel, ValidationError

from threetears.evals.actions import Action, ActionCatalogue, Caller, definition_drift_actions, eval_catalogue
from threetears.evals.kernel import EvalServiceError, RefusedInput, ValidationFailedError
from threetears.evals.ops import OpsHost


class _ReachedTheHost(Exception):
    """A handler used the host: whatever it refuses after this, it read the host to decide."""


def _trip(*_args: object, **_kwargs: object) -> NoReturn:
    raise _ReachedTheHost


class _Tripwire:
    """A host whose every use trips: an attribute is another tripwire, and calling, iterating, measuring, comparing or
    printing one raises :class:`_ReachedTheHost`. ``blocking_executor`` is ``None``, the loop's default executor, so a
    handler hands its blocking call off and the call trips on the worker."""

    def __getattr__(self, name: str) -> object:
        if name == "blocking_executor":
            return None
        if name.startswith("__"):
            raise AttributeError(name)
        return _Tripwire()

    __call__ = __iter__ = __len__ = __bool__ = __getitem__ = __contains__ = _trip
    __lt__ = __le__ = __gt__ = __ge__ = __add__ = __radd__ = __sub__ = __mul__ = __truediv__ = _trip
    __str__ = __format__ = __index__ = __int__ = __float__ = __hash__ = __enter__ = __aenter__ = __await__ = _trip


_CALLER = Caller(scope_id="probe-scope", identity="probe")


def _actions() -> tuple[Action, ...]:
    """every action the engine ships: its catalogue's, and the definitions factory's a host adds to it."""
    factory = definition_drift_actions(lambda _scope_id: cast(Any, _Tripwire()))
    return (*eval_catalogue().actions, *ActionCatalogue(factory).actions)


def _probes(action: Action) -> dict[str, dict[str, Any]]:
    """the calls an action is probed with: the parameters it requires alone, valued from its example; and the
    example."""
    required = [name for name, info in action.params.model_fields.items() if info.is_required()]
    return {"required alone": {name: action.example[name] for name in required}, "example": dict(action.example)}


async def _refused_on_its_arguments(
    params: type[BaseModel], handler: Callable[[OpsHost, Caller, Any], Awaitable[object]], call: Mapping[str, Any]
) -> str | None:
    """why the handler refused ``call`` as invalid before it used the host; ``None`` when the parameters refuse it,
    the handler reached the host, or it answered or refused otherwise."""
    try:
        validated = params.model_validate(dict(call))
    except ValidationError:
        return None
    try:
        await handler(cast(OpsHost, _Tripwire()), _CALLER, validated)
    except _ReachedTheHost:
        return None
    except RefusedInput as refused:
        return str(refused)
    except EvalServiceError as refused:
        return str(refused) if refused.status_code == 422 else None
    return None


def _defects(actions: tuple[Action, ...]) -> list[str]:
    """each action and probe whose call the parameters admit and the handler refused on its arguments alone."""

    async def probe_all() -> list[str]:
        found: list[str] = []
        for action in actions:
            for probe, call in _probes(action).items():
                why = await _refused_on_its_arguments(action.params, action.handler, call)
                if why is not None:
                    found.append(f"{action.name} ({probe}: {sorted(call)}): {why}")
        return found

    return asyncio.run(probe_all())


def test_the_probe_holds_every_action_the_engine_ships() -> None:
    """Flips if the actions stop being read from the catalogue: the rule below would then hold over nothing."""
    names = {action.name for action in _actions()}
    assert len(names) >= 110, sorted(names)
    for known in ("bars_propose", "label_queue_list", "claim_read_create", "campaign_update", "definitions_reset"):
        assert known in names, known


def test_an_action_refuses_in_its_parameters_what_its_handler_refuses_on_the_arguments_alone() -> None:
    """Flips if an action's parameters admit a call (its required parameters alone, or its example) that its handler
    refuses as invalid before it reads the host: hold the rule in the parameter model, calling the operation's own
    rule through refused_as_input."""
    defects = _defects(_actions())
    assert not defects, (
        "these calls are admitted by the action's parameters and refused by its handler on their arguments alone; "
        "refuse them in the parameter model with a validator calling the operation's rule (refused_as_input):\n"
        + "\n".join(defects)
    )


class _ToyParams(BaseModel):
    """A toy action's parameters: two sources, neither required."""

    campaign_id: str | None = None
    run_ids: list[str] | None = None


async def _refuses_no_source(host: OpsHost, caller: Caller, params: _ToyParams) -> object:

    if params.campaign_id is None and params.run_ids is None:
        raise ValidationFailedError("name a source", remedy="name campaign_id or run_ids")
    return host.eval_host.storage.load_campaign(params.campaign_id or "", caller.scope_id)


async def _reads_the_host_first(host: OpsHost, caller: Caller, params: _ToyParams) -> object:

    host.eval_host.storage.load_campaign(params.campaign_id or "", caller.scope_id)
    raise ValidationFailedError("name a source", remedy="name campaign_id or run_ids")


@pytest.mark.parametrize(
    ("handler", "call", "flagged"),
    [
        pytest.param(_refuses_no_source, {}, True, id="refused on the arguments alone"),
        pytest.param(_refuses_no_source, {"campaign_id": "c"}, False, id="a call it answers reaches the host"),
        pytest.param(_reads_the_host_first, {}, False, id="a refusal after reading the host"),
        pytest.param(_refuses_no_source, {"run_ids": "not a list"}, False, id="a call its parameters refuse"),
    ],
)
def test_the_probe_flags_a_refusal_made_on_the_arguments_alone(
    handler: Callable[[OpsHost, Caller, Any], Awaitable[object]], call: dict[str, Any], flagged: bool
) -> None:
    """Flips if the probe stops telling a handler's refusal of the arguments alone from one made after reading the
    host, or from a call the parameters refuse."""
    why = asyncio.run(_refused_on_its_arguments(_ToyParams, handler, call))
    assert (why is not None) is flagged, why
