# 3tears Registry

MCP-compatible tool registry for the 3tears tool system. Routes tool calls between agents and tool pods via NATS request/reply.

Part of the [3tears](https://github.com/pacepace/3tears) framework.

## Components

- **`ToolCatalog`** -- in-memory index of registered tool pods, backed by a NATS KV bucket for recovery across restarts. Each pod's copy of a tool keeps the definition that pod announced.
- **`RegistrationHandler`** -- subscribes to `{ns}.tools.register`, verifies who published each manifest, admits each tool copy by copy, and replies naming every refused tool.
- **`HeartbeatMonitor`** -- sweeps pods whose heartbeats fell behind the timeout and evicts their endpoints.
- **`DiscoveryHandler`** -- serves `{ns}.tools.discover` for pod-readiness polling.
- **`CallProxy`** -- the hot path. Subscribes to `{ns}.tools.call`, authorizes via `AgentToolAuthorizer`, selects an endpoint via the configured `RoutingStrategy`, and forwards the call to the tool pod via NATS request/reply with identity + correlation carried through the `CallContext` envelope.
- **`RegistryRbacStack`** -- self-contained rbac surface the standalone server constructs against the connected NATS client: NATS-proxy `NamespaceCollection` + four rbac metadata Collections + `AclCache` + invalidation subscribers. The `_run_server()` entry point uses this to wire `RbacEvaluatorAuthorizer` without any host-application loaders, so a standalone server no longer defaults to deny-all.

## Registration: copies and publishers

One `name@version` may be served by many pods. Each pod's endpoint is a COPY carrying the definition that pod announced (`ToolDefinition`: description, schemas, timeout, confirmation gate). `CatalogEntry.select_copies(caller_id, schema_digest=None)` is the one function discovery and the call proxy use to decide what a caller sees and where its call goes: the caller's available copies with a live definition, the confirmation gate OR'd across all of them, the caller's own in-process copies ahead of shared ones, the most recently announced definition shown, and only copies serving that input schema routed to.

Who may register a copy is decided from verified identity (`ToolPodAuthenticator`), never from the manifest:

- a single-token pod id is a Tool Pod's; its token must pass `verify_pod` and name that same pod. Its copies serve every caller, so under a provider node it must own the node, and under none it must be the platform (`ToolPodAuth.platform_shared`, set by the host);
- a dotted `{agent}.{instance}` pod id is an agent's in-process server; its token must pass `verify_agent` and name that agent. Its copies serve only that agent. In 0.55.0 an unsigned one is still admitted, for its own agent only;
- a refusal is named in `RegistrationResponse.refused_tools` with a `RefusalCode`. A pod's `ToolServer` raises `ToolRegistrationRefused` from `wait_until_ready` for a final code (`threetears.agent.tools.server.FINAL_REFUSAL_CODES`); any other refusal, including `OWNERSHIP_GRAPH_UNAVAILABLE`, `UNVERIFIED_PUBLISHER`, `PUBLISHER_VERIFICATION_UNAVAILABLE`, `CATALOG_UNAVAILABLE` and a failed reply with no code, is waited out while the pod's heartbeat re-offers its manifest.
- a host failure is answered, never dropped. When the authenticator raises (its store could not be read) the manifest is refused with `PUBLISHER_VERIFICATION_UNAVAILABLE`; when the catalog write fails, with `CATALOG_UNAVAILABLE`. On the call path, an authorizer that raises answers `TOOL_AUTHORIZATION_UNAVAILABLE`, a replay ledger that raises answers `TOOL_POP_LEDGER_UNAVAILABLE`, and a pod answer that does not parse answers `TOOL_RESPONSE_MALFORMED`. Anything else that fails inside the registry while it handles a call answers `REGISTRY_INTERNAL_ERROR`, on the subject the agent is listening on, and does not say whether the tool ran. Each is logged once at ERROR on the registry with its cause.

With no authenticator the registry runs in open mode: nothing is enforced, and it says so once at startup.

## Authorization

Tool dispatch authorization lives behind the `AgentToolAuthorizer` protocol. Implementations receive the calling principal id, the invoking user id (from `CallContext.user_id`), the fully qualified tool name and version, and one fact the ids cannot carry, `principal_is_tool_pod`, and return a boolean decision.

Production deployments wire `RbacEvaluatorAuthorizer` (in `threetears.registry.rbac_authorizer`) which delegates to the unified rbac evaluator from `threetears.agent.acl`:

- The platform-side `ToolNamespaceEmitter` listens on `{ns}.tools.register` and upserts a `namespaces` row of type `tool` per tool in every `RegistrationManifest`. The canonical `name` shape is `tools.<sanitized-mcp-name>.<sanitized-version>` (per `build_namespace_name`); `metadata` carries the pre-sanitized natural-identity fields `mcp_name` / `mcp_version` / `pod_id` so downstream pattern matching (the access materializer's agent.yaml `access.tools` patterns) does not need to reverse the sanitization rules.
- The authorizer resolves the tool namespace via an injected `NamespaceCollection`. The signature is `is_authorized(agent_id, user_id, tool_name, tool_version, *, principal_is_tool_pod)`. The implementation builds the canonical lookup key via `build_namespace_name(PLURAL_PREFIX_TOOL, tool_name, tool_version)` rather than passing the raw `mcp_name` directly, so the lookup matches the row the emitter wrote.
- `evaluate_decision` resolves the two-sided grant chain: user side (groups the invoking user is in) intersected with agent side (groups the calling agent is in, short-circuited by namespace ownership). The decision is cached in `threetears.agent.acl.AclCache`, which the `RegistryRbacStack` follows on the access tables' write generations at startup: a write evicts exactly the entries it reaches, and nothing in the cache ages.

Defense in depth: when `user_id=None` on an AGENT's dispatch the authorizer denies unconditionally, because an agent's tool grants are two-sided. When the namespace Collection's `get_by_name` returns `None` (tool registered but namespace row not yet visible) it denies. This catches registration races rather than defaulting to allow.

A TOOL POD is the one principal evaluated on its own grant alone. A pod acts on nobody's behalf and never carries a user; the hub mints its identity token with the platform customer sentinel (`threetears.core.security.PLATFORM_CUSTOMER_SENTINEL`) where a customer UUID would be, and `CallProxy._verify_identity` reads that signed claim as `customer_id=None` plus the mark it passes to the authorizer. `RbacEvaluatorAuthorizer` then evaluates the agent side only, against the pod's own group, exactly as the L3 broker and the hub's datasource authorizer evaluate the same principal. The mark buys evaluation and never authority: a marked pod holding no `ToolCaller` row on the tool's namespace is refused. Any non-UUID customer claim that is not the sentinel still fails closed at the door.

## Calling a tool from a tool pod

`ToolCallClient` (in `threetears.registry.client`) is the pod's half of the wire: it publishes the registry's own `ProxyCallRequest` on `{ns}.tools.call` with the pod's hub-minted identity token read from a provider on every call and a proof of possession minted by a caller-supplied signer (`PopSignerProtocol`, the shape the SDK's `PopSigner` has), and returns the `ProxyCallResponse` or raises `ToolCallError` carrying the registry's or the tool's refusal code, and a failed answer's `content` and `metadata` as `ToolCallError.content` and `ToolCallError.metadata` (a tool's own code, outside the platform's closed vocabulary, rides in its metadata). It is synchronous on the pod's own inbox and requests no durable reply; its default deadline sits above the registry's forward budget so a slow tool comes back as the registry's `TOOL_TIMEOUT` rather than the client's own transport fault.

### Updates while the call runs

`call(..., updates=sink)` asks for the tool's progress and log entries while it runs. A `threetears.mcp.CallContext`
is a sink, so an MCP face serving the call passes its own: its client gets `notifications/progress` for its own
progress token and `notifications/message` at the levels it takes. The client asks for progress only when the sink
holds a progress token and for log entries only at its levels; a sink that takes neither asks for nothing, and the
call is sent exactly as it was before updates existed. Updates are best effort and travel in two hops on core NATS:

| Hop | Subject | Who may publish | Containment |
|---|---|---|---|
| pod -> registry | `{ns}.tools.progress.{pod_id}.{call_id}`, minted by the proxy per forward | the pod, on its own id (`tools_progress_pod_wildcard`; an agent's in-process server under its agent's subtree) | the pod refuses (logs, sends nothing) a subject that is not its own |
| registry -> caller | `{ns}.tools.updates.{caller_id}.{call_id}`, minted by the caller per call | the registry (`tools_updates_wildcard`); the caller, a tool pod or an agent pod, subscribes its own subtree (`tools_updates_caller_subtree`, an agent's under its authenticated agent id) | the proxy refuses a call whose subject does not name its verified caller (`MALFORMED_REQUEST`, or a refused `ProxyCallAccepted` for a durable caller) |

The pod sends at most `POD_UPDATES_PER_SECOND` a call (progress coalesces to the latest while it waits, the oldest
of 64 pending entries is dropped first, and what is pending gets `UPDATE_FLUSH_SECONDS` to leave before the answer);
the registry relays at most `RELAY_UPDATES_PER_SECOND` a call and drops anything over `MAX_UPDATE_BYTES` or
unreadable; the caller drops an update whose `seq` does not exceed the last, and progress that does not increase, and
logs what it dropped once per call. Once the call has answered, the relay and the caller each keep listening until no
update has arrived for 50 ms (at most 0.5 s, `threetears.nats.UpdateDrain`), so the last progress is not lost
to a subscription ended on the answer. A NATS client that cannot subscribe runs the call without updates and logs why.
A tool never waits on the link. Both subscriptions are on their subject's per-call id alone (sender-posture rows N1 and
N2): a forged update is a progress report or log entry shown to the caller, never an action. The agent SDK and the
hub send no `updates` until they adopt it, and nothing changes for them.

## A tool pod's own events

A tool pod can tell a consumer about something that happened outside any call (work it runs on its own finished, a
session it serves changed state) on its own subject family, kept for a consumer that is away:

| Subject | Who may publish | Who may read |
|---|---|---|
| `{ns}.tools.events.{pod_id}.{event}` (`Subjects.tool_pod_events`; `{event}` is one token) | the pod, on its own `tool_pods.id` only (`tool_pod_events_pod_wildcard`) | an agent pod whose operator granted it that pod (`build_permissions(..., tool_pod_event_grants=[pod_id])`), through the stream below; nobody subscribes the family |

The registry declares the stream `{ns}-tool-events` over `{ns}.tools.events.>` at startup (`threetears.nats.tool_events`),
on limits retention bounded by `THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE` seconds (seven days by default) and
`THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES` (128 MiB by default; the oldest event goes first, so one pod publishing
without limit cannot fill the servers' memory store). It is on memory storage like every stream the platform declares:
a broker restart that takes every copy takes the stored events, and the client re-creates the stream empty. The pod publishes with `NatsClient.jetstream_publish` and counts an event
published only once the `PubAck` arrives; it sets `Nats-Msg-Id` to its own id for the event, so a retry inside the
stream's duplicate window is stored once. A granted agent holds one consumer grant per granted pod: the one consumer named
`threetears.nats.tool_events.tool_events_consumer_name(agent_id, pod_id)`, whose filter, in the create subject
(`$JS.API.CONSUMER.CREATE.{stream}.{name}.{filter}`), is `{ns}.tools.events.{pod_id}.*` or one event of it, pushed to its
own inbox. The name is pinned because a create on an existing name updates that consumer: another agent granted the same
pod cannot re-create it onto its own inbox. Made durable, it keeps its place across the agent's restarts, and an
acknowledged event is not delivered again. The grant holds no other verb (`CONSUMER.INFO`, `MSG.NEXT`, `DURABLE.CREATE`, `STREAM.INFO`),
so a consumer re-creates its consumer with the same config to resume rather than looking it up.

Platform-built-in tools land with `owner_agent_id=NULL, customer_id=NULL`. There is no implicit "anyone can call" behaviour for them. Grants are managed via explicit assignments on the platform-seeded `ToolCaller` role (same pattern as shared-type workspaces).

`RbacEvaluatorAuthorizer` is the only authorizer the production server wires: no dual-enforcement window, no back-compat aliases. The declarative `access.tools` expression on `agent.yaml` stays as operator-facing syntax and is translated to RBAC assignments at bootstrap.

## Dev-mode authorizers

`AllowAllAuthorizer` permits every dispatch unconditionally, enabled by `THREETEARS_REGISTRY_ALLOW_ALL_TOOLS=true`. Use only in local dev containers when an explicit RBAC bypass is needed.

`DenyAllAuthorizer` refuses every dispatch. Available as a panic-button kill switch via `THREETEARS_REGISTRY_FORCE_DENY_ALL=true`. It is also the millisecond-window placeholder the server holds *before* the rbac stack is wired against the live NATS client during `serve()`.

## Standalone entry point

```bash
python -m threetears.registry
```

Reads `THREETEARS_NATS_URL` (defaults to `nats://localhost:4222`) and `THREETEARS_NATS_SUBJECT_NAMESPACE` (the NATS subject namespace).

By default the entry point wires `RbacEvaluatorAuthorizer` against a self-contained `RegistryRbacStack` (NATS-proxy `NamespaceCollection` + four rbac metadata Collections + `AclCache` + invalidation subscribers). The proxy collections read through the platform broker's `system.platform.rbac` carve-out, so no direct DB credentials are needed. Optional knobs:

- `THREETEARS_REGISTRY_ALLOW_ALL_TOOLS=true` -- bypass the rbac stack entirely (dev only).
- `THREETEARS_REGISTRY_FORCE_DENY_ALL=true` -- kill switch for misconfigured deployments.
- `THREETEARS_REGISTRY_TOOL_EVENTS_MAX_AGE=<seconds>` -- how long the `{ns}-tool-events` stream keeps a tool pod's event, read or not (default seven days).
- `THREETEARS_REGISTRY_TOOL_EVENTS_MAX_BYTES=<bytes>` -- the most the `{ns}-tool-events` stream holds, oldest discarded first (default 128 MiB).

### The registry's identity, which is REQUIRED

The broker resolves the caller of an L3 request from a **signed identity token** and serves it only with a proof that the sender holds the key the token names, so the registry must be able to prove who it is. `registry_l3_backend(nats_client, subject_namespace=..., identity=...)` is the one place a registry process builds an L3 backend: the rbac stack uses it, and so does every host factory that reads L3. It raises `RegistryIdentityUnavailableError` for no identity, an identity without a token, and an identity without its key -- at WIRING, not on the first query, because a backend built without them looks built and then fails every read from wherever happens to touch L3 first. A factory that builds no backend asks the same question with `require_registry_identity(identity)`.

3tears defines no handshake protocol (the subject, the payload, the principal store and the verifier are all the host's), so the identity is supplied out-of-band, exactly like the three factories below it:

- `THREETEARS_REGISTRY_IDENTITY_TOKEN_PROVIDER_FACTORY` -- a `module:callable` dotted path to an async factory `Callable[[NatsClient], Awaitable[RegistryIdentity]]`. `RegistryServer.serve` awaits it ONCE when the connection is up, before every other factory, and `RegistryServer.shutdown` awaits its `close()` after everything that reads through it has stopped and before the connection drains -- so the host's refresh loop stops with the process. A `RegistryIdentity` answers `token()`, `pop_key()` (the key the current token names) and `close()`. The rbac, pod-authenticator, limit-guard and usage-emitter factories are then called as `(nc, identity)`, each with the SAME identity (`None` when no factory is configured): one handshake per process is the server's property, not host module state. The factories receive the **identity**, not a token: the token is short-lived and re-minted in place, and a captured value is expired within the hour.
- `THREETEARS_REGISTRY_IDENTITY_SIGNING_KEY_REF` -- the `scheme://locator` reference to the registry's own Ed25519 private key, default `env://THREETEARS_REGISTRY_IDENTITY_SIGNING_KEY`. 3tears only names the knob; the host's factory resolves it, because only the host knows what to do with it.

Unlike the other three hooks this one has no weaker-but-working default. Unset means the stack refuses to build, because a broker that refuses an unidentified request leaves nothing to fall back to.

Dispatch flow:

```mermaid
sequenceDiagram
    participant Agent
    participant Registry
    participant RbacStack
    participant PlatformBroker
    participant ToolPod

    Agent->>Registry: ProxyCallRequest(tool_name, tool_version, context.user_id)
    Registry->>RbacStack: is_authorized(agent_id, user_id, tool_name, tool_version, principal_is_tool_pod=...)
    RbacStack->>RbacStack: build_namespace_name(PLURAL_PREFIX_TOOL, tool_name, tool_version)
    RbacStack->>PlatformBroker: NamespaceCollection.get_by_name (system.platform.rbac proxy)
    PlatformBroker-->>RbacStack: tool namespace row
    RbacStack->>RbacStack: evaluate_decision (user ∩ agent grants)
    RbacStack-->>Registry: True / False
    Registry->>ToolPod: forward call (CallContext echoed)
    ToolPod-->>Registry: CallResponse
    Registry-->>Agent: ProxyCallResponse
```
