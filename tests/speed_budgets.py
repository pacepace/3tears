"""find the tests that assert a speed budget or a speed ratio on a real clock, by reading their source.

The timing suite's runtime gate (tests/timing_suite.py) refuses a test that uses the repo's timing helpers
(``HostTicker``, ``best_seconds()`` and the rest). A test that times itself with a bare ``time.perf_counter()`` or
``time.monotonic()`` never touches one, so the same flake got in by that door (#1488: ``large < 2 * small`` on two
sub-millisecond medians). This reads the test, and finds the shapes that fail by host and not by code, each in an
``assert`` and held *under* something (an upper bound on a measured time):

* a ratio: a measured time under a multiple of another measured time (``large < 2 * small``,
  ``arrow_cpu < rows_cpu / 10``), or a quotient of two measured times under anything (``large / small < 2``, also
  through an assigned name);
* a budget under a second: a measured time under a number below 1 s (``best < 2e-06``, ``took < 0.5``), the number
  resolved from the module's constants, a class's constants (``Pod.delay * 2``) and the test's own constants
  (``budget = 0.05``), and the time's unit followed (``*_ns`` clocks are nanoseconds, ``elapsed * 1000`` is
  milliseconds, through any number of derived names).

* a budget under the work's own timeout: a measured time under any number (seconds-scale too) smaller than a
  ``timeout`` the test set on the very work it timed (``took < 2.0`` on a span inside ``asyncio.wait_for(..., timeout=
  5.0)``). The timeout already catches a hang, so the tighter bound only says how fast the work was, which a loaded
  host breaks: 2026-12-17, ``took < 2.0`` on a pass that takes 1.3 s alone took 2.72 s beside a 44 s test on
  brooks-5950x.

A seconds-scale cap is otherwise left alone (``time.monotonic() - started < 2.0`` on a timeout path with no tighter
timeout of its own says it finished well before a hang), as is a lower bound (``elapsed >= 0.4``), a poll
loop's deadline (a ``while`` or ``if`` condition is never judged: only an ``assert``), and a name that holds no time (an
error rate under 0.01), and a loop clock in a test run ``in_virtual_time`` (its ``loop.time()`` is scripted: a wall clock
there is still read as one).

A name holds a time when it is assigned from a clock, from a function that *returns* one (a helper that merely reads a
clock to stamp something does not), or from a value made of one by arithmetic, ``min``/``max``/``sum`` and the like.

Known limits, each left as it is: a budget asserted inside a helper the test calls is not seen; a test inherited from a
base class in another module, or imported into the test module, is not read (the module collecting it is); a test
marked ``loop_timing`` for one of its parameters counts as marked for all of them; a bare ordering of two timings
(``cached < uncached``) has no constant and no multiple, so it is not flagged.
"""

from __future__ import annotations

import ast
import math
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

#: calls whose result is a time when an argument is one
_PASSES = frozenset(
    {"min", "max", "sum", "abs", "float", "int", "round", "sorted", "median", "mean", "fmean", "list", "tuple", "set"}
)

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


def _is_clock_call(node: ast.AST, virtual: bool = False) -> bool:
    """whether ``node`` reads a clock: ``time.monotonic()``, a bare ``monotonic()``, ``loop.time()``, a repo timer;
    ``loop.time()`` not when ``virtual`` (the test runs ``in_virtual_time``, whose loop clock is scripted)."""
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
        if virtual:
            return False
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


def _is_unit_factor(number: float) -> bool:
    """whether ``number`` converts a unit of time: 1e3, 1e6, 1e9 (a count like 50 or 50,000 does not)."""
    return number >= 1000 and 10 ** round(math.log10(number)) == number


class _Module:
    """what a test module's source says about its numbers and clocks: its constants (and its classes'), and the
    functions that return a time."""

    def __init__(self, tree: ast.Module) -> None:
        self.constants: dict[str, float] = {}
        self._constants_of(tree.body, "")
        for statement in tree.body:
            if isinstance(statement, ast.ClassDef):
                self._constants_of(statement.body, f"{statement.name}.")
        # a function that returns a time (not one that merely reads a clock) hands back times: until none is new
        self.timers: set[str] = set()
        functions = [n for n in ast.walk(tree) if isinstance(n, ast.FunctionDef | ast.AsyncFunctionDef)]
        changed = True
        while changed:
            changed = False
            for function in functions:
                if function.name in self.timers:
                    continue
                scope = _Scope(function, self)
                if any(
                    isinstance(node, ast.Return) and node.value is not None and scope.carries(node.value)
                    for node in _own_nodes(function)
                ):
                    self.timers.add(function.name)
                    changed = True

    def _constants_of(self, body: list[ast.stmt], prefix: str) -> None:
        """the numeric constants a body's plain assignments make, each under ``prefix`` and its name."""
        for statement in body:
            if isinstance(statement, ast.Assign) and len(statement.targets) == 1:
                target, value = statement.targets[0], statement.value
            elif isinstance(statement, ast.AnnAssign) and statement.value is not None:
                target, value = statement.target, statement.value
            else:
                continue
            folded = self.fold(value)
            if isinstance(target, ast.Name) and folded is not None:
                self.constants[f"{prefix}{target.id}"] = folded

    def fold(self, node: ast.AST, env: dict[str, float] | None = None) -> float | None:
        """the number ``node`` is, from literals, this module's constants and ``env``; None when it is anything
        else."""
        if isinstance(node, ast.Constant) and isinstance(node.value, int | float) and not isinstance(node.value, bool):
            return float(node.value)
        if isinstance(node, ast.Name):
            return (env or {}).get(node.id, self.constants.get(node.id))
        if isinstance(node, ast.Attribute) and isinstance(node.value, ast.Name):
            return self.constants.get(f"{node.value.id}.{node.attr}")
        if isinstance(node, ast.UnaryOp) and isinstance(node.op, ast.USub):
            inner = self.fold(node.operand, env)
            return None if inner is None else -inner
        if isinstance(node, ast.BinOp) and type(node.op) in _FOLDS:
            left, right = self.fold(node.left, env), self.fold(node.right, env)
            if left is None or right is None:
                return None
            try:
                return float(_FOLDS[type(node.op)](left, right))
            except ArithmeticError, ValueError:
                return None
        return None


class _Scope:
    """one function: which of its names hold a time (and in what unit), a quotient of two, or a constant, found by
    following what each is assigned from."""

    def __init__(self, node: ast.FunctionDef | ast.AsyncFunctionDef, module: _Module) -> None:
        self.module = module
        self.node = node
        #: whether the test runs on a virtual-time loop (``in_virtual_time``): its loop clock measures no host
        self.virtual = any(
            isinstance(name, ast.Name | ast.Attribute)
            and getattr(name, "id", getattr(name, "attr", "")) == "in_virtual_time"
            for decorator in node.decorator_list
            for name in ast.walk(decorator)
        )
        #: each name holding a time, with the seconds one unit of it is
        self.clocked: dict[str, float] = {}
        #: the names holding a quotient of two times
        self.quotients: set[str] = set()
        #: the names the function assigns once, to a number
        self.constants: dict[str, float] = {}
        assignments: list[tuple[list[str], ast.AST]] = []
        counts: dict[str, int] = {}
        #: each name's assignments: the line and the value
        self.assigned: dict[str, list[tuple[int, ast.AST]]] = {}
        for inner in ast.walk(node):
            targets: list[ast.AST] = []
            value: ast.AST | None = None
            if isinstance(inner, ast.Assign):
                targets, value = list(inner.targets), inner.value
            elif isinstance(inner, ast.AnnAssign | ast.AugAssign):
                targets, value = [inner.target], inner.value
            elif isinstance(inner, ast.NamedExpr):
                targets, value = [inner.target], inner.value
            if value is not None and isinstance(inner, ast.stmt | ast.expr):
                names = [name.id for target in targets for name in ast.walk(target) if isinstance(name, ast.Name)]
                assignments.append((names, value))
                for name in names:
                    counts[name] = counts.get(name, 0) + 1
                    self.assigned.setdefault(name, []).append((inner.lineno, value))
        arguments = {argument.arg for argument in ast.walk(node.args) if isinstance(argument, ast.arg)}
        for names, value in assignments:
            number = module.fold(value, self.constants)
            if len(names) == 1 and counts[names[0]] == 1 and names[0] not in arguments and number is not None:
                self.constants[names[0]] = number
        for _ in range(8):
            before = (dict(self.clocked), set(self.quotients))
            for names, value in assignments:
                if self.carries(value):
                    for name in names:
                        self.clocked[name] = self.scale_of(value)
                if self.is_quotient(value):
                    self.quotients.update(names)
            if (self.clocked, self.quotients) == before:
                break

    def carries(self, node: ast.AST) -> bool:
        """whether ``node`` is, or is made by arithmetic or ``min``/``max`` and the like from, a time."""
        if isinstance(node, ast.Name):
            return node.id in self.clocked
        if isinstance(node, ast.Call):
            if _is_clock_call(node, self.virtual) or _called_name(node) in self.module.timers:
                return True
            return _called_name(node) in _PASSES and any(self.carries(argument) for argument in node.args)
        if isinstance(node, ast.BinOp):
            return self.carries(node.left) or self.carries(node.right)
        return any(self.carries(child) for child in self._carried(node))

    @staticmethod
    def _carried(node: ast.AST) -> list[ast.AST]:
        """the parts of ``node`` its value is made of, for the node shapes that pass a time through."""
        if isinstance(node, ast.Await | ast.Starred | ast.NamedExpr | ast.Subscript):
            return [node.value]
        if isinstance(node, ast.UnaryOp):
            return [node.operand]
        if isinstance(node, ast.IfExp):
            return [node.body, node.orelse]
        if isinstance(node, ast.List | ast.Tuple | ast.Set):
            return list(node.elts)
        if isinstance(node, ast.ListComp | ast.SetComp | ast.GeneratorExp):
            return [node.elt]
        return []

    def scale_of(self, node: ast.AST) -> float:
        """the seconds one unit of the time ``node`` holds is: 1e-9 for a ``*_ns`` clock, 1e-3 after ``* 1000``."""
        if isinstance(node, ast.Name):
            return self.clocked.get(node.id, 1.0)
        if isinstance(node, ast.Call):
            if _is_clock_call(node, self.virtual):
                return 1e-9 if _called_name(node).endswith("_ns") else 1.0
            return min((self.scale_of(a) for a in node.args if self.carries(a)), default=1.0)
        if isinstance(node, ast.BinOp):
            if isinstance(node.op, ast.Mult):
                for factor, other in ((node.left, node.right), (node.right, node.left)):
                    number = self.module.fold(factor, self.constants)
                    if number is not None and _is_unit_factor(number) and self.carries(other):
                        return self.scale_of(other) / number
            return min((self.scale_of(s) for s in (node.left, node.right) if self.carries(s)), default=1.0)
        return min((self.scale_of(child) for child in self._carried(node) if self.carries(child)), default=1.0)

    def is_quotient(self, node: ast.AST) -> bool:
        """whether ``node`` divides one measured time by another, directly or through an assigned name."""
        if isinstance(node, ast.Name):
            return node.id in self.quotients
        return (
            isinstance(node, ast.BinOp)
            and isinstance(node.op, ast.Div)
            and self.carries(node.left)
            and self.carries(node.right)
        )

    def multiplies_a_time(self, node: ast.AST) -> bool:
        """whether ``node`` multiplies or divides a time: ``2 * small``, ``rows_cpu / 10``, ``max(1.0, 5 * best)``."""
        return any(
            isinstance(inner, ast.BinOp)
            and isinstance(inner.op, ast.Mult | ast.Div)
            and (self.carries(inner.left) or self.carries(inner.right))
            for inner in ast.walk(node)
        )

    def findings(self) -> list[str]:
        """each comparison in an ``assert`` of the test that holds a measured time under a ratio or a sub-second
        budget."""
        found: list[str] = []
        for statement in ast.walk(self.node):
            if not isinstance(statement, ast.Assert):
                continue
            for node in ast.walk(statement.test):
                if isinstance(node, ast.Compare):
                    found.extend(self._compared(node))
        return found

    def _span_start(self, node: ast.AST, before: int) -> int | None:
        """the first line of the clock reads ``node``'s time is made of, through the names it is assigned to, each
        name by its last assignment before line ``before`` (a name reused for a later span starts that span); None
        when it reads none there."""
        starts: list[int] = []
        seen: set[str] = set()
        pending = [name.id for name in ast.walk(node) if isinstance(name, ast.Name)]
        if any(_is_clock_call(inner, self.virtual) for inner in ast.walk(node)):
            starts.append(before)
        while pending:
            name = pending.pop()
            if name in seen or name not in self.clocked:
                continue
            seen.add(name)
            earlier = [(line, value) for line, value in self.assigned.get(name, []) if line < before]
            if not earlier:
                continue
            line, value = max(earlier, key=lambda assigned: assigned[0])
            if any(_is_clock_call(inner, self.virtual) for inner in ast.walk(value)):
                starts.append(line)
            pending.extend(inner.id for inner in ast.walk(value) if isinstance(inner, ast.Name))
        return min(starts) if starts else None

    def _timeout_over(self, lesser: ast.AST, line: int) -> float:
        """the largest ``timeout`` (in seconds) the test set on the work ``lesser`` timed: a call between the first
        clock read of the time and the assert at ``line`` that takes ``timeout=``, or ``asyncio.wait_for``'s second
        argument or ``asyncio.timeout``'s first; 0 when there is none."""
        start = self._span_start(lesser, line)
        if start is None:
            return 0.0
        found = 0.0
        for inner in _own_nodes(self.node):
            if not isinstance(inner, ast.Call) or not start <= inner.lineno <= line:
                continue
            given = [keyword.value for keyword in inner.keywords if keyword.arg == "timeout"]
            called = _called_name(inner)
            if called == "wait_for" and len(inner.args) > 1:
                given.append(inner.args[1])
            elif called == "timeout" and inner.args:
                given.append(inner.args[0])
            for value in given:
                number = self.module.fold(value, self.constants)
                if number is not None:
                    found = max(found, number)
        return found

    def _compared(self, node: ast.Compare) -> list[str]:
        """what one comparison holds under a bound that a busy host breaks."""
        found: list[str] = []
        sides = [node.left, *node.comparators]
        for left, op, right in zip(sides, node.ops, sides[1:], strict=False):
            if not isinstance(op, _ORDERS):
                continue
            lesser, greater = (left, right) if isinstance(op, ast.Lt | ast.LtE) else (right, left)
            if self.is_quotient(lesser):
                found.append(f"line {node.lineno}: a ratio of two measured times held under a bound")
            elif self.carries(lesser):
                limit = self.module.fold(greater, self.constants)
                if limit is not None:
                    seconds = limit * self.scale_of(lesser)
                    if seconds < SUB_SECOND:
                        found.append(f"line {node.lineno}: a measured time held under a sub-second budget")
                    elif seconds < self._timeout_over(lesser, node.lineno):
                        found.append(
                            f"line {node.lineno}: a measured time held under a budget tighter than the timeout set on"
                            " the work it timed"
                        )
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
                found = _Scope(statement, module).findings()
                if found:
                    flagged[f"{prefix}{statement.name}"] = found

    module_marks = [
        statement.value
        for statement in tree.body
        if isinstance(statement, ast.Assign | ast.AnnAssign)
        and statement.value is not None
        and any(isinstance(name, ast.Name) and name.id == "pytestmark" for name in ast.walk(statement))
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
