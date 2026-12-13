"""find the tests that assert a speed budget or a speed ratio on a real clock, by reading their source.

The timing suite's runtime gate (tests/timing_suite.py) refuses a test that uses the repo's timing helpers
(``HostTicker``, ``best_seconds()`` and the rest). A test that times itself with a bare ``time.perf_counter()`` or
``time.monotonic()`` never touches one, so the same flake got in by that door (#1488: ``large < 2 * small`` on two
sub-millisecond medians). This reads the test, and finds the two shapes that fail by host and not by code:

* a ratio: a measured time held under a multiple of another measured time (``large < 2 * small``,
  ``arrow_cpu < rows_cpu / 10``);
* a budget under a second: a measured time held under a number below 1 s (``best < 2e-06``, ``took < 0.5``), the
  number resolved from the module's constants where it names one.

A seconds-scale cap is left alone (``time.monotonic() - started < 2.0`` on a timeout path says it finished well before
a hang: a loaded host misses it by seconds, never by a fraction), as is a lower bound (``elapsed >= 0.4``) and a poll
loop's deadline.
"""

from __future__ import annotations

import ast
import operator
from collections.abc import Callable
from pathlib import Path

#: the clock functions a test times itself with, bare or as ``time.<name>``
_CLOCKS = frozenset(
    {
        "perf_counter",
        "perf_counter_ns",
        "monotonic",
        "monotonic_ns",
        "process_time",
        "process_time_ns",
        "thread_time",
        "thread_time_ns",
        "time",
    }
)

#: the repo's own timers, whose results are times too
_TIMERS = frozenset({"best_seconds", "best_cpu_seconds", "best_tree_cpu_interleaved", "best_seconds_interleaved"})

#: a budget under this many seconds is a speed budget; at or above it, a hang cap
SUB_SECOND = 1.0

_FOLDS: dict[type[ast.operator], Callable[[float, float], float]] = {
    ast.Add: operator.add,
    ast.Sub: operator.sub,
    ast.Mult: operator.mul,
    ast.Div: operator.truediv,
    ast.Pow: operator.pow,
}

_ORDERS = (ast.Lt, ast.LtE, ast.Gt, ast.GtE)


def _is_clock_call(node: ast.AST) -> bool:
    """whether ``node`` reads a clock: ``time.monotonic()``, a bare ``monotonic()``, ``loop.time()``, a repo timer."""
    if not isinstance(node, ast.Call):
        return False
    function = node.func
    if isinstance(function, ast.Name):
        return function.id in (_CLOCKS - {"time"}) | _TIMERS
    if not isinstance(function, ast.Attribute):
        return False
    receiver = function.value
    if isinstance(receiver, ast.Name) and receiver.id == "time" and function.attr in _CLOCKS:
        return True
    if function.attr == "time" and not node.args:
        if isinstance(receiver, ast.Call):
            return _called_name(receiver) in ("get_running_loop", "get_event_loop")
        named = receiver.id if isinstance(receiver, ast.Name) else getattr(receiver, "attr", "")
        return "loop" in named.lower()
    return function.attr in _TIMERS


def _called_name(node: ast.Call) -> str:
    """the name a call goes by: ``f`` for ``f()``, ``f`` for ``x.f()``."""
    function = node.func
    return function.attr if isinstance(function, ast.Attribute) else getattr(function, "id", "")


def _own_nodes(function: ast.AST) -> list[ast.AST]:
    """the nodes of a function's own body, not those of a function or lambda defined inside it."""
    found: list[ast.AST] = []
    pending = list(ast.iter_child_nodes(function))
    while pending:
        node = pending.pop()
        found.append(node)
        if not isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef | ast.Lambda):
            pending.extend(ast.iter_child_nodes(node))
    return found


class _Module:
    """what a test module's source says about its numbers and clocks: its constants, and the functions that return a
    time."""

    def __init__(self, tree: ast.Module) -> None:
        self.constants: dict[str, float] = {}
        for statement in tree.body:
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                target, value = statement.targets[0], statement.value
            elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                target, value = statement.target, statement.value
            else:
                continue
            folded = self.fold(value)
            if isinstance(target, ast.Name) and folded is not None:
                self.constants[target.id] = folded
        # a function that reads a clock in its own body (a function inside it counted apart) hands back times
        self.timers: set[str] = set()
        for node in ast.walk(tree):
            if isinstance(node, ast.FunctionDef | ast.AsyncFunctionDef):
                if any(_is_clock_call(inner) for inner in _own_nodes(node)):
                    self.timers.add(node.name)

    def fold(self, node: ast.AST) -> float | None:
        """the number ``node`` is, from literals and this module's constants; None when it is anything else."""
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.Name):
            return self.constants.get(node.id)
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            inner = self.fold(node.operand)
            return None if inner is None else -inner
        if isinstance(node, ast.BinOp) and type(node.op) in _FOLDS:
            left, right = self.fold(node.left), self.fold(node.right)
            if left is None or right is None:
                return None
            try:
                return float(_FOLDS[type(node.op)](left, right))
            except ArithmeticError, ValueError:
                return None
        return None

    def scale(self, value: ast.AST) -> float:
        """seconds per unit of what ``value`` computes: 1e-3 where it multiplies by 1,000 (milliseconds)."""
        scale = 1.0
        for node in ast.walk(value):
            if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Mult):
                for side in (node.left, node.right):
                    factor = self.fold(side)
                    if factor is not None and factor >= 1000:
                        scale /= factor
        return scale


class _Test:
    """one test function: which of its names hold a time, found by following what each is assigned from."""

    def __init__(self, node: ast.FunctionDef | ast.AsyncFunctionDef, module: _Module) -> None:
        self.module = module
        self.node = node
        #: each name holding a time, with the seconds one unit of it is
        self.clocked: dict[str, float] = {}
        assignments: list[tuple[list[str], ast.AST]] = []
        for inner in ast.walk(node):
            targets: list[ast.AST] = []
            value: ast.AST | None = None
            if isinstance(inner, ast.Assign):
                targets, value = list(inner.targets), inner.value
            elif isinstance(inner, ast.AnnAssign | ast.AugAssign):
                targets, value = [inner.target], inner.value
            elif isinstance(inner, ast.NamedExpr):
                targets, value = [inner.target], inner.value
            if value is not None:
                names = [name.id for target in targets for name in ast.walk(target) if isinstance(name, ast.Name)]
                assignments.append((names, value))
        changed = True
        while changed:
            changed = False
            for names, value in assignments:
                if self.holds_time(value):
                    for name in names:
                        if name not in self.clocked:
                            self.clocked[name] = module.scale(value)
                            changed = True

    def holds_time(self, node: ast.AST) -> bool:
        """whether ``node`` is, or is made from, a time read off a clock."""
        for inner in ast.walk(node):
            if _is_clock_call(inner):
                return True
            if isinstance(inner, ast.Call) and _called_name(inner) in self.module.timers:
                return True
            if isinstance(inner, ast.Name) and inner.id in self.clocked:
                return True
        return False

    def seconds_per_unit(self, node: ast.AST) -> float:
        """seconds one unit of the time ``node`` holds is (a name held in milliseconds is 1e-3)."""
        scales = [self.clocked[n.id] for n in ast.walk(node) if isinstance(n, ast.Name) and n.id in self.clocked]
        return min(scales) if scales else 1.0

    def multiplies_a_time(self, node: ast.AST) -> bool:
        """whether ``node`` multiplies or divides a time: ``2 * small``, ``rows_cpu / 10``, ``max(1.0, 5 * best)``."""
        return any(
            isinstance(inner, ast.BinOp)
            and isinstance(inner.op, ast.Mult | ast.Div)
            and (self.holds_time(inner.left) or self.holds_time(inner.right))
            for inner in ast.walk(node)
        )

    def findings(self) -> list[str]:
        """each comparison in the test that holds a measured time under a ratio or a sub-second budget."""
        found: list[str] = []
        for node in ast.walk(self.node):
            if not isinstance(node, ast.Compare):
                continue
            sides = [node.left, *node.comparators]
            for left, op, right in zip(sides, node.ops, sides[1:], strict=False):
                if not isinstance(op, _ORDERS):
                    continue
                lesser, greater = (left, right) if isinstance(op, ast.Lt | ast.LtE) else (right, left)
                if not self.holds_time(lesser):
                    continue
                limit = self.module.fold(greater)
                if limit is not None:
                    if limit * self.seconds_per_unit(lesser) < SUB_SECOND:
                        found.append(f"line {node.lineno}: a measured time held under a sub-second budget")
                elif self.multiplies_a_time(greater):
                    found.append(f"line {node.lineno}: a measured time held under a multiple of another")
        return found


def _marked(nodes: list[ast.expr]) -> bool:
    """whether any of ``nodes`` (decorators, or a module's ``pytestmark``) names ``loop_timing``."""
    return any(
        isinstance(name, ast.Attribute) and name.attr == "loop_timing" for node in nodes for name in ast.walk(node)
    )


def speed_budgets(source: str) -> dict[str, list[str]]:
    """each test in ``source`` not marked ``loop_timing`` that asserts a speed ratio or a sub-second budget on a clock,
    with where.

    :param source: a test module's text
    :ptype source: str
    :return: the test's name (``Class.name`` inside a class) to what it asserts, for each test that asserts one
    :rtype: dict[str, list[str]]
    """
    tree = ast.parse(source)
    module = _Module(tree)
    flagged: dict[str, list[str]] = {}

    def visit(body: list[ast.stmt], prefix: str, apart: bool) -> None:
        for statement in body:
            if isinstance(statement, ast.ClassDef):
                visit(statement.body, f"{prefix}{statement.name}.", apart or _marked(statement.decorator_list))
            elif isinstance(statement, ast.FunctionDef | ast.AsyncFunctionDef) and statement.name.startswith("test"):
                if apart or _marked(statement.decorator_list):
                    continue
                found = _Test(statement, module).findings()
                if found:
                    flagged[f"{prefix}{statement.name}"] = found

    module_marks = [
        statement.value
        for statement in tree.body
        if isinstance(statement, ast.Assign | ast.AnnAssign)
        and any(isinstance(name, ast.Name) and name.id == "pytestmark" for name in ast.walk(statement))
        and statement.value is not None
    ]
    visit(tree.body, "", _marked(module_marks))
    return flagged


def speed_budgets_in(path: Path) -> dict[str, list[str]]:
    """:func:`speed_budgets` over a file; a file that does not parse names no test.

    :param path: the test module
    :ptype path: Path
    :return: as :func:`speed_budgets`
    :rtype: dict[str, list[str]]
    """
    try:
        return speed_budgets(path.read_text())
    except SyntaxError, UnicodeDecodeError:
        return {}
