"""walker: an object's dict or set state changed in place after ``__init__``.

The ``__init__`` walker (:mod:`.walkers`) asks where state lives (an L1 backend or NATS KV, not a raw dict). This one
asks how it changes: in the trees a repo names (:attr:`DictStateConfig.immutable_roots`), a ``self._x`` that holds a
dict or a set is never changed in place outside ``__init__``. Its owner builds the next value (a
:class:`~types.MappingProxyType`, a ``frozenset``, a tuple) and assigns it whole, so a reader holding the old value (a
status, a coroutine across an await, a thread) never sees it change under it. There is no allowlist: "small, owner-only,
under the lock" is no exception (Pace, 2026-11-23).

An attribute counts as a dict or a set when any method of its class assigns it one: a dict or set display or
comprehension, a ``dict()`` / ``set()`` / ``OrderedDict()`` / ``defaultdict()`` / ``Counter()`` / ``dict.fromkeys()``
call, or an annotation naming one of those (or ``MutableMapping`` / ``MutableSet``). A change in place is, outside
``__init__``:

- ``self._x[k] = v``, ``self._x[k][j] = v``, ``self._x[k] += v``, ``del self._x[k]``;
- ``self._x |= ...`` (every augmented assignment to the attribute itself, which a dict or set does in place);
- a mutating method call on it or on an entry of it: ``self._x.pop(k)``, ``self._x[k].append(v)``, ...;
- the same through a name bound in the method to it or to an entry of it: ``waits = self._x.setdefault(t, {})`` then
  ``waits[f] = w``.

The widened walk (``widened=True``; Pace's ruling of 2026-11-24, opt-in per repo through
:attr:`DictStateConfig.immutable_widened` until each repo's sites are paid) closes four gaps:

- (a) public attributes count too (``self.documents``, not only ``self._documents``);
- (b) lists and deques count too (a list display or comprehension, ``list()`` / ``deque()``, an annotation naming
  ``list`` / ``deque`` / ``MutableSequence`` or a ``typing`` alias), and so do their changes: ``popleft``,
  ``appendleft``, ``extendleft``, ``rotate``, ``sort``, ``reverse``, slice assignment, and ``OrderedDict.move_to_end``;
  and so do the weak containers (``weakref.WeakSet`` / ``WeakValueDictionary`` / ``WeakKeyDictionary``, built or
  annotated), changed in place by this code as a set or a dict is (the GC dropping a dead entry is not this code);
- (c) class-body fields count too: ``x: dict[str, int] = field(default_factory=dict)``, an annotated field with no
  value (a dataclass's), ``ClassVar`` / ``Final`` / ``Optional`` wrappers, and a mutable class attribute (``_seen =
  set()``), changed through ``self`` or ``cls`` outside ``__init__`` / ``__post_init__``; and a change made from
  anywhere else in the same module through another object (``held.order.move_to_end(k)``) to a class-body field or a
  private attribute of a class there;
- (d) module-level state (Pace, decision 46): a module-level name bound to a dict, set, list or deque (assigned one,
  or annotated as one) changed in place from any function or method of the module, directly, through ``global``, or
  through a name bound to it or to an entry of it; reported as ``(module).NAME``. A constant built at import and never
  changed after stays fine.

Every walk, narrow or widened, also closes gap (e): state reached through an object's attribute dict. A value read out
of ``x.__dict__`` or ``vars(x)`` (``x.__dict__.setdefault(k, {})``, ``x.__dict__[k]``, ``x.__dict__.get(k)``,
``vars(x)[k]``, ``vars(x).setdefault(k, [])``; through a name bound to the attribute dict too) is the attribute ``k``
of ``x`` -- an application's ``request.app.state``, a module, any object another coroutine or thread reaches -- and is
refused when it, an entry of it, or a name bound to either is changed in place, in any function: a method, or a
module-level function in a module with no other shared state. Reported as ``(x.__dict__).k``. What stays fine:
reading the attribute dict, building a new value from it (``dict(x.__dict__)``, ``{**vars(x)}``, ``.copy()``), a
local container never read out of one, and setting an attribute through it (``x.__dict__[k] = v``,
``x.__dict__.setdefault(k, v)``, ``vars(x).update(...)``), which replaces the attribute whole as ``setattr`` does.

An ``asyncio.Queue`` (the approved hand-off between coroutines, Pace 2026-11-23) is no container here: ``put_nowait``
/ ``get_nowait`` on one hand an item over, in order, behind whatever bound its owner keeps, so a FIFO hand-off holds
one rather than a deque it pops.

Immutable values (tuple, frozenset, ``MappingProxyType``, ``Mapping`` / ``Sequence`` annotations) never count, and
neither does a function-local container. Nor, in the widened walk, does the state of a call-scoped class (Pace,
2026-11-24: function-local and call-scoped mutation is safe): one whose every instance lives and dies inside one call,
as :mod:`.call_scope` decides across all the walked trees, so no other coroutine or thread can reach it.
"""

from __future__ import annotations

import ast
from dataclasses import dataclass
from pathlib import Path

from threetears.enforcement.common import Violation, iter_python_files, parse_python_file, relative_posix_path
from threetears.enforcement.dict_state_detection.call_scope import call_scoped_classes
from threetears.enforcement.dict_state_detection.config import DictStateAllowlistEntry

__all__ = [
    "find_mutated_state_violations",
    "find_serving_state_violations",
    "find_stale_immutable_debts",
    "is_non_serving",
    "without_call_scoped",
]

_CATEGORY = "dict_state_detection.mutated_in_place"
_STALE_CATEGORY = "dict_state_detection.stale_immutable_debt"

#: the constructors of a dict or set
_CONSTRUCTORS: frozenset[str] = frozenset({"dict", "set", "OrderedDict", "defaultdict", "Counter"})

#: the annotations of a dict or set
_ANNOTATIONS: frozenset[str] = frozenset(
    {"dict", "set", "OrderedDict", "defaultdict", "Counter", "MutableMapping", "MutableSet"}
)

#: the methods that change a dict, a set or a list in place
_MUTATORS: frozenset[str] = frozenset(
    {
        "add",
        "append",
        "clear",
        "difference_update",
        "discard",
        "extend",
        "insert",
        "intersection_update",
        "pop",
        "popitem",
        "remove",
        "setdefault",
        "symmetric_difference_update",
        "update",
        "__setitem__",
        "__delitem__",
    }
)

#: gap (b): the constructors of a list or a deque
_SEQUENCE_CONSTRUCTORS: frozenset[str] = frozenset({"list", "deque"})

#: gap (b): the annotations of a list or a deque, and the ``typing`` aliases of every mutable container
_SEQUENCE_ANNOTATIONS: frozenset[str] = frozenset(
    {"list", "deque", "MutableSequence", "List", "Deque", "Dict", "Set", "DefaultDict"}
)

#: gap (b): the methods that change a list, a deque or an OrderedDict in place
_SEQUENCE_MUTATORS: frozenset[str] = frozenset(
    {"appendleft", "extendleft", "popleft", "rotate", "sort", "reverse", "move_to_end"}
)

#: the weak containers (``weakref.WeakSet`` / ``WeakValueDictionary`` / ``WeakKeyDictionary``): a set or a dict all the
#: same to a reader holding one while another coroutine or thread adds or drops an entry; the GC dropping a dead entry
#: is no change by this code
_WEAK: frozenset[str] = frozenset({"WeakSet", "WeakValueDictionary", "WeakKeyDictionary"})

#: gap (c): annotation wrappers whose first argument is the field's real type
_WRAPPERS: frozenset[str] = frozenset({"ClassVar", "Final", "Optional", "Annotated"})

#: gap (d): the holder a module-level container is reported under (``(module).NAME``): never a class, so never
#: call-scoped
_MODULE_HOLDER = "(module)"

#: the reads that hand back an entry of a dict (bound to a name, a change of the name is a change of the entry)
_ENTRY_READS: frozenset[str] = frozenset({"get", "setdefault"})

#: gap (e): what a name bound to an object's attribute dict itself (``ns = x.__dict__``) is held as among a function's
#: aliases: never state of its own (``ns[k] = v`` sets an attribute whole), only where an attribute is read from
_ATTRIBUTE_DICT = "(attribute dict)"


@dataclass(frozen=True)
class _Rules:
    """what one walk counts: the narrow (enforced) walk, or the widened one of 2026-11-24."""

    widened: bool
    constructors: frozenset[str]
    annotations: frozenset[str]
    mutators: frozenset[str]
    receivers: frozenset[str]
    builders: frozenset[str]


_NARROW = _Rules(
    widened=False,
    constructors=_CONSTRUCTORS,
    annotations=_ANNOTATIONS,
    mutators=_MUTATORS,
    receivers=frozenset({"self"}),
    builders=frozenset({"__init__"}),
)

_WIDE = _Rules(
    widened=True,
    constructors=_CONSTRUCTORS | _SEQUENCE_CONSTRUCTORS | _WEAK,
    annotations=_ANNOTATIONS | _SEQUENCE_ANNOTATIONS | _WEAK,
    mutators=_MUTATORS | _SEQUENCE_MUTATORS,
    receivers=frozenset({"self", "cls"}),
    builders=frozenset({"__init__", "__post_init__"}),
)


@dataclass(frozen=True)
class _Scope:
    """what a change in one function can reach: its class's own attributes, and the module's shared fields.

    :ivar owner: the function's class, or None for a module function
    :ivar own: the attributes of ``owner`` whose change through ``self`` / ``cls`` counts (empty in a builder)
    :ivar shared: gap (c): each class-body field or private attribute of the module, with the classes holding it
    :ivar module: gap (d): the module-level names holding a mutable container that the function reaches (not bound
        locally there)
    """

    owner: str | None
    own: frozenset[str]
    shared: tuple[tuple[str, str], ...]
    module: frozenset[str] = frozenset()


def _receiver_attr(node: ast.expr, rules: _Rules) -> str | None:
    """``x`` of ``self._x`` (widened: of ``self.x`` / ``cls.x`` too); None for anything else.

    :param node: the expression
    :ptype node: ast.expr
    :param rules: the walk
    :ptype rules: _Rules
    :return: the attribute's name
    :rtype: str | None
    """
    if (
        isinstance(node, ast.Attribute)
        and isinstance(node.value, ast.Name)
        and node.value.id in rules.receivers
        and (rules.widened or node.attr.startswith("_"))
    ):
        return node.attr
    return None


def _is_mutable_value(node: ast.expr, rules: _Rules) -> bool:
    """whether ``node`` builds a dict or a set (widened: a list or a deque too).

    :param node: the expression
    :ptype node: ast.expr
    :param rules: the walk
    :ptype rules: _Rules
    :return: whether it does
    :rtype: bool
    """
    if isinstance(node, (ast.Dict, ast.DictComp, ast.Set, ast.SetComp)):
        return True
    if rules.widened and isinstance(node, (ast.List, ast.ListComp)):
        return True
    if isinstance(node, ast.Call):
        func = node.func
        if isinstance(func, ast.Name) and func.id in rules.constructors:
            return True
        if isinstance(func, ast.Attribute) and isinstance(func.value, ast.Name) and func.value.id == "dict":
            return True
        if rules.widened:
            if isinstance(func, ast.Attribute) and func.attr in rules.constructors:
                return True
            if isinstance(func, ast.Name) and func.id == "field":
                return any(
                    keyword.arg == "default_factory" and _is_factory(keyword.value, rules) for keyword in node.keywords
                )
    if isinstance(node, ast.BoolOp):
        return any(_is_mutable_value(value, rules) for value in node.values)
    if rules.widened and isinstance(node, ast.IfExp):
        return _is_mutable_value(node.body, rules) or _is_mutable_value(node.orelse, rules)
    return False


def _is_factory(node: ast.expr, rules: _Rules) -> bool:
    """whether a ``default_factory`` builds a mutable container (``dict``, ``deque``, ``lambda: {...}``).

    :param node: the factory
    :ptype node: ast.expr
    :param rules: the walk
    :ptype rules: _Rules
    :return: whether it does
    :rtype: bool
    """
    if isinstance(node, ast.Name):
        return node.id in rules.constructors
    if isinstance(node, ast.Attribute):
        return node.attr in rules.constructors
    if isinstance(node, ast.Lambda):
        return _is_mutable_value(node.body, rules)
    return False


def _is_mutable_annotation(node: ast.expr, rules: _Rules) -> bool:
    """whether an annotation names a dict or a set (``dict[str, int]``, ``set[str] | None``, ...).

    :param node: the annotation
    :ptype node: ast.expr
    :param rules: the walk
    :ptype rules: _Rules
    :return: whether it does
    :rtype: bool
    """
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.BitOr):
        return _is_mutable_annotation(node.left, rules) or _is_mutable_annotation(node.right, rules)
    if rules.widened and isinstance(node, ast.Constant) and isinstance(node.value, str):
        try:
            parsed = ast.parse(node.value, mode="eval").body
        except SyntaxError:
            return False
        return _is_mutable_annotation(parsed, rules)
    if isinstance(node, ast.Subscript):
        wrapper = node.value
        wrapper_name = wrapper.id if isinstance(wrapper, ast.Name) else getattr(wrapper, "attr", None)
        if rules.widened and wrapper_name in _WRAPPERS:
            inner = node.slice
            if isinstance(inner, ast.Tuple) and inner.elts:
                inner = inner.elts[0]
            return _is_mutable_annotation(inner, rules)
        node = node.value
    if isinstance(node, ast.Name):
        return node.id in rules.annotations
    if isinstance(node, ast.Attribute):
        return node.attr in rules.annotations
    return False


def _methods(cls: ast.ClassDef) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    return [child for child in cls.body if isinstance(child, (ast.FunctionDef, ast.AsyncFunctionDef))]


def _mutable_attrs(cls: ast.ClassDef, rules: _Rules) -> frozenset[str]:
    """the attributes any method of ``cls`` assigns a dict or a set (widened: a list or a deque too).

    :param cls: the class
    :ptype cls: ast.ClassDef
    :param rules: the walk
    :ptype rules: _Rules
    :return: their names
    :rtype: frozenset[str]
    """
    found: set[str] = set()
    for method in _methods(cls):
        for stmt in ast.walk(method):
            if isinstance(stmt, ast.AnnAssign):
                name = _receiver_attr(stmt.target, rules)
                if name is not None and (
                    _is_mutable_annotation(stmt.annotation, rules)
                    or (stmt.value is not None and _is_mutable_value(stmt.value, rules))
                ):
                    found.add(name)
            elif isinstance(stmt, ast.Assign) and _is_mutable_value(stmt.value, rules):
                for target in stmt.targets:
                    name = _receiver_attr(target, rules)
                    if name is not None:
                        found.add(name)
    return frozenset(found)


def _class_fields(cls: ast.ClassDef, rules: _Rules) -> frozenset[str]:
    """gap (c): the class-body fields of ``cls`` holding a mutable container (annotated as one, or assigned one).

    :param cls: the class
    :ptype cls: ast.ClassDef
    :param rules: the walk
    :ptype rules: _Rules
    :return: their names
    :rtype: frozenset[str]
    """
    found: set[str] = set()
    for stmt in cls.body:
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if _is_mutable_annotation(stmt.annotation, rules) or (
                stmt.value is not None and _is_mutable_value(stmt.value, rules)
            ):
                found.add(stmt.target.id)
        elif isinstance(stmt, ast.Assign) and _is_mutable_value(stmt.value, rules):
            found.update(target.id for target in stmt.targets if isinstance(target, ast.Name))
    return frozenset(found)


def _attribute_dict(node: ast.expr, aliases: dict[str, str]) -> str | None:
    """gap (e): the object whose attribute dict ``node`` is (``x`` of ``x.__dict__`` / ``vars(x)``, or of a name bound
    to one), as source text; None for anything else.

    :param node: the expression
    :ptype node: ast.expr
    :param aliases: the function's names bound to state or to an attribute dict
    :ptype aliases: dict[str, str]
    :return: the object's source text
    :rtype: str | None
    """
    found: str | None = None
    if isinstance(node, ast.Attribute) and node.attr == "__dict__":
        found = ast.unparse(node.value)
    elif (
        isinstance(node, ast.Call)
        and isinstance(node.func, ast.Name)
        and node.func.id == "vars"
        and len(node.args) == 1
        and not node.keywords
    ):
        found = ast.unparse(node.args[0])
    elif isinstance(node, ast.Name) and aliases.get(node.id, "").startswith(f"{_ATTRIBUTE_DICT}:"):
        found = aliases[node.id].removeprefix(f"{_ATTRIBUTE_DICT}:")
    return found


def _attribute_read(node: ast.expr, aliases: dict[str, str]) -> str | None:
    """gap (e): the attribute ``node`` reads out of an object's attribute dict, or of an entry of it, as
    ``(x.__dict__).k``: ``x.__dict__[k]``, ``x.__dict__.get(k)``, ``x.__dict__.setdefault(k, ...)`` (``vars(x)`` the
    same), and ``...[j]`` beneath one. None for anything else, the attribute dict itself among them.

    :param node: the expression
    :ptype node: ast.expr
    :param aliases: the function's names bound to state or to an attribute dict
    :ptype aliases: dict[str, str]
    :return: the attribute, or None
    :rtype: str | None
    """
    found: str | None = None
    current: ast.expr | None = node
    while found is None and current is not None:
        holder: str | None = None
        key: ast.expr | None = None
        if isinstance(current, ast.Subscript):
            holder, key = _attribute_dict(current.value, aliases), current.slice
        elif (
            isinstance(current, ast.Call)
            and isinstance(current.func, ast.Attribute)
            and current.func.attr in _ENTRY_READS
            and current.args
        ):
            holder, key = _attribute_dict(current.func.value, aliases), current.args[0]
        if holder is not None and key is not None:
            name = key.value if isinstance(key, ast.Constant) and isinstance(key.value, str) else ast.unparse(key)
            found = f"({holder}.__dict__).{name}"
        # an entry beneath an attribute read is the attribute changed: walk out through the subscripts
        current = current.value if isinstance(current, ast.Subscript) else None
    return found


def _reached(node: ast.expr, scope: _Scope, aliases: dict[str, str], rules: _Rules) -> str | None:
    """the state ``node`` is, or is an entry of (through subscripts, or a name bound to either), as ``Class.attr``.

    :param node: the expression
    :ptype node: ast.expr
    :param scope: what the function can reach
    :ptype scope: _Scope
    :param aliases: the function's names bound to state, onto its ``Class.attr``
    :ptype aliases: dict[str, str]
    :param rules: the walk
    :ptype rules: _Rules
    :return: the state's ``Class.attr``, or None
    :rtype: str | None
    """
    found = _attribute_read(node, aliases)
    while isinstance(node, ast.Subscript):
        node = node.value
    if found is None and isinstance(node, ast.Name):
        if node.id in aliases and not aliases[node.id].startswith(_ATTRIBUTE_DICT):
            found = aliases[node.id]
        elif node.id in scope.module:
            found = f"{_MODULE_HOLDER}.{node.id}"
    elif found is None and isinstance(node, ast.Attribute):
        if isinstance(node.value, ast.Name) and node.value.id in rules.receivers:
            name = _receiver_attr(node, rules)
            found = f"{scope.owner}.{name}" if name is not None and name in scope.own else None
        else:
            found = next((f"{holders}.{attr}" for attr, holders in scope.shared if attr == node.attr), None)
    return found


def _entry_of(node: ast.expr, scope: _Scope, aliases: dict[str, str], rules: _Rules) -> str | None:
    """the state ``node`` hands back (itself, an entry by subscript or by ``.get`` / ``.setdefault``).

    :param node: the bound value
    :ptype node: ast.expr
    :param scope: what the function can reach
    :ptype scope: _Scope
    :param aliases: the function's names bound to state, onto its ``Class.attr``
    :ptype aliases: dict[str, str]
    :param rules: the walk
    :ptype rules: _Rules
    :return: the state's ``Class.attr``, or None
    :rtype: str | None
    """
    found: str | None = None
    if isinstance(node, ast.Call) and isinstance(node.func, ast.Attribute) and node.func.attr in _ENTRY_READS:
        found = _reached(node.func.value, scope, aliases, rules)
    if found is None:
        # gap (e): ``x.__dict__.setdefault(k, {})`` is no state's entry, it is the attribute ``k`` itself
        found = _reached(node, scope, aliases, rules)
    return found


def _changed(stmt: ast.AST, scope: _Scope, aliases: dict[str, str], rules: _Rules) -> str | None:
    """the state ``stmt`` changes in place (as ``Class.attr``), or None.

    :param stmt: the node
    :ptype stmt: ast.AST
    :param scope: what the function can reach
    :ptype scope: _Scope
    :param aliases: the function's names bound to state, onto its ``Class.attr``
    :ptype aliases: dict[str, str]
    :param rules: the walk
    :ptype rules: _Rules
    :return: the state's ``Class.attr``, or None
    :rtype: str | None
    """
    if isinstance(stmt, (ast.Assign, ast.Delete)):
        for target in stmt.targets:
            # the container a subscript changes is what it subscripts: ``x.__dict__[k] = v`` sets an attribute
            # whole, ``x.__dict__[k][j] = v`` changes the attribute ``k`` in place (gap (e))
            if isinstance(target, ast.Subscript):
                name = _reached(target.value, scope, aliases, rules)
                if name is not None:
                    return name
    elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Subscript):
        return _reached(stmt.target.value, scope, aliases, rules)
    elif isinstance(stmt, ast.AugAssign):
        # a name bound to an entry is rebound by an augmented assignment (``count += 1``), never changed in place
        target = stmt.target
        if isinstance(target, ast.Subscript):
            return _reached(target.value, scope, aliases, rules)
        if isinstance(target, ast.Attribute):
            return _reached(target, scope, aliases, rules)
        if isinstance(target, ast.Name) and target.id in scope.module and target.id not in aliases:
            # gap (d): ``global X`` then ``X += ...`` changes a module-level container in place
            return f"{_MODULE_HOLDER}.{target.id}"
    elif isinstance(stmt, ast.Call) and isinstance(stmt.func, ast.Attribute) and stmt.func.attr in rules.mutators:
        return _entry_of(stmt.func.value, scope, aliases, rules)
    return None


def _scan_function(
    function: ast.FunctionDef | ast.AsyncFunctionDef,
    scope: _Scope,
    module_path: Path,
    rules: _Rules,
) -> list[Violation]:
    """the changes in place of the state ``scope`` reaches, in one function.

    :param function: the method or module function
    :ptype function: ast.FunctionDef | ast.AsyncFunctionDef
    :param scope: what it can reach
    :ptype scope: _Scope
    :param module_path: the module
    :ptype module_path: Path
    :param rules: the walk
    :ptype rules: _Rules
    :return: the violations, in source order
    :rtype: list[Violation]
    """
    aliases: dict[str, str] = {}
    for stmt in ast.walk(function):
        bound: tuple[ast.Name, ast.expr] | None = None
        if isinstance(stmt, ast.Assign) and len(stmt.targets) == 1 and isinstance(stmt.targets[0], ast.Name):
            bound = (stmt.targets[0], stmt.value)
        elif isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name) and stmt.value is not None:
            # ``locks: dict[...] = x.__dict__.setdefault(k, {})`` binds as a bare assignment does
            bound = (stmt.target, stmt.value)
        if bound is not None:
            holder = _attribute_dict(bound[1], aliases)
            name = _entry_of(bound[1], scope, aliases, rules)
            if holder is not None:
                aliases[bound[0].id] = f"{_ATTRIBUTE_DICT}:{holder}"
            elif name is not None:
                aliases[bound[0].id] = name
    kinds = "dict, set, list or deque" if rules.widened else "dict or set"
    found: list[Violation] = []
    for stmt in ast.walk(function):
        symbol = _changed(stmt, scope, aliases, rules)
        if symbol is None:
            continue
        found.append(
            Violation(
                category=_CATEGORY,
                file=module_path,
                line=getattr(stmt, "lineno", function.lineno),
                symbol=symbol,
                reason=(
                    f"{symbol} holds a {kinds} changed in place in {function.name}(): keep it an "
                    f"immutable value (MappingProxyType, frozenset, tuple; threetears.core.frozen_state) "
                    f"and assign the next one whole"
                ),
            )
        )
    return sorted(found, key=lambda violation: violation.line)


def _module_functions(body: list[ast.stmt]) -> list[ast.FunctionDef | ast.AsyncFunctionDef]:
    """the functions of a module outside every class (under ``if`` / ``try`` / ``with`` too).

    :param body: the statements
    :ptype body: list[ast.stmt]
    :return: the functions
    :rtype: list[ast.FunctionDef | ast.AsyncFunctionDef]
    """
    found: list[ast.FunctionDef | ast.AsyncFunctionDef] = []
    for stmt in body:
        if isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef)):
            found.append(stmt)
        elif not isinstance(stmt, ast.ClassDef):
            for field_name in ("body", "orelse", "finalbody"):
                inner = getattr(stmt, field_name, None)
                if isinstance(inner, list):
                    found.extend(_module_functions([child for child in inner if isinstance(child, ast.stmt)]))
            for handler in getattr(stmt, "handlers", None) or ():
                if isinstance(handler, ast.ExceptHandler):
                    found.extend(_module_functions(handler.body))
    return found


def _module_state(tree: ast.Module, rules: _Rules) -> frozenset[str]:
    """gap (d): the module-level names bound to a mutable container (assigned one, or annotated as one).

    :param tree: the module
    :ptype tree: ast.Module
    :param rules: the walk
    :ptype rules: _Rules
    :return: their names
    :rtype: frozenset[str]
    """
    found: set[str] = set()
    pending = list(tree.body)
    while pending:
        stmt = pending.pop()
        if isinstance(stmt, ast.AnnAssign) and isinstance(stmt.target, ast.Name):
            if _is_mutable_annotation(stmt.annotation, rules) or (
                stmt.value is not None and _is_mutable_value(stmt.value, rules)
            ):
                found.add(stmt.target.id)
        elif isinstance(stmt, ast.Assign) and _is_mutable_value(stmt.value, rules):
            found.update(target.id for target in stmt.targets if isinstance(target, ast.Name))
        elif not isinstance(stmt, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)):
            # under ``if`` / ``try`` / ``with`` at module level, still module state
            for field_name in ("body", "orelse", "finalbody"):
                inner = getattr(stmt, field_name, None)
                if isinstance(inner, list):
                    pending.extend(child for child in inner if isinstance(child, ast.stmt))
            for handler in getattr(stmt, "handlers", None) or ():
                if isinstance(handler, ast.ExceptHandler):
                    pending.extend(handler.body)
    return frozenset(found)


def _locally_bound(function: ast.FunctionDef | ast.AsyncFunctionDef) -> frozenset[str]:
    """the names ``function`` (or a function nested in it) binds as its own locals, so a module-level name of the
    same spelling is not what it changes: parameters, assignment and loop targets, imports, nested definitions; a name
    declared ``global`` is the module's.

    :param function: the function
    :ptype function: ast.FunctionDef | ast.AsyncFunctionDef
    :return: the names
    :rtype: frozenset[str]
    """
    bound: set[str] = set()
    declared: set[str] = set()
    for node in ast.walk(function):
        if isinstance(node, ast.Global):
            declared.update(node.names)
        elif isinstance(node, ast.Name) and not isinstance(node.ctx, ast.Load):
            bound.add(node.id)
        elif isinstance(node, ast.arg):
            bound.add(node.arg)
        elif isinstance(node, (ast.Import, ast.ImportFrom)):
            bound.update((alias.asname or alias.name.split(".")[0]) for alias in node.names)
        elif isinstance(node, (ast.FunctionDef, ast.AsyncFunctionDef, ast.ClassDef)) and node is not function:
            bound.add(node.name)
    return frozenset(bound - declared)


def _scan_module(tree: ast.Module, module_path: Path, rules: _Rules) -> list[Violation]:
    """every change in place in one module.

    :param tree: the module
    :ptype tree: ast.Module
    :param module_path: its path
    :ptype module_path: Path
    :param rules: the walk
    :ptype rules: _Rules
    :return: the violations
    :rtype: list[Violation]
    """
    classes = [node for node in ast.walk(tree) if isinstance(node, ast.ClassDef)]
    own_by_class: list[tuple[ast.ClassDef, frozenset[str]]] = []
    holders: dict[str, set[str]] = {}
    for cls in classes:
        fields = _class_fields(cls, rules) if rules.widened else frozenset()
        attrs = _mutable_attrs(cls, rules) | fields
        own_by_class.append((cls, attrs))
        for attr in attrs:
            if attr in fields or attr.startswith("_"):
                holders.setdefault(attr, set()).add(cls.name)
    shared: tuple[tuple[str, str], ...] = (
        tuple((attr, "/".join(sorted(names))) for attr, names in sorted(holders.items())) if rules.widened else ()
    )
    violations: list[Violation] = []
    for cls, attrs in own_by_class:
        if not attrs and not shared:
            continue
        for method in _methods(cls):
            own = frozenset() if method.name in rules.builders else attrs
            if not own and not shared:
                continue
            violations.extend(_scan_function(method, _Scope(cls.name, own, shared), module_path, rules))
    if shared:
        for function in _module_functions(tree.body):
            violations.extend(_scan_function(function, _Scope(None, frozenset(), shared), module_path, rules))
    units = [*_module_functions(tree.body), *(method for cls in classes for method in _methods(cls))]
    state = _module_state(tree, rules) if rules.widened else frozenset()
    for function in units:
        reached = state - _locally_bound(function)
        # gap (e), in every walk: with nothing else to reach, a function still reaches attribute dicts
        violations.extend(_scan_function(function, _Scope(None, frozenset(), (), module=reached), module_path, rules))
    # a function nested in a class nested in a function is walked from both; each change counts once
    seen: set[tuple[int, str]] = set()
    unique: list[Violation] = []
    for violation in violations:
        key = (violation.line, violation.symbol)
        if key not in seen:
            seen.add(key)
            unique.append(violation)
    return unique


def is_non_serving(path: Path, non_serving: tuple[Path, ...]) -> bool:
    """whether ``path`` lies under (or is) one of the non-serving roots.

    :param path: the module
    :ptype path: Path
    :param non_serving: the non-serving roots (directories or modules)
    :ptype non_serving: tuple[Path, ...]
    :return: whether it does
    :rtype: bool
    """
    resolved = path.resolve()
    return any(resolved == root.resolve() or resolved.is_relative_to(root.resolve()) for root in non_serving)


def find_mutated_state_violations(
    roots: tuple[Path, ...],
    repo_root: Path,
    *,
    widened: bool = False,
    non_serving: tuple[Path, ...] = (),
) -> list[Violation]:
    """every change in place of an object's dict or set state outside ``__init__`` under ``roots``.

    :param roots: the trees (directories or single modules) where state is immutable
    :ptype roots: tuple[Path, ...]
    :param repo_root: the repo's root (kept for parity with the sibling walkers)
    :ptype repo_root: Path
    :param widened: also count public attributes, lists and deques, class-body fields, and changes made through
        another object in the same module, except the state of call-scoped classes (Pace's rulings of 2026-11-24)
    :ptype widened: bool
    :param non_serving: roots that are not serving code (:attr:`DictStateConfig.non_serving_roots`): no site under one
        is reported, though their modules still count as places a class is built or kept
    :ptype non_serving: tuple[Path, ...]
    :return: the violations, root-major, then file, then line
    :rtype: list[Violation]
    """
    _kept, mutated = find_serving_state_violations([], roots, repo_root, widened=widened, non_serving=non_serving)
    return mutated


def find_serving_state_violations(
    init_violations: list[Violation],
    roots: tuple[Path, ...],
    repo_root: Path,
    *,
    widened: bool = False,
    non_serving: tuple[Path, ...] = (),
) -> tuple[list[Violation], list[Violation]]:
    """``init_violations`` and every change in place under ``roots``, each less the state of call-scoped classes when
    ``widened``: :func:`without_call_scoped` and :func:`find_mutated_state_violations` over the same ``roots``, with
    one parse of them and one call-scope index between the two, not one each.

    :param init_violations: ``Class.attr`` violations (the ``__init__`` walker's, say) to drop the call-scoped ones of;
        kept whole when not ``widened``
    :ptype init_violations: list[Violation]
    :param roots: the trees (directories or single modules) where state is immutable, and where a class's uses are
        looked for
    :ptype roots: tuple[Path, ...]
    :param repo_root: the repo's root (kept for parity with the sibling walkers)
    :ptype repo_root: Path
    :param widened: see :func:`find_mutated_state_violations`
    :ptype widened: bool
    :param non_serving: see :func:`find_mutated_state_violations`
    :ptype non_serving: tuple[Path, ...]
    :return: ``init_violations`` left, and the changes in place (root-major, then file, then line)
    :rtype: tuple[list[Violation], list[Violation]]
    """
    _ = repo_root
    rules = _WIDE if widened else _NARROW
    parsed = _parsed(roots)
    mutated: list[Violation] = []
    for module_path, tree in parsed:
        if not is_non_serving(module_path, non_serving):
            mutated.extend(_scan_module(tree, module_path, rules))
    if not widened:
        return init_violations, mutated
    found = [*init_violations, *mutated]
    if not found:
        return init_violations, mutated
    scoped = call_scoped_classes((tree for _, tree in parsed), among=_holders(found))
    return _unscoped(init_violations, scoped), _unscoped(mutated, scoped)


def without_call_scoped(violations: list[Violation], roots: tuple[Path, ...]) -> list[Violation]:
    """``violations`` less those on the state of a call-scoped class (decided across every module under ``roots``):
    an object that lives and dies inside one call is no persistent state, whatever it starts with.

    :param violations: ``Class.attr`` violations (the ``__init__`` walker's, say)
    :ptype violations: list[Violation]
    :param roots: the trees a class's uses are looked for in
    :ptype roots: tuple[Path, ...]
    :return: the violations left
    :rtype: list[Violation]
    """
    if not violations:
        return violations
    scoped = call_scoped_classes((tree for _, tree in _parsed(roots)), among=_holders(violations))
    return _unscoped(violations, scoped)


def _parsed(roots: tuple[Path, ...]) -> list[tuple[Path, ast.Module]]:
    """every module under ``roots`` (directories or single modules) that parses, with its tree.

    :param roots: the trees
    :ptype roots: tuple[Path, ...]
    :return: each module's path and tree, root-major
    :rtype: list[tuple[Path, ast.Module]]
    """
    parsed: list[tuple[Path, ast.Module]] = []
    for root in roots:
        for module_path in [root] if root.is_file() else list(iter_python_files(root)):
            tree = parse_python_file(module_path)
            if tree is not None:
                parsed.append((module_path, tree))
    return parsed


def _holders(violations: list[Violation]) -> frozenset[str]:
    """the classes whose state ``violations`` are on: the only ones a call-scope question need be asked about.

    :param violations: ``Class.attr`` violations (``A/B.x`` for a field name shared by several)
    :ptype violations: list[Violation]
    :return: the class names
    :rtype: frozenset[str]
    """
    return frozenset(holder for violation in violations for holder in violation.symbol.rsplit(".", 1)[0].split("/"))


def _unscoped(violations: list[Violation], scoped: frozenset[str]) -> list[Violation]:
    """``violations`` less those whose every holder is call-scoped.

    :param violations: ``Class.attr`` violations
    :ptype violations: list[Violation]
    :param scoped: the call-scoped classes
    :ptype scoped: frozenset[str]
    :return: the violations left
    :rtype: list[Violation]
    """
    return [violation for violation in violations if not _call_scoped(violation.symbol, scoped)]


def _call_scoped(symbol: str, scoped: frozenset[str]) -> bool:
    """whether every class holding ``symbol``'s state (``A.x``, or ``A/B.x`` by a shared field name) is call-scoped.

    :param symbol: the violation's ``Class.attr``
    :ptype symbol: str
    :param scoped: the call-scoped classes
    :ptype scoped: frozenset[str]
    :return: whether they all are
    :rtype: bool
    """
    holders = symbol.rsplit(".", 1)[0].split("/")
    return all(holder in scoped for holder in holders)


def find_stale_immutable_debts(
    roots: tuple[Path, ...],
    debts: tuple[DictStateAllowlistEntry, ...],
    repo_root: Path,
    *,
    widened: bool = False,
    non_serving: tuple[Path, ...] = (),
) -> list[Violation]:
    """each tracked change in place that no longer happens: the redesign landed, so the entry goes.

    :param roots: the trees where state is immutable
    :ptype roots: tuple[Path, ...]
    :param debts: the tracked changes in place
    :ptype debts: tuple[DictStateAllowlistEntry, ...]
    :param repo_root: the repo's root, which the entries' files are relative to
    :ptype repo_root: Path
    :param widened: the walk the debts are tracked under (see :func:`find_mutated_state_violations`)
    :ptype widened: bool
    :param non_serving: the roots that are not serving code (see :func:`find_mutated_state_violations`)
    :ptype non_serving: tuple[Path, ...]
    :return: one violation a stale entry
    :rtype: list[Violation]
    """
    if not debts:
        return []
    real = {
        (relative_posix_path(violation.file, repo_root), violation.symbol)
        for violation in find_mutated_state_violations(roots, repo_root, widened=widened, non_serving=non_serving)
    }
    return [
        Violation(
            category=_STALE_CATEGORY,
            file=repo_root / debt.file,
            line=1,
            symbol=f"{debt.class_name}.{debt.attr_name}",
            reason=(
                f"immutable_known_violations entry {debt.file}:{debt.class_name}.{debt.attr_name} no longer changes "
                f"in place; drop the entry"
            ),
        )
        for debt in debts
        if (debt.file, f"{debt.class_name}.{debt.attr_name}") not in real
    ]
