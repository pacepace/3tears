"""Reader names: the one name a reader is shown for each id a key names (a check, a measure, a stratum, an arm)."""

from __future__ import annotations

import re
from collections.abc import Mapping
from typing import Literal

from threetears.evals.analysis.report.keys.vocabulary import _criterion, _printed_stratum, _stratum, _task
from threetears.evals.analysis.per_input import kept_for
from threetears.evals.analysis.report.words import (
    arm_tags,
    aspect_stratum_key,
    given_name,
    reader_arm_name,
    text_levers,
    told_apart,
)
from threetears.evals.analysis.style import judged_name
from threetears.evals.analysis.report_input import Arm, ReportInput
from threetears.evals.analysis.report_margins import aspect_of
from threetears.evals.analysis.style import check_names, measure_name
from threetears.evals.kernel.metrics import goal_check_of


# --- reader names: the one name a reader is shown for each id -----------------------------------------------------

#: The kinds of id a reader is given a name for (GENERATOR §6.3: reader names, not identifiers).
NamedKind = Literal["aspect", "measure", "judged", "stratum", "task", "criterion"]


def input_check_name(key: str, report_input: ReportInput) -> str | None:
    """What a report document's page calls the goal check ``key`` reads on a report input, through the one rule its
    tables and its evidence record both name a check by (:func:`~threetears.evals.analysis.style.check_names`):
    the name the input's label declares, else what it tests (``Field accuracy check``), as the code page names it,
    over every check the input reads. The input's label for an undeclared check is its expression, which the writer
    reads.

    :param key: Any measure key.
    :param report_input: The report input.
    :return: The check's name; None for a key that is no goal check's.
    """
    check = goal_check_of(key)
    if check is None:
        return None
    read = {
        expression: measure.label
        for name, measure in report_input.measures.items()
        if (expression := goal_check_of(name)) is not None
    }
    declared = {expression: label for expression, label in read.items() if label and label != expression}
    return check_names([*read, check], declared)[check]


def known_capitals(name: str, report_input: ReportInput) -> str:
    """A name code made from a lower-case id, its initials in the capitals the campaign itself writes them in: a judged
    dimension's ``faq answer`` reads ``FAQ answer`` where the campaign's question or a declared label says ``FAQ`` and
    none says ``faq``. A word the campaign never writes in capitals is left as it is, never guessed.

    :param name: The name, as made from its id.
    :param report_input: The report input, whose question and declared names say how a word is written.
    :return: The name.
    """
    known = kept_for(report_input).get(known_capitals, lambda: _capitals_written(report_input))
    return re.sub(r"\b[a-z]{2,6}\b", lambda word: word[0].upper() if word[0].upper() in known else word[0], name)


def _capitals_written(report_input: ReportInput) -> frozenset[str]:
    """Every short word the campaign's question and declared names write in capitals and nowhere in lower case."""
    declared = [measure.label for measure in report_input.measures.values()]
    declared += [judged.label for judged in report_input.judged.values()]
    declared += [aspect.name for aspect in report_input.aspects]
    said = " ".join(text for text in (report_input.meta.question, *declared) if text)
    return frozenset(re.findall(r"\b[A-Z]{2,6}\b", said)) - {word.upper() for word in re.findall(r"\b[a-z]+\b", said)}


def _measure_reader_name(key: str, report_input: ReportInput) -> str:
    """A measure's or judged dimension's reader name, whichever the key names."""
    if key in report_input.measures:
        return reader_name("measure", key, report_input)
    if key in report_input.judged:
        return reader_name("judged", key, report_input)
    return measure_name(key)


def reader_name(kind: NamedKind, identifier: str, report_input: ReportInput, *, aspect: str | None = None) -> str:
    """The one name a reader is shown for an id: the name the input declares, else the package's reader name for it.

    An aspect, stratum or task by its declared name, else its id with its underscores and dots as spaces
    (:func:`~threetears.evals.analysis.report.words.given_name`); a stratum among its own aspect's strata, two that
    would print alike each by its id (:func:`~threetears.evals.analysis.report.words.stratum_names`); a measure by its
    label (the catalog's reader name), else as :func:`~threetears.evals.analysis.style.measure_name` names it; a judged
    dimension by its declared label, else its name (:func:`~threetears.evals.analysis.report.words.judged_name`); a
    criterion by its label, else its measure's reader name. The ``.name`` and ``.label`` figure keys print the same
    name.

    :param kind: What the id names.
    :param identifier: The id, as the input keys it.
    :param report_input: The report input.
    :param aspect: For a stratum, the aspect whose stratum of that id is named: a stratum id held on more than one
        aspect is a stratum on each, and each aspect may name its own differently. None names the first the input
        holds.
    :return: The reader name.
    :raises KeyError: The input holds no such id of that kind (a stratum: on that aspect).
    """
    if kind == "aspect":
        named = aspect_of(report_input, identifier)
        return given_name(named.id, named.name)
    if kind == "measure":
        label = report_input.measures[identifier].label
        # A goal check the input declares no display name for carries its bare expression as its label: it is named
        # through the written page's one door for a check, as every table header and chart names it.
        if (check := input_check_name(identifier, report_input)) is not None:
            return check
        return measure_name(identifier) if label is None else label
    if kind == "judged":
        label = report_input.judged[identifier].label
        return label or known_capitals(judged_name(identifier), report_input)
    if kind == "stratum":
        return _printed_stratum(report_input, _stratum(report_input, identifier, aspect))
    if kind == "task":
        task = _task(report_input, identifier)
        return given_name(task.id, task.name)
    criterion = _criterion(report_input, identifier)
    return criterion.label or _measure_reader_name(criterion.measure, report_input)


def reader_names(report_input: ReportInput) -> dict[NamedKind, dict[str, str]]:
    """Every id's reader name (:func:`reader_name`), by kind, then id, in the input's order.

    A stratum id held on more than one aspect that the aspects print differently (each declares its own name, or two
    of one aspect's ids would print alike there) is a name for each: keyed by the stem its figure keys take on that
    aspect (``aspects.<aspect>.strata.<id>``), so no aspect's name of it is dropped. One every aspect prints alike is
    keyed by its id.

    :param report_input: The report input.
    :return: Aspects, measures, judged dimensions, strata, tasks and criteria, each kind present only where the input
        holds one.
    """
    ids: dict[NamedKind, list[str]] = {
        "aspect": [aspect.id for aspect in report_input.aspects],
        "measure": list(report_input.measures),
        "judged": list(report_input.judged),
        "stratum": [stratum.id for stratum in report_input.strata],
        "task": [task.id for task in report_input.tasks],
        "criterion": [criterion.id for criterion in report_input.criteria],
    }
    return {
        kind: (
            _strata_names(report_input)
            if kind == "stratum"
            else {identifier: reader_name(kind, identifier, report_input) for identifier in dict.fromkeys(held)}
        )
        for kind, held in ids.items()
        if held
    }


def _strata_names(report_input: ReportInput) -> dict[str, str]:
    """Each stratum's reader name, by id, or by its aspect's stem where its aspects print one id differently."""
    printed: dict[str, dict[str | None, str]] = {}
    for stratum in report_input.strata:
        printed.setdefault(stratum.id, {}).setdefault(stratum.aspect, _printed_stratum(report_input, stratum))
    named: dict[str, str] = {}
    for identifier, by_aspect in printed.items():
        if len(set(by_aspect.values())) == 1:
            named[identifier] = next(iter(by_aspect.values()))
            continue
        for aspect, name in by_aspect.items():
            named[identifier if aspect is None else aspect_stratum_key(aspect, identifier)] = name
    return named


def page_arm_names(report_input: ReportInput) -> dict[str, str]:
    """The name a page prints for each arm, read at render time: its declared short name, else its alias read by
    :func:`~threetears.evals.analysis.report.words.reader_arm_name` (a cut level by its lever, a level the arm did not
    set ``not changed``), told apart by its tag where two arms then read alike
    (:func:`~threetears.evals.analysis.report.words.told_apart`), else its id. The input itself is never renamed: a
    snapshot's id is its content's digest. The page, its blocks, the analyst's cited figures and the store gate all
    read arms by these names.

    The names are pure in the input, which is frozen, so they are read once per input
    (:func:`~threetears.evals.analysis.per_input.kept_for`); each caller gets its own copy.

    :param report_input: The report input.
    :return: Arm id -> its name on the page.
    """
    return dict(kept_for(report_input).get(_page_arm_names, lambda: _page_arm_names(report_input)))


#: A character that marks an arm's id as an id where the page prints the arm by another name: every id mark, and a
#: hyphen or a digit. Prose joins words with a hyphen ("cost-per-reply"), so a hyphen alone marks nothing in an
#: aspect's or a measure's id; an arm's id is the campaign's label for a run (``fanout-1``), and where the page prints
#: the arm otherwise (``fanout 1``), that label is never a reader's word.
_ARM_ID_MARKS = re.compile(r"[-\d_.:/=()\[\]\"]")


def internal_arm_ids(report_input: ReportInput) -> dict[str, str]:
    """Each arm's id a reader is never shown: one that differs, case-folded, from the name the page prints for its arm
    (:func:`page_arm_names`), its alias and its served model, and holds
    an id mark, a hyphen or a digit. A model arm, whose id is its served model's name, is the reader's word; a lever
    arm's id is not. The alias exempts nothing beyond the printed name it falls back to: an input built from a run
    sets every arm's alias to its id.

    :param report_input: The report input.
    :return: Each such id, to the name the page prints for its arm.
    """
    found: dict[str, str] = {}
    page = page_arm_names(report_input)
    for arm in report_input.arms:
        printed = page[arm.id]
        names = {name.casefold() for name in (printed, printed_arm_name(arm), arm.served_model) if name}
        if arm.id.casefold() not in names and _ARM_ID_MARKS.search(arm.id):
            found[arm.id] = printed
    return found


def arms_shown(text: str, report_input: ReportInput) -> str:
    """A sentence the pipeline stored, naming each arm as the page does: its sentences name an arm by its id, which is
    the campaign's label for it, and a page that prints one is refused by its own check (:func:`internal_arm_ids`).

    :param text: The stored sentence, code's own words.
    :param report_input: The report input.
    :return: The sentence, each id a reader is never shown replaced by the name the page prints.
    """
    shown = internal_arm_ids(report_input)
    if not shown:
        return text
    # The longest first, so an id another opens on is never cut in two.
    ids = "|".join(re.escape(arm) for arm in sorted(shown, key=len, reverse=True))
    return re.sub(rf"(?<![\w-])(?:{ids})(?![\w-])", lambda found: shown[found.group()], text)


def _page_arm_names(report_input: ReportInput) -> dict[str, str]:
    """The names :func:`page_arm_names` reads, worked out of the input."""
    arms = report_input.arms
    control = next((arm.id for arm in arms if arm.role == "control"), None)
    tags = arm_tags([arm.id for arm in arms], control)
    text = text_levers(arm.settings for arm in arms)
    printed = {arm.id: printed_arm_name(arm) for arm in arms}
    names = {
        arm.id: printed[arm.id]
        if arm.short_name
        else reader_arm_name(printed[arm.id], arm.settings, text=text, declared=report_input.lever_names)
        for arm in arms
    }
    return told_apart(names, tags, {key for key in names if names[key] != printed[key]})


def prose_arm_names(report_input: ReportInput, computed: Mapping[str, str] | None = None) -> dict[str, str]:
    """The name prose writes for each arm: its page name alone. Its letter tag stays in tables and charts, where a
    reader looks it up; in a sentence it is a code the reader has to skip. Only where another arm would read alike does
    prose carry the tag, since the sentence would otherwise name either.

    :param report_input: The report input.
    :param computed: Each arm's short name as its page computed it, by id, for an arm that declares none.
    :return: Arm id -> its name in a sentence.
    """
    arms, page = report_input.arms, page_arm_names(report_input)
    control = next((arm.id for arm in arms if arm.role == "control"), None)
    names = {arm.id: arm.short_name or (computed or {}).get(arm.id) or page[arm.id] for arm in arms}
    return told_apart(names, arm_tags([arm.id for arm in arms], control), names.keys())


def printed_arm_name(arm: Arm) -> str:
    """The name a page prints for an arm: its declared short name, else its alias, else its id.

    Every page passes these names to :func:`render`, so ``{arm:<id>}`` prints this.

    :param arm: The arm.
    :return: Its name on the page.
    """
    return arm.short_name or arm.name or arm.id


__all__ = [
    "NamedKind",
    "arms_shown",
    "input_check_name",
    "internal_arm_ids",
    "known_capitals",
    "page_arm_names",
    "printed_arm_name",
    "prose_arm_names",
    "reader_name",
    "reader_names",
]
