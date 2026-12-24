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

**What it cannot see.** A refused combination that is not the empty call (two fields that exclude each other, one
field that needs another): each such rule is held by its own model's tests. A ``TearsTool``'s hand-written JSON
schema, which no validator reads.
"""

from __future__ import annotations

import ast
import importlib
from pathlib import Path

import pytest
from pydantic import BaseModel, ValidationError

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
