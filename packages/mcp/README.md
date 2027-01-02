# 3tears-mcp

Shared MCP (Model Context Protocol) framework. Per-product MCP servers compose this framework instead of reimplementing stdio transport, JWT auth, error mapping, and per-tool RBAC.

## Install

```bash
pip install 3tears-mcp           # server, tools, identity, PlatformHttpClient
pip install "3tears-mcp[grants]" # plus the Postgres-backed grant store
```

The base depends on the `mcp` SDK (2.x; 1.x is not supported), `3tears-observe`, httpx, starlette and
uvicorn only. Everything below that needs the rest of the family -- `LocalGrantAuthorizer`, `rbac`,
`migrations/` -- is the `grants` extra. Bring your own `Authorizer` and the base is all you install.

## What's in here

| Module | Responsibility |
|---|---|
| `server` | `McpServer` -- wraps the official `mcp.server.Server`. Owns tool registration, RBAC gating before handler dispatch, structured error mapping per the MCP spec. `tool_error` builds a tool-execution error a handler returns. |
| `errors` | The error model: `ErrorCode`, `ErrorCodes` (a server's closed code set and the exceptions it maps), `McpToolError`, the built-in codes, `ERROR_META_KEY`. |
| `resources` | `McpResource`, `McpResourceTemplate`, `ResourceRegistry`, `ResourceProvider`, `ResourceContent`: resources served beside the tools, each with a required permission. |
| `push` | `Pushes`: the stateful sessions and 2026-07-28 listen streams the server's change notifications go to. |
| `tool` | `McpTool` dataclass (name, description, input_schema, required_permission, handler, and optional output_schema, title, annotations), `McpToolAnnotations`, `ToolRegistry`, `ToolProvider`, and the `register_tool` decorator. |
| `context` | `CallContext`, the per-call context a handler asks for by signature: the progress token and reporter, a log channel to the client, and a cancellation signal. |
| `http_server` | The Streamable-HTTP transport: `McpHttpTransport` for a host app to embed, `build_mcp_http_app` / `serve_mcp_http` to serve standalone, `current_bearer_token` for `BearerTokenIdentityProvider`. |
| `http_client` | `PlatformHttpClient` -- typed httpx client with JWT login + refresh-on-401. Used by both MCP server tool handlers (calling /api/v1/...) and CLI scripts. One HTTP-client implementation, two transports. |
| `auth` | `Identity` dataclass + `IdentityProvider` Protocol + `EnvVarIdentityProvider` (stdio impl). `Authorizer` Protocol + `LocalGrantAuthorizer` (default impl backed by `McpToolGrantCollection`). |
| `rbac` | `McpToolGrantCollection` -- `BaseCollection` over `mcp_tool_grants`. Exposes the in-memory grant cache that `LocalGrantAuthorizer` consults. |
| `migrations/` | `v01_create_mcp_tool_grants` -- platform-scope DDL. Consumers register via `MigrationRunner.register(epoch_pkg)` (same shape as `threetears.epoch`). |

## Server version and instructions

```python
server = McpServer(
    name="sessions",
    version="2.0.0",
    instructions="Use session_send for long work, and poll with session_status.",
    identity_provider=identity_provider,
    authorizer=authorizer,
    registry=registry,
)
```

| | handshake-era protocols (up to 2025-11-25) | 2026-07-28 |
|---|---|---|
| `version` | `serverInfo.version` in the `initialize` result | `version` in the `io.modelcontextprotocol/serverInfo` stamp in each result's `_meta` |
| `instructions` | `instructions` in the `initialize` result | `instructions` in the `server/discover` result |

Both are optional. Left unset, the version is advertised empty and no instructions are sent, as before.

### Instructions for the caller

`instructions` may be a callable of the caller instead of a string. It is called for each `initialize` (handshake
era) and each `server/discover` (2026-07-28) with the `Identity` the server's identity provider resolves for the
request carrying it (over HTTP, that request's bearer), and answers the text, or `None` to send none. It may be async.

```python
def guide(identity: Identity | None) -> str | None:
    if identity is None:
        return "Sign in to see the tools."
    return ADMIN_GUIDE if identity.is_admin else USER_GUIDE

server = McpServer(..., instructions=guide)
```

A caller whose identity cannot be resolved (no bearer, one that no longer resolves) is given `None`: a client reads
the instructions before it is refused anything. A stateful session keeps the instructions its `initialize` was
answered, whatever bearer a later message carries; on stdio the caller is the server's one identity. A callable that
raises fails the request with a JSON-RPC error that names no detail of its own, and logs the error.

## Tool metadata

`McpTool` (and `register_tool`) take three optional fields, listed by `tools/list` under their
protocol names:

```python
McpTool(
    name="runners.list",
    description="list the runners",
    input_schema={"type": "object", "properties": {}},
    required_permission="runners.read",
    handler=list_runners,
    output_schema={"type": "object", "properties": {"runners": {"type": "array"}}, "required": ["runners"]},
    title="List runners",
    annotations=McpToolAnnotations(read_only_hint=True, idempotent_hint=True),
)
```

| Field | Listed as | Notes |
|---|---|---|
| `output_schema` | `outputSchema` | A JSON Schema whose `type` is `"object"`, checked when the tool is constructed. While a tool declares one, every successful call must carry `structuredContent` that validates against it. Otherwise the server answers `OUTPUT_VALIDATION_ERROR` in place of the result and logs an error, because the bug is in the tool. Error results are exempt. |
| `title` | `title` | A human-readable display name. `name` stays the identifier the client calls. |
| `annotations` | `annotations` | `McpToolAnnotations(read_only_hint=, destructive_hint=, idempotent_hint=, open_world_hint=)`, listed as `readOnlyHint`, `destructiveHint`, `idempotentHint` and `openWorldHint`. A hint left `None` is omitted, so the client applies the spec's default for it (read-only `False`, destructive `True`, idempotent `False`, open-world `True`). Hints are advice to the client, not something the server enforces. |

## Preparing arguments

A tool that accepts a looser form than its schema states keeps its schema and prepares the value:
`McpTool(..., prepare_arguments=fn)`, where `fn(arguments: Mapping[str, Any]) -> dict[str, Any]` is given the call's
arguments read-only, before they are checked against `input_schema`, and answers new ones.

```python
def integers(arguments):
    prepared = dict(arguments)
    if isinstance(prepared.get("n"), str) and prepared["n"].isdigit():
        prepared["n"] = int(prepared["n"])  # "5" was accepted for an integer, and still is
    return prepared
```

What it answers is what the schema checks, an authorizer that sees the call sees, and the handler is called with. A
hook that raises is logged and the call refused as `INVALID_ARGUMENTS`; so is one that answers something other than a
dict. A tool without one is unchanged.

### Answering bad input in the tool's own shape

`McpTool(..., enforce_input_schema=False)` makes the listed schema advice to the client. The server lists it as
before but does not check a call against it, so a wrong type, a missing argument or a name the schema does not
admit reaches the authorizer and the handler (after `prepare_arguments`, when the tool has one), which answers it
in the server's own error envelope:

```python
async def count(**arguments):
    if not isinstance(arguments.get("n"), int):
        return tool_error({"ok": False, "error": "n must be a whole number"}, code="INVALID_ARGUMENTS", argument="n")
    ...

McpTool(name="count", ..., handler=count, enforce_input_schema=False)
```

The handler then takes whatever a client sends: `**kwargs`, or a `prepare_arguments` that keeps only the names it
takes. A keyword it does not take fails the call as `HANDLER_ERROR`. An argument named as its context parameter is
still refused. The default, `True`, refuses a mismatch as `INVALID_ARGUMENTS` before anything else sees it, as before.

## Results and tool errors

What a handler returns becomes the call's result:

| Handler returns | The client receives |
|---|---|
| a `dict` | `structuredContent` set to the dict, plus a text block holding its serialized JSON (the spec asks for both) |
| any other JSON-serializable value | the same, with the value wrapped as `{"result": value}` |
| `str`, `TextContent` or a list of `TextContent` | text content only, with no `structuredContent` |
| `tool_error({...})` | `isError: true`, with the object as `structuredContent` and as serialized JSON in a text block |
| an `mcp.types.CallToolResult` | that result, passed through unchanged |

`tool_error` is for the spec's *tool-execution error*: the tool ran, and the call failed in a way the
caller can read and act on. Its content is the tool's own (a JSON object, which also rides as
`structuredContent`, or text), and `code=` names the failure:

```python
from threetears.mcp import ErrorCode, ErrorCodes, McpServer, tool_error

NOT_FOUND = ErrorCode("NOT_FOUND", "no such runner")

async def get_runner(runner_id: str) -> dict:
    runner = registry.find(runner_id)
    if runner is None:
        return tool_error({"ok": False, "error": f"no runner {runner_id!r}"}, code=NOT_FOUND, argument="runner_id")
    return {"runner": runner.describe()}

server = McpServer(..., error_codes=ErrorCodes([NOT_FOUND]))
```

A tool error is not logged, and `output_schema` doesn't apply to it. A handler that raises still gets
`HANDLER_ERROR`, unless it raises `McpToolError(code, message, argument=...)` or an exception the server mapped.

## Error codes

Every failed `tools/call` carries its error on the protocol result, under `_meta["threetears.mcp/error"]`
(`ERROR_META_KEY`):

```json
{"code": "INVALID_ARGUMENTS", "message": "'name' is a required property", "retryable": false, "argument": "name"}
```

`retryable` says whether the same call, unchanged, can succeed later. `argument` names the argument at fault,
when one is. The content stays what it was: the framework's own refusals carry
`{"tool_name": ..., "error": {"code", "message", "retryable", "argument"?}}` in a text block (and no
`structuredContent`), an argument-validation failure keeps the SDK's `Input validation error: ...` text, and a
tool's failure keeps the tool's content. So a client that reads only the text is unaffected, and one that branches
on the code reads it from `_meta`.

The codes are a closed set, `McpServer.error_codes` (an `ErrorCodes`). The built-in ones:

| Code | Retryable | When |
|---|---|---|
| `UNKNOWN_TOOL` | no | no tool of that name is served |
| `TOOLS_UNAVAILABLE` | yes | the tool provider failed |
| `INVALID_ARGUMENTS` | no | the arguments do not match the input schema; `argument` names the one at fault |
| `IDENTITY_UNAVAILABLE` | no | the caller's identity could not be resolved |
| `PERMISSION_DENIED` | no | the caller may not call the tool (or may not have what it asked for) |
| `AUTHZ_ERROR` | yes | the authorizer failed, or its grant cache is reloading |
| `HANDLER_ERROR` | no | the handler raised something it did not name, or named a code the server never registered |
| `OUTPUT_VALIDATION_ERROR` | no | a successful result breaks the tool's `output_schema` |
| `TOOL_ERROR` | no | the tool returned a failure (`isError`) and named no code |
| `UNKNOWN_RESOURCE` | no | no resource or template matches a URI (resources, below) |
| `CONFLICT`, `MALFORMED_REQUEST`, `TOOL_AUTHORIZATION_UNAVAILABLE`, `TOOL_NOT_READY` | yes, no, yes, yes | a `ToolResult`'s codes from 3tears-agent-tools, with their meaning there |

A server adds its own with `ErrorCodes([...])` or `register(code)`. A code is a letter followed by letters, digits
and underscores; lower case is allowed, but not a code that differs from another only in case. `map_exception(
KeyError, NOT_FOUND)` answers a code when a handler raises that type (the most specific mapping wins). A failure
that names a code the server never registered answers `HANDLER_ERROR` and logs an error once per code, since the
server is missing a registration.

## The call context

A handler that wants to talk to the client while it runs declares a parameter annotated
`CallContext`. The server finds it from the handler's signature when the `McpTool` is built and passes
the call's context in it. A handler that declares none is called with its arguments only, as before.

```python
from threetears.mcp import CallContext

async def build(*, target: str, ctx: CallContext) -> dict:
    await ctx.report_progress(1, 3, "cloning")
    await ctx.log("info", {"phase": "clone", "target": target})
    ...
```

| Member | What it is |
|---|---|
| `progress_token` | The token the client sent to ask for progress, or `None`. |
| `report_progress(progress, total=None, message=None)` | Sends `notifications/progress` for this call. It sends nothing when the client sent no token. Each value must be finite and greater than the last, as the protocol requires; a value that isn't raises `ValueError`. |
| `log(level, data, *, logger=None)` | Sends a `notifications/message` entry to the client on this call's stream. On protocol 2026-07-28 and later it is sent only when the request opted in at that level or below (the `io.modelcontextprotocol/logLevel` key of its `_meta`). |
| `cancelled`, `wait_cancelled()` | Set when the call is cancelled: the client sent `notifications/cancelled` or went away. The handler itself sees the cancellation as `CancelledError` at its next `await`. The signal is for work the call started outside its own task, such as a worker thread or a task in a longer-lived group. `wait_cancelled()` returns only on cancellation; a call that ends normally never sets it, so whoever starts such a waiter stops it when the call returns. |
| `log_levels` | The levels of log entry the client takes for this call (empty when it takes none); `log` sends nothing at any other. A handler that forwards the call elsewhere, over the 3tears mesh, asks for entries at these levels only. |
| `tool_name`, `request_id` | The tool being called and the call's protocol request id. |
| `identity` | The caller, the `Identity` the server resolved and the authorizer allowed for this call, `host` and all. `None` only in a context a test built without one. |
| `headers` | The headers of the HTTP request that carried this call, read-only: names lower case, looked up in any case, `Authorization` included as sent. In a stateful session they are the call's own POST's. `None` over stdio. |

The context holds no MCP SDK type, so a handler needs no SDK import to use it. Its parameter is
passed by keyword, and may be annotated `CallContext | None` (or `Optional[CallContext]`) with a
default of `None` to keep the handler callable without one; the server passes a context either way. A
tool whose handler declares two, a positional-only one, one named as an input property, or one that
names `CallContext` in any other form (`list[CallContext]`, `CallContext | int`) is refused when the
`McpTool` is built. An annotation that cannot be evaluated (a type imported only for type checking) is
read by the import statements of the handler's module: a name imported from `threetears.mcp`, an alias
of it included, or the qualified `threetears.mcp.CallContext`, is the call context, and the
`CallContext` that `threetears.core` exports is not. One that names nothing the module imports is
logged as a warning, once per tool and parameter, instead of passing it nothing in silence. An argument with the context's name, admitted by a
schema that allows extra properties, is refused as an input validation error before the handler runs.
A test of a handler builds its own `CallContext(tool_name=..., progress_token=..., progress_sender=...,
log_sender=..., log_levels=..., identity=..., headers=...)` with senders that record what they are given (every
level when `log_levels` is not given).

A handler that serves a tool running elsewhere on the 3tears mesh hands the call its own context, and its client gets
the remote tool's progress for its own progress token and its log entries at the levels it takes:
`await ToolCallClient.call(name, version, arguments, updates=ctx)` (3tears-registry's README, "Updates while the call
runs").

### The host's own object on an identity

`Identity(..., host=...)` carries whatever the host keeps about a caller (its user record, its session, its grants),
from the identity provider or bearer resolver that builds the identity to the authorizer, `tools_for`, the
instructions callable and each handler (`ctx.identity.host`). The package never reads it. It takes no part in
equality, hashing or `repr`, so an unhashable or sensitive object is safe there, and two identities for one
principal compare equal whatever each carries. A host that set the caller in a context variable of its own reads it
from the call's context instead.

```python
async def resolve(token: str) -> Identity:
    account = await accounts.by_token(token)
    return Identity(principal_type="user", principal_id=account.id, host=account)

async def whoami(*, ctx: CallContext) -> str:
    return ctx.identity.host.handle
```

### Progress, logging and cancellation over Streamable HTTP

Progress and log entries ride the call's own response stream, so they reach the client before the
call's result. Over Streamable HTTP that stream is SSE, which a transport answers with when it is built
with `json_response=False`. That works in stateless mode as well as stateful, on the handshake-era
protocol and on 2026-07-28:

```python
app = server.build_http_app(json_response=False)            # or build_http_transport / serve_http
```

| | `json_response=False` (SSE) | `json_response=True` (the default, plain JSON) |
|---|---|---|
| progress and log entries | sent on the call's stream, before the result | not sent: the response is the result alone. The server logs one warning, the first time a handler's entry is dropped, naming `json_response=False` |
| the client gives up on the call (cancels it, or drops its connection) | the handler is cancelled, and `ctx.cancelled` is set, in stateless and stateful mode and on both protocol eras | in stateless mode the handler is not cancelled; it runs to its end |

A dropped connection is a client that closes the connection carrying a `tools/call` before its result, without a
`notifications/cancelled` or a DELETE. The SDK (2.3) cancels a handler on those two, and in stateless mode when the
request's own task ends, but a stateful session's handler ran on after its POST dropped. The transport now watches
each request (`http.disconnect` on its receive, or a failed send before the response is complete) and cancels the
call that request carried, and only that one: the handler sees `CancelledError` at its next `await`, and
`ctx.cancelled` is set, as for `notifications/cancelled`. A call whose result was sent is never cancelled.
`threetears.mcp.http_server.on_request_drop(callback)` is the hook, for a host with work of its own to stop.

`json_response=True` stays the default, so a client that reads a plain JSON body is unaffected. A
server whose tools report progress builds its transport with `json_response=False`; every MCP client
handles both, since the protocol requires it. `current_request_streams()` (in
`threetears.mcp.http_server`) says whether the request being served can carry them.

On 2026-07-28 the client chooses per request, as above. On the handshake-era protocols (up to
2025-11-25) the server declares the `logging` capability in its `initialize` result and serves
`logging/setLevel`, as the specification has a server that sends log entries do (owner-confirmed
2026-11-25):

| | handshake-era protocols (up to 2025-11-25) | 2026-07-28 |
|---|---|---|
| `logging` capability | declared | not declared (the protocol removed it) |
| which levels a call's log entries are sent at | every level, until the connection sends `logging/setLevel`; from then on that level and every more severe one, for the connection's later calls (a later `setLevel` replaces it) | the level the request opts in at, and every more severe one; none when it does not opt in |

A level is the connection's: another client's connection keeps every level. In stateless mode each
request is a connection of its own, so `logging/setLevel` is answered but leaves no level for a later
call to keep, and every level is sent as before. The SDK's server warns that the logging capability is
deprecated as of 2026-07-28; `McpServer` serves it on purpose for the handshake-era protocols and
builds its SDK server without that warning.

## A call log

`McpServer(..., call_observer=fn)` tells `fn` of every `tools/call` as it ends, once per call, with a `CallRecord`:

| Field | What it holds |
|---|---|
| `tool_name` | The tool the call named; `None` when the request named none |
| `identity` | The caller as the server resolved it (resolved for the record when the call was refused first); `None` when it has none |
| `code` | The error code the result carries under `_meta`: the server's own refusals (`UNKNOWN_TOOL`, `INVALID_ARGUMENTS`, `IDENTITY_UNAVAILABLE`, `PERMISSION_DENIED`, `AUTHZ_ERROR`, `TOOLS_UNAVAILABLE`), the authorizer's or the tool's own code, `HANDLER_ERROR` for a raised error; `MALFORMED_REQUEST` for a request the SDK refused before the server saw it. `None` for a success, and for a call cancelled before it had an answer |
| `duration` | Seconds from the request reaching the server to its answer or its cancellation |
| `cancelled` | The client cancelled the call, closed its session, or dropped its connection (which still answers `HANDLER_ERROR`) |
| `error` | The exception the server answered for: the handler's, the tool provider's, the authorizer's, `prepare_arguments`', the identity provider's, or the SDK's refusal |

`record.succeeded` is a call that answered a result that is not an error. The observer is called on the serving loop
as the answer goes out, so it is a plain function that returns quickly; a host that writes somewhere slow queues the
record. One that raises is logged (with the record's tool and code) and counted, and the call's answer is unchanged.
Without one, nothing is observed, as before.

```python
def log_call(record: CallRecord) -> None:
    call_log.info("tool call", extra={"tool": record.tool_name, "code": record.code, "ms": record.duration * 1000})

server = McpServer(..., call_observer=log_call)
```

## A live tool set

`McpServer` takes either a fixed `registry=` or a `tool_provider=`. A provider is a callable that
returns the tools as they stand right now (any iterable of `McpTool`). The server calls it on every
`tools/list` and every `tools/call`, so a tool set that follows a live registry is served as it is at
each request: a tool added at runtime can be called, a removed one answers `UNKNOWN_TOOL`, and arguments
are checked against the input schema the tool has now.

```python
server = McpServer(
    name="coordinator",
    identity_provider=identity_provider,
    authorizer=authorizer,
    tool_provider=lambda: [op_to_tool(op) for op in ops.current()],
)
```

Tool names must be unique in each answer. If the provider raises, or returns two tools with one name, a
`tools/call` answers `TOOLS_UNAVAILABLE` and logs an error, and a `tools/list` fails with a JSON-RPC
error. When the set changes, `await server.notify_tools_changed()` tells the clients that can be told
(stateful mode, below); every other client sees the changed set on its next `tools/list`.

### Each caller's own tools

`tools_for=` in place of `registry=` takes the caller: a callable given the resolved `Identity` that answers the
tools that caller may see and call (it may be async). The server resolves the caller first, then asks, on every
`tools/list` and every `tools/call`:

```python
server = McpServer(
    name="statements",
    identity_provider=identity_provider,
    authorizer=authorizer,
    tools_for=lambda identity: [tool for tool in all_tools if may_use(identity, tool)],
)
```

A caller is listed only what its answer holds, and a call naming a tool its answer leaves out is answered
`UNKNOWN_TOOL`, word for word as a name nobody registered, its handler never run. A caller that cannot be resolved
gets no tools: its `tools/list` is a JSON-RPC `IDENTITY_UNAVAILABLE` error, and its `tools/call` answers
`IDENTITY_UNAVAILABLE` before any tool is looked up (with `registry=` or `tool_provider=`, an unknown tool still
answers `UNKNOWN_TOOL` first, as before). The authorizer still decides each call the answer lets through.

`notify_tools_changed()` tells every client that can be told, whichever callers' lists changed; each lists again
as itself, so a list that did not change comes back the same.

## Resources

A server serves MCP resources when it is given a `ResourceRegistry` (`resources=`) or a live `ResourceProvider`
(`resource_provider=`, called on every resource request, as `tool_provider` is for tools). Each resource and
template declares the permission a caller needs:

```python
from threetears.mcp import McpResource, McpResourceTemplate, ResourceRegistry

resources = ResourceRegistry()
resources.register(
    McpResource(uri="app://config", name="config", required_permission="app.read", reader=read_config,
                mime_type="application/json")
)
resources.register(
    McpResourceTemplate(uri_template="app://sessions/{name}/status", name="session status",
                        required_permission="app.read", reader=read_status)  # read_status(name="s1")
)
server = McpServer(..., resources=resources)
```

| Request | What it answers |
|---|---|
| `resources/list`, `resources/templates/list` | the resources (templates) the caller may read: its identity resolved, each distinct permission asked of the authorizer once |
| `resources/read` | the resource at the URI, or the first template it matches (RFC 6570, the SDK's matcher), read with the URI's variables as keywords. A reader answers `str` (text), `bytes` (a blob), a `ResourceContent` or an iterable of them |
| `resources/subscribe`, `resources/unsubscribe` | a stateful session's subscription to a URI it may read (handshake era); refused with `INVALID_REQUEST` on a stateless transport, which has nothing to push to |
| `subscriptions/listen` (2026-07-28) | a stream of the changes it names; a URI it names must be one the caller may read |

`await server.notify_resource_updated(uri)` sends `notifications/resources/updated` to each session subscribed to
the URI and each listen stream that named it; `notify_resources_changed()` sends
`notifications/resources/list_changed` as `notify_tools_changed()` does. Only the URI travels: reading it again is
a request of its own, resolved and authorized as every request is.

A resource request has no failed result, so a refusal is a JSON-RPC error whose `data` is the error model's
detail (`{"code", "message", "retryable"}`): `UNKNOWN_RESOURCE` with `-32602`, `IDENTITY_UNAVAILABLE`,
`PERMISSION_DENIED` and `AUTHZ_ERROR` with `RESOURCE_REFUSED` (`-32010`), and `HANDLER_ERROR` (a reader that
raised, logged) with `-32603`. A resource asks the authorizer's `allows`, or its `authorize_resource` when it has one
(an authorizer that sees the request, below); `authorize_call` is for tool calls. A
server given no resources serves none and declares no `resources` capability, as before.

## Stateful mode

Stateless is the default: each HTTP request is a connection of its own. `stateless=False` (on
`build_http_app`, `build_http_transport` and `serve_http`) serves stateful sessions on the handshake-era
protocols: the client keeps an `Mcp-Session-Id` across requests and a standalone stream the server can
push to.

```python
app = server.build_http_app(stateless=False, json_response=False)
...
await server.notify_tools_changed()            # notifications/tools/list_changed to every client that can take it
```

| | stateless (default) | stateful |
|---|---|---|
| the bearer | resolved for every message | resolved for every message: a token revoked while a session is open is refused (`IDENTITY_UNAVAILABLE`) on the session's next message, and no tool runs |
| `tools.listChanged`, `resources.listChanged`, `resources.subscribe` capabilities (handshake era) | not declared | declared |
| `notify_tools_changed()` | reaches no handshake-era client (it lists again on its next request) | sent on each open session's standalone stream |
| cancellation (`notifications/cancelled`, the client deleting its session, a dropped connection) | cancels the handler with an SSE transport (the progress table above) | cancels the handler, and `ctx.cancelled` is set; a dropped connection cancels only the call its POST carried |

On 2026-07-28 there are no sessions in either mode: a client asks for change notifications with a
`subscriptions/listen` request, whose response stream the server keeps open, and `notify_tools_changed()`
reaches each such stream too. stdio is one connection for the server's life, and is pushed to as a stateful
session is.

The bearer of each message is the one its own HTTP request carried: the SDK runs each message's handler in the
contextvars of the request that delivered it, so `current_bearer_token()` answers that message's token even on a
session opened by an earlier request (`tests/unit/test_stateful_mode.py` holds the SDK to it). A message without a
bearer is resolved as having none, never as an earlier message's caller.

## Embedding the HTTP transport in a host app

`build_http_app()` returns a standalone Starlette app that runs the SDK's session manager in its own
lifespan. Starlette does not run a mounted sub-app's lifespan, so a host serving MCP inside its own app
uses `build_http_transport()` instead. It adds the transport's routes and enters the transport's
lifespan in its own:

```python
await server.start()
transport = server.build_http_transport(path="/mcp")  # stateless=True, json_response=True by default

@contextlib.asynccontextmanager
async def lifespan(app: Starlette) -> AsyncIterator[None]:
    async with transport.lifespan():
        yield

app = Starlette(routes=[*own_routes, *transport.routes], lifespan=lifespan)
```

- `transport.routes` serves the endpoint at exactly `path`.
- `transport.endpoint` is the raw ASGI app, for a host's own `Route` or `Mount`. A
  `Mount("/mcp", app=transport.endpoint)` answers at `/mcp/`, and Starlette redirects `POST /mcp` there,
  so use `transport.routes` if the endpoint has to be exactly `/mcp`.
- A request that arrives while the lifespan isn't running gets a 503 that names
  `McpHttpTransport.lifespan()`. Without that, the SDK raises a bare "Task group is not initialized".
- A transport runs once, because the SDK's session manager is single-use. A host that restarts builds a
  new transport.

Bearer identity works the same way it does under `build_http_app()`. The endpoint reads the request's
`Authorization: Bearer` header into `current_bearer_token()`, which is the `token_source` to give
`BearerTokenIdentityProvider`.

## Protocol versions

The protocol versions are the SDK's. With the locked `mcp` 2.3.0, the HTTP transport serves the
handshake-era revisions (up to 2025-11-25) and the 2026-07-28 single-exchange protocol, including
`server/discover`. An `mcp.Client` in its default `auto` mode probes `server/discover` and settles
on 2026-07-28, and its calls go through the same dispatch, RBAC gate and bearer identity
(`tests/unit/test_http_transport_embedding.py` proves it). 3tears adds nothing per version, so a newer
SDK's versions are served once the lock moves to it.

## A Claude Code channel

`threetears-mcp channel --url <request stream> --key-file <path> --name <name>` is a stdio MCP server that
Claude Code loads as a [channel](https://code.claude.com/docs/en/channels-reference.md): it declares
`capabilities.experimental["claude/channel"]`, follows an app's request stream
(`threetears.conversations.requests.stream`: server-sent events behind the app's key) and sends one
`notifications/claude/channel` per delivery or notice, with `request_id`, `kind` and `from` as tag
attributes. It answers the `initialize` handshake at 2025-11-25 or older and refuses the 2026-07-28 envelope
(Claude Code's MCP client runtime does not register a channel at that revision), reconnects when the stream
drops, and never logs the key. It confirms each delivery to the app once its client has it, and drops one the app
sends again. A message from an inbox that comes again under a new `handover` number is passed on again: only the new
number reads or answers it. In `.mcp.json`:

```json
{"mcpServers": {"app-requests": {"command": "threetears-mcp",
  "args": ["channel", "--url", "https://app.example/api/v1/requests/stream",
           "--key-file", "~/.app.key", "--name", "app-requests"]}}}
```

started with `claude --dangerously-load-development-channels server:app-requests` (interactive sessions only).

## RBAC model

Per-tool, default-deny. Each `McpTool` declares a `required_permission` string (e.g. `"conversations.read"`, `"audit.read"`). On every dispatch:

1. The framework calls `Authorizer.allows(identity, required_permission)`, or, for an authorizer whose class defines
   it, `authorize_call(identity, call)` (a tool call) or `authorize_resource(identity, request)` (a resource request):
   below.
2. `LocalGrantAuthorizer` checks whether the caller's identity matches an active grant in `McpToolGrantCollection` for the requested permission.
3. If denied, the framework returns a structured MCP error to the client (not a Python exception in the response body).

The configured admin identity (env-var creds in the stdio impl) is **auto-granted in memory at server startup**. The grant is logged but NOT written to `mcp_tool_grants`. This keeps the table truthful (only operator-added grants live there).

Grant changes propagate cross-pod via the `mcp.rbac` epoch broadcast. `LocalGrantAuthorizer` subscribes to `Subjects.mcp_rbac_epoch()` via an `EpochListener`; on bump it reloads the grant cache from L3. Cold-start primes from `EpochClient.current(...)`. Missed broadcasts recover via the standard pull-on-stale path.

### An authorizer that sees the call

`allows(identity, permission)` sees no arguments, so a gate that depends on one (a session the caller may not
reach, a target whose state refuses the call) cannot be written as it. An authorizer whose class also defines
`authorize_call(identity, call)` is given the whole call, as a `ToolCall(tool_name, arguments,
required_permission)`, in place of `allows`. It runs after the arguments pass the input schema and before the
handler, and answers `True`, `False` (`PERMISSION_DENIED`) or a `Refusal(code, message, argument=None)` to refuse
with a code of the server's set:

```python
from threetears.mcp import ErrorCode, ErrorCodes, Refusal, ResourceRequest, ToolCall

TAINTED = ErrorCode("tainted", "the session is tainted")

class SessionGate:
    async def allows(self, identity, permission):
        return True

    async def authorize_call(self, identity, call: ToolCall) -> bool | Refusal:
        session = call.arguments.get("session")
        if session in tainted_sessions:
            return Refusal(TAINTED, f"session {session!r} is tainted", argument="session")
        return True

    async def authorize_resource(self, identity, request: ResourceRequest) -> bool | Refusal:
        # app://sessions/{name}/status: the same gate on the session a resource's URI names
        session = request.variables.get("name")
        if session in tainted_sessions:
            return Refusal(TAINTED, f"session {session!r} is tainted")
        return True

    async def start(self): ...
    async def stop(self): ...

server = McpServer(..., authorizer=SessionGate(), error_codes=ErrorCodes([TAINTED]))
```

A server whose failures have a shape of their own (an envelope its clients read) gives the refusal that shape:
`Refusal(TAINTED, message, content={"ok": False, "error": message, "error_code": "tainted"})` is answered as
`tool_error` answers it. A mapping is the text block's JSON and the `structuredContent`, a string the text block
alone, and the refusal's code, message and argument go under `_meta["threetears.mcp/error"]`, with `retryable` from
the registered code. Without `content`, the refusal carries the framework's text, `{"tool_name", "error": {...}}`. A
resource refusal is a JSON-RPC error, whose `data` is the error model's detail, so `content` is not used there.

`call.arguments` is read-only. A refusal naming a code the server never registered answers `PERMISSION_DENIED`
and logs an error once per code. An authorizer that raises denies with `AUTHZ_ERROR`, as `allows` does. The
`CallAuthorizer` protocol states the shape; an authorizer with `allows` alone is called exactly as before.

Resources have the same gate. An authorizer whose class defines `authorize_resource(identity, request)` is given a
`ResourceRequest(uri, variables, required_permission, action)` in place of `allows` for each fixed resource a
listing would hold (`action="list"`; one it refuses is left out) and for every read, `resources/subscribe` and
`subscriptions/listen` naming a resource (`"read"`, `"subscribe"`, `"listen"`). `variables` is what the URI binds in
its template, read-only. It answers as `authorize_call` does, and a refusal is the JSON-RPC error of a refused
resource request, carrying the refusal's code. The `ResourceAuthorizer` protocol states the shape. A gate written only
in `authorize_call` does not reach resources: a server serving per-session resources writes it in both, as above.

## Identity in v1

`EnvVarIdentityProvider` returns one fixed `Identity` for the lifetime of the server, derived from env-var credentials. v2 (HTTP transport + per-call bearer-token identity) plugs in by adding a `BearerTokenIdentityProvider`; the rest of the framework is unchanged. The `Authorizer.allows(identity, permission)` interface is unchanged between v1 and v2.

## Stdio transport discipline

Every byte on stdout/stderr from a stdio MCP server confuses the client. The framework configures logging to a file or to NATS; **no module under `threetears.mcp` should write to `sys.stdout` / `sys.stderr`**. An AST enforcement test guards this.

## Postgres backing

```
CREATE TABLE IF NOT EXISTS mcp_tool_grants (
    grant_id UUID PRIMARY KEY,
    principal_type TEXT NOT NULL,   -- 'user' | 'group' | 'role'
    principal_id UUID NOT NULL,
    tool_name TEXT NOT NULL,
    permission TEXT NOT NULL,
    date_created TIMESTAMPTZ NOT NULL DEFAULT now()
);
```

Mutation paths (admin `POST /admin/mcp/grants`, `DELETE /admin/mcp/grants/{id}`) bump `Subjects.mcp_rbac_epoch()` after the row commit; sibling pods reload via the epoch listener.
