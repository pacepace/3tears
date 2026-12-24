"""tests for the walker refusing an object's dict or set state changed in place after ``__init__``."""

from __future__ import annotations

from pathlib import Path

import pytest

from threetears.enforcement.dict_state_detection import (
    DictStateAllowlistEntry,
    DictStateConfig,
    find_mutated_state_violations,
    find_stale_immutable_debts,
    run_dict_state_enforcement,
)

_RATIONALE = "one record a key in flight, a redesign of the fence to agree first"


def _module(tmp_path: Path, source: str) -> tuple[Path, Path]:
    repo = tmp_path / "repo"
    module = repo / "src" / "pkg" / "mod.py"
    module.parent.mkdir(parents=True)
    module.write_text(source)
    return repo, repo / "src"


def _found(tmp_path: Path, source: str) -> list[tuple[int, str]]:
    repo, root = _module(tmp_path, source)
    return [(violation.line, violation.symbol) for violation in find_mutated_state_violations((root,), repo)]


#: the copy follower's bookkeeping before 2026-11-23, in small: each change in place the walker refuses
_OLD_FOLLOWER = """\
class Follower:
    def __init__(self, tables):
        self._heard: dict[str, tuple] = {name: () for name in tables}
        self._counts = dict.fromkeys(tables, 0)
        self._whole: dict[str, str] = {}
        self._file_waits: dict[str, dict[str, object]] = {}
        self._dropping: set[str] = set()
        self._partitions = {name: [] for name in tables}

    def hear(self, table, batch):
        self._heard[table] = (*self._heard[table], batch)
        self._counts[table] += 1

    def read_whole(self, table, why):
        self._whole.setdefault(table, why)
        self._partitions[table].clear()

    def wait_for_file(self, table, file, wait):
        waits = self._file_waits.setdefault(table, {})
        waits[file] = wait

    def file_read(self, table, name):
        waits = self._file_waits.get(table, {})
        waits.pop(name, None)
        del self._file_waits[table]

    def forget(self, name):
        self._dropping.update((name,))
        self._dropping |= {name}
"""


def test_the_old_follower_bookkeeping_is_refused_at_each_change(tmp_path: Path) -> None:
    assert _found(tmp_path, _OLD_FOLLOWER) == [
        (11, "Follower._heard"),
        (12, "Follower._counts"),
        (15, "Follower._whole"),
        (16, "Follower._partitions"),
        (19, "Follower._file_waits"),
        (20, "Follower._file_waits"),
        (24, "Follower._file_waits"),
        (25, "Follower._file_waits"),
        (28, "Follower._dropping"),
        (29, "Follower._dropping"),
    ]


def test_immutable_values_replaced_whole_pass(tmp_path: Path) -> None:
    source = """\
from types import MappingProxyType


class Follower:
    def __init__(self, tables):
        self._heard = MappingProxyType({name: () for name in tables})
        self._dropping: frozenset[str] = frozenset()
        self._count = 0

    def hear(self, table, batch):
        self._heard = MappingProxyType({**self._heard, table: (*self._heard[table], batch)})
        self._dropping = self._dropping | {table}
        self._count += 1
        local = {}
        local[table] = batch
        held = self._heard.get(table)
        count = len(held)
        count += 1
"""
    assert _found(tmp_path, source) == []


def test_a_change_in_init_passes_and_one_in_a_closure_does_not(tmp_path: Path) -> None:
    source = """\
class Owner:
    def __init__(self):
        self._tasks: dict[str, object] = {}
        self._tasks["first"] = None

    def start(self, name, task):
        def done():
            self._tasks.pop(name, None)

        return done
"""
    assert _found(tmp_path, source) == [(8, "Owner._tasks")]


def test_an_entry_changed_through_its_container_is_refused(tmp_path: Path) -> None:
    source = """\
class Owner:
    def __init__(self):
        self._by_table: dict[str, list[str]] = {}

    def add(self, table, name):
        self._by_table[table].append(name)
        self._by_table.get(table).append(name)
"""
    assert _found(tmp_path, source) == [(6, "Owner._by_table"), (7, "Owner._by_table")]


def test_the_runner_refuses_a_change_the_allowlist_names_and_tracks_a_named_debt(
    tmp_path: Path, monkeypatch: pytest.MonkeyPatch
) -> None:
    monkeypatch.setenv("THREETEARS_DICT_STATE_ENFORCEMENT_MODE", "strict")
    repo, root = _module(tmp_path, _OLD_FOLLOWER)
    (repo / "pyproject.toml").write_text('[project]\nname = "synthetic"\n')
    allowed = tuple(
        DictStateAllowlistEntry(file="src/pkg/mod.py", class_name="Follower", attr_name=name, rationale=_RATIONALE)
        for name in ("_whole", "_file_waits")
    )
    config = DictStateConfig(repo_root=repo, src_roots=(root,), allowlist=allowed, immutable_roots=(root,))
    with pytest.raises(pytest.fail.Exception, match="Follower._file_waits"):
        run_dict_state_enforcement(config, walker="detect")
    debts = tuple(
        DictStateAllowlistEntry(file="src/pkg/mod.py", class_name="Follower", attr_name=name, rationale=_RATIONALE)
        for name in ("_heard", "_counts", "_whole", "_partitions", "_file_waits", "_dropping")
    )
    tracked = DictStateConfig(
        repo_root=repo, src_roots=(root,), allowlist=allowed, immutable_roots=(root,), immutable_known_violations=debts
    )
    run_dict_state_enforcement(tracked, walker="detect")


def test_a_debt_paid_is_reported_stale(tmp_path: Path) -> None:
    repo, root = _module(tmp_path, "class Owner:\n    def __init__(self):\n        self._x = frozenset()\n")
    debt = DictStateAllowlistEntry(file="src/pkg/mod.py", class_name="Owner", attr_name="_x", rationale=_RATIONALE)
    stale = find_stale_immutable_debts((root,), (debt,), repo)
    assert [violation.symbol for violation in stale] == ["Owner._x"]
    assert stale[0].category == "dict_state_detection.stale_immutable_debt"


def _widened(tmp_path: Path, source: str) -> list[tuple[int, str]]:
    repo, root = _module(tmp_path, source)
    return [
        (violation.line, violation.symbol) for violation in find_mutated_state_violations((root,), repo, widened=True)
    ]


#: gap (a): evals' InMemoryDocumentStore before 2026-11-24, in small: a public dict changed in place
_PUBLIC_STORE = """\
class InMemoryDocumentStore:
    def __init__(self):
        self.documents: dict[str, str] = {}

    def put(self, key, document):
        self.documents[key] = document

    def drop(self, key):
        del self.documents[key]
"""


def test_gap_a_a_public_attribute_changed_in_place_is_refused_when_widened(tmp_path: Path) -> None:
    assert _widened(tmp_path, _PUBLIC_STORE) == [
        (6, "InMemoryDocumentStore.documents"),
        (9, "InMemoryDocumentStore.documents"),
    ]


def test_gap_a_the_narrow_walk_still_skips_a_public_attribute(tmp_path: Path) -> None:
    assert _found(tmp_path, _PUBLIC_STORE) == []


def test_gap_a_a_public_attribute_replaced_whole_passes(tmp_path: Path) -> None:
    source = """\
from types import MappingProxyType


class Store:
    def __init__(self):
        self.documents = MappingProxyType({})
        self.names: frozenset[str] = frozenset()

    def put(self, key, document):
        self.documents = MappingProxyType({**self.documents, key: document})
        self.names = self.names | {key}
"""
    assert _widened(tmp_path, source) == []


#: gap (b): every change in place of a list, a deque and an OrderedDict
_SEQUENCES = """\
from collections import OrderedDict, deque


class Queue:
    def __init__(self):
        self._items: list[str] = []
        self._ring = deque(maxlen=4)
        self._order = OrderedDict()

    def churn(self, item):
        self._items.append(item)
        self._items.extend([item])
        self._items.insert(0, item)
        self._items.pop()
        self._items.remove(item)
        self._items.sort()
        self._items.reverse()
        self._items.clear()
        self._items[0] = item
        del self._items[0]
        self._items[1:2] = [item]
        self._items += [item]
        self._ring.popleft()
        self._ring.appendleft(item)
        self._order.move_to_end(item)
        self._order.popitem(last=False)
"""


def test_gap_b_lists_deques_and_ordered_dicts_changed_in_place_are_refused_when_widened(tmp_path: Path) -> None:
    found = _widened(tmp_path, _SEQUENCES)
    assert [line for line, _ in found] == list(range(11, 27))
    assert {symbol for _, symbol in found} == {"Queue._items", "Queue._ring", "Queue._order"}


def test_gap_b_the_narrow_walk_keeps_its_rules(tmp_path: Path) -> None:
    # only OrderedDict.popitem: the narrow walk counts no list or deque, and no move_to_end
    assert _found(tmp_path, _SEQUENCES) == [(26, "Queue._order")]


def test_gap_b_tuples_and_function_local_lists_pass(tmp_path: Path) -> None:
    source = """\
from collections import deque


class Queue:
    def __init__(self):
        self._items: tuple[str, ...] = ()
        self._seq: "Sequence[str]" = ()

    def churn(self, item):
        self._items = (*self._items, item)
        local = [item]
        local.append(item)
        local.sort()
        ring = deque()
        ring.popleft()
        self._items = tuple(sorted(self._items))
"""
    assert _widened(tmp_path, source) == []


#: gap (c): the L1Ledger shape: a dataclass field changed by its owner and from another class in the module
_LEDGER = """\
from collections import OrderedDict
from dataclasses import dataclass, field
from typing import ClassVar


@dataclass
class Held:
    order: OrderedDict = field(default_factory=OrderedDict)
    names: list[str] = field(default_factory=list)
    tags: "set[str]" = field(default_factory=lambda: {"a"})
    seen: ClassVar[dict[str, int]] = {}
    size: int = 0
    label: tuple[str, ...] = ()

    def __post_init__(self):
        self.names.append("built")

    def touch(self, key):
        self.order.move_to_end(key)

    @classmethod
    def note(cls, key):
        cls.seen[key] = 1


class L1Ledger:
    def __init__(self):
        self._held = {}

    def read(self, key):
        held = self._held_for(key)
        held.order.move_to_end(key)
        names = held.names
        names.append(key)
        held.tags.add(key)
        held.size += 1
        held.label = (*held.label, key)


def rebuild(held, key):
    held.order[key] = None
"""


def test_gap_c_class_body_fields_are_refused_from_the_owner_and_from_another_class(tmp_path: Path) -> None:
    assert _widened(tmp_path, _LEDGER) == [
        (19, "Held.order"),
        (23, "Held.seen"),
        (32, "Held.order"),
        (34, "Held.names"),
        (35, "Held.tags"),
        (41, "Held.order"),
    ]


def test_gap_c_the_narrow_walk_skips_class_body_fields(tmp_path: Path) -> None:
    assert _found(tmp_path, _LEDGER) == []


def test_gap_c_immutable_fields_and_unrelated_receivers_pass(tmp_path: Path) -> None:
    source = """\
from dataclasses import dataclass, field
from types import MappingProxyType
from typing import Mapping


@dataclass(frozen=True)
class Held:
    order: tuple[str, ...] = ()
    names: frozenset[str] = frozenset()
    index: Mapping[str, int] = field(default_factory=lambda: MappingProxyType({}))


class Reader:
    def read(self, other, key):
        other.items.append(key)
        other.order_by.sort()
        held = Held()
        return Held(order=(*held.order, key))
"""
    assert _widened(tmp_path, source) == []


def test_the_runner_walks_widened_only_when_a_repo_opts_in(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("THREETEARS_DICT_STATE_ENFORCEMENT_MODE", "strict")
    repo, root = _module(tmp_path, _PUBLIC_STORE)
    (repo / "pyproject.toml").write_text('[project]\nname = "synthetic"\n')
    run_dict_state_enforcement(DictStateConfig(repo_root=repo, src_roots=(root,), immutable_roots=(root,)))
    widened = DictStateConfig(repo_root=repo, src_roots=(root,), immutable_roots=(root,), immutable_widened=True)
    with pytest.raises(pytest.fail.Exception, match="InMemoryDocumentStore.documents"):
        run_dict_state_enforcement(widened, walker="detect")
    debt = DictStateAllowlistEntry(
        file="src/pkg/mod.py", class_name="InMemoryDocumentStore", attr_name="documents", rationale=_RATIONALE
    )
    stale = find_stale_immutable_debts((root,), (debt,), repo)
    assert [violation.symbol for violation in stale] == ["InMemoryDocumentStore.documents"]
    assert find_stale_immutable_debts((root,), (debt,), repo, widened=True) == []


#: call-scoped state (Pace, 2026-11-24): a CLI report built in one call and filled by helpers
_REPORT = """\
from dataclasses import dataclass, field


@dataclass
class ApplyReport:
    created: list[str] = field(default_factory=list)
    skipped: list[str] = field(default_factory=list)
    counts: dict[str, int] = field(default_factory=dict)

    def note(self, name):
        self.counts[name] = self.counts.get(name, 0) + 1


def _apply_providers(report: ApplyReport, names):
    for name in names:
        report.created.append(name)
        report.note(name)


def _apply_models(report, names):
    report.skipped.extend(names)


def apply(names):
    report = ApplyReport()
    _apply_providers(report, names)
    _apply_models(report=report, names=names)
    print(report.created)
    return report


def main(names):
    result = apply(names)
    print(len(result.created))
"""


def test_call_scoped_a_report_built_and_filled_inside_one_call_passes(tmp_path: Path) -> None:
    assert _widened(tmp_path, _REPORT) == []


@pytest.mark.parametrize(
    "escape",
    [
        "class Runner:\n    def run(self, names):\n        report = ApplyReport()\n        _apply_providers(report, names)\n"
        "        self._last = report\n",
        "LAST = ApplyReport()\n",
        "def keep(names):\n    held = apply(names)\n    REGISTRY.append(held)\n",
        "def later(names):\n    report = ApplyReport()\n    return lambda: report\n",
        "def spawn(loop, names):\n    report = ApplyReport()\n    loop.create_task(fill(report, names))\n",
        "class Store:\n    report: ApplyReport = field(default_factory=ApplyReport)\n",
    ],
    ids=["stored-on-self", "module-state", "returned-to-a-keeper", "closure", "task", "field-factory"],
)
def test_call_scoped_the_same_report_kept_beyond_its_call_is_refused(tmp_path: Path, escape: str) -> None:
    found = _widened(tmp_path, f"{_REPORT}\n\n{escape}")
    assert {symbol for _, symbol in found} >= {"ApplyReport.created", "ApplyReport.counts"}


def test_call_scoped_a_dataclass_cache_on_a_service_is_refused(tmp_path: Path) -> None:
    source = """\
from dataclasses import dataclass, field


@dataclass
class Cache:
    entries: dict[str, bytes] = field(default_factory=dict)


class Service:
    def __init__(self):
        self._cache = Cache()

    def put(self, key, value):
        self._cache.entries[key] = value
"""
    assert _widened(tmp_path, source) == [(14, "Cache.entries")]


def test_call_scoped_a_class_never_built_in_the_trees_is_refused(tmp_path: Path) -> None:
    source = """\
class Visitor:
    def __init__(self):
        self.found = []

    def visit(self, node):
        self.found.append(node)
"""
    assert _widened(tmp_path, source) == [(6, "Visitor.found")]
    built = source + "\n\ndef walk(tree):\n    visitor = Visitor()\n    visitor.visit(tree)\n    return visitor.found\n"
    assert _widened(tmp_path / "built", built) == []


def test_call_scoped_reports_gathered_in_a_local_list_and_returned_in_a_tuple_pass(tmp_path: Path) -> None:
    source = (
        _REPORT
        + """

def plan(batches):
    planned = []
    for names in batches:
        report = ApplyReport()
        _apply_providers(report, names)
        planned.append(report)
    return planned, len(planned)


def run(batches, totals):
    planned, count = plan(batches)
    totals.update(planned[0].counts)
    return count
"""
    )
    assert _widened(tmp_path, source) == []
    kept = source + "\n\nclass Keeper:\n    def keep(self, batches):\n        self.planned, _ = plan(batches)\n"
    assert {symbol for _, symbol in _widened(tmp_path / "kept", kept)} >= {"ApplyReport.created"}


def _two_modules(tmp_path: Path) -> tuple[Path, Path, Path]:
    """a serving module and a tooling one holding the same change in place."""
    repo, root = _module(tmp_path, _OLD_FOLLOWER)
    tooling = root / "pkg" / "cli"
    tooling.mkdir()
    (tooling / "report.py").write_text(_PUBLIC_STORE.replace("self.documents", "self._documents"))
    (repo / "pyproject.toml").write_text('[project]\nname = "synthetic"\n')
    return repo, root, tooling


def test_non_serving_roots_are_skipped_by_the_narrow_and_the_widened_walks(tmp_path: Path) -> None:
    repo, root, tooling = _two_modules(tmp_path)
    for widened in (False, True):
        everything = find_mutated_state_violations((root,), repo, widened=widened)
        assert {violation.file.name for violation in everything} == {"mod.py", "report.py"}
        serving = find_mutated_state_violations((root,), repo, widened=widened, non_serving=(tooling,))
        assert {violation.file.name for violation in serving} == {"mod.py"}
        single = find_mutated_state_violations((root,), repo, widened=widened, non_serving=(tooling / "report.py",))
        assert {violation.file.name for violation in single} == {"mod.py"}


def test_the_runner_honours_non_serving_roots_in_every_walk(tmp_path: Path, monkeypatch: pytest.MonkeyPatch) -> None:
    monkeypatch.setenv("THREETEARS_DICT_STATE_ENFORCEMENT_MODE", "strict")
    repo, root, tooling = _two_modules(tmp_path)
    (repo / "src" / "pkg" / "mod.py").write_text("class Quiet:\n    def __init__(self):\n        self._x = ()\n")
    for widened in (False, True):
        config = DictStateConfig(repo_root=repo, src_roots=(root,), immutable_roots=(root,), immutable_widened=widened)
        with pytest.raises(pytest.fail.Exception, match="InMemoryDocumentStore._documents"):
            run_dict_state_enforcement(config)
        scoped = DictStateConfig(
            repo_root=repo,
            src_roots=(root,),
            immutable_roots=(root,),
            immutable_widened=widened,
            non_serving_roots=(tooling,),
        )
        run_dict_state_enforcement(scoped)


#: gap (e): the hub's customer-users re-sync locks before 2026-12-03, in small: a dict kept on the application's state
#: through its attribute dict, then changed in place, in a module-level function of a module with no other shared state
_APP_STATE_LOCKS = """\
import asyncio


async def resync(request, customer_id):
    locks: dict = request.app.state.__dict__.setdefault("customer_users_resync_locks", {})
    async with locks.setdefault(customer_id, asyncio.Lock()):
        pass
"""


def test_gap_e_the_app_state_locks_are_refused_in_every_walk(tmp_path: Path) -> None:
    expected = [(6, "(request.app.state.__dict__).customer_users_resync_locks")]
    assert _found(tmp_path / "narrow", _APP_STATE_LOCKS) == expected
    assert _widened(tmp_path / "widened", _APP_STATE_LOCKS) == expected


#: gap (e): each shape of a value read out of an object's attribute dict and changed in place (one per function)
_ATTRIBUTE_DICT_CHANGES = """\
def setdefault_then_entry(holder, key, value):
    holder.__dict__.setdefault("seen", {})[key] = value


def setdefault_then_method(holder, key):
    holder.__dict__.setdefault("seen", set()).add(key)


def subscript_then_method(holder, item):
    holder.__dict__["pending"].append(item)


def subscript_then_entry_deleted(holder, key):
    del holder.__dict__["seen"][key]


def vars_subscript_then_entry(holder, key, value):
    vars(holder)["seen"][key] = value


def vars_setdefault_then_method(holder, item):
    vars(holder).setdefault("pending", []).append(item)


def get_then_alias(holder, key):
    seen = holder.__dict__.get("seen")
    seen.pop(key)


def alias_of_the_attribute_dict(holder, key, value):
    attributes = vars(holder)
    seen = attributes.setdefault("seen", {})
    seen[key] = value


def an_entry_of_the_attribute(holder, key, item):
    holder.__dict__["by_key"][key].append(item)


def augmented_entry(holder, key):
    holder.__dict__["counts"][key] += 1


class Service:
    def remember(self, key, value):
        self.__dict__.setdefault("_seen", {})[key] = value
"""


def test_gap_e_each_shape_is_refused_in_every_walk(tmp_path: Path) -> None:
    expected = [
        (2, "(holder.__dict__).seen"),
        (6, "(holder.__dict__).seen"),
        (10, "(holder.__dict__).pending"),
        (14, "(holder.__dict__).seen"),
        (18, "(holder.__dict__).seen"),
        (22, "(holder.__dict__).pending"),
        (27, "(holder.__dict__).seen"),
        (33, "(holder.__dict__).seen"),
        (37, "(holder.__dict__).by_key"),
        (41, "(holder.__dict__).counts"),
        (46, "(self.__dict__)._seen"),
    ]
    assert sorted(_found(tmp_path / "narrow", _ATTRIBUTE_DICT_CHANGES)) == expected
    assert sorted(_widened(tmp_path / "widened", _ATTRIBUTE_DICT_CHANGES)) == expected


#: gap (e)'s look-alikes: reading an attribute dict, building a new value from it, a local container, and setting an
#: attribute whole through it; none changes a value another holder of the object can see
_ATTRIBUTE_DICT_LOOK_ALIKES = """\
def reads(holder, key):
    return holder.__dict__.get("seen", {}).get(key), vars(holder)["seen"], key in holder.__dict__


def copies(holder, key, value):
    attributes = dict(holder.__dict__)
    attributes[key] = value
    merged = {**vars(holder)}
    merged.setdefault(key, value)
    copied = holder.__dict__.copy()
    copied.pop(key, None)
    return attributes, merged, copied


def local_only(key, value):
    seen = {}
    seen[key] = value
    seen.setdefault(key, []).append(value)
    return seen


def sets_an_attribute_whole(holder, key, value):
    holder.__dict__["seen"] = {key: value}
    holder.__dict__.setdefault("pending", ())
    vars(holder).update(counts={})
    del holder.__dict__["stale"]
    holder.__dict__["total"] += 1
    attributes = holder.__dict__
    attributes["seen"] = frozenset()


def rebinds_a_name_read_from_it(holder):
    count = holder.__dict__["count"]
    count += 1
    return count


def locals_namespace(key, value):
    vars()[key] = value
"""


def test_gap_e_look_alikes_pass_in_every_walk(tmp_path: Path) -> None:
    assert _found(tmp_path / "narrow", _ATTRIBUTE_DICT_LOOK_ALIKES) == []
    assert _widened(tmp_path / "widened", _ATTRIBUTE_DICT_LOOK_ALIKES) == []
