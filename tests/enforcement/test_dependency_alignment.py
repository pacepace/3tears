"""thin shell — walker logic in :mod:`threetears.enforcement.dependency_alignment`.

the 3tears self-test consumes the shared ``3tears-enforcement``
workspace package and injects only the per-repo configuration. the
walkers, exemption parser, mode resolver, and report emitter live in
the package; this file declares the knobs and calls the runner.

mode is controlled by ``THREETEARS_DEPENDENCY_ALIGNMENT_ENFORCEMENT_MODE`` —
defaults to ``strict``. catches the drift class where the uv workspace
masks undeclared (or stale) cross-package dependencies until a
standalone ``pip install`` of one package ImportErrors in a consumer.
"""

from __future__ import annotations

import tomllib
from pathlib import Path

from threetears.enforcement.dependency_alignment import (
    DependencyAlignmentConfig,
    DependencyFloor,
    run_dependency_alignment_enforcement,
)

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: packages whose hard-dependency list is an argued ruling, not an accretion.
#:
#: ``interfaces`` and ``tool-schema`` need no entry: their floor is *nothing*, which
#: ``contract_packages`` below already states more strongly. This list is for the
#: packages that cannot be dependency-free but whose floor was still ruled -- where
#: "nothing" is unavailable and "these three" is the promise instead.
_DEPENDENCY_FLOORS = (
    DependencyFloor(
        package="packages/models",
        allowed=(
            "3tears-interfaces",
            "3tears-observe",
            "3tears-tool-schema",
            "pydantic",
            "langchain-core",
            "anthropic",
            "jsonschema",
            "langchain-anthropic",
            "langchain-openai",
            "langchain-openrouter",
            "openai",
            "httpx",
            "openrouter",
            "uuid-utils",
        ),
        rationale=(
            "every name is imported on the base install path, so none is trusted to arrive transitively: "
            "langchain-core and pydantic are the chat-model surface the package is; each of the three "
            "providers is its langchain binding plus the SDK it imports directly (anthropic for "
            "transform_schema and its client middleware, openai for its error types and default HTTP "
            "client, openrouter for the result types the factory extends); httpx's transport errors and "
            "headers are read by the key pool's classifiers; jsonschema checks a structured-output schema "
            "before it is sent; uuid-utils mints uuid7 ids for the CLI pool's messages and the key pool's "
            "reservations; and three dependency-free family leaves carry the media contracts, logging, and "
            "the tool input schema. Nothing optional (the CLI subscription, prometheus) is on it"
        ),
    ),
    DependencyFloor(
        package="packages/search",
        allowed=("3tears-interfaces", "3tears-observe", "pydantic", "pydantic-core"),
        rationale=(
            "search-spec.md D24, matching SR-L7's permitted floor exactly. The leaf's whole "
            "value to a constrained host (samsung on a Pi; any embedded consumer) is that "
            "taking it costs pydantic plus two dependency-free family leaves and nothing "
            "else -- so httpx and trafilatura ride the [standalone] and [extract] extras, and "
            "the provider adapters, being pure logic over an injected transport, add no "
            "weight at all. A fourth hard dependency arriving here is exactly the drift that "
            "makes a leaf untakeable, and it would arrive one innocent import at a time"
        ),
    ),
    DependencyFloor(
        package="packages/numbers",
        allowed=("3tears-interfaces", "3tears-observe", "httpx"),
        rationale=(
            "the number service's client, taken by a loader that needs nothing else of the platform: httpx is the "
            "wire (the service speaks HTTP/1.1 and JSON), observe gives the logger and retry_bounded for the repeats, "
            "and interfaces gives PicklesWhole so its errors cross a process boundary as themselves. core is left out "
            "on purpose: it would bring a NATS client, a Postgres driver and pydantic for one env:// resolver"
        ),
    ),
    DependencyFloor(
        package="packages/mcp",
        allowed=("3tears-interfaces", "3tears-observe", "mcp", "httpx", "starlette", "uvicorn", "jsonschema"),
        rationale=(
            "owner ruling 2026-10-17: a host that wants an MCP server -- testament, which is outside "
            "the family's platform -- takes the server, the tools, identity and PlatformHttpClient and "
            "nothing else. The grant store (LocalGrantAuthorizer, rbac, migrations) is heavily used by "
            "other apps but is the only part that needs core, epoch, nats and sqlalchemy, so it rides "
            "the [grants] extra; as a hard dependency it put nats-py, asyncpg and sqlalchemy into every "
            "server, though a server with its own Authorizer loads none of them. jsonschema added by "
            "owner ruling 2026-10-22: mcp 2.x's low-level server no longer checks a call's arguments against "
            "the tool's inputSchema, so McpServer does, with the library mcp itself depends on "
            "(mcp requires jsonschema>=4.20) -- declared, it adds nothing to an install. interfaces is dependency-free: "
            "the event-stream reader and the handshake the channel bridge shares with the messaging connector"
        ),
    ),
    DependencyFloor(
        package="packages/tool-contract",
        allowed=("3tears-observe", "3tears-tool-schema"),
        rationale=(
            "the TearsTool contract installable on its own: a host that serves its tools locally -- over MCP, with "
            "no platform behind it -- takes TearsTool, ToolResult and MCPToolDefinition and must not install a NATS "
            "client, a Postgres driver, LangGraph or LangChain, which 3tears-agent-tools' base pulls. TearsTool.run "
            "reports a coercion fallback through observe's contain() and reads declared types through tool-schema; "
            "the REST face's type comes from core for type checking only. The MCP face rides the [mcp] extra. "
            "tests/enforcement/test_tool_contract_installs_light.py checks what the lock resolves an install to"
        ),
    ),
    DependencyFloor(
        package="packages/messaging",
        allowed=(
            "3tears",
            "3tears-agent-acl",
            "3tears-agent-audit",
            "3tears-conversations",
            "3tears-iam",
            "3tears-observe",
            "3tears-scheduled-jobs",
            "asyncpg",
        ),
        rationale=(
            "the messaging directory is rows and grants: its tables are core collections, and who may do what is "
            "agent-acl's namespaces, groups, roles and grants, so neither can be left out. conversations stores and "
            "delivers the messages these rules let through, and agent-audit types the event each command and refusal is "
            "recorded as. iam[core] is how an agent proves who it is: its one-time code, the proof of its key and its "
            "token. asyncpg is imported for its error types: the loser of two commands making one row runs again, "
            "and rights that cannot be read are not a no. observe logs. scheduled-jobs runs the time "
            "limits and the notices of what waits on one pod at a time. A message broker client is not declared: this "
            "package opens no connection to one"
        ),
    ),
    DependencyFloor(
        package="packages/connector",
        allowed=("3tears-iam", "3tears-interfaces", "3tears-observe", "cryptography", "httpx", "joserfc"),
        rationale=(
            "one of these runs beside every session, so it takes what calling the service needs and nothing of the service: "
            "iam's dpop_client makes the proofs of the agent's key, cryptography reads that key from its file and joserfc, which iam brings anyway, writes it, httpx carries the "
            "calls and the stream, interfaces has the fence, the event-stream reader and the MCP handshake, and observe the "
            "logger and contain(). The MCP SDK and 3tears-mcp are left out on purpose: they bring a web server and pydantic's "
            "start-up time to a program that starts with every session"
        ),
    ),
    DependencyFloor(
        package="packages/iam",
        allowed=(
            "3tears-observe",
            "3tears-interfaces",
            "argon2-cffi",
            "bcrypt",
            "pyjwt",
            "cryptography",
            "httpx",
            "pyotp",
            "joserfc",
            "pydantic",
        ),
        rationale=(
            "owner ruling 2026-10-24 (#943): iam owns protocol, crypto and policy, and a consumer outside "
            "the platform -- testament's coordinator, which runs neither NATS nor Postgres -- takes it for "
            "GitHub sign-in, CI OIDC, session tokens and client-IP resolution with nothing else behind it. "
            "Only dpop, CollectionAttemptLimiter and TOTP seed sealing build on core, so 3tears[security] "
            "rides the [core] extra; the NATS client rides [nats], since stores.nats_kv names it for type "
            "checking only; and agent-acl, needed for one six-member enum, is replaced by the "
            "dependency-free interfaces package that holds it. As hard dependencies they put sqlalchemy, "
            "asyncpg, nats-py and nkeys into every install, though the base modules load none of them"
        ),
    ),
    DependencyFloor(
        package="packages/conversations",
        allowed=(
            "3tears",
            "3tears-agent-acl",
            "3tears-agent-audit",
            "3tears-interfaces",
            "3tears-langgraph",
            "3tears-observe",
            "3tears-scheduled-jobs",
            "asyncpg",
            "langchain",
            "langchain-core",
            "pydantic",
        ),
        rationale=(
            "owner ruling 2026-11-24: the conversation-request broker (approvals, questions and messages, "
            "docs/conversation-requests-design.md) lives in this package, not a new one, and it is the "
            "package's core path: every request is audited (agent-audit), times out through a scheduled job "
            "(scheduled-jobs), reads the confirmation rule a tool declares (interfaces), builds the stock "
            "HumanInTheLoopMiddleware map (langchain), reads its NATS bodies as tolerant pydantic models, and "
            "refuses a second answer through the answers table's primary key (asyncpg's UniqueViolationError). "
            "langchain, pydantic and asyncpg were already in the closure through langgraph and core, so the "
            "install grows by agent-audit and scheduled-jobs only"
        ),
    ),
    DependencyFloor(
        package="packages/evals",
        allowed=("httpx", "pydantic", "regex", "3tears-interfaces"),
        rationale=(
            "owner ruling 2026-10-11: 3tears-evals depends on no 3tears package that brings a closure. A "
            "product outside the family adopts it at the cost of httpx and pydantic alone. Owner ruling "
            "2026-11-11: its one family dependency is 3tears-interfaces, which depends on nothing, for the "
            "SQLite store's keyed statements (the shared builders, never SQL written by hand). Bounded to the "
            "family's minor like every intra-family dependency, so evals installs beside a family of its own "
            "minor. Owner ruling 2026-12-11: regex, which depends on nothing, for the Unicode word boundaries "
            "an extractor's excerpt match starts and ends on and the Sentence_Terminal and Quotation_Mark "
            "properties the claims kernel splits and folds text on. The fastmcp transport is the one extra"
        ),
    ),
)

#: why every package below is pinned at the dependencies it had, rather than at an argued floor.
_AS_FOUND_RATIONALE = (
    "owner ruling 2026-10-17: every package's hard dependencies are pinned, so a new one arrives as a "
    "visible edit to tests/enforcement/test_dependency_alignment.py instead of one line in a pyproject. "
    "This floor was recorded as found that day and has not been argued. Before adding to it, ask whether "
    "the new dependency serves the package's core path or belongs behind an extra (family-convergence.md "
    "section 3, principle 7); arguing the floor moves the entry into _DEPENDENCY_FLOORS with its own rationale"
)

#: the packages with hard dependencies and no argued floor yet, pinned at what they declared on
#: 2026-10-17. An entry leaves this list when its floor is argued and moves to ``_DEPENDENCY_FLOORS``.
_RECORDED_AS_FOUND: tuple[tuple[str, tuple[str, ...]], ...] = (
    (
        "packages/agent/acl",
        (
            "3tears",
            "3tears-interfaces",
            "3tears-observe",
            "pydantic",
            "sqlalchemy",
        ),
    ),
    (
        "packages/agent/audit",
        (
            "3tears",
            "3tears-nats",
            "3tears-observe",
            "pydantic",
        ),
    ),
    (
        "packages/agent/identity",
        (
            "3tears",
            "3tears-agent-acl",
            "3tears-langgraph",
            "3tears-observe",
            "langchain-core",
            "pydantic",
            "uuid-utils",
            "sqlalchemy",
        ),
    ),
    (
        "packages/agent/intention",
        (
            "3tears",
            "3tears-agent-acl",
            "3tears-langgraph",
            "3tears-observe",
            "pgvector",
            "langchain-core",
            "pydantic",
            "uuid-utils",
            "sqlalchemy",
        ),
    ),
    (
        "packages/agent/knowledge",
        (
            "3tears",
            "3tears-agent-acl",
            "3tears-agent-memory",
            "3tears-langgraph",
            "3tears-nats",
            "3tears-observe",
            "pgvector",
            "langchain-core",
            "langchain",
            "langgraph",
        ),
    ),
    (
        "packages/agent/memory",
        (
            "3tears",
            "3tears-agent-acl",
            "3tears-interfaces",  # message_text reads a model's reply; dependency-free
            "3tears-tool-contract",  # its tool inputs hold argument rules (HoldsArgumentRules); observe + tool-schema
            "3tears-langgraph",
            "3tears-nats",
            "3tears-observe",
            "pgvector",
            "uuid-utils",
            "langchain-core",
            "langchain",
            "langgraph",
            "pydantic",
            "sqlalchemy",
        ),
    ),
    (
        "packages/agent/skills",
        (
            "3tears",
            "3tears-observe",
            "3tears-tool-contract",  # its tool inputs hold argument rules (HoldsArgumentRules); observe + tool-schema
            "langchain-core",
            "pydantic",
            "uuid-utils",
            "sqlalchemy",
        ),
    ),
    (
        "packages/agent/tools",
        (
            "3tears",
            "3tears-agent-audit",
            "3tears-agent-memory",
            "3tears-epoch",
            "3tears-langgraph",
            "3tears-interfaces",
            "3tears-nats",
            "3tears-observe",
            "3tears-search",
            "3tears-tool-contract",
            "3tears-tool-schema",
            "langchain-core",
            "httpx",
            "prometheus-client",
            "pydantic",
            "sqlalchemy",
        ),
    ),
    (
        "packages/agent/wake",
        (
            "3tears",
            "3tears-agent-skills",
            "3tears-observe",
            "3tears-scheduled-jobs",
            "3tears-tool-contract",  # its tool inputs hold argument rules (HoldsArgumentRules); observe + tool-schema
            "uuid-utils",
            "apscheduler",
            "langchain-core",
            "pydantic",
            "jinja2",
            "sqlalchemy",
        ),
    ),
    (
        "packages/agent/workspace",
        (
            "3tears",
            "3tears-agent-acl",
            "3tears-agent-audit",
            "3tears-agent-tools",
            "3tears-nats",
            "3tears-observe",
            "pydantic",
            "ruamel.yaml",
            "jsonpath-ng",
            "watchfiles",
            "asyncpg",
        ),
    ),
    (
        "packages/backup",
        (
            "3tears",
            "3tears-interfaces",
            "3tears-object-store",
            "3tears-observe",
            "pydantic",
        ),
    ),
    (
        "packages/channels",
        (
            "3tears",
            "3tears-agent-acl",
            "3tears-nats",
            "3tears-observe",
            "pydantic",
            "sqlalchemy",
        ),
    ),
    (
        "packages/core",
        (
            # owner ruling 2026-11-11: the keyed helpers' vocabulary and pure builders live in the interfaces
            # package, which core re-exports and runs
            "3tears-interfaces",
            "3tears-observe",
            "3tears-nats",
            "sqlalchemy",
            "asyncpg",
            "pydantic",
            "pyyaml",
            "pydantic-core",
            # pyarrow is NOT here (Pace 2026-11-15): it is the arrow / snapshot extras' only. A lost change log's
            # keeper imports Arrow (through core.collections.quiet_cleanup), so it lives in core.collections.log_keeper,
            # apart from the readers every epoch follower imports; test_core_imports_without_arrow.py holds it
        ),
    ),
    (
        "packages/datasources",
        (
            "3tears",
            "3tears-nats",
            "3tears-observe",
            "pydantic",
            "asyncpg",
            "pyyaml",
            # the query client measures a reply's width as the hub does (pydantic_core.to_json): pydantic's own core,
            # pinned by pydantic, declared where it is imported (test_imports_declared)
            "pydantic-core",
        ),
    ),
    (
        "packages/enforcement",
        (
            "3tears",
            "3tears-observe",
        ),
    ),
    (
        "packages/epoch",
        (
            "3tears",
            "3tears-nats",
            "3tears-observe",
            "pydantic",
            "uuid-utils",
        ),
    ),
    (
        "packages/geo",
        (
            "3tears",
            "3tears-observe",
            "3tears-interfaces",
            "shapely",
            "mapbox-vector-tile",
            "pyarrow",
            "numpy",
        ),
    ),
    (
        "packages/langgraph",
        (
            "3tears",
            "3tears-interfaces",
            "3tears-observe",
            "langchain",
            "langchain-core",
            "langgraph",
            "langgraph-checkpoint",
            "asyncpg",
            "uuid-utils",
            "pydantic",
        ),
    ),
    (
        "packages/nats",
        (
            "3tears-observe",
            "pydantic",
        ),
    ),
    (
        "packages/object-store",
        (
            "3tears",
            "3tears-interfaces",
            "3tears-observe",
            "aiobotocore",
            "cryptography",
            "pydantic",
            "botocore",
        ),
    ),
    (
        "packages/registry",
        (
            "3tears",
            "3tears-agent-acl",
            "3tears-epoch",
            "3tears-nats",
            "3tears-observe",
            "nats-py",
            "prometheus-client",
            "pydantic",
            "sqlalchemy",
        ),
    ),
    (
        "packages/scheduled-jobs",
        (
            "3tears",
            "3tears-nats",
            "3tears-observe",
            "uuid-utils",
            "apscheduler",
            "sqlalchemy",
        ),
    ),
    (
        "packages/scrape",
        (
            "3tears",
            "3tears-agent-tools",
            "3tears-models",
            "3tears-observe",
            "3tears-search",
            "httpx",
            "langchain-core",
            "pydantic",
            "pyyaml",
            "uuid-utils",
            "beautifulsoup4",
            "camoufox",
            "playwright",
            "soupsieve",
            # owner's ruling 2026-12-04, the argued exception the 2026-10-17 ruling asks for: link discovery's
            # answer crosses back from its worker process as Arrow (scrape.link_discovery); DIPP and identity,
            # the only direct installers of this package, already lock pyarrow
            "pyarrow",
        ),
    ),
)

_ALL_FLOORS = _DEPENDENCY_FLOORS + tuple(
    DependencyFloor(package=package, allowed=allowed, rationale=_AS_FOUND_RATIONALE)
    for package, allowed in _RECORDED_AS_FOUND
)

_CONFIG = DependencyAlignmentConfig(
    repo_root=_REPO_ROOT,
    package_globs=("packages/*", "packages/agent/*"),
    exemptions_path=_REPO_ROOT / "tests" / "enforcement" / "_dependency_alignment_exemptions.txt",
    # the interfaces package, and tool-schema, which keeps the same rule: stdlib and their own namespace only
    contract_packages=("packages/interfaces", "packages/tool-schema"),
    dependency_floors=_ALL_FLOORS,
)


class TestDependencyAlignment:
    """declared deps match actual imports for every workspace package."""

    def test_declared_dependencies_match_actual_imports(self) -> None:
        """no undeclared module-top imports; no stale 3tears declarations."""
        run_dependency_alignment_enforcement(_CONFIG, walker="alignment")

    def test_the_interfaces_package_stays_dependency_free(self) -> None:
        """the interfaces package (and tool-schema, under the same rule) imports only stdlib + its own namespace."""
        run_dependency_alignment_enforcement(_CONFIG, walker="contract_purity")

    def test_floor_pinned_packages_declare_exactly_their_ruled_floor(self) -> None:
        """a pinned package's hard deps are the ruled list -- no more, no fewer."""
        run_dependency_alignment_enforcement(_CONFIG, walker="dependency_floor")

    def test_every_floor_pin_names_a_real_package(self) -> None:
        """guard the guard: a pin over a path that holds nothing passes vacuously,
        so the pinned directories are asserted to exist as packages here rather
        than only inside the walker's own report."""
        for floor in _ALL_FLOORS:
            assert (_REPO_ROOT / floor.package / "pyproject.toml").is_file(), floor.package
            assert floor.allowed, f"{floor.package} pins an empty floor"
        pinned = [floor.package for floor in _ALL_FLOORS]
        assert len(pinned) == len(set(pinned)), f"a package is pinned twice: {sorted(pinned)}"

    def test_every_package_with_hard_dependencies_has_a_floor(self) -> None:
        """a package without a floor can take a new hard dependency in one unreviewed pyproject line.

        a package that declares no hard dependencies needs no entry: adding its first one leaves it
        with dependencies and no floor, which this test then refuses.
        """
        pinned = {floor.package for floor in _ALL_FLOORS} | set(_CONFIG.contract_packages)
        packages: list[str] = []
        unpinned: list[str] = []
        for pattern in _CONFIG.package_globs:
            for pyproject in sorted(_REPO_ROOT.glob(f"{pattern}/pyproject.toml")):
                package = pyproject.parent.relative_to(_REPO_ROOT).as_posix()
                packages.append(package)
                declared = tomllib.loads(pyproject.read_text(encoding="utf-8"))["project"].get("dependencies") or []
                if declared and package not in pinned:
                    unpinned.append(package)
        assert len(packages) > 20, f"only {len(packages)} packages found; the workspace layout changed"
        assert not unpinned, (
            f"packages with hard dependencies and no floor: {unpinned}. Argue a floor in _DEPENDENCY_FLOORS, "
            "or, failing that, record the package in _RECORDED_AS_FOUND."
        )
