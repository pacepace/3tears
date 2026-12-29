"""the TearsTool contract: the abstract base class, its result and its MCP-compatible definition.

defines the interface every tool implements to be served on any face -- called directly from agent code, on
the platform mesh by 3tears-agent-tools' ``ToolServer``, or over MCP through :mod:`threetears.tool_contract.
mcp_face`. no platform dependency: this package needs 3tears-observe and 3tears-tool-schema only, so a host
serving its tools locally installs no NATS client, Postgres driver, LangGraph or LangChain.
``threetears.agent.tools.base_tool`` re-exports these same objects.
"""

from __future__ import annotations

import dataclasses
import functools
from abc import ABC, abstractmethod
from collections.abc import Callable
from dataclasses import dataclass
from typing import TYPE_CHECKING, Any, Final

from threetears.observe import contain, get_logger

from threetears.tool_contract.argument_rules import ArgumentRule, given_arguments, with_argument_rules
from threetears.tool_contract.coercion import normalize_kwargs

if TYPE_CHECKING:
    # the REST face's declaration type lives in core, which the registry reads from the manifest too; a class
    # attribute annotation needs it for type checking only, so the contract pulls no core at run time
    from threetears.core.tool_wire.rest import RestAffordance

    # the gate's rule type lives in interfaces; a class attribute annotation needs it for type checking only
    from threetears.interfaces.confirmation import ConfirmationRule

__all__ = [
    "CONFLICT",
    "MALFORMED_REQUEST",
    "PERMISSION_DENIED",
    "TOOL_AUTHORIZATION_UNAVAILABLE",
    "TOOL_ERROR_PREFIX",
    "TOOL_NOT_READY",
    "TOOL_RESULT_ERROR_CODES",
    "MCPToolDefinition",
    "TearsTool",
    "ToolResult",
]

_log = get_logger(__name__)

#: how the text of a failed call opens, so a reader of the text alone (a model, a transcript) knows it failed
TOOL_ERROR_PREFIX: Final[str] = "[TOOL ERROR]"

#: what the call changes was changed by someone else at the same moment -- the tool's write lost
#: its compare-and-swap race past any bounded re-read and retry, and nothing was written. the caller
#: reads the thing again and retries. the platform renders it as HTTP 409 with a retryable sentence.
CONFLICT = "CONFLICT"

#: the call itself cannot be served as asked -- an argument names something the tool does not
#: have, or a value it does not take -- and the message says which. the platform renders it as
#: HTTP 400; the same call meets the same refusal.
MALFORMED_REQUEST = "MALFORMED_REQUEST"

#: the tool cannot answer yet (its data is still being loaded or checked); the same call can succeed
#: shortly. the platform renders it as HTTP 503.
TOOL_NOT_READY = "TOOL_NOT_READY"

#: the caller may call the tool but not have what it asked for -- a part of the tool's data its
#: grants do not reach (a state a reader may not read) -- and the message says what. the platform
#: renders it as HTTP 403; the same call meets the same refusal until the caller's grants change.
PERMISSION_DENIED = "PERMISSION_DENIED"

#: the tool could not confirm what the caller may have (the platform's answer about the caller could
#: not be had), so it answered nothing rather than guess. the platform renders it as HTTP 503; the same
#: call can succeed shortly.
TOOL_AUTHORIZATION_UNAVAILABLE = "TOOL_AUTHORIZATION_UNAVAILABLE"

#: every code a tool may name on :attr:`ToolResult.error_code`. a closed vocabulary on purpose: the
#: code is what every caller branches on and what the platform maps to an HTTP status, an agent
#: summary and a channel sentence, so a code the platform has no face for would reach every one of
#: them as the generic fallback. growing it is a release of this package plus a face in the
#: platform's error map, never a string a single tool invents. upper case, like every platform code,
#: so one condition never travels under two spellings.
TOOL_RESULT_ERROR_CODES: frozenset[str] = frozenset(
    {CONFLICT, MALFORMED_REQUEST, PERMISSION_DENIED, TOOL_AUTHORIZATION_UNAVAILABLE, TOOL_NOT_READY}
)


@dataclass
class ToolResult:
    """result returned from tool execution.

    :param success: whether execution succeeded
    :ptype success: bool
    :param content: result content string
    :ptype content: str
    :param metadata: optional additional metadata
    :ptype metadata: dict[str, Any] | None
    :param error: error message if execution failed
    :ptype error: str | None
    :param error_code: the machine-readable code a FAILED call names, one of
        :data:`TOOL_RESULT_ERROR_CODES`. the tool server copies it onto
        ``CallResponse.error_code`` and the registry forwards it unchanged, so the caller
        branches on it exactly as on a registry refusal. ``None`` for a success and for a
        failure the tool does not name
    :ptype error_code: str | None
    :raises ValueError: when ``error_code`` is set on a success, or is not a declared code --
        including a lower-case spelling of one
    """

    success: bool
    content: str
    metadata: dict[str, Any] | None = None
    error: str | None = None
    error_code: str | None = None

    def __post_init__(self) -> None:
        """refuse a code no caller could branch on, at the line that names it.

        a refusal here surfaces in the tool's own tests and in its pod's log as a failed call,
        rather than as a code that reaches every platform face as the generic fallback.

        :return: nothing
        :rtype: None
        :raises ValueError: when ``error_code`` is set on a success, or is not a declared code
        """
        if self.error_code is None:
            return
        if self.success:
            raise ValueError(
                f"ToolResult(success=True) names error_code={self.error_code!r}; a code names a refusal, "
                f"so set success=False or drop the code"
            )
        if self.error_code not in TOOL_RESULT_ERROR_CODES:
            canonical = self.error_code.upper()
            hint = f"; the declared spelling is {canonical!r}" if canonical in TOOL_RESULT_ERROR_CODES else ""
            raise ValueError(
                f"ToolResult names error_code={self.error_code!r}, which is not in "
                f"TOOL_RESULT_ERROR_CODES {sorted(TOOL_RESULT_ERROR_CODES)}{hint}. a new code is added "
                f"to threetears.tool_contract and mapped by the platform before a tool names it"
            )


@dataclass
class MCPToolDefinition:
    """MCP-compatible tool definition schema.

    :param name: tool name in namespace convention ({package}.{name})
    :ptype name: str
    :param version: semver-compatible version string
    :ptype version: str
    :param description: human-readable tool description
    :ptype description: str
    :param input_schema: JSON Schema for tool input parameters
    :ptype input_schema: dict[str, Any]
    :param output_schema: optional JSON Schema for tool output
    :ptype output_schema: dict[str, Any] | None
    :param timeout_seconds: expected maximum execution time, None uses caller default
    :ptype timeout_seconds: float | None
    """

    name: str
    version: str
    description: str
    input_schema: dict[str, Any]
    output_schema: dict[str, Any] | None = None
    timeout_seconds: float | None = None


class TearsTool(ABC):
    """abstract base class for all platform tools.

    tools implement this interface to work in both direct mode
    (called from agent code) and MCP server mode (served via
    ToolServer, called through Registry proxy). no platform
    dependencies required -- standalone by design.

    ``run`` is the callable surface: a template method that normalizes
    loose LLM-supplied inputs (empty strings or JSON-encoded strings
    for object/array fields) against this tool's declared
    ``mcp_schema()`` input schema, then dispatches to subclass
    ``execute``. subclasses override ``execute`` and never ``run``;
    the ``__init_subclass__`` guard below enforces that contract at
    class-creation time so the coercion step can never be bypassed.

    Visibility flags decouple "is this tool in the agent's default tool
    surface?" from "is this tool discoverable via the skills catalog?".
    They govern default visibility only -- ACL still governs
    authorization. The four-state matrix is:

    - ``tool_eligible=True, skill_eligible=False`` (default): regular
      tool; appears in the agent's default tool surface, NOT in the
      skills catalog.
    - ``tool_eligible=True, skill_eligible=True``: tool-shaped skill;
      in the default surface AND surfaced via the skills catalog.
    - ``tool_eligible=False, skill_eligible=True``: skill-only tool;
      not in the default surface, available only when a skill lists
      it in ``tool_additions``. The "code-skill without sandbox"
      pattern.
    - ``tool_eligible=False, skill_eligible=False``: registers but
      never visible. Almost certainly a configuration error;
      :class:`~threetears.agent.tools.server.ToolServer` emits a
      WARNING at registration time.

    Subclasses set these as class attributes, not instance attributes;
    they are part of the tool's authored declaration and do not change
    at runtime. Per-customer overrides live in the ACL grant layer, not
    in these flags.

    Face flags decouple a capability's *reach* -- the surfaces through
    which it can be called -- from its declaration. A tool may expose
    any combination of the four reach faces:

    - ``face_platform_tool`` (default ``True``): reachable over the
      internal NATS mesh as a native platform tool (the historical
      one-and-only reach). ON by default so a tool authored before this
      distinction is a platform mesh tool unless told otherwise.
    - ``face_api`` (default ``False``): reachable as an external HTTP
      API operation.
    - ``face_mcp`` (default ``False``): reachable as an external MCP
      tool.
    - ``face_rest`` (default ``None``): reachable as an external REST
      resource. The odd one out, and NOT a boolean: the other three
      have a derived address (a mesh subject, an API operation name,
      an MCP tool name all fall out of ``mcp_name()``), while a REST
      resource needs a method, a path template, a binding from URL
      positions to schema properties, and a cacheability posture.
      Those live on a
      :class:`~threetears.core.tool_wire.rest.RestAffordance`,
      and ``None`` is the off state.

    The face flags govern *reach* only -- ACL still governs
    *authorization*. Like the eligibility flags, subclasses set them as
    class attributes, not instance attributes.

    :cvar tool_eligible: whether this tool appears in the agent's
        default tool surface. Defaults to ``True`` so existing tools
        keep their pre-shard behaviour without opting in.
    :cvar skill_eligible: whether this tool is discoverable via the
        skills catalog (e.g. via ``skill_list`` queries or
        ``list_skill_eligible_tools``). Defaults to ``False`` so no
        existing tool leaks into the skills catalog without explicit
        opt-in.
    :cvar face_platform_tool: whether this tool is reachable over the
        internal NATS mesh as a native platform tool. Defaults to
        ``True`` so existing tools keep their historical reach without
        opting in.
    :cvar face_api: whether this tool is reachable as an external HTTP
        API operation. Defaults to ``False``.
    :cvar face_mcp: whether this tool is reachable as an external MCP
        tool. Defaults to ``False``.
    :cvar face_rest: how this tool is addressed when served as an
        external REST resource, or ``None`` when it is not. Defaults to
        ``None`` -- every face is surface to defend, so REST is off
        until authored. Intra-tool coherence (method vocabulary, cache
        posture) is checked when the declaration is constructed, i.e.
        at class-definition time; the half that needs this tool's own
        ``mcp_schema()`` is checked at registration. NOTHING serves it
        yet: the declaration rides outward on the registration manifest
        and stops there.
    :cvar requires_confirmation: whether a call to this tool must be
        gated behind a human-in-the-loop approval (the agent pauses via
        a LangGraph ``interrupt`` and only runs the tool after an
        authorized operator approves). Defaults to ``False`` so ordinary
        tools run without a gate; intrusive tools (exploit / brute-force
        / post-exploitation) set it ``True``. Governs the gate only --
        ACL still governs whether the tool is callable at all, and who
        may approve is a separate authorization decision at the hub.
    :cvar confirmation: the gate's rule, when a tool needs more than "always
        ask": ask ``always`` / ``never`` / ``unless_yolo`` (the conversation's
        yolo switch), whom to ask (addresses), under which approval policy,
        whether agents may approve, and whether yolo may ever skip it. ``None``
        (the default) keeps ``requires_confirmation`` exactly as before: ``True``
        means always ask the default approvers. A rule gates the tool whether or
        not ``requires_confirmation`` is set.
    :cvar argument_rules: which arguments a call may give together, beyond the schema's ``required``: at least
        one of some, never two together, one that needs another
        (:mod:`threetears.tool_contract.argument_rules`). ``run`` refuses a call that breaks one before
        ``execute`` runs, as ``MALFORMED_REQUEST`` naming the arguments to give, and the base passes the schema
        every ``mcp_schema`` returns through :func:`~threetears.tool_contract.argument_rules.with_argument_rules`,
        so each argument's description says the rule on every face that reads the schema. A subclass declares
        the rules and writes its schema plainly; it never applies them itself. Empty by default.
    """

    tool_eligible: bool = True
    skill_eligible: bool = False
    face_platform_tool: bool = True
    face_api: bool = False
    face_mcp: bool = False
    face_rest: RestAffordance | None = None
    requires_confirmation: bool = False
    confirmation: ConfirmationRule | None = None
    argument_rules: tuple[ArgumentRule, ...] = ()

    def __init_subclass__(cls, **kwargs: Any) -> None:
        """enforce the run/execute contract at subclass-creation time.

        subclasses MUST NOT override ``run`` -- coercion is the
        platform's job, not the subclass's. the "must define execute"
        half of the contract is already handled by Python's abstract
        method machinery: an intermediate base (SchemaTool, AdminTool)
        can satisfy ``execute`` on behalf of its concrete subclasses,
        and Python raises cleanly on instantiation if the abstract
        set is nonempty. adding an explicit "execute in __dict__"
        check here would wrongly reject those intermediate-base
        dispatch patterns.

        the class's own ``mcp_schema`` is wrapped so the schema it returns says
        :attr:`argument_rules`: ``run`` holds the rules for every subclass, so
        the base states them for every subclass too, and every reader of the
        schema (``run``'s coercion, the mesh registration, the MCP face, the
        LangChain adapter, a consumer's own) reads the rules without asking.

        :param kwargs: forwarded to ``object.__init_subclass__``
        :ptype kwargs: Any
        :raises TypeError: when ``run`` is overridden by a subclass, or ``mcp_schema`` is a property, classmethod or
            staticmethod, which is not called with the tool
        """
        super().__init_subclass__(**kwargs)
        if "run" in cls.__dict__:
            msg = (
                f"{cls.__name__} overrides TearsTool.run; run is the "
                "platform-owned template method that wraps input "
                "coercion. override ``execute`` instead."
            )
            raise TypeError(msg)
        own = cls.__dict__.get("mcp_schema")
        if own is None or getattr(own, "__isabstractmethod__", False):
            return
        if isinstance(own, property | classmethod | staticmethod) or not callable(own):
            # none of these is called with the instance, so a wrapper could not read self.argument_rules
            msg = (
                f"{cls.__name__}.mcp_schema is not a method called with the tool; "
                "the base states argument_rules through it"
            )
            raise TypeError(msg)
        setattr(cls, "mcp_schema", _stating_argument_rules(own))

    async def run(self, **kwargs: Any) -> ToolResult:
        """normalize loose LLM-supplied kwargs, hold the argument rules, then dispatch to subclass.

        coerces wrong-shape object/array values (empty strings or
        JSON-encoded strings) toward their declared JSON schema
        types, then calls subclass ``execute`` with the normalized
        kwargs. if ``mcp_schema`` itself raises, falls back to the
        original kwargs so coercion never breaks a tool. a call that
        breaks one of :attr:`argument_rules` is refused here, before
        ``execute`` runs: a failed result coded ``MALFORMED_REQUEST``
        whose text names what to give.

        :param kwargs: raw tool input parameters
        :ptype kwargs: Any
        :return: execution result from subclass ``execute``
        :rtype: ToolResult
        """
        properties: dict[str, Any] = {}
        try:
            schema = self.mcp_schema()
            normalized = normalize_kwargs(kwargs, schema.input_schema)
            properties = schema.input_schema.get("properties") or {}
        except Exception as exc:
            # coercion never breaks a tool: fall back to raw kwargs if
            # mcp_schema() or normalize_kwargs raises. log so the fallback
            # is visible in diagnostics instead of silently masking a bug
            # in the tool's schema.
            contain(
                exc,
                log=_log,
                what="tool input coercion fell back to raw kwargs",
                extra={"tool_class": type(self).__name__},
            )
            normalized = kwargs
        # an argument sent at the value its schema declares as the default says what leaving it out says
        defaults = {
            name: spec["default"] for name, spec in properties.items() if isinstance(spec, dict) and "default" in spec
        }
        given = given_arguments(normalized, defaults)
        broken = [refusal for rule in self.argument_rules if (refusal := rule.refusal(given)) is not None]
        if broken:
            refused = f"{TOOL_ERROR_PREFIX} {self.mcp_name()}: call refused, nothing ran: {' '.join(broken)}"
            return ToolResult(success=False, content=refused, error=refused, error_code=MALFORMED_REQUEST)
        return await self.execute(**normalized)

    @abstractmethod
    async def execute(self, **kwargs: Any) -> ToolResult:
        """execute tool with normalized parameters.

        subclasses implement this. ``run`` runs coercion against
        ``mcp_schema().input_schema`` before calling ``execute``, so
        object/array kwargs arrive as native containers even when the
        LLM caller supplied empty strings or JSON-encoded strings.

        :param kwargs: tool-specific input parameters, post-coercion
        :ptype kwargs: Any
        :return: execution result
        :rtype: ToolResult
        """
        ...

    @abstractmethod
    def mcp_schema(self) -> MCPToolDefinition:
        """return MCP-compatible tool definition.

        :return: tool definition with name, version, description, schemas
        :rtype: MCPToolDefinition
        """
        ...

    @abstractmethod
    def mcp_name(self) -> str:
        """return namespaced tool name.

        format: {package}.{name} (e.g., 'threetears.calculator')

        :return: namespaced tool name
        :rtype: str
        """
        ...

    @abstractmethod
    def mcp_version(self) -> str:
        """return semver-compatible tool version.

        :return: version string (e.g., '1.0.0')
        :rtype: str
        """
        ...


def _stating_argument_rules(mcp_schema: Callable[[Any], MCPToolDefinition]) -> Callable[[Any], MCPToolDefinition]:
    """``mcp_schema`` returning its definition with the tool's argument rules said in its input schema.

    :func:`~threetears.tool_contract.argument_rules.with_argument_rules` copies the schema and is idempotent, so a
    subclass whose ``mcp_schema`` calls its parent's, or a schema that already says a rule, says each rule once.

    :param mcp_schema: a subclass's own ``mcp_schema``
    :ptype mcp_schema: Callable[[Any], MCPToolDefinition]
    :return: the method the class is given in its place
    :rtype: Callable[[Any], MCPToolDefinition]
    """

    @functools.wraps(mcp_schema)
    def stating(self: TearsTool) -> MCPToolDefinition:
        definition = mcp_schema(self)
        if not self.argument_rules:
            return definition
        return dataclasses.replace(
            definition, input_schema=with_argument_rules(definition.input_schema, self.argument_rules)
        )

    return stating
