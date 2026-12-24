"""What an arm was set to, in words a reader cannot take for its opposite: the one owner of how a setting is said.

**Not set is not empty.** A level a run left unset is stored as a placeholder
(:data:`~threetears.evals.kernel.host.kinds.NO_VALUE_DISPLAY`), and so is one it set to nothing
(:data:`~threetears.evals.kernel.host.kinds.EMPTY_VALUE_DISPLAY`). They are different facts. An unset setting leaves in
place whatever the subject or its provider already has, so it reads ``not changed``, with what stayed in place where the
host says (``the subject's own directives``), else ``its own``. An empty one was taken away, and reads ``empty``. A
page, a tool or an editor that printed ``none`` for both would say an arm ran without something it had. Neither
placeholder is ever shown (owner ruling, 2026-11-07).

**A long text is said by what differs.** A stored level's display is a label, cut short, and two long texts alike at
their start are cut alike. Where the evidence holds the texts whole (``Arm.setting_texts``), one arm's is the base: the
control's or the reference's where that one sets the text, else the arm whose text the others are closest to. Every other
arm's is said as what it adds to the base and leaves out of it, sentence by sentence (:func:`setting_changes`). Where a
text is not held whole, that is said.
"""

from __future__ import annotations

import difflib
import json
import re
from collections.abc import Mapping, Sequence
from dataclasses import dataclass

from threetears.evals.analysis.arms import ELISION
from threetears.evals.analysis.per_input import kept_for
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import Arm, ReportInput, SettingValue
from threetears.evals.analysis.report.keys.names import page_arm_names
from threetears.evals.analysis.report.level_words import EMPTY, is_empty, is_unset, unset_said
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.style import lever_reader_name

__all__ = [
    "against_said",
    "arm_is_said",
    "arm_setting_said",
    "is_stored_object",
    "left_alone",
    "setting_changes",
    "setting_name",
]

#: What a stored value cut short says of the rest.
_CUT_SAID = "the rest was not stored"

#: A stored object that sets nothing.
_NOTHING_SET = "nothing set"

#: The setting naming an arm's model.
_MODEL = "model"

#: The part the arm the others are read against plays, and one that ran with every setting the arms differ on left alone.
BASE_IS = {"control": "the control", "reference": "the reference"}
NOTHING_CHANGED = "nothing changed for this run"

#: Where one sentence ends and the next begins, or one line does.
_SENTENCE_END = re.compile(r"(?<=[.!?])\s+|\n+")


def setting_name(report_input: ReportInput, setting: str) -> str:
    """A setting as a reader is shown it (:func:`~threetears.evals.analysis.style.lever_reader_name`, the one source a
    computed arm name reads too): the name the input stores for its lever (``lever_names``) or for the factor its id
    keys (``Reasoning budget``), else its id read as words where nothing declares it.

    :param report_input: The report input.
    :param setting: The setting's id.
    :return: Its name.
    """
    declared = report_input.lever_names | {factor.id: factor.name for factor in report_input.factors if factor.name}
    return lever_reader_name(setting, declared)


# --- one value ------------------------------------------------------------------------------------------------------


def _stored_object(text: str) -> tuple[dict[str, object], bool] | None:
    """The JSON object a stored setting holds, and whether it was cut short: one that ends on an ellipsis is read up to
    its last whole entry. None for any other text."""
    if not text.startswith("{"):
        return None
    cut = text.endswith(ELISION)
    body = text.removesuffix(ELISION).rstrip(", ")
    while body:
        try:
            read = json.loads(f"{body}}}" if cut else body)
        except json.JSONDecodeError:
            # NOSILENT: an entry the cut fell inside is dropped, and the words say the value was cut short; text that is
            # no JSON at all is returned as it is.
            if not cut or "," not in body:
                return None
            body = body.rpartition(",")[0]
            continue
        return (read, cut) if isinstance(read, dict) else None
    return None


def _listed(items: Sequence[str]) -> str:
    *first, last = items
    return f"{', '.join(first)} and {last}" if first else last


def _entry_said(key: str, value: object) -> str:
    """One entry of a stored object in words: a provider routing's by what it does, any other by its name and value."""
    several = [str(item) for item in value] if isinstance(value, list) else []
    if several and key == "only":
        return f"served by {_listed([label_case(item) for item in several])} only"
    if several and key == "order":
        return f"asks {', then '.join(label_case(item) for item in several)}"
    if several and key == "ignore":
        return f"never served by {_listed([label_case(item) for item in several])}"
    if key == "allow_fallbacks" and isinstance(value, bool):
        return "fallback allowed" if value else "no fallback"
    if isinstance(value, bool):
        said = "yes" if value else "no"
    elif isinstance(value, dict):
        said = f"({_object_said(value)})"
    else:
        said = _listed(several) if several else str(value)
    return f"{lever_reader_name(key)} {said}"


def _object_said(held: Mapping[str, object]) -> str:
    """A stored object in words, who serves it first; an entry that is null or empty says nothing, so it is left out."""
    first = ("only", "order", "ignore")
    kept = {key: value for key, value in held.items() if value is not None and value != [] and value != {}}
    return (
        ", ".join(_entry_said(key, kept[key]) for key in sorted(kept, key=lambda key: key not in first)) or _NOTHING_SET
    )


def is_stored_object(value: SettingValue) -> bool:
    """Whether a value is a JSON object, which is said in other words than it is stored in.

    :param value: The setting's value.
    :return: Whether :func:`setting_said` words it from its entries.
    """
    return _stored_object(str(value).strip()) is not None


def setting_said(value: SettingValue, *, unset_means: str | None = None, whole: str | None = None) -> str:
    """A setting's value as a person would say it: one the run did not set ``not changed (its own)``, one it set to
    nothing ``empty``, a stored JSON object in words (``served by Anthropic only, no fallback``), a list by how much it
    holds (``set to a text of 14 entries``), anything else as written.

    :param value: The setting's value, as the input stores it.
    :param unset_means: What an unset level leaves in place, as the host says (``ReportInput.unset_means``).
    :param whole: The value's whole text, where its display is cut and the input holds it (``Arm.setting_texts``).
    :return: The words.
    """
    if is_unset(value):
        return unset_said(unset_means)
    if is_empty(value):
        return EMPTY
    text = (whole if whole is not None else str(value)).strip()
    held = _stored_object(text)
    if held is not None:
        said, cut = held
        return f"{_object_said(said)}; {_CUT_SAID}" if cut else _object_said(said)
    if whole is not None:
        return f"set to a text of {_size(whole)}"
    if text.startswith("[") and text.endswith(ELISION):
        return f"set to a list whose text is not held whole: {text}"
    return text


def arm_setting_said(report_input: ReportInput, arm: Arm, setting: str) -> str:
    """One of an arm's settings in words (:func:`setting_said`), with what the input holds of it.

    :param report_input: The report input.
    :param arm: The arm.
    :param setting: The setting, one the arm states.
    :return: The words.
    """
    return setting_said(
        arm.settings[setting],
        unset_means=report_input.unset_means.get(setting),
        whole=arm.setting_texts.get(setting),
    )


# --- long texts, by what differs ------------------------------------------------------------------------------------


@dataclass(frozen=True)
class SettingChange:
    """What one arm was set to on one setting, as a writer is told it.

    :ivar setting: The setting's id.
    :ivar name: Its reader name.
    :ivar said: What it is, in a few words (:func:`setting_said`), read against the base where there is one.
    :ivar base: The arm whose text this one is said against, by id; None where this text is said whole or has none.
    :ivar adds: The sentences this text holds and the base's does not, in order.
    :ivar leaves_out: The sentences the base's holds and this one does not, in order.
    :ivar text: The text whole, the entries the arms differ in first; empty for a level said in full already, and for
        one whose text the input does not hold.
    """

    setting: str
    name: str
    said: str
    base: str | None = None
    adds: tuple[str, ...] = ()
    leaves_out: tuple[str, ...] = ()
    text: str = ""


def _entries(text: str) -> list[str]:
    """A text by its parts: a JSON list's items, each as it would be read, a JSON object's entries, else the text."""
    try:
        read = json.loads(text)
    except json.JSONDecodeError:
        # NOSILENT: a text that is no JSON is its own one entry, which is what most settings hold.
        return [text.strip()]
    if isinstance(read, dict):
        return [f"{key}: {_item(value)}" for key, value in read.items()]
    return [_item(item) for item in read] if isinstance(read, list) else [text.strip()]


def _item(value: object) -> str:
    """One item of a stored list or object as it would be read."""
    if isinstance(value, dict):
        return "; ".join(f"{key}: {_item(held)}" for key, held in value.items())
    return value if isinstance(value, str) else json.dumps(value, ensure_ascii=False)


def _sentences(text: str) -> list[str]:
    return [said.strip() for entry in _entries(text) for said in _SENTENCE_END.split(entry) if said.strip()]


def _size(text: str) -> str:
    entries = _entries(text)
    characters = f"{FixedForms().count(sum(len(entry) for entry in entries)).text} characters"
    return f"{len(entries)} entries, {characters}" if len(entries) > 1 else characters


def _moved(base: Sequence[str], other: Sequence[str]) -> tuple[tuple[str, ...], tuple[str, ...]]:
    """What ``other`` adds to ``base`` and what it leaves out of it, in order."""
    adds: list[str] = []
    out: list[str] = []
    for step, start, end, first, last in difflib.SequenceMatcher(None, base, other, autojunk=False).get_opcodes():
        if step != "equal":
            out += base[start:end]
            adds += other[first:last]
    return tuple(adds), tuple(out)


def _base(texts: Mapping[str, str], preferred: str | None) -> str | None:
    """The arm whose text the others are said against: the preferred one where it sets one, else the one whose text is
    the fewest sentences from all the others'; None where fewer than two set one."""
    if len(texts) < 2:
        return None
    if preferred in texts:
        return preferred
    said = {arm: _sentences(text) for arm, text in texts.items()}
    away = {
        arm: sum(len(part) for other in said for part in _moved(said[arm], said[other]) if other != arm) for arm in said
    }
    return min(away, key=lambda arm: away[arm])


def _differing_first(text: str, others: Sequence[str]) -> str:
    """A text's entries as lines, those the other texts do not all hold first, each numbered by its own place."""
    entries = _entries(text)
    if len(entries) == 1:
        return entries[0]
    shared = [set(_entries(other)) for other in others]
    placed = [(all(entry in held for held in shared), place, entry) for place, entry in enumerate(entries, start=1)]
    ordered = sorted(placed, key=lambda one: one[0]) if others else placed
    return "\n".join(f"{place}. {entry}" for _, place, entry in ordered)


def setting_changes(report_input: ReportInput) -> dict[str, list[SettingChange]]:
    """What each arm was set to on every setting the arms differ on, its model left out (this module's account).

    :param report_input: The report input.
    :return: Arm id -> its settings, each arm's in the order the input states them.
    """
    kept: dict[str, list[SettingChange]] = kept_for(report_input).get(
        setting_changes, lambda: _setting_changes(report_input)
    )
    return kept


def _setting_changes(report_input: ReportInput) -> dict[str, list[SettingChange]]:
    arms = report_input.arms
    first = report_input.base_arm
    changes: dict[str, list[SettingChange]] = {arm.id: [] for arm in arms}
    for setting in dict.fromkeys(name for arm in arms for name in arm.settings if name != _MODEL):
        name = setting_name(report_input, setting)
        texts = {arm.id: arm.setting_texts[setting] for arm in arms if setting in arm.setting_texts}
        base = _base(texts, first.id if first is not None else None)
        for arm in arms:
            if setting not in arm.settings:
                continue
            whole = texts.get(arm.id)
            said = arm_setting_said(report_input, arm, setting)
            if whole is None or is_stored_object(whole):
                changes[arm.id].append(SettingChange(setting, name, said))
                continue
            others = [text for other, text in texts.items() if other != arm.id]
            text = _differing_first(whole, others)
            if base is None or arm.id == base:
                changes[arm.id].append(SettingChange(setting, name, said, text=text))
                continue
            adds, out = _moved(_sentences(texts[base]), _sentences(whole))
            changes[arm.id].append(SettingChange(setting, name, said, base, adds, out, text))
    return changes


def against_said(change: SettingChange, names: Mapping[str, str]) -> str:
    """One arm's setting in a few words, a text said against another arm's by how much it changes in it: ``V0's text, 1
    sentence added and 1 left out``.

    :param change: What the arm was set to.
    :param names: Each arm's name on the page, by id.
    :return: The words.
    """
    if change.base is None:
        return change.said
    added, out = len(change.adds), len(change.leaves_out)
    moved = [f"{added} {'sentence' if added == 1 else 'sentences'} added"] if added else []
    if out:
        noun = "" if moved else " sentence" if out == 1 else " sentences"
        moved.append(f"{out}{noun} left out")
    return (
        f"{names[change.base]}'s text, {' and '.join(moved)}" if moved else f"the same words as {names[change.base]}'s"
    )


def left_alone(report_input: ReportInput, arm: Arm) -> bool:
    """Whether the arm the others are read against changed none of the settings they differ on, and nothing describes it:
    all there is to say of it is that nothing changed.

    :param report_input: The report input.
    :param arm: The arm.
    :return: Whether it did.
    """
    settings = [setting for setting in arm.settings if setting != _MODEL]
    return not arm.description and bool(settings) and all(is_unset(arm.settings[setting]) for setting in settings)


def arm_is_said(report_input: ReportInput, arm: Arm, *, values: bool = True) -> str:
    """What an arm is, as a sentence: that it is the one the others are read against, where it is, then what it was set
    to: its description where the campaign gives one, else each setting the arms differ on, the ones it did not change
    said together. ``The reference: nothing changed for this run (its own directives and goals)`` where it left alone
    every one of them.

    :param report_input: The report input.
    :param arm: The arm.
    :param values: Whether to say the values and the sizes too; False where each is listed beside this by its key.
    :return: The words, with no full stop; empty where nothing is known past the arm's name.
    """
    base = report_input.base_arm
    setup = _setup_said(report_input, arm, values=values)
    if base is None or base.id != arm.id:
        return setup
    part = BASE_IS["control" if arm.role == "control" else "reference"]
    if left_alone(report_input, arm):
        settings = [setting for setting in arm.settings if setting != _MODEL]
        said = [report_input.unset_means[setting] for setting in settings if setting in report_input.unset_means]
        rest = [setting_name(report_input, setting) for setting in settings if setting not in report_input.unset_means]
        setup = f"{NOTHING_CHANGED} ({_listed([*said, *([f'its own {_listed(rest)}'] if rest else [])])})"
    return f"{part}: {setup}" if setup else ""


def _setup_said(report_input: ReportInput, arm: Arm, *, values: bool) -> str:
    if arm.description:
        return arm.description.strip().rstrip(".")
    names = page_arm_names(report_input)
    unset: dict[str, list[str]] = {}
    said: list[str] = []
    for change in setting_changes(report_input)[arm.id]:
        if is_unset(arm.settings[change.setting]):
            unset.setdefault(change.said, []).append(change.name)
        elif values:
            said.append(f"{change.name}: {against_said(change, names)}")
        elif change.text:
            text = "a text given to it" if change.base is None else f"{names[change.base]}'s text, changed"
            said.append(f"{change.name}: {text}")
    return "; ".join([*(f"{_listed(names)} {words}" for words, names in unset.items()), *said])
