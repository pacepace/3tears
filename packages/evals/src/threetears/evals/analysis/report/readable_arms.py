"""An arm nobody labelled, named by what it changed: the input every tool, page and check reads it from.

A campaign may leave an arm without a label, and code then spells one from its levels. A level that is a long text is cut
in that spelling, so the arm's id and name are a piece of the text: nothing a reader can use, and nothing a writer can
type in a figure key (it may hold a brace or a bar, which the grammar reads). :func:`readable_arms` names such an arm by
what it changed from the arm the others are read against, never by the text: ``changed directives``, with a level short
enough to print whole beside it (``temperature 0.7``), and a number where two arms would read alike (``changed directives
1``, ``changed directives 2``). The name is its id too, everywhere in the input, so a key, a tool's parameter, a block's
query and a page all take the one form a result prints.

**It is a view, read off the frozen input and never stored.** A snapshot keeps its input as it was frozen, and its digest
is checked on that; the campaign's own label for the arm does not move. The view is pure in the input, so an arm reads by
one name however often it is read.

**One change is stated once.** A host that records both a setting and what it resolved into gives an arm two levers
holding one text. The view keeps the setting a launch turned.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Any

from threetears.evals.analysis.arms import elide_level
from threetears.evals.analysis.report.setting_words import arm_setting_said, setting_name
from threetears.evals.analysis.report.words import cut_level, joined_change
from threetears.evals.analysis.report_input import Arm, ReportInput, SettingValue

__all__ = ["readable_arms"]

#: The setting naming an arm's model.
_MODEL = "model"

#: What a figure key's grammar reads, so no id a writer types may hold.
_GRAMMAR = frozenset("{}|")


def readable_arms(report_input: ReportInput) -> ReportInput:
    """The input with every arm whose name is a piece of a setting's text named by what it changed (this module's
    account); the input itself where no arm's is, which is any campaign whose arms carry labels.

    :param report_input: The report input, as it was frozen.
    :return: The input to read.
    """
    spelled = [arm for arm in report_input.arms if _spelled_from_text(arm)]
    if not spelled:
        return report_input
    once = report_input.model_copy(
        update={
            "arms": [
                arm.model_copy(update={"settings": _said_once(report_input, arm)}) if arm in spelled else arm
                for arm in report_input.arms
            ]
        }
    )
    taken = {arm.id for arm in report_input.arms if arm not in spelled}
    named = _numbered({arm.id: _change_said(once, arm) for arm in once.arms if arm.id not in taken}, taken)
    # The id first: a name is spelled as the id is, but for its levers' names, and neither may be left in a sentence.
    written = {old: named[arm.id] for arm in spelled for old in (arm.id, arm.name) if old}
    document = once.model_dump(mode="json", by_alias=True)
    # One arm's spelling may open another's, so the longest that fits is the one meant.
    old = re.compile("|".join(re.escape(one) for one in sorted(written, key=len, reverse=True)))
    return ReportInput.model_validate(_renamed(document, old, written))


def _spelled_from_text(arm: Arm) -> bool:
    """Whether code spelled the arm's id or name from a level that cannot be printed or typed whole."""
    levels = [value for value in arm.settings.values() if isinstance(value, str)]
    return any(
        elide_level(level).casefold() in text.casefold()
        for level in levels
        if cut_level(level) or _GRAMMAR & set(level)
        for text in (arm.id, arm.name or "")
    )


def _said_once(report_input: ReportInput, arm: Arm) -> dict[str, SettingValue]:
    """An arm's settings without a resolved one that holds the same text as the setting written into it: the one the
    input names as its knob, else, on an input that names none, the one the arm the others are read against states."""
    knobs = {surface.rpartition(":")[2]: knob for surface, knob in report_input.caveats.knobs.items()}
    base = report_input.base_arm
    stated = base.settings if base is not None else {}
    kept = dict(arm.settings)
    for setting, value in arm.settings.items():
        twins = [other for other, held in kept.items() if other != setting and held == value and cut_level(str(held))]
        if knobs.get(setting) in twins or (setting not in stated and any(twin in stated for twin in twins)):
            del kept[setting]
    return kept


def _change_said(report_input: ReportInput, arm: Arm) -> str:
    """What an arm changed from the arm the others are read against, in a few words; for that arm itself, its part."""
    base = report_input.base_arm
    if base is not None and base.id == arm.id:
        return "control" if arm.role == "control" else "reference"
    texts: list[str] = []
    whole: list[str] = []
    for setting, value in arm.settings.items():
        if setting == _MODEL:
            if base is None or base.settings.get(_MODEL) != value:
                whole.append(str(value))
            continue
        if (
            base is not None
            and setting in base.settings
            and base.settings[setting] == value
            and not cut_level(str(value))
        ):
            continue
        name, said = setting_name(report_input, setting), arm_setting_said(report_input, arm, setting)
        if cut_level(str(value)) or cut_level(said):
            texts.append(name)
        else:
            whole.append(f"{name} {said}")
    return joined_change(texts, whole)


def _numbered(names: Mapping[str, str], taken: set[str]) -> dict[str, str]:
    """Names with each of several alike, or one another arm holds, numbered in the arms' order."""
    worn = list(names.values())
    count: dict[str, int] = {}
    apart: dict[str, str] = {}
    for arm, name in names.items():
        if worn.count(name) == 1 and name not in taken:
            apart[arm] = name
            continue
        count[name] = count.get(name, 0) + 1
        apart[arm] = f"{name} {count[name]}"
    return apart


def _renamed(held: Any, old: re.Pattern[str], written: Mapping[str, str]) -> Any:
    """A document with each old spelling written as its new name, in every key and every text that holds it."""
    if isinstance(held, dict):
        return {_renamed(key, old, written): _renamed(value, old, written) for key, value in held.items()}
    if isinstance(held, list):
        return [_renamed(value, old, written) for value in held]
    return old.sub(lambda found: written[found.group()], held) if isinstance(held, str) else held
