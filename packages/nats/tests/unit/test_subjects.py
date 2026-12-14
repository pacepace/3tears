"""unit tests for :mod:`threetears.nats.subjects`."""

from __future__ import annotations

from collections.abc import Iterator
from uuid import UUID

import pytest

from threetears.nats import (
    NamespaceNotConfiguredError,
    Subject,
    Subjects,
    get_default_namespace,
    set_default_namespace,
)

_TEST_NAMESPACE = "3tears"


@pytest.fixture(autouse=True)
def _reset_namespace(monkeypatch: pytest.MonkeyPatch) -> Iterator[None]:
    """ensure each test starts with the default namespace and leaks none after.

    the default namespace is a process-wide module global (no longer a
    ContextVar that reset itself per test), so this fixture clears it after each
    test to keep tests isolated from one another.
    """
    from threetears.nats.testing import reset_default_namespace

    monkeypatch.delenv("THREETEARS_NATS_SUBJECT_NAMESPACE", raising=False)
    set_default_namespace(_TEST_NAMESPACE)
    yield
    reset_default_namespace()


def test_get_default_namespace_raises_when_unconfigured(monkeypatch: pytest.MonkeyPatch) -> None:
    """with no env var and no explicit set, resolution raises."""
    from threetears.nats.testing import reset_default_namespace

    monkeypatch.delenv("THREETEARS_NATS_SUBJECT_NAMESPACE", raising=False)
    reset_default_namespace()
    with pytest.raises(NamespaceNotConfiguredError):
        get_default_namespace()


def test_namespace_overridable_via_env(monkeypatch: pytest.MonkeyPatch) -> None:
    """env var observable at call time, not import time."""
    monkeypatch.setenv("THREETEARS_NATS_SUBJECT_NAMESPACE", "prod14")
    # set_default_namespace was called in fixture so env wins only after we reset
    # the explicit process-wide value; verify the fallback path by clearing it.
    from threetears.nats.testing import reset_default_namespace

    reset_default_namespace()
    assert get_default_namespace() == "prod14"


def test_set_default_namespace_rejects_empty() -> None:
    """empty namespace is invalid."""
    with pytest.raises(ValueError):
        set_default_namespace("")


def test_subject_str_returns_path() -> None:
    """str(Subject) produces the dotted subject string."""
    sub = Subjects.tools_call()
    assert str(sub) == sub.path == "3tears.tools.call"


def test_subject_raw_validates_input() -> None:
    """Subject.raw rejects empty input."""
    with pytest.raises(ValueError):
        Subject.raw("")


def test_subject_raw_default_kind_point() -> None:
    """Subject.raw default kind is 'point'."""
    sub = Subject.raw("3tears.custom.thing")
    assert sub.kind == "point"


def test_agent_subjects_namespace_prefix() -> None:
    """agent subject builders include the configured namespace."""
    agent_id = UUID("019470a8-b5c3-7def-8123-456789abcdef")
    pod_id = "pod-abc"

    assert Subjects.agent_register().path == "3tears.agents.register"
    assert Subjects.agent_deregister().path == "3tears.agents.deregister"
    assert Subjects.agent_deregister().kind == "point"
    assert Subjects.agent_heartbeat(agent_id, pod_id).path == (
        "3tears.agents.heartbeat.019470a8-b5c3-7def-8123-456789abcdef.pod-abc"
    )
    assert Subjects.agent_heartbeat_wildcard().path == "3tears.agents.heartbeat.>"
    assert Subjects.agent_heartbeat_wildcard().kind == "pattern"
    assert Subjects.agent_reregister_request(agent_id, pod_id).path == (
        "3tears.agents.reregister_request.019470a8-b5c3-7def-8123-456789abcdef.pod-abc"
    )
    assert Subjects.agent_reregister_request(agent_id, pod_id).kind == "point"
    assert Subjects.agent_route(agent_id).path == ("3tears.agents.route.019470a8-b5c3-7def-8123-456789abcdef")
    assert Subjects.agent_route_wildcard().path == "3tears.agents.route.>"
    assert Subjects.agent_internal(agent_id, pod_id).path == (
        "3tears.agents.internal.019470a8-b5c3-7def-8123-456789abcdef.pod-abc"
    )


def test_tools_subjects() -> None:
    """tool subject builders produce documented shapes."""
    pod_id = "tool-pod-xyz"
    assert Subjects.tools_register().path == "3tears.tools.register"
    assert Subjects.tools_discover().path == "3tears.tools.discover"
    assert Subjects.tools_call().path == "3tears.tools.call"
    assert Subjects.tools_heartbeat(pod_id).path == "3tears.tools.heartbeat.tool-pod-xyz"
    assert Subjects.tools_heartbeat_wildcard().path == "3tears.tools.heartbeat.>"
    assert Subjects.tools_internal(pod_id).path == "3tears.tools.internal.tool-pod-xyz"
    assert Subjects.tools_probe(pod_id).path == "3tears.tools.probe.tool-pod-xyz"


_AGENT_A = UUID("01948a00-aaaa-7000-8000-00000000000a")
_AGENT_B = UUID("01948a00-aaaa-7000-8000-00000000000b")


def test_agent_inprocess_pod_id_composes_two_token_routing_key() -> None:
    """an agent in-process tool pod-id is the ``{agent_id}.{instance}`` composite."""
    composite = Subjects.agent_inprocess_pod_id(_AGENT_A, "inst-1")
    assert composite == f"{_AGENT_A}.inst-1"


@pytest.mark.parametrize(
    "agent_id",
    [
        "agent-A",  # names no agent
        "01948A00-AAAA-7000-8000-00000000000A",  # a real uuid, spelled the way no grant is keyed
    ],
)
def test_agent_inprocess_pod_id_refuses_an_agent_id_that_is_not_a_uuid(agent_id: str) -> None:
    """the composer cannot emit an id its own inverse, and so every registry and pod, refuses."""
    with pytest.raises(TypeError):
        Subjects.agent_inprocess_pod_id(agent_id, "inst-1")  # type: ignore[arg-type]


class TestAgentInprocessOwnerId:
    """reading the owning agent back out of a tool routing pod-id.

    the registry routes an agent's in-process tool only to that agent, so it has to know who owns
    an endpoint from the one fact the endpoint carries: its pod-id.
    """

    def test_an_in_process_pod_id_names_the_agent_that_built_it(self) -> None:
        agent_id = UUID("01948a00-aaaa-7000-8000-000000a9e777")
        instance = UUID("01948a00-bbbb-7000-8000-000000000001")

        pod_id = Subjects.agent_inprocess_pod_id(agent_id, instance)

        assert Subjects.agent_inprocess_owner_id(pod_id) == agent_id

    def test_a_string_instance_round_trips_too(self) -> None:
        """the SDK threads the connect name, a string, as the instance."""
        agent_id = UUID("01948a00-aaaa-7000-8000-000000a9e777")

        assert Subjects.agent_inprocess_owner_id(Subjects.agent_inprocess_pod_id(agent_id, "pod-7")) == agent_id

    def test_a_tool_pod_id_has_no_owning_agent(self) -> None:
        """a tool pod's id is one token, and a tool pod serves every caller."""
        assert Subjects.agent_inprocess_owner_id("01948a00-cccc-7000-8000-00000000c001") is None
        assert Subjects.agent_inprocess_owner_id("tool-pod-xyz") is None

    def test_a_deeper_id_is_owned_by_the_agent_its_first_token_names(self) -> None:
        """the agent's grant is its whole ``{agent_id}.>`` subtree, whatever lies beneath it."""
        agent_id = UUID("01948a00-aaaa-7000-8000-000000a9e777")

        assert Subjects.agent_inprocess_owner_id(f"{agent_id}.inst.extra") == agent_id

    @pytest.mark.parametrize(
        "pod_id",
        [
            "agent-A.inst-1",  # names no agent: agent ids are uuids
            "01948A00-AAAA-7000-8000-000000A9E777.inst",  # not the canonical spelling a grant is keyed on
            "01948a00aaaa70008000000000a9e777.inst",  # hex without hyphens: same uuid, different token
            ".inst",  # empty agent token
            "01948a00-aaaa-7000-8000-000000a9e777.",  # empty instance token
            "",  # nothing at all
        ],
    )
    def test_an_id_that_names_no_agent_is_refused_loudly(self, pod_id: str) -> None:
        """a dotted id is an agent's by construction, so one naming no agent is malformed, not a tool pod."""
        with pytest.raises(ValueError):
            Subjects.agent_inprocess_owner_id(pod_id)


def test_tools_subjects_preserve_the_agent_composite_structural_dot() -> None:
    """a composite pod-id renders as a TWO-token subject under the agent subtree.

    the structural dot between ``{agent_id}`` and ``{instance}`` must survive into the subject
    (unlike single-token tool-pod ids that :func:`sanitize_subject_segment` leaves intact) so the agent-id segment
    is its own NATS token and the ``tools.internal.{agent_id}.>`` grant can wildcard-match it. a
    sanitize-collapsed ``{agent_id}-inst-1`` single token would make the subtree grant impossible.
    """
    composite = Subjects.agent_inprocess_pod_id(_AGENT_A, "inst-1")
    assert Subjects.tools_internal(composite).path == f"3tears.tools.internal.{_AGENT_A}.inst-1"
    assert Subjects.tools_probe(composite).path == f"3tears.tools.probe.{_AGENT_A}.inst-1"
    assert Subjects.tools_heartbeat(composite).path == f"3tears.tools.heartbeat.{_AGENT_A}.inst-1"
    # the composite subject nests UNDER the authenticated-agent subtree grant ...
    assert Subjects.tools_internal(composite).path.startswith(
        Subjects.tools_internal_agent_subtree(_AGENT_A).path.removesuffix(">")
    )
    # ... but NOT under a peer agent's subtree (different leading token).
    assert not Subjects.tools_internal(composite).path.startswith(
        Subjects.tools_internal_agent_subtree(_AGENT_B).path.removesuffix(">")
    )


def test_tools_subtree_and_router_wildcards() -> None:
    """agent-subtree grant patterns + the registry router ``>`` wildcards."""
    assert Subjects.tools_internal_agent_subtree("agent-A").path == "3tears.tools.internal.agent-A.>"
    assert Subjects.tools_probe_agent_subtree("agent-A").path == "3tears.tools.probe.agent-A.>"
    assert Subjects.tools_heartbeat_agent_subtree("agent-A").path == "3tears.tools.heartbeat.agent-A.>"
    # registry router forward/probe wildcards span single-token tool pods AND two-token agent pods.
    assert Subjects.tools_internal_wildcard().path == "3tears.tools.internal.>"
    assert Subjects.tools_probe_wildcard().path == "3tears.tools.probe.>"


def test_tools_result_subjects() -> None:
    """the pod-owned durable result family renders responder-id first."""
    assert Subjects.tools_result("tool-pod-xyz", "call-1").path == "3tears.tools.result.tool-pod-xyz.call-1"
    assert Subjects.tools_result("tool-pod-xyz", "call-1").kind == "point"
    assert Subjects.tools_result_pod_wildcard("tool-pod-xyz").path == "3tears.tools.result.tool-pod-xyz.>"
    assert Subjects.tools_result_pod_wildcard("tool-pod-xyz").kind == "pattern"
    assert Subjects.tools_result_agent_subtree("agent-A").path == "3tears.tools.result.agent-A.>"
    assert Subjects.tools_result_wildcard().path == "3tears.tools.result.>"


def test_tools_result_of_inprocess_pod_nests_under_the_agent_subtree() -> None:
    """an agent's in-process result subject sits inside the grant its AGENT_POD JWT carries.

    the composite pod-id's structural dot has to survive here for the same reason it does on
    ``tools.internal``: the agent-id must be its own token or ``tools.result.{agent_id}.>`` cannot
    wildcard-match it, and the agent could not publish its own in-process tool's result at all.
    """
    composite = Subjects.agent_inprocess_pod_id(_AGENT_A, "inst-1")
    assert Subjects.tools_result(composite, "call-1").path == f"3tears.tools.result.{_AGENT_A}.inst-1.call-1"
    grant = Subjects.tools_result_agent_subtree(_AGENT_A).path.removesuffix(">")
    assert Subjects.tools_result(composite, "call-1").path.startswith(grant)
    assert not Subjects.tools_result(composite, "call-1").path.startswith(f"3tears.tools.result.{_AGENT_B}.")


def test_tools_reply_subjects_are_keyed_on_the_calling_agent() -> None:
    """the registry->agent family names the CALLER, because the responder is queue-grouped.

    ``tools.call`` load-balances across registry replicas, so the caller cannot know which replica
    will answer and cannot subscribe a responder-named subject before dispatching. keying on the
    caller keeps the subject derivable in advance; containment comes from the agent subscribing only
    its own subtree and the registry refusing a subject that does not name the VERIFIED agent id.
    """
    assert Subjects.tools_reply("agent-A", "call-1").path == "3tears.tools.reply.agent-A.call-1"
    assert Subjects.tools_reply("agent-A", "call-1").kind == "point"
    assert Subjects.tools_reply_wildcard().path == "3tears.tools.reply.*.*"
    assert Subjects.tools_reply_wildcard().kind == "pattern"


def test_tools_result_and_reply_families_do_not_overlap() -> None:
    """the two families are siblings, so one stream can hold both and no grant spans both.

    a pod's standing ``tools.result.{pod}.>`` grant must not reach the reply family the registry
    publishes to agents; if it did, any tool pod could forge an answer into any agent's in-flight
    call -- the cross-tenant injection the per-request inbox grant was rejected for.
    """
    pod_grant = Subjects.tools_result_pod_wildcard("tool-pod-xyz").path.removesuffix(">")
    assert not Subjects.tools_reply("agent-A", "call-1").path.startswith(pod_grant)
    assert not Subjects.tools_result_wildcard().path.startswith("3tears.tools.reply.")


def test_gateway_subjects() -> None:
    """gateway subject builders produce documented shapes."""
    agent_id = "agent-7"
    correlation_id = "corr-1"
    assert Subjects.gateway_completion().path == "3tears.gateway.completion"
    assert Subjects.gateway_embedding().path == "3tears.gateway.embedding"
    assert Subjects.gateway_health().path == "3tears.gateway.health"
    assert Subjects.gateway_stream(agent_id, correlation_id).path == ("3tears.gateway.stream.agent-7.corr-1")


def test_hub_subjects() -> None:
    """hub subject builders produce documented shapes."""
    agent_id = "agent-3"
    correlation_id = "corr-9"
    assert Subjects.hub_handshake().path == "3tears.hub.handshake"
    assert Subjects.hub_secrets_request().path == "3tears.hub.secrets.request"
    assert Subjects.hub_user_resolve().path == "3tears.hub.user.resolve"
    assert Subjects.hub_object_commit().path == "3tears.hub.object.commit"
    assert Subjects.hub_object_resolve().path == "3tears.hub.object.resolve"
    assert Subjects.hub_engagement_scope().path == "3tears.hub.engagement.scope"
    assert Subjects.hub_audit_anonymize().path == "3tears.hub.audit.anonymize"
    assert Subjects.hub_geo_layers_reloaded().path == "3tears.hub.geo.layers.reloaded"
    assert Subjects.hub_collection_keys_purge().path == "3tears.hub.collection_keys.purge"
    assert Subjects.hub_usage_track().path == "3tears.hub.usage.track"
    assert Subjects.hub_stream(agent_id, correlation_id).path == "3tears.hub.stream.agent-3.corr-9"


def test_audit_subjects() -> None:
    """audit subject builders preserve event-type dots (subscribe hierarchy)."""
    assert Subjects.audit_event("workspace.doc_set").path == ("3tears.audit.workspace.doc_set")
    assert Subjects.audit_wildcard().path == "3tears.audit.>"
    assert Subjects.audit_wildcard(area="workspace").path == "3tears.audit.workspace.>"


def test_audit_event_rejects_empty() -> None:
    """audit_event requires a non-empty event_type."""
    with pytest.raises(ValueError):
        Subjects.audit_event("")


def test_audit_event_takes_an_explicit_namespace() -> None:
    """a publisher or consumer routing audit on a per-call namespace names it, not the bound one."""
    assert Subjects.audit_event("tool.call", namespace="prod").path == "prod.audit.tool.call"
    assert Subjects.audit_deadletter(namespace="prod").path == "prod.audit-deadletter"


def test_l3_subjects() -> None:
    """l3 broker subject builders produce documented shapes.

    the platform broker exposes seven per-op transaction subjects so DML
    ``execute``, single-row ``fetchrow``, multi-row ``fetch`` and the bulk
    ``copy`` are addressable independently, and ``truncate`` outside any
    transaction.
    """
    assert Subjects.l3_query().path == "3tears.l3.query"
    assert Subjects.l3_batch().path == "3tears.l3.batch"
    assert Subjects.l3_truncate().path == "3tears.l3.truncate"
    assert Subjects.l3_truncate(namespace="aibots").path == "aibots.l3.truncate"
    assert Subjects.l3_load_files().path == "3tears.l3.load_files"
    assert Subjects.l3_load_files(namespace="aibots").path == "aibots.l3.load_files"
    assert Subjects.l3_load_lane_files().path == "3tears.l3.load_lane_files"
    assert Subjects.l3_load_lane_files(namespace="aibots").path == "aibots.l3.load_lane_files"
    assert Subjects.l3_noted_keys().path == "3tears.l3.noted_keys"
    assert Subjects.l3_noted_keys(namespace="aibots").path == "aibots.l3.noted_keys"
    assert Subjects.l3_tx("copy").path == "3tears.l3.tx.copy"
    assert Subjects.l3_tx("begin").path == "3tears.l3.tx.begin"
    assert Subjects.l3_tx("execute").path == "3tears.l3.tx.execute"
    assert Subjects.l3_tx("fetchrow").path == "3tears.l3.tx.fetchrow"
    assert Subjects.l3_tx("fetch").path == "3tears.l3.tx.fetch"
    assert Subjects.l3_tx("commit").path == "3tears.l3.tx.commit"
    assert Subjects.l3_tx("rollback").path == "3tears.l3.tx.rollback"


def test_acl_subjects() -> None:
    """the retired acl invalidation subjects, still named for an agent pod's subscribe grant."""
    assert Subjects.acl_invalidate("membership").path == ("3tears.acl.membership.invalidate")
    assert Subjects.acl_invalidate("assignment").path == ("3tears.acl.assignment.invalidate")
    assert Subjects.acl_invalidate("role").path == "3tears.acl.role.invalidate"


def test_metallm_capabilities_epoch_under_metallm_namespace() -> None:
    """metallm-bound builder produces ``metallm.capabilities.epoch`` (no product segment).

    metallm uses its own namespace so the path has nothing after the
    namespace to disambiguate against. asymmetric on purpose vs the
    3tears-bound builders, which carry a product segment.
    """
    set_default_namespace("metallm")
    assert Subjects.capabilities_epoch().path == "metallm.capabilities.epoch"
    set_default_namespace("3tears")


def test_gateway_catalog_epoch_under_3tears_namespace() -> None:
    """3tears-bound builder produces ``3tears.gateway.catalog.epoch`` (with product segment)."""
    assert Subjects.gateway_catalog_epoch().path == "3tears.gateway.catalog.epoch"


def test_mcp_rbac_epoch_under_3tears_namespace() -> None:
    """3tears-bound builder produces ``3tears.mcp.rbac.epoch`` (with product segment)."""
    assert Subjects.mcp_rbac_epoch().path == "3tears.mcp.rbac.epoch"


def test_datasource_tile_epoch_is_per_datasource_per_layer() -> None:
    """each geo layer carries its own version.

    a single global tile version would discard every layer's edge cache
    worldwide whenever any one of them was reseeded, so the subject -- and
    therefore the epoch row -- is per (datasource, layer).
    """
    subject = Subjects.datasource_tile_epoch("0f9b1c2e-0000-0000-0000-000000000001", "census_tracts")
    assert subject.path == "3tears.datasource.0f9b1c2e-0000-0000-0000-000000000001.tiles.census_tracts.epoch"


def test_datasource_tile_epoch_separates_layers_of_one_datasource() -> None:
    """two layers of the same datasource must not share a version."""
    tracts = Subjects.datasource_tile_epoch("ds-1", "census_tracts")
    locations = Subjects.datasource_tile_epoch("ds-1", "locations")
    assert tracts.path != locations.path


@pytest.mark.parametrize(("datasource_id", "layer"), [("", "layer"), ("ds-1", "")])
def test_datasource_tile_epoch_rejects_empty_segments(datasource_id: str, layer: str) -> None:
    """an empty segment would collapse two distinct layers onto one subject."""
    with pytest.raises(ValueError, match="must be non-empty"):
        Subjects.datasource_tile_epoch(datasource_id, layer)


def test_epoch_subjects_track_namespace_changes() -> None:
    """epoch subjects honour the bound namespace at call time, like every other Subject."""
    set_default_namespace("metallm-staging")
    assert Subjects.capabilities_epoch().path == "metallm-staging.capabilities.epoch"
    set_default_namespace("3tears-staging")
    assert Subjects.gateway_catalog_epoch().path == "3tears-staging.gateway.catalog.epoch"
    assert Subjects.mcp_rbac_epoch().path == "3tears-staging.mcp.rbac.epoch"
    set_default_namespace("3tears")


def test_epoch_subject_path_is_row_pk_identity() -> None:
    """subject path is also the ``config_epochs`` row PK; same string both places.

    regression-frame: identity binding is part of the contract; if the
    builder path diverges from the EpochClient row-key encoding, every
    cross-pod coordination silently fails.
    """
    # under 3tears namespace, gateway catalog and mcp rbac collide on
    # nothing because their paths are distinct -- structural assertion.
    set_default_namespace("3tears")
    catalog = Subjects.gateway_catalog_epoch().path
    rbac = Subjects.mcp_rbac_epoch().path
    assert catalog != rbac
    # under metallm namespace, capabilities epoch is different from any
    # 3tears-namespace path (no cross-product collision).
    set_default_namespace("metallm")
    capabilities = Subjects.capabilities_epoch().path
    assert capabilities not in (catalog, rbac)
    set_default_namespace("3tears")


def test_namespace_discover() -> None:
    """namespace discovery subject."""
    assert Subjects.namespace_discover().path == "3tears.namespace.discover"


def test_datasource_query() -> None:
    """datasource query subject."""
    assert Subjects.datasource_query("redshift_prod").path == ("3tears.datasource.redshift_prod.query")


def test_datasource_query_wildcard_spans_every_name() -> None:
    """the hub's one subscription and the pod's one grant are the same pattern."""
    pattern = Subjects.datasource_query_wildcard()
    assert pattern.path == "3tears.datasource.*.query"
    assert pattern.kind == "pattern"


def test_datasource_query_rejects_empty() -> None:
    """datasource_query requires non-empty name."""
    with pytest.raises(ValueError):
        Subjects.datasource_query("")


def test_cache_invalidate_is_namespace_independent() -> None:
    """cache invalidation subject is a cross-platform constant — no namespace prefix."""
    assert Subjects.cache_invalidate().path == "threetears.cache.invalidate"
    set_default_namespace("prod14")
    assert Subjects.cache_invalidate().path == "threetears.cache.invalidate"


def test_deadletter_uses_namespace() -> None:
    """deadletter subject is namespace-prefixed."""
    assert Subjects.deadletter("3tears.tools.call").path == ("3tears.deadletter.3tears.tools.call")


def test_dot_in_segment_is_sanitized() -> None:
    """dots in raw segment values are sanitized to '-'."""
    # model name like 'claude-sonnet-4.5' would round-trip with dot replaced
    sub = Subjects.datasource_query("redshift.prod")
    assert sub.path == "3tears.datasource.redshift-prod.query"


def test_namespace_change_observed_by_subsequent_calls() -> None:
    """changing namespace mid-process affects subsequent subject builders."""
    set_default_namespace("staging")
    assert Subjects.tools_call().path == "staging.tools.call"
    set_default_namespace("3tears")
    assert Subjects.tools_call().path == "3tears.tools.call"


def test_subject_is_frozen_dataclass() -> None:
    """Subject instances cannot be mutated."""
    sub = Subjects.tools_call()
    with pytest.raises(Exception):  # FrozenInstanceError subclasses AttributeError
        sub.path = "different"  # type: ignore[misc]


def test_room_subject_is_namespaced_and_sha256_tokened() -> None:
    """room subject is ``{ns}.channels.room.{sha256hex(room_id)}``."""
    import hashlib

    room_id = "cust:story-1:main:scene.md"
    expected_token = hashlib.sha256(room_id.encode("utf-8")).hexdigest()
    sub = Subjects.room(room_id)
    assert sub.path == f"3tears.channels.room.{expected_token}"
    assert sub.kind == "point"
    # the token is subject-safe: lowercase hex only, no separators/wildcards.
    assert set(expected_token) <= set("0123456789abcdef")
    assert len(expected_token) == 64


def test_room_subject_is_deterministic() -> None:
    """the same room id always derives the same subject."""
    room_id = "cust:story-1:main:scene.md"
    assert Subjects.room(room_id).path == Subjects.room(room_id).path


def test_room_subject_distinct_ids_distinct_subjects() -> None:
    """two distinct room ids derive distinct subjects."""
    a = Subjects.room("cust:story-1:main:scene.md")
    b = Subjects.room("cust:story-1:main:other.md")
    assert a.path != b.path


def test_room_subject_handles_out_of_grammar_room_ids() -> None:
    """colons, dots, spaces, and NATS wildcards all yield a valid subject token.

    a raw room id carrying characters illegal/ambiguous in a NATS subject
    (space, ``*``, ``>``, ``.``) must NOT leak into the subject token —
    the SHA-256 digest is always pure hex, so the resulting subject is a
    single, valid, point subject regardless of the room id's contents.
    """
    nasty = "cust:my story:main:a *weird* file > name.md"
    sub = Subjects.room(nasty)
    token = sub.path.rsplit(".", 1)[-1]
    assert set(token) <= set("0123456789abcdef")
    assert len(token) == 64
    # no overloaded separators / wildcards bled into the subject path.
    for illegal in (" ", "*", ">"):
        assert illegal not in sub.path
    assert sub.path.startswith("3tears.channels.room.")


def test_room_subject_rejects_empty_room_id() -> None:
    """an empty room id is a programming error."""
    with pytest.raises(ValueError):
        Subjects.room("")


def test_knowledge_draft_subject() -> None:
    """correction-harvest draft subject is namespace-prefixed (knowledge-task-06)."""
    assert Subjects.knowledge_draft().path == "3tears.knowledge.draft"


def test_knowledge_draft_subject_honors_namespace() -> None:
    """the knowledge-draft subject picks up the active namespace prefix."""
    set_default_namespace("staging")
    assert Subjects.knowledge_draft().path == "staging.knowledge.draft"
    set_default_namespace("3tears")
    assert Subjects.knowledge_draft().path == "3tears.knowledge.draft"


def test_credential_refusal_sits_under_the_principals_own_inbox() -> None:
    assert Subjects.credential_refusal("_INBOX_agent_pod_a1").path == "_INBOX_agent_pod_a1.credential-refused"


@pytest.mark.parametrize("inbox_prefix", ["", "_INBOX_agent_pod_*", "_INBOX.>", "_INBOX a"])
def test_credential_refusal_needs_a_literal_inbox_prefix(inbox_prefix: str) -> None:
    """a wildcard would publish one principal's refusal to every inbox it matched."""
    with pytest.raises(ValueError, match="literal inbox prefix"):
        Subjects.credential_refusal(inbox_prefix)
