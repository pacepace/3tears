"""``docs/concepts.md`` lists what an ``Eval`` takes and what its result answers: each name on it is the code's."""

from __future__ import annotations

import inspect
import re
from pathlib import Path

from threetears.evals import Eval, Result

SECTION = (Path(__file__).parents[1] / "docs" / "concepts.md").read_text(encoding="utf-8").split("\n## ")
SCREEN = next(section for section in SECTION if section.startswith("`Eval` and its result, on one screen"))


def test_the_table_holds_every_argument_once_the_three_every_eval_needs_first() -> None:
    listed = re.findall(r"^\| `(\w+)` \|", SCREEN, re.MULTILINE)
    taken = [name for name in inspect.signature(Eval.__init__).parameters if name != "self"]
    assert listed[:3] == taken[:3]
    assert sorted(listed) == sorted(taken)


def test_every_call_listed_is_one_a_result_answers() -> None:
    called = set(re.findall(r"`result\.(\w+)\(", SCREEN))
    assert called >= {"misses", "results", "exit_code"}
    assert not {name for name in called if not callable(getattr(Result, name, None))}
