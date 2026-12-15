"""``build_permissions(..., ns=X)`` is a pure function of its arguments: the namespace it is given is the only one read.

The hub derives NATS grants in a worker process for the namespace it names. Given ``ns``, the grant must be byte-equal
to the one the process default would have produced for that namespace, must carry nothing of whatever namespace the
process happens to hold, and must never consult the process-wide getter at all. Omitted, it reads the process default
exactly as before.
"""

from __future__ import annotations

import uuid
from collections.abc import Callable, Iterator
from dataclasses import dataclass, field

import pytest

from threetears.nats import result_delivery, subject_permissions, subjects, tool_events
from threetears.nats.errors import NamespaceNotConfiguredError
from threetears.nats.subject_permissions import (
    AgentBucketGrant,
    AgentTableGrant,
    EpochChangeGrant,
    Principal,
    PrincipalPermissions,
    build_permissions,
    retired_subscriptions,
)
from threetears.nats.result_delivery import result_stream_name
from threetears.nats.subjects import set_default_namespace
from threetears.nats.testing import reset_default_namespace

_X = "prod7"
_Y = "dev3"

_AGENT = "019470a8-b5c3-7def-8123-000000000001"
_OWNER = uuid.UUID("019470a8-b5c3-7def-8123-0000000000bb")
_POD = "01947100-0000-7000-8000-000000000001"


@dataclass(frozen=True)
class _Case:
    """one grant derivation: a principal, its ids and the options it is asked for."""

    name: str
    principal: Principal
    kwargs: dict[str, object] = field(default_factory=dict)


_EPOCH_GRANTS = (
    EpochChangeGrant(tenant="s-agent_0123"),
    EpochChangeGrant(tenant="v-customer-a", table="groups"),
)

#: every principal the grant table covers, and every option that adds subjects, buckets or streams of its own.
_CASES = (
    _Case("agent_pod", Principal.AGENT_POD, {"agent_id": _AGENT, "pod_id": _POD}),
    _Case(
        "agent_pod_everything",
        Principal.AGENT_POD,
        {
            "agent_id": _AGENT,
            "pod_id": _POD,
            "tool_namespaces": ("pentest.sqlmap",),
            "coordination_buckets": ("nonces", "quota-cells"),
            "epoch_change_grants": _EPOCH_GRANTS,
            "tool_pod_event_grants": (_POD,),
        },
    ),
    _Case("tool_pod", Principal.TOOL_POD, {"pod_id": _POD}),
    _Case(
        "tool_pod_everything",
        Principal.TOOL_POD,
        {
            "pod_id": _POD,
            "tool_namespaces": ("pentest.sqlmap", "tools.geo"),
            "agent_table_grants": (AgentTableGrant(owner_agent_id=_OWNER, table="responses", writable=True),),
            "agent_bucket_grants": (AgentBucketGrant(owner_agent_id=_OWNER, suffix="quota-cells", writable=False),),
            "object_store": True,
            "delta_files": True,
            "epoch_change_grants": _EPOCH_GRANTS,
        },
    ),
    _Case("registry", Principal.REGISTRY, {"conn_id": "reg-1"}),
    _Case("hub", Principal.HUB, {"conn_id": "hub-1"}),
    _Case("gateway", Principal.GATEWAY, {"conn_id": "gw-1"}),
    _Case("channel_adapter", Principal.CHANNEL_ADAPTER, {"conn_id": "chan-1"}),
    _Case("agent_router", Principal.AGENT_ROUTER, {"conn_id": "router-1"}),
    _Case("dataset_executor", Principal.DATASET_EXECUTOR, {"conn_id": "dsx-1"}),
)


@pytest.fixture(autouse=True)
def _unbound_namespace() -> Iterator[None]:
    reset_default_namespace()
    yield
    reset_default_namespace()


def _derive(case: _Case, **extra: object) -> PrincipalPermissions:
    return build_permissions(case.principal, **{**case.kwargs, **extra})  # type: ignore[arg-type]


def _text(permissions: PrincipalPermissions) -> str:
    """every subject, bucket, stream and filter of the grant, as one text."""
    return repr(permissions)


def _no_global_read(monkeypatch: pytest.MonkeyPatch) -> None:
    """make every reader of the process-wide namespace raise."""

    def _refuse() -> str:
        raise AssertionError("the process-wide namespace was read")

    refuse: Callable[[], str] = _refuse
    monkeypatch.setattr(subjects, "get_default_namespace", refuse)
    monkeypatch.setattr(subject_permissions, "get_default_namespace", refuse)
    monkeypatch.setattr(result_delivery, "get_default_namespace", refuse)
    monkeypatch.setattr(tool_events, "get_default_namespace", refuse)


def test_every_principal_kind_is_covered() -> None:
    assert {case.principal for case in _CASES} == set(Principal)


@pytest.mark.parametrize("case", _CASES, ids=lambda c: c.name)
class TestGivenNamespace:
    def test_equals_the_grant_the_process_default_gives(self, case: _Case) -> None:
        set_default_namespace(_X)
        from_global = _derive(case)
        reset_default_namespace()
        given = _derive(case, ns=_X)
        assert given == from_global
        assert given.publish == from_global.publish
        assert given.subscribe == from_global.subscribe
        assert given.js_resources == from_global.js_resources
        assert given.inbox_prefix == from_global.inbox_prefix

    def test_wins_over_a_different_process_default(self, case: _Case) -> None:
        set_default_namespace(_X)
        expected = _derive(case)
        set_default_namespace(_Y)
        given = _derive(case, ns=_X)
        assert given == expected
        assert _Y not in _text(given)
        assert _X in _text(given)

    def test_never_reads_the_process_default(self, case: _Case, monkeypatch: pytest.MonkeyPatch) -> None:
        set_default_namespace(_X)
        expected = _derive(case)
        _no_global_read(monkeypatch)
        assert _derive(case, ns=_X) == expected

    def test_omitted_still_reads_the_process_default(self, case: _Case) -> None:
        set_default_namespace(_Y)
        omitted = _derive(case)
        assert omitted == _derive(case, ns=_Y)
        assert _X not in _text(omitted)


def test_omitted_with_no_namespace_bound_still_refuses(monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.delenv("THREETEARS_NATS_SUBJECT_NAMESPACE", raising=False)
    with pytest.raises(NamespaceNotConfiguredError):
        build_permissions(Principal.HUB, conn_id="hub-1")


def test_retired_subscriptions_take_the_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    set_default_namespace(_X)
    expected = retired_subscriptions()
    set_default_namespace(_Y)
    _no_global_read(monkeypatch)
    assert retired_subscriptions(_X) == expected


def test_result_stream_name_takes_the_namespace(monkeypatch: pytest.MonkeyPatch) -> None:
    set_default_namespace(_X)
    expected = result_stream_name()
    _no_global_read(monkeypatch)
    assert result_stream_name(_X) == expected
