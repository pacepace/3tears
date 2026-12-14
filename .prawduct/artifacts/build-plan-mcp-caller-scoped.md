---
artifact: build-plan
version: 2
scope: mcp-caller-scoped
branch: fix/mcp-caller-scoped
base: feat/mcp-face
working-branches: []
last_validated: 2026-11-29
depends_on:
  - artifact: api-contract
  - artifact: security-model
governed_by:
  - artifact: project-preferences
    dispositions:
      - "leading underscores are a stability contract → conforms: SDK internals stay in _mcp_sdk_internals.py"
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: a raising observer is contained with contain(); a raising instructions callable fails the request and logs"
      - "test fakes declare parity → conforms"
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump (work PRs never bump)"
      - "delegation and delegate verification (owner 2026-11-22) → conforms: see partition"
partition: "serial, one Opus delegate: all three groups change server.py's call path; the main session integrates, runs the mcp suite on the pool and the SDK-floor suite locally"
---

# Build plan: caller-scoped MCP

## Goals

**Response taken:** Proceed. The owner, 2026-11-29: "Yes to recs" (build Hearsay's MCP gaps here rather than file
them), under the temporary ruling "optimize for velocity over stability" (`owner-rulings.md`). Hearsay's gap list,
checked against `feat/mcp-face` at 1512a0f29, is the requirement; it serves each caller only what that caller may
call. Each change is an optional keyword whose default is today's behaviour: other servers (metallm, faidh) pass none.

**Out of scope:** P2 (on the branch; needs only a release), P5 (exception text withheld) and P3 (tools from pydantic
models): Hearsay works around both at no cost. A release: the maintainer's.

**Decisions made mid-build:**
- `tools_for=` is its own keyword rather than an arity check on `tool_provider`: arity is unreliable on bound
  methods and partials, and the caller-scoped form resolves the caller before the lookup, which changes the order;
  the default order stays exactly as it was.
- The call observer is synchronous: it is also called on the cancellation path, where nothing can be awaited.
- Chunk 02's 'stdio gives no headers' test was not written (Critic R-1, accepted under the velocity ruling): every new test runs over the loopback HTTP fixture; the stdio branch is one isinstance check.
- `Identity.host` is left out of equality, hashing and repr, so an unhashable or sensitive host object breaks nothing.

**Level:** Medium: a public surface addition across server, tool, context and auth.

## Build Chunks

### Chunk 01: Each caller's own tools and instructions (P7, P8)

- **Description:** `McpServer(tools_for=)`, a provider of the resolved `Identity`, serves both `tools/list` and
  `tools/call`; a tool a caller's list omits answers exactly as an unknown tool. `instructions=` may be a callable
  of the identity, in both protocol eras.
- **Depends on:** none
- **Deliverables:** `tools_for`, `CallerToolProvider`, callable `instructions`
- **Tests:** per-caller lists differ by identity; a hidden tool cannot be called; instructions differ by identity in
  both eras; defaults unchanged
- **Acceptance criteria:** a caller neither sees nor calls a tool its list omits
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed

### Chunk 02: The caller on the call context (P1)

- **Description:** `CallContext.identity` and `.headers` (HTTP only), and `Identity.host`, which the package never reads.
- **Depends on:** Chunk 01
- **Deliverables:** the context properties and the identity field
- **Tests:** a handler reads its caller and its request's headers; stdio gives no headers
- **Acceptance criteria:** a handler needs no context variable of the host's own to know its caller
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed

### Chunk 03: A tool answers bad input itself, and a host hears of every call (P6, P4)

- **Description:** `McpTool(enforce_input_schema=False)` makes the listed schema advice; `McpServer(call_observer=)`
  is called once per `tools/call` for every outcome, the framework's own refusals included.
- **Depends on:** Chunk 02
- **Deliverables:** the opt-out, `CallObserver`, `CallRecord`
- **Tests:** a handler answers a schema-invalid call itself; the observer sees each refusal kind and success once;
  a raising observer does not change the answer
- **Acceptance criteria:** one call-log line per call is possible from the observer alone
- **Type:** cumulative-final
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed, then `/prawduct:critic cumulative` run and blocking findings resolved
