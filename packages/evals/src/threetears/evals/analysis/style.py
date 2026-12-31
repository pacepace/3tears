"""How a report speaks: one place for the names, the glossary and the rules every rendered sentence is held to.

The renderer (:mod:`threetears.evals.analysis.report`) reads this module for every sentence code writes on a page.

- :func:`humanize` is the one seam an identifier passes through on its way to a reader: a model id, an arm, a judged
  dimension, a case, a provider. :data:`HUMANIZE_OVERRIDES` names exceptions by hand. A check expression is code and
  never passes through it: :func:`measure_name` names a check's measure by the name :func:`check_names` gives it (the
  caller passes it as ``declared=``, read off the bundle), and no header or lead prints a check's expression; the
  page's glossary carries it, once, as the definition of the check's name (:func:`check_definition`).
- :class:`ArmName` names an arm twice: in full on its first mention (``deepseek-v4.1-flash (production, control)``)
  and by its given label after that (``production``).
- :func:`arm_display_name` is the one rule a name code computed from an arm's levers is printed by, on every page:
  ``Fanout 2``, never ``fanout 2`` beside a ``Fanout 2`` elsewhere.
- :data:`GLOSSARY` defines every term of art a page uses, once, in one plain sentence.
- :func:`lint_prose` holds a sentence to the rules. The package's own tests apply them to the text code writes (the
  page, whole); a host may apply them to its own. Nothing here reads, rewrites or drops what a model wrote; the
  writer's skill states the same rules, and a host's report_writer eval can measure whether a report keeps them, on
  the dimensions its rubric declares.
"""

from __future__ import annotations

import ast
import functools
import re
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from datetime import datetime
from typing import TYPE_CHECKING, Literal

from threetears.evals.analysis.arms import arm_names
from threetears.evals.analysis.luck import LUCK_EDGE
from threetears.evals.analysis.stats import EVIDENCE_STEPS, SIGNIFICANCE_ALPHA
from threetears.evals.kernel.declaration import CampaignArm, resolve_control_arm
from threetears.evals.kernel.metrics import MATCH_MEASURE, MetricDescriptor, goal_check_of
from threetears.evals.kernel.numbers import spell_share
from threetears.evals.schema.models import OUTCOME_DIM_ID, TRANSCRIPT_DIM_ID
from threetears.evals.schema.lever_words import lever_id_words
from threetears.evals.schema.goal_grammar import (
    ACTION_BUILTINS,
    FIRE_PREDICATES,
    PATH_ROOTS,
    REFUSAL_BUILTINS,
    WORLD_ROOT,
)

if TYPE_CHECKING:
    from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
    from threetears.evals.analysis.campaign_bundle import CampaignBundle

#: What :func:`humanize` names.
HumanizeKind = Literal["model", "arm", "dimension", "case", "provider"]

#: Names fixed by hand, by kind and identifier, ahead of every rule below.
HUMANIZE_OVERRIDES: dict[tuple[str, str], str] = {
    ("dimension", "__outcome__"): "outcome",
    ("dimension", "__transcript__"): "transcript",
}

#: The longest a case label runs before a page names the case by its number instead.
CASE_LABEL_CHARS = 40

_LABELLED = re.compile(r"^(?P<model>\S+) \((?P<label>[^()]+)\)$")
#: What marks a name as code (a check expression) rather than an identifier: a call, a comparison or a quote.
_EXPRESSION = re.compile(r"[()<>=\"']")
_PAIR = re.compile(r"^(?P<axis>[\w.-]+)=(?P<level>.+)$")
#: What marks a case label as no name: whitespace (a sentence, or a stratum before a label), the run of hex a
#: generated id carries, or a bare number, which a sentence would read as a count.
_NOT_A_NAME = re.compile(r"\s|[0-9a-f]{12,}|^\d+$")


def page_date(stamp: str) -> str:
    """A date or an ISO-8601 instant in the one form every page dates in (``14 Oct 2026``), or as given when it does
    not parse.

    :param stamp: The date or instant, as stored.
    :return: The date as a page prints it.
    """
    try:
        moment = datetime.fromisoformat(stamp)
    except ValueError:
        # NOSILENT: an unparseable stamp is printed as stored rather than dropped or reformatted.
        return stamp
    return f"{moment.day} {moment:%b %Y}"


def humanize(kind: HumanizeKind, identifier: str) -> str:
    """An identifier as a reader is shown it after its first mention.

    :param kind: What the identifier names.
    :param identifier: The identifier as stored.
    :return: A model id without its vendor prefix; an arm by its given label (else its model id, vendor dropped), its
        ``axis=level`` pairs read as words; a dimension with its underscores as spaces, but a check expression (a
        call, a comparison, a quote) as written, since it is code; a case label where it reads as a name someone
        gave (``double-charge``: one token, not a generated id, not a bare number — empty for a dump, a sentence or
        an id, so the caller names the case by number); a provider as given.
    """
    if (kind, identifier) in HUMANIZE_OVERRIDES:
        return HUMANIZE_OVERRIDES[(kind, identifier)]
    text = " ".join(identifier.split())
    if kind == "model":
        return text.rsplit("/", 1)[-1]
    if kind == "arm":
        return arm_name(text).label
    if kind == "dimension":
        if _EXPRESSION.search(text):
            return text
        return re.sub(r"[_.]+", " ", text).strip() or text
    if kind == "case":
        return "" if is_dump(text) or _NOT_A_NAME.search(text) else text
    return text


def code(text: str) -> str:
    """``text`` as a code span: what a reader copies, never reworded."""
    return f"`{text}`" if "`" not in text else text


#: What a page calls a goal check its template names nothing and whose expression names no subject a reader can read
#: (:func:`_check_subject`): numbered where an aspect reads several such.
GOAL_CHECK = "Goal check"


def check_held(name: str, descriptor: MetricDescriptor, *, failed: bool = False) -> str:
    """A check that is no goal check, in the one wording every page gives it: the measure by the name the page gives
    it and a value it holds. A pass rule names the value a trial must hold to pass, ``Never topped up is false``; a
    trial's failure names the other, ``Never topped up is true``, which fails it
    (:func:`~threetears.evals.kernel.scoring.failed_checks`): a label match fails on false, a pass/fail scorer on its
    worse end. A pass/fail scorer's value is its grade, 1 or 0, written as a pass rule writes its rubric level: a
    digit of the rule, no figure.

    :param name: The check measure's key: the label (``match``), or a measure its descriptor calls a check
        (:attr:`~threetears.evals.kernel.metrics.MetricDescriptor.is_check`).
    :param descriptor: Its descriptor.
    :param failed: Word the value that fails the trial rather than the one that passes it.
    :return: The check at that value.
    """
    passes = (name == MATCH_MEASURE or descriptor.higher_is_better is not False) != failed
    if name == MATCH_MEASURE or descriptor.data_type == "boolean":
        held = "true" if passes else "false"
    else:
        held = "1" if passes else "0"
    return f"{measure_name(name, descriptor.reader_name)} is {held}"


def measure_name(name: str, reader_name: str | None = None, *, declared: str | None = None) -> str:
    """A measure as a page names it, in every header and every lead.

    A goal check's measure is named by ``declared``: the name its aspect's bundle gives it
    (:meth:`~threetears.evals.analysis.bundle.schema.AnalysisContextBundle.check_name`), the display name its template
    declares (``EvalTemplate.goal_check_names``), else what it tests (``Refund amount check``, :func:`check_names`).
    The bundle's ``measure_catalog`` never carries it, since the catalog is in every fingerprint. With none passed, a
    check is named by what it tests alone. Never by its expression, which a long check makes a paragraph in a header,
    and never by the catalog's rate name ("Pass rate of …"), since a single trial's failure has no rate: the expression
    is the glossary's definition of the name (:func:`check_definition`). Any other measure by its reader name, else its
    key humanized; ``declared`` names checks only.

    :param name: The measure's key.
    :param reader_name: Its reader-facing name, when the catalog carries one. Never read for a goal check.
    :param declared: A goal check's name on its aspect, or None for none given.
    :return: The name.
    """
    if (check := goal_check_of(name)) is not None:
        return declared if declared is not None else check_names([check], {})[check]
    return reader_name or humanize("dimension", name)


def judged_name(dimension: str, declared: str | None = None) -> str:
    """A judged dimension's name, the one rule every surface names it by: the label its input declares for it
    (``Judged.label``) wherever one is declared, on a chart, a table, a figure key and in prose alike; else its name as
    :func:`measure_name` spells it (``reply stays on topic``). Unmarked: a heading adds the judged mark
    (:func:`~threetears.evals.analysis.report.words.judged_heading`), and a label its capital
    (:func:`~threetears.evals.analysis.report.words.label_case`).

    :param dimension: The dimension, as the rubric names it.
    :param declared: The label its input declares, or None for none.
    :return: The name.
    """
    return declared or measure_name(dimension)


def _action_word(builtin: str | None) -> str | None:
    """The word a call predicate's subject takes after its action (``Send message calls``), read off the goal
    grammar's own sets, so a builtin the grammar gains is named as its set's are: ``refusals`` for a builtin reading
    the calls a tool refused, ``calls`` for any other naming an action, ``firing`` for an event predicate; None for a
    builtin naming no action."""
    if builtin in REFUSAL_BUILTINS:
        return "refusals"
    if builtin in ACTION_BUILTINS:
        return "calls"
    if builtin in FIRE_PREDICATES:
        return "firing"
    return None


#: The roots a path names no subject under: a case parameter (``variation``), the expectation a check holds the end
#: state to rather than what it tests, and the element a generator binds. A path under the end state's root
#: (``state.refund.amount``) names its subject with that root dropped.
_NO_SUBJECT_ROOTS = PATH_ROOTS - {WORLD_ROOT}


def _path(node: ast.expr) -> list[str] | None:
    """A dotted path's names (``state.refund.amount`` -> ``[state, refund, amount]``), indexes skipped; None for any
    other node."""
    names: list[str] = []
    while True:
        if isinstance(node, ast.Attribute):
            names.append(node.attr)
            node = node.value
        elif isinstance(node, ast.Subscript):
            node = node.value
        elif isinstance(node, ast.Name):
            names.append(node.id)
            return names[::-1]
        else:
            return None


#: A literal a call predicate's action is read from: a dotted identifier (``support.send_message``). Any other text is a
#: host's words, never a name's: a name is built from identifiers only, so no literal's markup reaches a page.
_IDENTIFIER = re.compile(r"[A-Za-z_][A-Za-z0-9_]*(?:\.[A-Za-z_][A-Za-z0-9_]*)*")

#: The most subjects a check's name joins (``Send message or reply check``); a check reading more is a goal check.
_MOST_SUBJECTS = 2

#: How many goal checks' subjects :func:`_check_subject` keeps read, the most recently asked first. A page names each
#: of its checks several times, so the reading is kept; a long-running host reads checks without end (every template
#: it seeds, every page it renders), so what is kept is bounded: a few hundred checks a page, many pages' worth held,
#: each entry a short expression and its few words.
_CHECK_SUBJECTS_HELD = 1024


@dataclass(frozen=True)
class _Subject:
    """One thing a check tests: its words (``send message``) and, for a call predicate, the action word after them
    (``calls``)."""

    words: str
    action: str | None = None

    def text(self, *, action: bool = True) -> str:
        return f"{self.words} {self.action}" if action and self.action else self.words


def _reads(node: ast.AST) -> set[tuple[str, ...]]:
    """Every path and call predicate an expression reads, each as a tuple: what tells a guard from its consequent. A
    path under a root that names no subject (a case parameter, a generator's element) is the expectation, not what is
    tested, so a guard reading one beside the end state (``contains(state.inventory.orders, variation.sku)``) is still a
    guard when a later operand reads that end state."""
    found: set[tuple[str, ...]] = set()
    # A predicate's own name (``contains``, ``call_count``) is the function a call makes, never a path it reads.
    called = {id(part.func) for part in ast.walk(node) if isinstance(part, ast.Call)}
    for part in ast.walk(node):
        if id(part) in called:
            continue
        if isinstance(part, ast.Call) and isinstance(part.func, ast.Name) and _action_word(part.func.id) is not None:
            first = part.args[0] if part.args else None
            if isinstance(first, ast.Constant) and isinstance(first.value, str):
                found.add((part.func.id, first.value))
        elif isinstance(part, ast.Attribute | ast.Name) and (path := _path(part)) is not None:
            if path[0] not in _NO_SUBJECT_ROOTS:
                found.add(tuple(path))
    return found


def _consequents(operands: Sequence[ast.expr]) -> list[ast.expr]:
    """An ``and``'s operands less its guards: an operand every path of which a later operand reads too
    (``state.order.total > 0`` before ``state.refund.amount <= state.order.total``) only guards what follows it."""
    reads = [_reads(operand) for operand in operands]
    return [
        operand
        for index, operand in enumerate(operands)
        if not (reads[index] and any(reads[index] <= later for later in reads[index + 1 :]))
    ]


def _subjects_of(node: ast.AST, bound: frozenset[str]) -> list[_Subject]:
    """The subjects an expression tests, in the order it is written, each once: every operand's of an ``and`` or an
    ``or`` (an ``and``'s guards passed over, :func:`_consequents`), else the first one it reads: the action a call
    predicate names, else a path's names, the world's root and a trailing ``length`` dropped; none where nothing in it
    names one."""
    if isinstance(node, ast.BoolOp):
        operands = _consequents(node.values) if isinstance(node.op, ast.And) else node.values
        found: list[_Subject] = []
        for operand in operands:
            found.extend(one for one in _subjects_of(operand, bound) if one not in found)
        return found
    if isinstance(node, ast.Call):
        name = node.func.id if isinstance(node.func, ast.Name) else None
        first = node.args[0] if node.args else None
        if (
            (action := _action_word(name)) is not None
            and isinstance(first, ast.Constant)
            and isinstance(first.value, str)
        ):
            if not _IDENTIFIER.fullmatch(first.value):
                return []
            return [_Subject(re.sub(r"_+", " ", first.value.rsplit(".", 1)[-1]).strip(), action)]
        if name == "passed" and not node.args:
            return [_Subject("deliberate pass")]
        children: list[ast.AST] = [*node.args, *(keyword.value for keyword in node.keywords)]
    elif isinstance(node, ast.GeneratorExp | ast.ListComp):
        targets = {
            target.id for gen in node.generators for target in ast.walk(gen.target) if isinstance(target, ast.Name)
        }
        bound = bound | targets
        # A generator tests each element of a collection: the collection is its subject.
        children = [*(gen.iter for gen in node.generators), node.elt]
    elif isinstance(node, ast.expr) and (path := _path(node)) is not None:
        if path[0] in bound or path[0] in _NO_SUBJECT_ROOTS:
            return []
        words = path[1:] if path[0] == WORLD_ROOT and len(path) > 1 else path
        words = words[:-1] if len(words) > 1 and words[-1] == "length" else words
        said = " ".join(re.sub(r"_+", " ", word) for word in words).strip()
        return [_Subject(said)] if said else []
    else:
        children = list(ast.iter_child_nodes(node))
    for child in children:
        if found := _subjects_of(child, bound):
            return found
    return []


def _joined(subjects: Sequence[_Subject], node: ast.AST) -> str | None:
    """A check's subjects as its name says them: one alone; two joined by the word their ``and`` or ``or`` reads, the
    action word they share said once and dropped (``Send message or reply``); None for none or more than
    :data:`_MOST_SUBJECTS`."""
    if not subjects or len(subjects) > _MOST_SUBJECTS:
        return None
    if len(subjects) == 1:
        return subjects[0].text()
    shared = len({one.action for one in subjects}) == 1
    word = "and" if isinstance(_top_bool(node), ast.And) else "or"
    return f" {word} ".join(one.text(action=not shared) for one in subjects)


def _top_bool(node: ast.AST) -> ast.boolop | None:
    """The first ``and`` or ``or`` an expression reads, outermost first."""
    for part in ast.walk(node):
        if isinstance(part, ast.BoolOp):
            return part.op
    return None


@functools.lru_cache(maxsize=_CHECK_SUBJECTS_HELD)
def _check_subject(expression: str) -> str | None:
    """What a goal check tests, in a reader's words, read off its expression alone: ``Refund amount`` for
    ``state.refund.amount <= state.order.total`` (and for it guarded by ``state.order.total > 0 and ...``, named by
    what the guard lets through), ``Send message or reply`` for ``call_count("support.send_message") >= 1 or
    call_count("support.reply") >= 1``, ``Field accuracy`` for ``field_accuracy >= 0.92``; None where the expression
    does not parse, names no subject, or tests more than two. A call's action is read only from a literal that is a
    dotted identifier, never from other text.

    :param expression: The check, verbatim.
    :return: The subject, capitalised, or None.
    """
    for text in (expression.strip(), f"({expression.strip()})"):
        try:
            tree = ast.parse(text, mode="eval")
        except SyntaxError:
            # NOSILENT: an expression this grammar cannot parse is named a goal check, never refused here.
            continue
        found = _joined(_subjects_of(tree.body, frozenset()), tree.body)
        return f"{found[:1].upper()}{found[1:]}" if found else None
    return None


def check_names(checks: Iterable[str], declared: Mapping[str, str]) -> dict[str, str]:
    """The name a page gives each of an aspect's goal checks, by expression: the display name ``declared`` gives it,
    else what it tests (:func:`_check_subject`) with ``check`` after it (``Refund amount check``), else
    :data:`GOAL_CHECK`. An expression is named alike wherever none of the ``checks`` beside it would share its name;
    where two would (or an unnamed one would take a declared one's) each is numbered, in the checks' sorted order
    (``Ticket status check 1``, ``Ticket status check 2``), so a check added beside it can move its number.

    :param checks: The checks a page names, by expression, in any order and with repeats.
    :param declared: Declared display names, by expression.
    :return: Each check's name, by expression, declared ones included, in sorted order.
    """
    every = sorted({*checks, *declared})
    taken = {name.casefold() for name in declared.values()}
    named = {check: f"{subject} check" if (subject := _check_subject(check)) else GOAL_CHECK for check in every}
    shared: dict[str, list[str]] = {}
    for check in every:
        if check not in declared:
            shared.setdefault(named[check], []).append(check)
    names = dict(declared)
    for name, held in shared.items():
        alone = len(held) == 1 and name.casefold() not in taken
        names.update({check: name if alone else f"{name} {index}" for index, check in enumerate(held, start=1)})
    return {check: names[check] for check in every}


#: The hover a link to a check's name carries: never the check's expression or its name, which are a host's text and
#: never belong in an attribute; the glossary entry the link lands on states them.
CHECK_LINK_TITLE = "Code runs this goal check on every trial; the glossary states it in full."


#: A line break in a check's expression, with the indentation around it: laid out on one line, a reader's line wraps
#: where the page does. Whitespace inside a line, a quoted string's included, stays as written.
_ONE_LINE = re.compile(r"[ \t]*\r?\n[ \t]*")


def _check_expression(expression: str) -> str:
    """A check's expression on one line, as the glossary prints it: each line break and the indentation around it a
    single space, every other character as written."""
    return _ONE_LINE.sub(" ", expression).strip()


def check_definition(
    by_aspect: Sequence[tuple[str, str | None]],
    *,
    span: Callable[[str], str] = code,
    words: Callable[[str], str] = str,
) -> str:
    """The glossary's sentence for a check's name: the expression it stands for, whole, as code, the one place a page
    prints it beside the name.

    :param by_aspect: Each expression the name stands for, with the aspect it does so on, or None where it stands for
        one expression on every aspect the page reads.
    :param span: Sets an expression as code in the page's form: a backtick span (the default, :func:`code`), a
        Markdown span no backtick inside can close, or escaped HTML.
    :param words: Sets an aspect's name as the page's form prints text: as written, or escaped HTML.
    :return: The sentence.
    """
    said = [span(_check_expression(check)) + (f" on {words(aspect)}" if aspect else "") for check, aspect in by_aspect]
    checks = said[0] if len(said) == 1 else f"{', '.join(said[:-1])} and {said[-1]}"
    return f"The goal check {checks}, which code runs on every trial."


def declared_check_name(names: Mapping[str, str], measure: str) -> str | None:
    """The display name ``names`` (a check's expression to its name) declares for the goal check ``measure`` reads.

    :param names: Declared display names, by check expression (``AnalysisContextBundle.goal_check_names``).
    :param measure: Any measure key.
    :return: The declared name, or None when ``measure`` is no goal check's or its check is not named.
    """
    check = goal_check_of(measure)
    return names.get(check) if check is not None else None


def is_dump(label: str) -> bool:
    """Whether a case label is the start of a world dump or a payload rather than a name."""
    return label.startswith("The world") or "{" in label or len(label) > CASE_LABEL_CHARS


@dataclass(frozen=True)
class ArmName:
    """One arm, named in full once and by its label after that."""

    label: str
    model: str | None = None
    control: bool = False
    given: bool = True
    #: The levers whose reader names spell ``label``, where code computed it from them (``fanout 2, retry 1``); empty
    #: for a label given, or a level value read as written (``careful``, a model's name).
    levers: tuple[str, ...] = ()
    #: Each of ``levers``' level as ``label`` spells it, in their order (the last carrying the digest that tells the
    #: arm from another named alike, where it has one); empty where ``levers`` is.
    levels: tuple[str, ...] = ()

    def first(self) -> str:
        """The first mention: ``deepseek-v4.1-flash (production, control)``, ``v1 (control)``, or the label."""
        marks = [self.label] if self.model is not None and self.given else []
        marks += ["control"] if self.control else []
        head = self.model if self.model is not None else self.label
        return f"{head} ({', '.join(marks)})" if marks else head


def arm_name(display: str, *, control: bool = False, declared: Mapping[str, str] | None = None) -> ArmName:
    """Read an arm's display (``model=deepseek-v4.1-flash (production)``, ``candidate=v1``) as an :class:`ArmName`.

    :param display: The arm's name as :func:`~threetears.evals.analysis.arms.arm_names` spells it.
    :param control: Whether it is the control.
    :param declared: Each lever's stored reader name, by id (:func:`lever_reader_name`), which an arm named by several
        levers is spelled with.
    :return: The arm's given label and model, never as ``key=value``.
    """
    pairs = [_PAIR.match(part.strip()) for part in display.split(", ")]
    if len(pairs) > 1 and all(pairs):
        # The candidate's kind is no name: an arm named by its kind and one other lever is named by that lever.
        named: list[re.Match[str] | None] = [match for match in pairs if match and match["axis"] != "candidate_kind"]
        pairs = named if len(named) == 1 else pairs
    if len(pairs) > 1 and all(pairs):
        levers = tuple(match["axis"] for match in pairs if match)
        levels = tuple(match["level"] for match in pairs if match)
        return ArmName(label=lever_spelled(levers, levels, declared), control=control, levers=levers, levels=levels)
    return level_arm_name(pairs[0]["level"] if len(pairs) == 1 and pairs[0] else display, control=control)


def level_arm_name(level: str, *, control: bool = False) -> ArmName:
    """An arm named by one level, read as a reader reads it: a labelled model (``deepseek-v4.1-flash (production)``)
    by its label, a model's path by its name, any other level as written. The one rule :func:`arm_name` reads a
    single level by, and a derived arm is labelled by from its level as data
    (:func:`~threetears.evals.analysis.campaigns.campaign_arms_spelled`), so a level holding ``, `` is read whole.

    :param level: The level, as a name spells it (cut as a name cuts it).
    :param control: Whether it is the control.
    :return: The arm's name.
    """
    if labelled := _LABELLED.match(level):
        return ArmName(label=labelled["label"], model=labelled["model"], control=control)
    if "/" in level and " " not in level:
        return ArmName(label=humanize("model", level), model=level, control=control, given=False)
    return ArmName(label=level, control=control)


def lever_spelled(levers: Sequence[str], levels: Sequence[str], declared: Mapping[str, str] | None = None) -> str:
    """An arm's name spelled from several levers, each by its reader name then its level (``prompt v2, effort low``):
    the one rule, which an arm's frozen label is spelled by (``declared`` none, each lever by its id read as words) and
    a page prints it by (each lever by its stored name), from the levers and levels the arm carries, never from text.

    :param levers: The levers, by id, in the name's order.
    :param levels: Each lever's level as the name spells it, in the same order.
    :param declared: Each lever's stored reader name, by id (:func:`lever_reader_name`); None names each by its id.
    :return: The name.
    :raises ValueError: ``levers`` and ``levels`` differ in length.
    """
    if len(levers) != len(levels):
        raise ValueError(f"an arm spelled from {len(levers)} lever(s) names {len(levels)} level(s); one level each")
    return ", ".join(
        f"{lever_reader_name(lever, declared)} {level}" for lever, level in zip(levers, levels, strict=True)
    )


def lever_reader_name(lever: str, declared: Mapping[str, str] | None = None) -> str:
    """The one name a reader is shown for a lever, everywhere a page names one: an arm name computed from it, a
    configuration's setting, a factor of a grid, the production check and a lever-effect row. The name stored for it
    (``declared``: the campaign's axis and the host's lever declaration, as a bundle's ``lever_names`` or a report
    input's carry them, ``prompt``, ``Reasoning budget``). Its id read as words
    (:func:`~threetears.evals.schema.lever_words.lever_id_words`, the one rule that reads a lever's id as words: ``max
    output tokens``) only where no declaration of it exists at all: a lever of an analysis frozen before levers were
    named, or one its host no longer declares.

    :param lever: The lever, by id.
    :param declared: Each lever's stored reader name, by id; None or empty where nothing declares one.
    :return: Its reader name.
    """
    return (declared or {}).get(lever) or lever_id_words(lever)


def arm_display_name(name: str, levers: Iterable[str], declared: Mapping[str, str] | None = None) -> str:
    """The name every surface prints for an arm whose name code computed from its levers: its first character upper
    case where it opens on one of ``levers``' reader names (``fanout 2`` to ``Fanout 2``, ``fanout 2 · retry 1`` to
    ``Fanout 2 · retry 1``), so prose, tables, legends and keys print one name and no reader takes ``Fanout 2`` and
    ``fanout 2`` for two arms (owner, 2026-10-28). A name opening on anything else, a level value (``careful``) or a
    model's name, is a value, printed as written.

    Called only where the data says code computed the name: a label a person gave, a declared short name and a
    model's name never pass through it. The name is shown capitalised and never stored so: an arm's id, its variant
    key and :func:`~threetears.evals.analysis.arms.arm_names`' ``axis=level`` names are unchanged.

    :param name: The computed name, as code spelled it.
    :param levers: The levers it was spelled from, by id; their reader names (:func:`lever_reader_name`) are what
        may open it.
    :param declared: Each lever's declared name, by id, as :func:`lever_reader_name` reads it.
    :return: The name as printed.
    """
    for lever in levers:
        reader = lever_reader_name(lever, declared)
        if reader and (name == reader or name.startswith(f"{reader} ")):
            return name[:1].upper() + name[1:]
    return name


#: The reader's word for a contrast neither the strict test nor a luck figure decides, as the glossary defines it once:
#: never a phrase a first-time reader takes for "the two are the same". A contrast that holds a luck figure is said by
#: it (:mod:`~threetears.evals.analysis.report.luck_words`); a sentence says one with none whole, naming the arms
#: (:func:`left_undecided`).
UNDECIDED_TERM = "undecided"

#: The undecided reading where a sentence says it about its arms (``the evidence leaves v2 and v1 undecided``,
#: :func:`left_undecided`): what a page links to the glossary's entry.
UNDECIDED_PHRASE = re.compile(r"\bleaves\b[^<>]{1,160}?\sundecided\b", re.IGNORECASE)

#: The glossary's term for how often chance alone would give a difference, which a page's verdicts are said by.
LUCK_TERM = "luck"


#: The glossary's term for the graded evidence a bet holds, which a lead that grades it links.
EVIDENCE_TERM = "evidence"

#: What a quick-path comparison says, in its family's disclosure and under its first line, where a switch declared hard
#: to undo before its results was declared easy after them: the lowering is ignored, since a bar lowered once the
#: evidence was seen would be a second look, and the advice reads strong evidence. A bar raised after the results is
#: honoured, which can only make the advice say switch less often, and says nothing.
UNDO_LOWERING_IGNORED_SENTENCE = (
    "The switch was declared easy to undo after these results were in, and that was ignored: it was declared hard to "
    "undo before them, so the advice reads strong evidence."
)


def unknown_passes_said(
    control: str, arm: str, *, unknown: tuple[int, int], ran: tuple[int, int], whole_pass: bool = False
) -> str:
    """Why a claim the graded trials alone would make is not made, or is made more weakly: the trials the reading holds
    nothing of, by arm, are enough to change it.

    :param control: What the sentence calls the control.
    :param arm: What it calls the arm.
    :param unknown: The control's unread trials, and the arm's; at least one.
    :param ran: The trials each ran.
    :param whole_pass: Whether the reading is the pass rate, whose trials are read on some checks and not on others.
    :return: The sentence, with no closing stop.
    """
    sides = [
        (name, count, of)
        for name, count, of in zip((arm, control), reversed(unknown), reversed(ran), strict=True)
        if count
    ]
    counted = " and ".join(
        f"{count} of {name}'s {of}{' trials' if place == 0 else ''}" for place, (name, count, of) in enumerate(sides)
    )
    was = "was" if sum(unknown) == 1 else "were"
    return f"{counted} {was} not read on {'every check' if whole_pass else 'it'}, enough to change this"


def quick_waits_on_said(
    control: str, arm: str, *, unread: tuple[int, int], ran: tuple[int, int], whole_pass: bool = False
) -> str:
    """What the proof of a quick yes/no comparison waits on, where trials that hold no answer are all that keep it from
    being decided. It stands in a page's first line, which says what is there and never what is not, so its words differ
    from :func:`unknown_passes_said`'s.

    :param control: What the sentence calls the control.
    :param arm: What it calls the arm.
    :param unread: The control's trials nobody read the reading on, and the arm's; at least one.
    :param ran: The trials each ran.
    :param whole_pass: Whether the reading is the pass rate, whose trials are read on some checks and not on others.
    :return: The sentence, with no closing stop.
    """
    sides = [(arm, unread[1], ran[1]), (control, unread[0], ran[0])]
    counted = " and ".join(f"{count} of {name}'s {of} trials" for name, count, of in sides if count)
    return f"{counted} went unread on {'some check' if whole_pass else 'it'}, enough to change this"


def lost_trials_said(
    control: str, arm: str, *, lost: tuple[tuple[int, int], tuple[int, int]], uneven: bool, margined: bool = False
) -> str:
    """Why nothing is called of a gap the trials the setup lost leave open
    (:func:`~threetears.evals.analysis.shown.lost_trials`): which side lost how many, what that leaves open, and that an
    answer nobody could read is one of them, since a version whose own answers its grader cannot read is the one to look at.

    :param control: What the sentence calls the control, or the first arm.
    :param arm: What it calls the arm.
    :param lost: The control's trials that were not graded and those it ran, and the arm's; at least one was not.
    :param uneven: Whether one side lost clearly more than the other; else those could close the gap, or take the arm past
        its margin.
    :param margined: Whether what they leave open is that the arm is within its margin.
    :return: The clause, with no closing stop.
    """
    sides = sorted(((arm, *lost[1]), (control, *lost[0])), key=lambda side: -side[1])
    (most, count, ran), (other, fewer, of) = sides
    counted = f"{count} of {most}'s {ran} trials {'was' if count + fewer == 1 else 'were'} not graded"
    if fewer or uneven:
        counted += f" and {fewer or 'none'} of {other}'s{'' if of == ran else f' {of}'}"
    could = f"take {arm} past its margin" if margined else "close this gap"
    leaves = "too uneven a loss to compare the two" if uneven else f"enough to {could}"
    return f"{counted}, {leaves}; an answer its grader could not read counts as not graded"


def lost_lead_said(
    arm: str,
    other: str,
    *,
    lost: tuple[tuple[int, int], tuple[int, int]],
    rates: tuple[str, str],
    reading: str | None = None,
) -> str:
    """What is said beside a call, or an advised switch, of a version that lost more of its trials than the one it is read
    against: how many each lost, and what its rate would be had they failed. Answers a grader cannot read are not graded,
    and where those are the wrong ones the version looks better for losing them, at a loss too small to hold the row for
    (:func:`lost_trials_said`). It moves no call.

    :param arm: What the sentence calls the version the call favours.
    :param other: What it calls the other.
    :param lost: The version's trials that were not graded and those it ran, and the other's.
    :param rates: Its rate over its graded trials as the page prints it, and with those that were not graded counted against
        it.
    :param reading: The reading the rate is of, by the name the page gives it; None for the pass rate.
    :return: The sentences.
    """
    (count, ran), (fewer, of) = lost
    was = "was" if count == 1 else "were"
    said = f"{count} of {arm}'s {ran} trials {was} not graded"
    if not fewer:
        said += f", and none of {other}'s"
    elif of == ran:
        said += f", and {fewer} of {other}'s"
    else:
        said += f". Of {other}'s {of}, {fewer} {'was' if fewer == 1 else 'were'} not"
    now, failed = rates
    held = f"{arm} passes" if reading is None else f"{arm}'s {reading} is"
    return f"{said}. If {'it' if count == 1 else 'they'} failed, {held} {failed}, not {now}."


def unfinished_said(control: str, arm: str, *, waits_on: tuple[bool, bool]) -> str:
    """Why nothing is claimed of a comparison yet: a run it reads has trials to come.

    :param control: What the sentence calls the control, or the first arm.
    :param arm: What it calls the arm.
    :param waits_on: Whether a run of the control's has not finished, and one of the arm's; at least one.
    :return: The clause, with no closing stop.
    """
    whose = f"{control} and a run of {arm}" if all(waits_on) else control if waits_on[0] else arm
    return f"a run of {whose} {'have' if all(waits_on) else 'has'} not finished, so nothing is claimed of this yet"


#: Why a comparison that came late is called nothing, and what to do about it at no cost.
LATE_COMPARISON = (
    "it was not named before the campaign's first comparison could be read, and the looks the design planned are spent on "
    "the comparisons that were. Name a version or an aspect before the first result, or put its runs and the control's in "
    "a campaign of their own; nothing has to run again"
)


#: What a stated error rate leaves out, where a question, a control or what a pass is made of was set after the results:
#: whoever set it could see which way each choice would read.
AFTER_THE_RESULTS = "That does not cover choices made after the results."

#: Why a stated error rate is over 5%: a comparison counts against those read after it joins, not those read before.
COUNTED_SINCE = (
    "That is more than 5% because some comparisons joined after the first results and were not counted until then."
)
#: What a stated error rate closes with where when some comparison was added is not recorded, so nothing bounds it.
ADDITIONS_UNTIMED = "when each comparison was added is not recorded"


def cases_unread_said(
    control: str,
    arm: str,
    *,
    unread: tuple[int, int],
    lost: tuple[int, int],
    unrun: tuple[int, int],
    planned: tuple[int, int],
    waits_on: tuple[bool, bool],
    apart: int,
) -> str:
    """Why a guardrail that must never get worse is not held where no case is shown worse: which trials, or which cases,
    nothing says that of.

    :param control: What the sentence calls the control.
    :param arm: What it calls the arm.
    :param unread: The control's trials not read on it, and the arm's.
    :param lost: Those the test setup lost, in the same order.
    :param unrun: Those its runs planned and hold no result of.
    :param planned: The trials each planned.
    :param waits_on: Whether a run of each has not finished, so its missing trials have not run.
    :param apart: The cases read on one of the two alone. Said where no trial's want explains it.
    :return: The clauses, with no closing stop.
    """

    def said(counts: Sequence[int], one: str, several: str) -> str:
        sides = [(arm, counts[1], planned[1]), (control, counts[0], planned[0])]
        named = " and ".join(f"{count} of {name}'s {of} trials" for name, count, of in sides if count)
        return f"{named} {one if sum(counts) == 1 else several}" if named else ""

    to_come = [count if waits else 0 for count, waits in zip(unrun, waits_on, strict=True)]
    gone = [count - later for count, later in zip(unrun, to_come, strict=True)]
    clauses = [
        said(to_come, "has not run", "have not run"),
        said(gone, "left no result", "left no result"),
        said(lost, "was lost to the test setup", "were lost to the test setup"),
        said(unread, "was not read on it", "were not read on it"),
    ]
    if not any(clauses):
        clauses = [f"{apart} case{' was' if apart == 1 else 's were'} read on one of the two alone"]
    return " and ".join(filter(None, clauses))


def unread_trials_said(both_ends: int, left_out: int = 0, failed: int = 0, *, on: str = "it") -> str:
    """What a claim on a measure makes of the trials not read on it, those the candidate failed first among them: how many
    its interval counts at both ends of the measure's range, or how many it leaves out, since a measure that declares no
    range bounds none of them.

    :param both_ends: How many are counted at both ends.
    :param left_out: How many are left out.
    :param failed: How many of those the candidate failed, where they keep a claim from being made: the clause then says
        so and names the remedy. 0 where none does.
    :param on: What the sentence calls the measure, where nothing beside it names it.
    :return: The clause, with no closing stop; empty where every trial was read.
    """

    def said(count: int, became: str) -> str:
        return f"{count} trial{' was' if count == 1 else 's were'} not read on {on}{became}" if count else ""

    out = f" and {'is' if left_out == 1 else 'are'} left out, since the measure declares no range"
    if failed:
        who = "it" if left_out == 1 else "all of them" if failed == left_out else f"{failed} of them"
        counted = "it" if failed == 1 else "them"
        out += f"; {who} failed, so declare a range on the measure to have {counted} counted"
    return "; ".join(filter(None, (said(both_ends, ", counted at both ends"), said(left_out, out))))


#: The graded evidence a bet holds, in the reader's words, from weakest: below the first of
#: :data:`~threetears.evals.analysis.stats.EVIDENCE_STEPS` weak, from it moderate, from the second strong.
_EVIDENCE_GRADES: tuple[str, str, str] = ("weak", "moderate", "strong")


def evidence_grade(evidence: float, *, together: int = 1) -> str:
    """The word every surface says an e-value's strength in (:data:`_EVIDENCE_GRADES`): ``weak`` below 3,
    ``moderate`` from 3, ``strong`` from 10 (:data:`~threetears.evals.analysis.stats.EVIDENCE_STEPS`). Never a
    verdict: a decision is the comparison's ``verdict``, read off the bet's capital at ``1/α``.

    :param evidence: The e-value.
    :param together: How many times over each step is: the comparisons its luck and its call count, since a word at another
        scale would read against both.
    :return: The word.
    """
    moderate, strong = (step * together for step in EVIDENCE_STEPS)
    return (
        _EVIDENCE_GRADES[2]
        if evidence >= strong
        else _EVIDENCE_GRADES[1]
        if evidence >= moderate
        else _EVIDENCE_GRADES[0]
    )


#: How the undecided reading opens (:func:`left_undecided`): the one owner of those words, so whether a sentence opening on them is capitalised (:func:`as_sentence`) never rests on a
#: copy of them that a rewording would leave behind.
_UNDECIDED_OPENING = "the evidence leaves "

#: What a gap too likely to be chance comes to, whichever way it runs and whatever it is of: never "the same", which
#: nothing measured, so its figure goes beside it. And what opens a line that names the closest of its gaps, none of
#: them shown.
NO_CLEAR_DIFFERENCE = "no clear difference"
NO_DIFFERENCE_SHOWN = "no difference is shown"

#: How a clause code writes about its arms opens where it opens on no arm's name: with one of these, or with how few
#: cases there are.
_OWN_OPENING = re.compile(
    "|".join(
        (
            *map(re.escape, (_UNDECIDED_OPENING, NO_CLEAR_DIFFERENCE, NO_DIFFERENCE_SHOWN)),
            r"only \d",
            "no pair is judged",
        )
    ),
    re.IGNORECASE,
)


def left_undecided(arms: Sequence[str], control: str) -> str:
    """The undecided reading as a sentence says it, each arm by name and the control last: ``the evidence leaves v2 and
    v1 undecided``; with several arms ``the evidence leaves v2 or v3 against v1 undecided``.

    The one sentence form of :data:`UNDECIDED_TERM`: every page, print and exit line that says a contrast is undecided,
    with no luck figure to say it by, says it so.

    :param arms: The arms read against the control, as the page names them; at least one.
    :param control: The control, as the page names it.
    :return: The clause, with no closing stop.
    """
    if len(arms) == 1:
        return f"{_UNDECIDED_OPENING}{arms[0]} and {control} undecided"
    named = f"{', '.join(arms[:-1])} or {arms[-1]}"
    return f"{_UNDECIDED_OPENING}{named} against {control} undecided"


def all_alike(arms: Sequence[str]) -> str:
    """What a choice comes to where every arm passed as many of the same trials: ``no clear difference between alpha and
    beta``, with more arms ``no clear difference between C, R-ground and Bad``. The word each of their pairs says, said once.

    :param arms: The arms, as the page names them; at least two.
    :return: The clause, with no closing stop.
    :raises ValueError: Fewer than two arms: there is nothing to decide between.
    """
    if len(arms) < 2:
        raise ValueError(f"deciding between arms needs two or more, and {len(arms)} were given")
    *first, last = arms
    return f"{NO_CLEAR_DIFFERENCE} between {', '.join(first)} and {last}"


def as_sentence(said: str) -> str:
    """``said`` as it opens a sentence: the opening word of a reading that tells no arm apart capitalised (``The
    evidence leaves v2 and v1 undecided``, ``No clear difference between v2 and v1``), anything else as given, since an
    arm's name or a reading's heading opens a sentence as written. The one rule every lead, fold and bold decision
    capitalises by.

    :param said: A clause.
    :return: The clause, sentence-cased where it opens on words of code's own.
    """
    return said[:1].upper() + said[1:] if _OWN_OPENING.match(said) else said


def as_clause(said: str) -> str:
    """``said`` as it stands inside a sentence, the inverse of :func:`as_sentence`: the opening word of a reading that
    tells no arm apart in lower case (``the evidence leaves v2 and v1 undecided``), anything else as given.

    :param said: A clause, maybe sentence-cased.
    :return: The clause.
    """
    return said[:1].lower() + said[1:] if _OWN_OPENING.match(said) else said


#: Every term of art a page may use, in one plain sentence each.
GLOSSARY: dict[str, str] = {
    "control": (
        "The arm every other arm is compared against, usually what runs in production today; ▸ marks it in a table."
    ),
    "reference": (
        "The arm an exploratory campaign's other arms are read beside, which ▸ marks in a table and against which "
        "nothing is tested."
    ),
    "trial": "One case run once on one arm.",
    "aspect": (
        "One part of what a campaign asks, read on its own cases with its own margin; every aspect is read against "
        "the control."
    ),
    "case": "One input the eval feeds every arm; repeats of a case are not independent.",
    "usable": "A trial that could be scored; only usable trials count for or against an arm.",
    "lost": (
        "A trial that could not be scored, as the test setup broke or a check of its pass was not read, so it "
        "counts for no arm."
    ),
    "failed by check": "A trial that broke a rule code checks, such as a required tool call.",
    "failed by judge": "A trial the judge model scored below the bar on some dimension.",
    "cost per reply": "What production would spend per reply on the models the arm runs, as its runs were routed.",
    "measuring spend, all roles": (
        "What measuring a trial cost: every call billed, the judge's and any simulated user's included, not what "
        "production would spend."
    ),
    "cost per 1,000 replies": (
        "What production would spend on 1,000 replies on the models the arm runs, as its runs were routed."
    ),
    "case floor": (
        "Five independent cases per arm: below it a gap has no interval; from there an interval says whether the "
        "gap would hold on more cases."
    ),
    UNDECIDED_TERM: (
        "The difference from the control could be chance either way, so neither arm is shown better, and it never "
        "means the two are the same."
    ),
    LUCK_TERM: (
        "How often two identical versions would differ this much: the smaller it is, the less a change could be chance."
    ),
    "likely range": (
        "How big the change could be; it leaves out zero exactly where luck is "
        f"{spell_share(SIGNIFICANCE_ALPHA)} or less ({spell_share(LUCK_EDGE)} on a quick comparison that counts one read)."
    ),
    "interval": "The range the evidence leaves the true value in; a wide one means the run measured it loosely.",
    EVIDENCE_TERM: (
        "How strongly cases favour one arm: weak below 3, strong from 10, moderate between, times the comparisons "
        "tested together, doubled on a score with no question set beforehand."
    ),
    # The promise the advice keeps (stats.advice_path), said with what it is.
    "advice": (
        "Switch while the candidate leads and the evidence for it is at least moderate, or strong for a switch that is hard "
        "to undo; else keep."
    ),
    "advice promise": (
        "However often anyone looks, the advice switches to a candidate that matches the control (with a margin, one "
        "worse by more) at most one time in three (one in ten)."
    ),
    "change": "The arm's value minus the control's: in points for a rate, in the reading's own unit otherwise.",
    "cases": "How many independent cases are behind a figure; paired means both arms ran the same ones.",
    "depth": "How many times an arm ran each case: the fewest, the median and the most.",
    "common depth": "The fewest runs any arm gave a case all arms share, where pass^k compares them over those cases.",
    "between cases": (
        "The share of a comparison's noise that comes from cases differing, which only more cases lower, never "
        "more repeats."
    ),
    "control mean": "The control's figure on the reading, over the cases the test read.",
    "arm mean": "The arm's figure on the reading, over the same cases as the control's.",
    "Hedges' g": (
        "The change in units of the spread between trials, so readings on different scales compare; 0.2 is small, "
        "0.8 large."
    ),
    "pairing r": "How much a case's result on one arm predicts its result on the other; high means pairing helped.",
    "adjusted p": (
        "The chance that luck alone gives a change this large on any of the comparisons decided together; at 0.05 or "
        "less it is called better or worse."
    ),
    "decision": "What the guardrail or bar came to on this arm: held or breached, cleared or missed, else undecided.",
    "stratum": "A named group of cases the author set apart, read on its own beside the whole.",
    "label": "One class a classifier may predict; precision and recall are read per label.",
    "margin": "The biggest drop you said you would accept, declared before the run.",
    "guardrail": "A reading an arm must not get worse on, whatever it gains elsewhere.",
    "bar": "A threshold a reading must clear on its own, without a control.",
    "exploratory": (
        "A campaign that asks no question: each aspect's pass rate decides it, in a quick comparison every reading does, "
        "and any other reading is a lead."
    ),
    "floor status": (
        "Broken where an interval shows the arm past the floor, or it costs no less; held where one shows it "
        "within, from 5 cases per arm."
    ),
    "point estimate": (
        "A difference as this run measured it, before its interval says how far more cases could move it."
    ),
    "judge": "The model that scores each trial's transcript against a rubric.",
    "judged score": ("A judge's score on one dimension of a trial, from 1 to 5 where 5 is best, or pass or fail."),
    "calibrated": "A judge whose scores have been shown to agree with people's.",
    "marks": "✓ passed, ✗ failed, – lost; one mark per repeat.",
    "ran": "Every trial the arm ran, usable or not.",
    "verdict": (
        "What a contrast came to for the arm against the control: shown better or worse, within the margin, or "
        "undecided."
    ),
    "passed": "Usable trials that met every check a pass is made of and cleared every judged bar in it.",
    "answered": (
        "Usable trials the candidate answered in full; where nothing graded can fail a trial, the arms are compared on "
        "how often they answered, never on a pass rate."
    ),
    "answer marks": "● answered, ✗ failed to answer, – lost to the test setup; one mark per repeat.",
    "answer outcome": "How a trial ended: answered, failed to answer, or lost to the test setup.",
    "answer cause": "What kept the candidate from answering the trial, or what the test setup broke.",
    "answer flag": (
        "Regression marks a case a candidate answered on a smaller share of its usable trials than the control; a tie "
        "or a gain never flags."
    ),
    "flag": (
        "Regression marks a case a candidate passed on a smaller share of its usable trials than the control; a tie "
        "or a gain never flags."
    ),
    "outcome": "How a trial ended: passed, failed, or lost.",
    "why": "Which check or judged dimension failed the trial, or why it was lost.",
    "floor": "A line an arm is warned for crossing, such as a pass rate dropping too far; it warns and never decides.",
    "reading": "One thing measured on a trial: a check, a judged dimension, a cost or a time.",
    "confidence": "How sure the analysis's writer was of the finding: low, medium, high or very high.",
    "based on": (
        "The evidence behind a finding: checks and measures, or a judge's scores and how far that judge has been "
        "checked against people."
    ),
    "lever": "A setting the campaign can change, such as the model or a prompt; a finding names the levers it bears on.",
    "leverage": "How much a next step would change what the campaign can decide, in the writer's judgement.",
    "coverage": "How well the campaign swept a lever: measured, thin (too few repeats) or unswept (one level ran).",
}

#: Constructions a page never uses: meta-prose about the page itself, and hedges on a measured fact.
BANNED_PHRASES: tuple[str, ...] = (
    "a count, not a ranking",
    "numbered f1 onward",
    "the control first",
    "what each arm ran",
    "written by",
    "every number is code's",
    "every number on the page is code's",
    "rests on",
    "stands on",
    "as the author listed",
    "no measurable",
)

#: The most words a sentence may carry, and the most numerals before it should be a table.
MAX_WORDS = 28
MAX_NUMERALS = 3
MAX_HEADER_WORDS = 3

_SENTENCE_END = re.compile(r"(?<=[.!?])\s+(?=[A-Z▸\"'(*$])|\s·\s")
_WORD = re.compile(r"(?<![\w(\"'=./-])[A-Za-z][a-z']*(?:-[a-z]+)*(?![\w(\"'=/])")
_NUMERAL = re.compile(r"(?<![\w.$/-])\$?\d[\d,]*(?:\.\d+)?%?(?![\w-])")
_KEY_VALUE = re.compile(r"\b[a-z_][a-z0-9_]*=[^\s,;)}=]+")
_FACT_LINE = re.compile(r"^[A-Z][a-z ]+: .* · [A-Z][a-z ]+: ")
_CODE_SPAN = re.compile(r"`[^`]*`")
_CASE_NUMBER = re.compile(r"\bcase \d+\b")


@dataclass(frozen=True)
class StyleViolation:
    """One rule a piece of text breaks."""

    rule: Literal["banned", "long_sentence", "numerals", "question", "header", "dash_chain", "key_value", "facts"]
    text: str
    detail: str


def sentences(text: str) -> list[str]:
    """``text`` split into sentences (and `` · `` segments), each on one line."""
    flat = " ".join(text.split())
    return [part.strip() for part in _SENTENCE_END.split(flat) if part.strip()]


def lint_prose(text: str, *, question: str | None = None, header: bool = False) -> list[StyleViolation]:
    """Every rule ``text`` breaks.

    :param text: A sentence, a paragraph or a header.
    :param question: The declared question; a sentence of it repeated verbatim is a violation.
    :param header: Whether ``text`` is a header, held to :data:`MAX_HEADER_WORDS` words.
    :return: The violations, in the order found; empty when the text passes.
    """
    found: list[StyleViolation] = []
    lowered = text.casefold()
    # A code span is code a reader copies, not prose: it is held to the banned phrases only.
    text = _CODE_SPAN.sub("code", text)
    found += [StyleViolation("banned", text, phrase) for phrase in BANNED_PHRASES if phrase in lowered]
    for line in text.splitlines():
        if line.count(" — ") >= 2:
            found.append(StyleViolation("dash_chain", line, f"{line.count(' — ') + 1} segments joined by dashes"))
        if _FACT_LINE.search(line):
            found.append(StyleViolation("facts", line, "a `Key: value · Key: value` line belongs in a table"))
    found += [StyleViolation("key_value", text, match) for match in _KEY_VALUE.findall(text)]
    if header and (words := len(_WORD.findall(text))) > MAX_HEADER_WORDS:
        found.append(StyleViolation("header", text, f"{words} words"))
    for sentence in sentences(text):
        if (words := len(_WORD.findall(sentence))) > MAX_WORDS:
            found.append(StyleViolation("long_sentence", sentence, f"{words} words"))
        # A case named by its number is a name, not a figure, as a trial's ``T4`` is.
        if (numerals := len(_NUMERAL.findall(_CASE_NUMBER.sub("case", sentence)))) > MAX_NUMERALS:
            found.append(StyleViolation("numerals", sentence, f"{numerals} numerals: make it a table"))
    if question:
        found += [
            StyleViolation("question", text, asked)
            for asked in sentences(question)
            if len(asked.split()) >= 8 and asked in " ".join(text.split())
        ]
    return found


#: How a trial's drill-down names a reserved judge axis, where a reader sees it: never by its stored id.
_RESERVED_AXIS_WORDS: dict[str, str] = {TRANSCRIPT_DIM_ID: "transcript", OUTCOME_DIM_ID: "outcome"}


def trial_dimension(dimension: str) -> str:
    """A judged dimension as a trial's drill-down and its examples name it: a reserved axis by its word (``outcome``),
    any other by its id as the rubric names it. A bundle's trials hold every dimension by its id
    (:attr:`~threetears.evals.analysis.bundle.schema.TrialJudgement.dim`); this names it when a page is rendered.

    :param dimension: The dimension's id.
    :return: What a trial prints for it.
    """
    return _RESERVED_AXIS_WORDS.get(dimension, dimension)


def declared_arm_names(arms: Iterable[CampaignArm]) -> dict[str, str]:
    """The short name each arm declares (``CampaignArm.short_name``), by every variant key that names its cells: its
    own, and those it resolves to under this build's identity predicate. A declared name is what a page prints for
    the arm in its tight places, ahead of any short name a page would compute (GENERATOR.md §6.1); an arm declaring
    none is absent.

    :param arms: A campaign's arms.
    :return: Variant key -> declared short name.
    """
    return {
        key: arm.short_name
        for arm in arms
        if arm.short_name is not None
        for key in (arm.variant_key, *resolve_control_arm(arm).variant_keys)
    }


def printed_arm_labels(bundle: CampaignBundle) -> dict[str, str]:
    """The name every page prints for each arm of a campaign, by every variant key a label names: the one display-name
    rule (:func:`~threetears.evals.analysis.style.arm_display_name`) every surface reads, the doc page's ``Arm.name``,
    the campaign page's folds and readings, and the plan page alike.

    "Computed" is read from data: an arm no arm of the campaign's declaration covers is labelled by code. One code
    spelled from several levers is printed from the spelling the bundle carries for it
    (:class:`~threetears.evals.analysis.campaign_bundle.ArmSpelling`: each lever by id and its level), each lever by the
    name every page calls it (``lever_names``), never by reading its frozen label's text back; the bundle refuses a
    spelling that does not spell the label. Any other arm, a person's or one labelled by a single level, keeps its label
    as written. The labels themselves, which name the arms as ids and are frozen and fingerprinted with the evidence,
    are unchanged: a name is applied here, at render time only.

    :param bundle: The campaign's evidence.
    :return: Variant key -> the name a page prints.
    """
    return {
        key: arm_display_name(label, levers, bundle.lever_names)
        for key, (label, levers) in named_arm_labels(bundle).items()
    }


def named_arm_labels(bundle: CampaignBundle) -> dict[str, tuple[str, tuple[str, ...]]]:
    """Each arm's label by every variant key a label names, a derived arm code spelled from several levers printed
    from its spelling with each lever named as every page names it (:attr:`CampaignBundle.arm_spellings`), and the
    levers code spelled it from (none for a label a person gave): what :func:`printed_arm_labels` prints by the display
    rule, and
    :func:`~threetears.evals.analysis.report.words.reader_arms` names an arm by.

    :param bundle: The campaign's evidence.
    :return: Variant key -> the label and the levers code spelled it from.
    """
    given = {key for arm in bundle.declaration.arms for key in bundle.arm_keys(arm)}
    entries = {entry.variant_key: entry for aspect in bundle.aspects for entry in aspect.variant_index}
    spelled = arm_names(list(entries.values()))
    spellings = {
        key: spelling
        for arm in bundle.arms
        if (spelling := bundle.arm_spellings.get(arm.variant_key)) is not None
        for key in bundle.arm_keys(arm)
    }
    keys = [*(key for arm in bundle.arms for key in bundle.arm_keys(arm)), *entries]
    labels: dict[str, tuple[str, tuple[str, ...]]] = {}
    for key in dict.fromkeys(keys):
        if (spelling := spellings.get(key)) is not None:
            labels[key] = (spelling.label(bundle.lever_names), tuple(spelling.levers))
            continue
        levers = arm_name(spelled[key]).levers if key in spelled and key not in given else ()
        labels[key] = (bundle.label_of(key), levers)
    return labels


def measure_name_of(bundle: AnalysisContextBundle, measure: str) -> str:
    """What the page calls ``measure`` on the aspect ``bundle`` reads.

    A goal check's measure by the display name the aspect's template declares for it, else by what it tests
    (``Refund amount check``, ``AnalysisContextBundle.check_name``); any other measure by its catalog reader
    name, else its key humanized
    (:func:`~threetears.evals.analysis.style.measure_name`).

    :param bundle: The aspect's evidence.
    :param measure: The measure's key, as the bundle's readings carry it.
    :return: Its name on the page.
    """
    described = bundle.measure_catalog.get(measure)
    return measure_name(
        measure, described.reader_name if described is not None else None, declared=bundle.check_name(measure)
    )


__all__ = [
    "declared_arm_names",
    "measure_name_of",
    "named_arm_labels",
    "printed_arm_labels",
    "trial_dimension",
    "BANNED_PHRASES",
    "LUCK_TERM",
    "UNDECIDED_TERM",
    "EVIDENCE_TERM",
    "UNDO_LOWERING_IGNORED_SENTENCE",
    "UNDECIDED_PHRASE",
    "NO_CLEAR_DIFFERENCE",
    "NO_DIFFERENCE_SHOWN",
    "cases_unread_said",
    "unread_trials_said",
    "quick_waits_on_said",
    "unknown_passes_said",
    "CASE_LABEL_CHARS",
    "CHECK_LINK_TITLE",
    "GLOSSARY",
    "GOAL_CHECK",
    "HUMANIZE_OVERRIDES",
    "MAX_HEADER_WORDS",
    "MAX_NUMERALS",
    "MAX_WORDS",
    "ArmName",
    "HumanizeKind",
    "arm_display_name",
    "arm_name",
    "left_undecided",
    "all_alike",
    "as_sentence",
    "as_clause",
    "evidence_grade",
    "lost_lead_said",
    "lost_trials_said",
    "check_definition",
    "check_held",
    "check_names",
    "code",
    "declared_check_name",
    "humanize",
    "judged_name",
    "is_dump",
    "lever_reader_name",
    "lever_spelled",
    "level_arm_name",
    "lint_prose",
    "measure_name",
    "page_date",
    "sentences",
    "StyleViolation",
]
