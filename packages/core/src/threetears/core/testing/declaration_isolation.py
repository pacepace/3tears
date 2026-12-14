"""pytest plugin: a test module's table declarations and collection classes are seen by that module's tests alone.

The keyed reads judge a table by what the process's declarations registered for its name
(``threetears.interfaces.keyed.keys``: its keys, indexes, stated predicates, versioned and stamped declarations).
Those registrations are per process, made as a declaration is built, and a test module builds its own at import
(``_SCHEMA = TableSchema(name="results", ...)``). In one process that collects many modules, each is judged by every
other module's declarations of the same name: CI's integration step (one ``pytest`` over whole packages, unit modules
collected beside the integration ones) read ``test_row_hash_live``'s own bare ``results`` table by the keys four
other test modules declared for theirs, and refused the read (2026-11-30). The pool's batches hold fewer modules, so
the same test passed there, until a batch put two of them together. The collection classes a process defines are held
the same way (``threetears.core.collections.generation``'s class registries, read by the table they name): epoch's
unit module defines two classes naming ``role_assignments`` keyed by ``id``, and in that same CI process
:func:`~threetears.core.collections.generation.primary_key_of_table` found them disagreeing with acl's
``RoleAssignmentCollection`` and answered None, so acl's namespace delete read none of the grants it cascades to.

So a registration is held to the test module that made it:

- **Made by a test module** (its import, one of its tests, or a fixture it defines): it is live while that module
  is imported and while each of its own tests runs, and gone otherwise. Its calls are kept, and before each of the
  module's tests they are made again, so a test sees its module's declarations as the module's import left them,
  with those its module's earlier tests made.
- **Made by anything else** (a package's module imported for the first time, a ``conftest.py``, a helper module
  beside the tests): it stays, as in a serving process that imported that module.

Which one made a call is read from the stack: walking out from the call, the first frame that is a test file's
(``test_*.py`` or ``*_test.py``, outside the installed packages) makes it that test module's; the first module body
(``<module>``) of any other file makes it the process's. A test module's declarations reach no other module, even
one importing its names.

A test module loaded outside a collection (``pytest -p threetears.core.testing.declaration_isolation -p <test
module>``) registers live, and its declarations are taken out as the next import or test starts; one loaded before
this plugin is out of its reach, and its declarations stay.

Enabled by the workspace's root ``conftest.py`` (``pytest_plugins``); a consumer's suite enables it the same way.
"""

from __future__ import annotations

import functools
import inspect
import os
import sys
import types
import weakref
from collections.abc import Callable, Generator, Iterator, Mapping
from dataclasses import dataclass
from typing import Any, Final

import pytest

from threetears.core.collections import generation
from threetears.core.collections.generation import CollectionClasses, collection_classes, restore_collection_classes
from threetears.interfaces.keyed import keys
from threetears.interfaces.keyed.keys import Declarations, declarations, restore_declarations

__all__: list[str] = []

#: the registering functions held to the test module that calls them, each with whether it notes a class (held
#: weakly, as the registry holds it: a class a test defines and drops leaves with it)
_REGISTERS: Final[tuple[tuple[types.ModuleType, str, bool], ...]] = (
    (keys, "register_table_keys", False),
    (keys, "register_table_indexes", False),
    (keys, "register_partial_predicates", False),
    (keys, "register_versioned_table", False),
    (keys, "register_stamped_table", False),
    (generation, "note_generation_class", True),
    (generation, "note_l2_first_class", True),
    (generation, "note_schema_class", True),
    (generation, "note_tenancy_class", True),
)

#: this plugin's own file, whose frames are skipped when reading who made a call
_HERE: Final = os.path.realpath(__file__)

#: where installed packages live: a test file there is a library's, never a suite's
_INSTALLED: Final = tuple({os.path.realpath(sys.prefix), os.path.realpath(sys.base_prefix)})


@dataclass(frozen=True)
class _Call:
    """one registering call, as made: the original function and its arguments, a noted class held weakly."""

    function: Callable[..., Any]
    args: tuple[Any, ...]
    kwargs: tuple[tuple[str, Any], ...]
    noted: weakref.ref[type] | None = None

    def make(self) -> None:
        """make the call again (a noted class only while it lives)."""
        if self.noted is None:
            self.function(*self.args, **dict(self.kwargs))
            return
        cls = self.noted()
        if cls is not None:
            self.function(cls)


@dataclass(frozen=True)
class _Saved:
    """the registrations and classes when a window opened."""

    declarations: Declarations
    classes: CollectionClasses

    @staticmethod
    def now() -> _Saved:
        """the registrations and classes now."""
        return _Saved(declarations(), collection_classes())

    def restore(self) -> None:
        """put them back."""
        restore_declarations(self.declarations)
        restore_collection_classes(self.classes)


@dataclass
class _Window:
    """an import or a test while it runs: whose it is, and the process's calls made inside it.

    :ivar owner: the test file whose test runs, or None for a module's import
    :ivar saved: the registrations when it opened, put back as it ends
    :ivar kept: the calls made inside it that are the process's, made again once it ends (a tuple replaced whole)
    """

    owner: str | None
    saved: _Saved
    kept: tuple[_Call, ...] = ()


@dataclass
class _State:
    """what the held calls left: each a value replaced whole, never changed in place.

    :ivar made: each test file's calls, in order
    :ivar process: the process's calls since the plugin was installed, in order
    :ivar windows: the open windows, the innermost last (a test running an inner session opens one inside its own)
    :ivar stray: whether a test module registered outside every window (a module loaded with ``pytest -p``): its
        declarations are taken out as the next window opens
    """

    made: Mapping[str, tuple[_Call, ...]]
    process: tuple[_Call, ...] = ()
    windows: tuple[_Window, ...] = ()
    stray: bool = False


_STATE: Final = _State(made=types.MappingProxyType({}))


def _is_test_file(path: str) -> bool:
    """whether ``path`` is a test module of a suite (not an installed library's).

    :param path: a frame's file
    :ptype path: str
    :return: whether it is
    :rtype: bool
    """
    name = os.path.basename(path)
    if not name.endswith(".py") or not (name.startswith("test_") or name.endswith("_test.py")):
        return False
    return not os.path.realpath(path).startswith(_INSTALLED)


def _owner() -> str | None:
    """the test file a registering call being made now belongs to: the first test file on the stack, walking out,
    or None when another file's module body comes first (a package's module, imported: the process's).

    :return: the test file, or None
    :rtype: str | None
    """
    frame = inspect.currentframe()
    while frame is not None:
        path = frame.f_code.co_filename
        if os.path.realpath(path) != _HERE:
            if _is_test_file(path):
                return os.path.realpath(path)
            if frame.f_code.co_name == "<module>":
                return None
        frame = frame.f_back
    return None


def _kept(value: Any) -> Any:
    """``value`` as a call made again can read it: an iterator (a generator) as a tuple, since it is read once.

    :param value: an argument
    :ptype value: Any
    :return: the argument, an iterator read into a tuple
    :rtype: Any
    """
    return tuple(value) if isinstance(value, Iterator) else value


def _note(owner: str, call: _Call) -> None:
    """add ``call`` to ``owner``'s calls, once.

    :param owner: the test file
    :ptype owner: str
    :param call: the call
    :ptype call: _Call
    :return: nothing
    :rtype: None
    """
    made = _STATE.made.get(owner, ())
    if call not in made:
        _STATE.made = types.MappingProxyType({**_STATE.made, owner: (*made, call)})


def _held(function: Callable[..., Any], notes: bool) -> Callable[..., Any]:
    """``function``, its calls held to the test module that makes them (the module docstring).

    :param function: the registering function
    :ptype function: Callable[..., Any]
    :param notes: whether it notes a class (its one argument), held weakly
    :ptype notes: bool
    :return: the wrapper
    :rtype: Callable[..., Any]
    """

    @functools.wraps(function)
    def held(*args: Any, **kwargs: Any) -> Any:
        if notes:
            result = function(*args, **kwargs)
            call = _Call(function, (), (), noted=weakref.ref(args[0] if args else kwargs["cls"]))
        else:
            args = tuple(_kept(value) for value in args)
            kwargs = {name: _kept(value) for name, value in kwargs.items()}
            call = _Call(function, args, tuple(kwargs.items()))
            result = function(*args, **kwargs)
        owner = _owner()
        window = _STATE.windows[-1] if _STATE.windows else None
        if owner is None:
            if call not in _STATE.process:
                _STATE.process = (*_STATE.process, call)
            if window is not None:
                window.kept = (*window.kept, call)
            return result
        if window is None:
            _STATE.stray = True
        elif window.owner is not None:
            # inside a test: its module's, whichever test file on the stack made it
            owner = window.owner
        _note(owner, call)
        return result

    return held


def _install() -> None:
    """put the held functions in place of the registering ones, wherever a loaded module holds one."""
    for module, name, notes in _REGISTERS:
        original = getattr(module, name)
        if getattr(original, "__wrapped__", None) is not None:
            continue
        wrapper = _held(original, notes)
        for loaded in list(sys.modules.values()):
            held = getattr(loaded, "__dict__", None)
            if not isinstance(held, dict):
                continue
            for attribute in [attribute for attribute, value in list(held.items()) if value is original]:
                setattr(loaded, attribute, wrapper)


_install()

#: the registrations and classes when the plugin was installed, before any call it holds
_INSTALLED_STATE: Final = _Saved.now()


def _open(owner: str | None) -> _Window:
    """open a window for ``owner`` (a test file, or None for a module's import), a stray test module's declarations
    taken out first: the registrations as installed, and every call of the process's since made again.

    :param owner: the test file, or None
    :ptype owner: str | None
    :return: the window
    :rtype: _Window
    """
    if _STATE.stray:
        _STATE.stray = False
        _INSTALLED_STATE.restore()
        for call in _STATE.process:
            call.make()
    window = _Window(owner=owner, saved=_Saved.now())
    _STATE.windows = (*_STATE.windows, window)
    return window


def _close(window: _Window) -> None:
    """end ``window``: the registrations as they were when it opened, and the process's calls made inside it again.

    :param window: the window
    :ptype window: _Window
    :return: nothing
    :rtype: None
    """
    _STATE.windows = tuple(open_ for open_ in _STATE.windows if open_ is not window)
    window.saved.restore()
    for call in window.kept:
        call.make()


@pytest.hookimpl(wrapper=True)
def pytest_make_collect_report(collector: pytest.Collector) -> Generator[None, Any, Any]:
    """a test module's import, its declarations live while it runs and gone after it.

    :param collector: the node collected
    :ptype collector: pytest.Collector
    :return: the collect report
    :rtype: Generator[None, Any, Any]
    """
    if not isinstance(collector, pytest.Module):
        return (yield)
    window = _open(None)
    try:
        return (yield)
    finally:
        _close(window)


@pytest.hookimpl(wrapper=True)
def pytest_runtest_protocol(item: pytest.Item, nextitem: pytest.Item | None) -> Generator[None, Any, Any]:
    """a test, with its module's declarations made again before it and every one it or its module made gone after it.

    :param item: the test
    :ptype item: pytest.Item
    :param nextitem: the test after it
    :ptype nextitem: pytest.Item | None
    :return: the protocol's result
    :rtype: Generator[None, Any, Any]
    """
    owner = os.path.realpath(str(item.path))
    window = _open(owner)
    try:
        for call in _STATE.made.get(owner, ()):
            call.make()
        return (yield)
    finally:
        _close(window)
