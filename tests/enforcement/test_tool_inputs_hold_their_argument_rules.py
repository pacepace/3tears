"""enforcement: a tool's argument schema refuses the empty call unless the tool answers it.

A tool whose arguments are all optional but whose body then refuses the call that gives none of them ("nothing to
change was given", "give todo_id or title") tells the model a call is valid that is not: the model reads the schema,
sends the empty call, and spends a turn learning the rule from an error. The rule belongs in the schema, as a
``model_validator`` naming the fields to give (and a line in each field's description, which is what the model reads),
so validation refuses the call before the tool runs.

**What is held.** Every pydantic model a tool takes as ``args_schema=`` in a package's sources (``@tool(...,
args_schema=Model)``, ``StructuredTool.from_function(..., args_schema=Model)``), found by walking the sources, not
listed by hand. A model that validates ``{}`` must be in :data:`_EMPTY_CALL_IS_A_CALL`, with what the tool does
with the empty call; any other must refuse it. An ``args_schema=`` that names no model of its module is in
:data:`_NOT_A_MODEL_HERE` with why.

**TearsTools.** A ``TearsTool`` advertises a hand-written JSON schema that nothing validates, so its rules are
declared as ``argument_rules`` (:mod:`threetears.tool_contract.argument_rules`), which ``TearsTool.run`` holds before
the tool runs. Every TearsTool subclass in the sources is found by importing them and walking the subclasses, and
held two ways: each declared rule names arguments its schema declares and is said in the description of each, and a
schema that requires nothing with no at-least-one rule is in :data:`_TEARS_EMPTY_CALL_IS_A_CALL`, with what the tool
does with the empty call. A tool whose schema cannot be read without its host's wiring is in
:data:`_SCHEMA_NEEDS_ITS_HOST` with why.

**What it cannot see.** A refused combination that is not the empty call (two fields that exclude each other, one
field that needs another) is a line of the tool's body, and no walk can tell it from any other refusal: each such rule
is held by its own model's tests, or for a TearsTool by its tests through ``run``. The one place a TearsTool's rule
may live is ``argument_rules``, so a body that refuses a combination is the defect to look for in review.
"""

from __future__ import annotations

import ast
import importlib
import inspect
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError
from threetears.tool_contract import TearsTool

_REPO_ROOT = Path(__file__).resolve().parents[2]

#: every tool input model whose tool answers the call that gives no argument, and what it answers
_EMPTY_CALL_IS_A_CALL: dict[str, str] = {
    "threetears.agent.intention.tools:IntentionListInput": "lists the wants it holds",
    "threetears.agent.memory.tools:MemoryListInput": "lists the newest memories",
    "threetears.agent.skills.tools:SkillListInput": "lists the skills",
    "threetears.agent.tools.relevance:ToolSearchFamilyInput": "with no query and no family, lists every tool",
    "threetears.agent.tools.todo:ListTodosInput": "lists every todo of the conversation",
    "threetears.agent.tools.workflow:ListVariablesInput": "lists every variable",
    "threetears.agent.wake.tools.schedule_tools:ScheduleListInput": "lists the wake schedules",
    "threetears.agent.wake.tools.schedule_tools:_WakeYieldInput": "takes no argument: it yields the wake turn",
    "threetears.agent.wake.tools.webhook_tools:_ListInput": "takes no argument: it lists the subscriptions",
}

#: each ``args_schema=`` that names no model of its own module, keyed by module and expression, and why
_NOT_A_MODEL_HERE: dict[tuple[str, str], str] = {
    ("threetears.agent.identity.tools", "_input_for(allowed)"): (
        "built per host from IdentityProposeInput, whose block_key, content and rationale are required"
    ),
    ("threetears.agent.tools.langchain_adapter", "schema.input_schema"): (
        "a TearsTool's own JSON schema, forwarded; no validator reads it"
    ),
    ("threetears.models.tool_name_translation", "delegate.args_schema"): (
        "the wrapped tool's own schema, forwarded under a provider's name for it"
    ),
}


def _source_roots() -> list[Path]:
    """every workspace package's source tree."""
    roots = [*_REPO_ROOT.glob("packages/*/src"), *_REPO_ROOT.glob("packages/agent/*/src")]
    return sorted(root for root in roots if (root.parent / "pyproject.toml").is_file())


def _module_of(root: Path, path: Path) -> str:
    """the dotted module a source file is."""
    parts = path.relative_to(root).with_suffix("").parts
    return ".".join(parts[:-1] if parts[-1] == "__init__" else parts)


def _named_models(expr: ast.expr) -> list[str] | None:
    """the class names an ``args_schema=`` expression picks between; None when it names none itself."""
    if isinstance(expr, ast.Name):
        return [expr.id]
    if isinstance(expr, ast.IfExp):
        body, orelse = _named_models(expr.body), _named_models(expr.orelse)
        return None if body is None or orelse is None else [*body, *orelse]
    return None


def _schema_sites() -> list[tuple[str, str, list[str] | None, ast.Module]]:
    """each ``args_schema=`` in the sources: its module, the expression's text, the model names it picks, and the
    module's tree."""
    sites: list[tuple[str, str, list[str] | None, ast.Module]] = []
    for root in _source_roots():
        for path in sorted(root.rglob("*.py")):
            tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
            for node in ast.walk(tree):
                if isinstance(node, ast.Call):
                    for keyword in node.keywords:
                        if keyword.arg == "args_schema":
                            module = _module_of(root, path)
                            sites.append((module, ast.unparse(keyword.value), _named_models(keyword.value), tree))
    return sites


def _model_named(module: str, name: str, tree: ast.Module) -> object:
    """the class ``name`` of ``module``: a module attribute, or a class a tool factory defines in its own body,
    built here from its definition in the module's namespace."""
    loaded = importlib.import_module(module)
    if hasattr(loaded, name):
        return getattr(loaded, name)
    (definition,) = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef) and node.name == name]
    namespace = dict(vars(loaded))
    exec(compile(ast.Module(body=[definition], type_ignores=[]), module, "exec"), namespace)  # noqa: S102
    return namespace[name]


def _tool_input_models() -> dict[str, type[BaseModel]]:
    """every tool input model the sources name, by ``module:Name``."""
    models: dict[str, type[BaseModel]] = {}
    for module, expression, names, tree in _schema_sites():
        if names is None:
            assert (module, expression) in _NOT_A_MODEL_HERE, (
                f"{module}: args_schema={expression} names no model this test can find; name the model there, "
                "or say in _NOT_A_MODEL_HERE why it is not one"
            )
            continue
        for name in names:
            model = _model_named(module, name, tree)
            assert isinstance(model, type) and issubclass(model, BaseModel), f"{module}.{name} is not a pydantic model"
            models[f"{module}:{name}"] = model
    return models


def _admits_the_empty_call(model: type[BaseModel]) -> bool:
    """whether ``model`` validates a call giving no argument."""
    try:
        model.model_validate({})
    except ValidationError:
        return False
    return True


def test_the_walk_finds_the_tool_input_models() -> None:
    """Flips if the walk stops finding tools' input models: the rule below would then hold over nothing."""
    models = _tool_input_models()
    assert len(models) >= 40, sorted(models)
    for known in (
        "threetears.agent.tools.todo:UpdateTodoInput",
        "threetears.agent.wake.tools.schedule_tools:WakeFiresInput",
        "threetears.agent.skills.tools:ToolSkillCreateInput",
        "threetears.agent.skills.tools:SkillCreateInput",
    ):
        assert known in models, known


def test_a_tool_input_admits_the_empty_call_only_when_its_tool_answers_it() -> None:
    """Flips if a tool's input model validates the call giving no argument while its tool refuses that call (put the
    rule in the model, naming the fields to give), or if a model listed as answering it no longer admits it."""
    models = _tool_input_models()
    admitted = {name for name, model in models.items() if _admits_the_empty_call(model)}
    unlisted = sorted(admitted - set(_EMPTY_CALL_IS_A_CALL))
    assert not unlisted, (
        f"these tool inputs admit the empty call: {unlisted}. If the tool refuses it, refuse it in the model with a "
        "model_validator naming the fields to give; if the tool answers it, add it to _EMPTY_CALL_IS_A_CALL"
    )
    stale = sorted(set(_EMPTY_CALL_IS_A_CALL) - admitted)
    assert not stale, f"listed as answering the empty call, but not found or refusing it: {stale}"


def test_every_listed_exception_is_still_an_args_schema_site() -> None:
    """Flips if an entry of _NOT_A_MODEL_HERE names a site the sources no longer have."""
    sites = {(module, expression) for module, expression, names, _tree in _schema_sites() if names is None}
    assert not set(_NOT_A_MODEL_HERE) - sites, sorted(set(_NOT_A_MODEL_HERE) - sites)


@pytest.mark.parametrize(
    ("source", "expected"),
    [
        ("tool('x', args_schema=Model)", ["Model"]),
        ("StructuredTool.from_function(f, args_schema=A if offered else B)", ["A", "B"]),
        ("tool('x', args_schema=build(allowed))", None),
    ],
)
def test_the_walk_reads_each_spelling_of_a_schema(source: str, expected: list[str] | None) -> None:
    """Flips if the walk misreads a name, a choice between two, or a call it cannot resolve."""
    call = ast.parse(source, mode="eval").body
    assert isinstance(call, ast.Call)
    (keyword,) = [k for k in call.keywords if k.arg == "args_schema"]
    assert _named_models(keyword.value) == expected


# ---------------------------------------------------------------------------
# TearsTools: a hand-written JSON schema, and the argument rules TearsTool.run holds
# ---------------------------------------------------------------------------

#: every TearsTool whose schema requires nothing and declares no at-least-one rule, and what it does with no argument
_TEARS_EMPTY_CALL_IS_A_CALL: dict[str, str] = {
    "threetears.agent.tools.builtin.current_date:CurrentDateTool": "says today's date in the person's zone",
    "threetears.agent.tools.builtin.date_math:DateMathTool": "says today's weekday, day of the year and ISO week",
    "threetears.agent.workspace.tools.fs_list:FsListTool": "lists every file of the pinned workspace",
    "threetears.agent.workspace.tools.workspace_current:WorkspaceCurrentTool": "says which workspace is pinned",
    "threetears.agent.workspace.tools.workspace_flush:WorkspaceFlushTool": "flushes the pinned workspace",
    "threetears.agent.workspace.tools.workspace_history:WorkspaceHistoryTool": "lists the pinned workspace's history",
    "threetears.agent.workspace.tools.workspace_list:WorkspaceListTool": "lists the agent's workspaces",
    "threetears.agent.workspace.tools.workspace_refresh:WorkspaceRefreshTool": "refreshes the pinned workspace",
    "threetears.agent.workspace.tools.workspace_reset:WorkspaceResetTool": "resets the pinned workspace",
}

#: every TearsTool whose schema is built from what its host wires in, so no schema can be read here, and why
_SCHEMA_NEEDS_ITS_HOST: dict[str, str] = {
    "threetears.agent.tools.background_operation:OperationStatusTool": "named and described by the host's operation",
    "threetears.agent.tools.background_operation:RequestOperationTool": "named and described by the host's operation",
    "threetears.agent.tools.background_operation:StartOperationTool": "named and described by the host's operation",
    "threetears.agent.tools.background_operation:_OperationTool": "the base the three operation tools share",
    "threetears.agent.tools.builtin.analyze_media:AnalyzeMediaTool": "its schema lists the analyzers the host wires in",
    "threetears.agent.tools.builtin.http_api_tool:HttpApiTool": "its schema is the host's API descriptor",
    "threetears.scrape.tool:ScrapeTool": "its schema carries the host's default timeout",
}


def _source_modules() -> list[str]:
    """every source module that defines a class, by dotted name."""
    modules: list[str] = []
    for root in _source_roots():
        for path in sorted(root.rglob("*.py")):
            text = path.read_text(encoding="utf-8")
            if "class " in text and "Tool" in text:
                modules.append(_module_of(root, path))
    return modules


def _subclasses(cls: type) -> list[type]:
    """every subclass of ``cls``, at any depth."""
    found: list[type] = []
    sub: type
    for sub in cls.__subclasses__():
        found.extend([sub, *_subclasses(sub)])
    return found


def _tears_tools() -> dict[str, type[TearsTool]]:
    """every concrete TearsTool subclass the sources define, by ``module:Name``."""
    modules = _source_modules()
    for module in modules:
        importlib.import_module(module)
    sources = set(modules)
    return {
        f"{cls.__module__}:{cls.__qualname__}": cls
        for cls in _subclasses(TearsTool)
        if issubclass(cls, TearsTool) and cls.__module__ in sources and not inspect.isabstract(cls)
    }


def _schema_of(cls: type[TearsTool]) -> dict[str, object] | None:
    """the JSON schema a tool advertises, read from a tool built with no argument or not built at all; None when
    neither can read it."""
    for build in (cls, lambda: cls.__new__(cls)):
        try:
            return dict(build().mcp_schema().input_schema)
        except TypeError, AttributeError, KeyError, ValueError:
            continue
    return None


def test_the_walk_finds_the_tears_tools() -> None:
    """Flips if the walk stops finding TearsTools: the rules below would then hold over nothing."""
    tools = _tears_tools()
    assert len(tools) >= 35, sorted(tools)
    for known in (
        "threetears.agent.tools.builtin.date_math:DateMathTool",
        "threetears.agent.tools.builtin.timezone_converter:TimezoneConverterTool",
        "threetears.agent.tools.builtin.unit_converter:UnitConverterTool",
        "threetears.agent.tools.report:ReportTool",
        "threetears.agent.workspace.tools.workspace_create:WorkspaceCreateTool",
    ):
        assert known in tools, known
        assert tools[known].argument_rules, f"{known} declares no argument rule"


def test_every_argument_rule_is_said_in_the_schema_it_holds() -> None:
    """Flips if a TearsTool's rule names an argument its schema lacks, or the description of an argument the rule is
    on does not say the rule: the model would read a call as valid that run refuses."""
    unsaid: list[str] = []
    for name, cls in sorted(_tears_tools().items()):
        if not cls.argument_rules:
            continue
        schema = _schema_of(cls)
        assert schema is not None, f"{name} declares argument rules but its schema cannot be read here"
        properties = schema.get("properties")
        assert isinstance(properties, dict), name
        for rule in cls.argument_rules:
            missing = [field for field in rule.fields if field not in properties]
            assert not missing, f"{name}: the rule {rule.sentence!r} names {missing}, which its schema lacks"
            for field in rule.described_on():
                if rule.sentence not in str(properties[field].get("description") or ""):
                    unsaid.append(f"{name}.{field}: {rule.sentence!r}")
    assert not unsaid, (
        f"these descriptions do not say their rule: {unsaid}. Pass the schema through with_argument_rules in mcp_schema"
    )


def test_a_tears_tool_admits_the_empty_call_only_when_it_answers_it() -> None:
    """Flips if a TearsTool's schema requires nothing and no at-least-one rule refuses the empty call while the tool
    is not listed as answering it, or if a listed tool or host-built schema is stale."""
    tools = _tears_tools()
    admitted: set[str] = set()
    unread: set[str] = set()
    for name, cls in tools.items():
        schema = _schema_of(cls)
        if schema is None:
            unread.add(name)
            continue
        refuses_it = any(rule.kind == "at_least_one" for rule in cls.argument_rules)
        if not schema.get("required") and not refuses_it:
            admitted.add(name)
    unlisted = sorted(admitted - set(_TEARS_EMPTY_CALL_IS_A_CALL))
    assert not unlisted, (
        f"these TearsTools admit the empty call: {unlisted}. If the tool refuses it, declare the rule in "
        "argument_rules (at_least_one_of naming the arguments to give); if it answers it, add it to "
        "_TEARS_EMPTY_CALL_IS_A_CALL"
    )
    assert not set(_TEARS_EMPTY_CALL_IS_A_CALL) - admitted, sorted(set(_TEARS_EMPTY_CALL_IS_A_CALL) - admitted)
    assert unread == set(_SCHEMA_NEEDS_ITS_HOST), (
        f"schemas this test cannot read: {sorted(unread)}; listed as needing their host: {sorted(_SCHEMA_NEEDS_ITS_HOST)}"
    )
