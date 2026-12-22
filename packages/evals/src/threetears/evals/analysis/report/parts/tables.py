"""The tables of code's own a report document's page lays out: the arms table and the arms key.

**The arms table** (:func:`arms_table`), a report document's options table: every arm in the input's order, whatever
the document says, as its chip, its role (the arms the document recommends marked ``recommended`` beside it), what
it runs (its settings as the campaign declared them, and its served model where the settings do not name it, where
some arm declares either), its quality and its cost side by side:

- its pass rate, with its passes over its usable trials, where some arm's scoreboard holds one;
- its cost per run (per one of what the cost counts), or per 1,000 where the column's
  :func:`~threetears.evals.kernel.numbers.money_form` goes per 1,000 (#993): one form for the whole column, so the
  header says which and every cell is written in it. Beside it, the uplift against the control's, the priced share of
  the calls the cost counts (``all 897 calls priced``), and the arm's unanswered calls. A partly priced arm states
  ``n of m calls priced`` in place of a cost, which would be a smaller total read as whole; an arm none of whose calls
  were priced reads ``unpriced``, never ``$0``;
- what priced it: its price sources, the providers that served its model calls, where some arm's pricing names one,
  and the tools its cost spent on as tool spend, never as a provider of the model
  (:class:`~threetears.evals.analysis.report_input.Pricing`).

It reads no plan: which arms and columns it shows is the input's, and only the mark is the document's.

**The arms key** (GENERATOR §2.8, §6.1): each arm's full configuration once, and the one home of what it cost and who
priced it: its chip, its role, its model, a column per setting that differs between the arms, its served model where
that is not the model it names, the share of its output spent reasoning, its usable trials and its cost, then what
priced the cost, who served its model calls and where its tools spent, each aspect named where they differ. A column is
present where some arm holds it.

**A setting is said in words** (:func:`setting_said`): ``served by Anthropic only, no fallback``, never the JSON it is
stored as, which the table's last column keeps whole for whoever has to match it. A setting an arm leaves out has the
control's value, which its cell says; one the control does not state either is ``not stated``.

**More than one aspect.** The input's scoreboard holds the lead aspect's trials alone, so where more than one aspect
counts usable trials, each table lays out one column group per aspect, in the input's aspect order, each head naming
its aspect (``Speed pass rate``): the arms table each aspect's pass rate, its cost and its usable trials; the arms key
each aspect's cost and usable trials. Each aspect's figures are its keys'
(``aspects.<aspect>.scoreboard.<arm>.*``, ``aspects.<aspect>.calls.unanswered.<arm>``), and its cost the one cost
rule read on it (:func:`~threetears.evals.analysis.report.figure_keys.aspect_costs_per_thousand`), every aspect's cost
in one form. An aspect's cost carries no uplift against the control's: that ratio's key reads the lead aspect alone.
An input of one aspect, or whose other aspects count no trials of their own, is laid out as above.
"""

from __future__ import annotations

import json
from collections.abc import Callable, Collection, Iterable, Mapping

from threetears.evals.analysis.bundle.schema import TRIAL_PASS_NAME
from threetears.evals.analysis.report.blocks import TableBlock, TableCell, TableColumn
from threetears.evals.analysis.report.cost_unit import (
    PRICED_SHARE_TEMPLATE,
    MoneyRuler,
    money_ruler,
    per_one,
    priced_in_part,
)
from threetears.evals.analysis.report.keys.figure import Figure
from threetears.evals.analysis.report.keys.reads import aspect_costs_per_thousand, cost_basis, cost_measure
from threetears.evals.analysis.report.keys.resolve import format_figure, held_figure
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.parts.appendix_words import (
    MODEL_HEADER,
    NOT_STATED,
    SERVED_BY_HEADER,
    STORED_HEADER,
    TOOLS_HEADER,
    listed,
)
from threetears.evals.analysis.report.parts.look import ArmLook, PageLook
from threetears.evals.analysis.report.parts.model import WRITER_SECTION, PageArmsKey
from threetears.evals.analysis.report.words import given_name, label_case
from threetears.evals.analysis.report.parts.words import (
    ALL_PRICED_TEMPLATE,
    ARM_HEADERS,
    AT_LEAST_COUNT_TEMPLATE,
    ARM_ROLE_WORDS,
    REFERENCE_ROLE_WORD,
    ARMS_EYEBROW,
    ASPECT_HEADER_TEMPLATE,
    ARMS_TABLE_ORDER,
    ARMS_TAKEAWAY,
    COST_HEADER,
    OPTION_HEADERS,
    OPTIONS_TITLE,
    PASSES_TEMPLATE,
    PRICED_HEADER,
    RECOMMENDED_MARK,
    SERVED_BY_IN_PART_TEMPLATE,
    SERVED_BY_TEMPLATE,
    TOOL_SPEND_TEMPLATE,
    UPLIFT_NOT_COMPARABLE,
)
from threetears.evals.analysis.report_input import Arm, Aspect, Pricing, ReportInput
from threetears.evals.analysis.report_margins import aspect_board
from threetears.evals.analysis.style import lever_reader_name
from threetears.evals.kernel.numbers import UNPRICED

__all__ = ["arms_key", "arms_table", "pass_rate_cell", "setting_said", "unanswered_calls_said"]


def _said(figure: Figure | None, forms: PageForms, filters: tuple[str, ...] = ()) -> str | None:
    """A figure as its cell says it, by the package's number rule in the page's forms; None (a dash) for none."""
    return format_figure(figure, filters, forms=forms) if figure is not None else None


def _unanswered_counts(arm: str, report_input: ReportInput, where: str) -> list[tuple[str, Figure]]:
    """The arm's unanswered calls as counted: retried and lost together, else each kind a role counted alone (the two
    together are not counted there), each with the words its count reads in; empty where no role counted them.
    ``where`` is the keys' aspect prefix (``aspects.<aspect>.``), empty for the lead aspect's."""
    together = held_figure(f"{where}calls.unanswered.{arm}", report_input)
    if together is not None:
        return [("unanswered", together)]
    kinds = ((kind, held_figure(f"{where}calls.unanswered.{arm}.{kind}", report_input)) for kind in ("lost", "retried"))
    return [(f"{kind} unanswered", held) for kind, held in kinds if held is not None]


def _counted_in_part(arm: str, report_input: ReportInput, where: str) -> bool:
    """Whether some of the arm's trials counted none of their calls in a role that counted unanswered ones
    (``calls.unanswered.<arm>.uncounted``): each count is then a lower bound, read ``at least`` (the keys' rule)."""
    uncounted = held_figure(f"{where}calls.unanswered.{arm}.uncounted", report_input)
    return uncounted is not None and bool(uncounted.value)


def _unanswered_marks(arm: str, report_input: ReportInput, forms: PageForms, where: str = "") -> list[str]:
    """How many of the arm's calls went unanswered, where any did (:func:`_unanswered_counts`), each ``at least``
    where some trials counted none."""
    at_least = _counted_in_part(arm, report_input, where)
    return [
        _calls(held, what, forms, at_least=at_least)
        for what, held in _unanswered_counts(arm, report_input, where)
        if held.value
    ]


def unanswered_calls_said(arm: str, report_input: ReportInput, forms: PageForms, where: str = "") -> str | None:
    """An arm's calls answered and unanswered, as a scoreboard's cell states them: the answered calls of the roles that
    counted unanswered ones (``18 calls answered``), then its unanswered ones in the words the options table flags
    them in (``8 calls unanswered``, else each kind a role counted alone), a zero included. Each count is its key's
    (``calls.unanswered.<arm>`` and ``.calls``), never a sum of the roles' records, which hold no one number; a count
    no role counted is left out, and an arm none counted is None (a dash). Where some trials counted none
    (``.uncounted``), every count is a lower bound and reads so (``at least 18 calls answered``), as the options
    table's flag does.

    :param arm: The arm, by id.
    :param report_input: The report input.
    :param forms: The page's forms, which print each count.
    :param where: The keys' aspect prefix (``aspects.<aspect>.``), empty for the input's own scoreboard.
    :return: The counts in words, joined by ``; ``; None where no role counted any.
    """
    at_least = _counted_in_part(arm, report_input, where)
    answered = held_figure(f"{where}calls.unanswered.{arm}.calls", report_input)
    said = [_calls(answered, "answered", forms, at_least=at_least)] if answered is not None else []
    said += [
        _calls(held, what, forms, at_least=at_least) for what, held in _unanswered_counts(arm, report_input, where)
    ]
    return "; ".join(said) or None


def _calls(figure: Figure, what: str, forms: PageForms, *, at_least: bool = False) -> str:
    """A count of calls in words: ``1 call unanswered``, ``3 calls unanswered``; ``at least 3 calls unanswered`` where
    the count is a lower bound (:data:`~threetears.evals.analysis.report.parts.words.AT_LEAST_COUNT_TEMPLATE`)."""
    count = format_figure(figure, forms=forms)
    said = AT_LEAST_COUNT_TEMPLATE.format(count=count) if at_least else count
    return f"{said} {'call' if figure.value == 1 else 'calls'} {what}"


def _chip(arm: ArmLook) -> TableCell:
    """An arm's cell, drawn as its chip: its tag on its colour, then its name."""
    return TableCell(value=arm.name, tag=arm.tag, color=arm.token)


def _option_cell(option: str, look: PageLook) -> TableCell:
    """An option's cell: its arm's chip, or a modeled option's id."""
    return _chip(look.arm(option)) if option in look.arms else TableCell(value=option)


#: The options table's column saying what an option runs.
_RUNS = "runs"


def _runs(report_input: ReportInput, option: str) -> str:
    """What an option runs, in a few words: its settings as the campaign declared them, then its served model where
    they do not name it; empty for an option that is no arm, or declares neither."""
    arm = next((arm for arm in report_input.arms if arm.id == option), None)
    if arm is None:
        return ""
    settings = _settings(report_input, arm.id)
    served = arm.served_model
    if served and served not in settings:
        return f"{settings} · {served}" if settings else served
    return settings


def arms_table(
    report_input: ReportInput, look: PageLook, recommends: Collection[str], *, forms: PageForms
) -> TableBlock:
    """The arms table, a report document's options table (this module's account).

    :param report_input: The report input the document was written from.
    :param look: The page's look.
    :param recommends: The arms the document recommends, by id; empty for no call.
    :param forms: The page's forms (:meth:`~threetears.evals.analysis.report.forms.PageForms.of` over the same
        input), which state each arm's pass rate.
    :return: The table, a row per arm in the input's order.
    :raises ValueError: The forms were built from another input.
    """
    forms = forms.checked(report_input)
    arms = [arm.id for arm in report_input.arms]
    described = any(_runs(report_input, arm) for arm in arms)
    aspects = _laid_out_aspects(report_input)
    quality = {arm: pass_rate_cell(report_input, arm, forms=forms) for arm in arms}
    rated = not aspects and any(cell.value is not None for cell in quality.values())
    header, cells = _arm_costs(report_input, look, forms)
    costed = not aspects and any(cell.value is not None for cell in cells.values())
    cells = {arm: _unknown_cost(cell) for arm, cell in cells.items()} if costed else cells
    grouped, by_aspect = _aspect_groups(report_input, look, aspects, (_PASS_RATE, _COST, "usable"), per=1, forms=forms)
    priced = {arm: _priced_by(_pricing(report_input, arm)) for arm in arms}
    sourced = any(cell.value is not None or cell.flag is not None for cell in priced.values())
    columns = [
        TableColumn(key="option", header=OPTION_HEADERS["option"]),
        TableColumn(key="role", header=OPTION_HEADERS["role"]),
        *([TableColumn(key=_RUNS, header=ARM_HEADERS["settings"])] if described else []),
        *([TableColumn(key=_PASS_RATE, header=OPTION_HEADERS[_PASS_RATE])] if rated else []),
        *([TableColumn(key=_COST, header=header)] if costed else []),
        *grouped,
        *([TableColumn(key=_PRICED, header=PRICED_HEADER)] if sourced else []),
    ]
    rows = []
    for arm in report_input.arms:
        row = {
            "option": _option_cell(arm.id, look),
            "role": TableCell(value=_role_word(arm), flag=RECOMMENDED_MARK if arm.id in recommends else None),
        }
        if described:
            row[_RUNS] = TableCell(value=_runs(report_input, arm.id) or None)
        if rated:
            row[_PASS_RATE] = quality[arm.id]
        if costed:
            row[_COST] = cells[arm.id]
        row |= by_aspect[arm.id]
        if sourced:
            row[_PRICED] = priced[arm.id]
        rows.append(row)
    return TableBlock(
        section=WRITER_SECTION,
        name="options",
        title=OPTIONS_TITLE,
        columns=columns,
        # Each rate prints its measure's decided text, at its measure's one precision on the whole page, recorded as
        # it prints.
        rows=forms.as_printed(rows),
        order=ARMS_TABLE_ORDER,
        total_rows=len(rows),
    )


#: The arms table's cost column: the options table's cost family.
_COST = "cost_per_1k"

#: The arms table's quality column, the options table's pass-rate family, and its column of what priced each cost.
_PASS_RATE = "pass_rate"
_PRICED = "priced_by"


def _pricing(report_input: ReportInput, arm: str, aspect: str | None = None) -> Pricing | None:
    """How an arm's cost was priced on one aspect (the lead's where None), as its scoreboard row says; None where the
    input does not say."""
    row = aspect_board(report_input, aspect).get(arm)
    return row.pricing if row is not None else None


def _arm_costs(report_input: ReportInput, look: PageLook, forms: PageForms) -> tuple[str, dict[str, TableCell]]:
    """The arms table's cost column: its header and each arm's cell, every cost in one form (:func:`_costs`)."""
    header, costs, ruler = _costs(report_input, [None], per=1)
    return header, {arm.id: _cost_cell(arm.id, report_input, look, costs, ruler, forms) for arm in report_input.arms}


def _costs(
    report_input: ReportInput, aspects: Collection[str | None], *, per: int
) -> tuple[str, dict[tuple[str | None, str], float], MoneyRuler]:
    """Each arm's cost per ``per`` of what the cost counts on each aspect asked (None for the lead's, the one-aspect
    column's), by aspect and arm, with the form every cost asked shares and the head that says it (#993).

    An arm's cost is its cost per 1,000 of what the cost counts on the aspect
    (:func:`~threetears.evals.analysis.report.figure_keys.aspect_costs_per_thousand`) scaled to ``per``. The form is
    chosen from every cost stated (:func:`~threetears.evals.kernel.numbers.money_form`), never one cell's, so the
    aspects' costs read side by side: per ``per`` in dollars, or, where some cost is under a cent there, per 1,000
    times as many (and again), which the header says, so the cells are written without the mark. A partly priced arm
    is left out of the choice and states its priced share in place of a cost.
    """
    costs: dict[tuple[str | None, str], float] = {}
    for aspect in aspects:
        held = aspect_costs_per_thousand(report_input, aspect)
        for arm in (arm.id for arm in report_input.arms):
            if priced_in_part(report_input, arm, aspect) is not None:
                continue
            if arm in held:
                costs[aspect, arm] = held[arm] * per / 1000
    # The one owner of money's scale states the column: per ``per``, or per 1,000 (1,000,000) times as many where a
    # cost is under a cent there.
    ruler = money_ruler(costs.values(), per=per, start=per, reconciles=report_input.meta.volume_per_month is not None)
    noun = cost_basis(report_input).noun
    return COST_HEADER.format(per=per_one(noun) if ruler.counted == 1 else ruler.words(noun)), costs, ruler


def _unknown_cost(cell: TableCell) -> TableCell:
    """A cost cell that states nothing (the arm's cost is not known) says so: ``unpriced``, never a blank."""
    return TableCell(value=UNPRICED, flag=cell.flag) if cell.value is None else cell


def _cost_cell(
    arm: str,
    report_input: ReportInput,
    look: PageLook,
    costs: Mapping[tuple[str | None, str], float],
    ruler: MoneyRuler,
    forms: PageForms,
    aspect: str | None = None,
) -> TableCell:
    """One arm's cost cell on one aspect (the lead's where None) in the column's form: its cost, then the uplift (on
    the one-aspect column alone, whose ratio's key reads the lead aspect), the priced share and the unanswered calls.
    A partly priced arm states its share in place of a cost, and an arm none of whose calls were priced reads
    ``unpriced``."""
    pricing = _pricing(report_input, arm, aspect)
    share = _priced_share(pricing)
    unanswered = _unanswered_marks(arm, report_input, forms, "" if aspect is None else f"aspects.{aspect}.")
    if pricing is not None and pricing.priced_calls == 0 and pricing.calls:
        return TableCell(value=UNPRICED, flag="; ".join([share or "", *unanswered]).strip("; ") or None)
    if priced_in_part(report_input, arm, aspect) is not None:
        return TableCell(value=share, flag="; ".join(unanswered) or None)
    if (aspect, arm) not in costs:
        return TableCell(value=None)
    marks: list[str] = []
    control = look.control
    if aspect is None and control is not None and arm != control.id:
        # An uplift on a control whose cost counts only part of its calls is a ratio to a smaller total: none is read.
        partial = priced_in_part(report_input, control.id)
        uplift = held_figure(f"cost.uplift.{arm}", report_input) if partial is None else None
        if partial is not None:
            marks.append(UPLIFT_NOT_COMPARABLE.format(share=partial))
        elif uplift is not None and isinstance(uplift.value, float):
            marks.append(("+" if uplift.value > 0 else "") + format_figure(uplift, forms=forms))
    if share is not None:
        marks.append(share)
    marks += unanswered
    # The cost is a figure of the measure the page reads it from, where that is a measure (not the scoreboard), as its
    # key's is (``cost_per_1k.<arm>``).
    held = cost_measure(report_input)
    cost = forms.money_on(ruler, costs[aspect, arm], measure=held[0] if held else "")
    return TableCell(value=cost.text, flag="; ".join(marks) or None)


def _priced_share(pricing: Pricing | None) -> str | None:
    """How many of the calls an arm's cost counts were priced, in words; None where they were not counted."""
    if pricing is None or pricing.calls is None or pricing.priced_calls is None or not pricing.calls:
        return None
    if pricing.priced_calls == pricing.calls:
        return ALL_PRICED_TEMPLATE.format(calls=pricing.calls)
    return PRICED_SHARE_TEMPLATE.format(priced=pricing.priced_calls, calls=pricing.calls)


def _priced_by(pricing: Pricing | None) -> TableCell:
    """What priced an arm's cost: its price sources, and beside them who served its model calls (and that the rest
    were not recorded where only some replies named one, never guessed), then the tools it spent on as tool spend
    (never as the model's providers); empty where unsaid.

    Where no reply named a provider the cell names none, as it did before any was recorded: every page built over
    calls recorded before then reads byte for byte as it did, and a judge comparing such pages is asked what it was
    asked when its replies were recorded."""
    if pricing is None:
        return TableCell(value=None)
    served = ", ".join(pricing.providers)
    said: list[str] = []
    if served:
        template = SERVED_BY_IN_PART_TEMPLATE if pricing.providers_in_part else SERVED_BY_TEMPLATE
        said.append(template.format(providers=served))
    if pricing.tool_providers:
        said.append(TOOL_SPEND_TEMPLATE.format(providers=", ".join(pricing.tool_providers)))
    return TableCell(value=", ".join(pricing.sources) or None, flag="; ".join(said) or None)


# --- more than one aspect ----------------------------------------------------------------------------------------
#
# The by-arm maps hold the lead aspect's figures alone, so a table of an input with several aspects lays out each
# aspect's figures in a column group of its own. Each is read by the reader the one-aspect column reads, given the
# aspect: its scoreboard (``aspect_board``, which ``aspects.<aspect>.scoreboard.*`` reads), its unanswered-call keys
# (``aspects.<aspect>.calls.unanswered.*``) and the one cost rule read on it.


def _laid_out_aspects(report_input: ReportInput) -> list[Aspect]:
    """The aspects a table lays out a column group each, in the input's order: every aspect some arm's trials count
    usable on, where more than one is; none otherwise, and the table is laid out for the one aspect it reads."""
    held = [
        aspect
        for aspect in report_input.aspects
        if any(row.usable for row in aspect_board(report_input, aspect.id).values())
    ]
    return held if len(held) > 1 else []


def _aspect_key(family: str, aspect: Aspect) -> str:
    """The key of one aspect's column of a family (``pass_rate@speed``)."""
    return f"{family}@{aspect.id}"


def _aspect_header(aspect: Aspect, header: str) -> str:
    """One aspect's column head: its name, then what the column holds (``Speed pass rate``)."""
    name = given_name(aspect.id, aspect.name)
    return ASPECT_HEADER_TEMPLATE.format(aspect=name[:1].upper() + name[1:], header=header[:1].lower() + header[1:])


#: The measure an arm's pass rate falls back to where no scoreboard counts its passes (``pass_rate.<arm>``).
_FALLBACK_PASS_RATE = "pass_rate"


def pass_rate_cell(report_input: ReportInput, arm: str, aspect: str | None = None, *, forms: PageForms) -> TableCell:
    """An arm's pass rate on one aspect, as its scoreboard counts it, its passes over its usable trials beside it; on
    the lead aspect, an arm its scoreboard counts no passes for reads the ``pass_rate.<arm>`` figure, which falls back
    to the input's ``pass_rate`` measure where no arm's scoreboard counts passes. Every table's pass-rate cell is this
    one, so the options, arms and full-results tables state one rate for an arm, in the pass rate's form on the page.

    :param report_input: The report input.
    :param arm: The arm, by id.
    :param aspect: The aspect, by id (:func:`~threetears.evals.analysis.report_margins.aspect_board`); None for the
        lead aspect's, the input's own scoreboard.
    :param forms: The page's forms, which hold the pass rate's wherever a scoreboard counts passes.
    :return: The cell; a dash where neither the scoreboard nor, on the lead aspect, the figure states a rate.
    :raises ValueError: The forms were built from another input.
    """
    forms = forms.checked(report_input)
    row = aspect_board(report_input, aspect).get(arm)
    if row is None or row.passed is None or not row.usable:
        figure = held_figure(f"pass_rate.{arm}", report_input) if aspect is None else None
        cell = TableCell(value=_said(figure, forms) if aspect is None else None)
        # Where no scoreboard counts this arm's passes, the figure is the input's own pass rate measure's, which the
        # column rules record the cell under.
        return cell if figure is None else forms.of_measure(cell, measure=_FALLBACK_PASS_RATE, kind="measure")
    cell = TableCell(
        value=forms.level(TRIAL_PASS_NAME, row.passed / row.usable, kind="trial").text,
        flag=PASSES_TEMPLATE.format(passed=row.passed, usable=row.usable),
    )
    # A figure of the pass rate, which the column rules record the cell under.
    return forms.of_measure(cell, measure=TRIAL_PASS_NAME, kind="trial")


def _trials(report_input: ReportInput, arm: str, aspect: str | None = None) -> TableCell:
    """An arm's usable trials on one aspect (the lead's where None), over those it ran there."""
    row = aspect_board(report_input, aspect).get(arm)
    if row is None or row.usable is None or not row.ran:
        return TableCell(value=None)
    return TableCell(value=PASSES_TEMPLATE.format(passed=row.usable, usable=row.ran))


def _aspect_groups(
    report_input: ReportInput,
    look: PageLook,
    aspects: list[Aspect],
    families: Collection[str],
    *,
    per: int,
    forms: PageForms,
) -> tuple[list[TableColumn], dict[str, dict[str, TableCell]]]:
    """Each laid-out aspect's column group, in the input's aspect order, of the families asked (``pass_rate``,
    ``cost_per_1k``, ``usable``, in that order within a group), and each arm's cells, by arm; a column no arm fills is
    left out, and a cost column that some arm fills says ``unpriced`` for an arm it states no cost for. A pass rate and
    a cost's marks are stated in the page's ``forms``.
    """
    if not aspects:
        return [], {arm.id: {} for arm in report_input.arms}
    cost_header, costs, ruler = _costs(report_input, [aspect.id for aspect in aspects], per=per)
    readers: dict[str, tuple[str, Callable[[Aspect, str], TableCell]]] = {
        _PASS_RATE: (
            OPTION_HEADERS[_PASS_RATE],
            lambda aspect, arm: _aspect_pass_rate(report_input, arm, aspect, forms),
        ),
        _COST: (cost_header, lambda aspect, arm: _cost_cell(arm, report_input, look, costs, ruler, forms, aspect.id)),
        "usable": (ARM_HEADERS["usable"], lambda aspect, arm: _trials(report_input, arm, aspect.id)),
    }
    columns: list[TableColumn] = []
    cells: dict[str, dict[str, TableCell]] = {arm.id: {} for arm in report_input.arms}
    for aspect in aspects:
        for family, (header, read) in readers.items():
            if family not in families:
                continue
            column = {arm.id: read(aspect, arm.id) for arm in report_input.arms}
            if not any(cell.value is not None for cell in column.values()):
                continue
            if family == _COST:
                column = {arm: _unknown_cost(cell) for arm, cell in column.items()}
            key = _aspect_key(family, aspect)
            columns.append(TableColumn(key=key, header=_aspect_header(aspect, header)))
            for arm, cell in column.items():
                cells[arm][key] = cell
    return columns, cells


def _aspect_pass_rate(report_input: ReportInput, arm: str, aspect: Aspect, forms: PageForms) -> TableCell:
    """One aspect's pass-rate cell (:func:`pass_rate_cell`), in the page's forms."""
    return pass_rate_cell(report_input, arm, aspect.id, forms=forms)


def _setting_name(report_input: ReportInput, setting: str) -> str:
    """A setting as a reader is shown it (:func:`~threetears.evals.analysis.style.lever_reader_name`, the one source
    a computed arm name reads too): the name the input stores for its lever (``lever_names``) or for the factor its id
    keys (``Reasoning budget``), else its id read as words where nothing declares it."""
    declared = report_input.lever_names | {factor.id: factor.name for factor in report_input.factors if factor.name}
    return lever_reader_name(setting, declared)


def _settings(report_input: ReportInput, arm_id: str) -> str:
    """An arm's configuration, once: its model as written, then each other setting by its reader name and its value
    as written (``Meridian-4.1 · max output tokens 32k · reasoning medium``)."""
    arm = next(arm for arm in report_input.arms if arm.id == arm_id)
    return " · ".join(
        str(value) if setting == "model" else f"{_setting_name(report_input, setting)} {value}"
        for setting, value in arm.settings.items()
    )


#: What a stored value cut short ends on, and what its words then say.
_CUT = "…"
_CUT_SAID = "and more, cut short where it was stored"

#: How an unset value is stored, and how it is said.
_UNSET = frozenset({"", "(none)"})
_NONE_SAID = "none"


def _stored_object(text: str) -> tuple[dict[str, object], bool] | None:
    """The JSON object a stored setting holds, and whether it was cut short: one that ends on an ellipsis is read up to
    its last whole entry. None for any other text."""
    if not text.startswith("{"):
        return None
    cut = text.endswith(_CUT)
    body = text.removesuffix(_CUT).rstrip(", ")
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


def _entry_said(key: str, value: object) -> str:
    """One entry of a stored object in words: a provider routing's by what it does, any other by its name and value."""
    several = [str(item) for item in value] if isinstance(value, list) else []
    if several and key == "only":
        return f"served by {listed([label_case(item) for item in several])} only"
    if several and key == "order":
        return f"asks {', then '.join(label_case(item) for item in several)}"
    if several and key == "ignore":
        return f"never served by {listed([label_case(item) for item in several])}"
    if key == "allow_fallbacks" and isinstance(value, bool):
        return "fallback allowed" if value else "no fallback"
    if isinstance(value, bool):
        said = "yes" if value else "no"
    elif isinstance(value, dict):
        said = f"({_object_said(value)})"
    else:
        said = listed(several) if several else str(value)
    return f"{lever_reader_name(key)} {said}"


def _object_said(held: Mapping[str, object]) -> str:
    """A stored object in words, who serves it first; an entry that is null or empty says nothing, so it is left out."""
    first = ("only", "order", "ignore")
    kept = {key: value for key, value in held.items() if value is not None and value != [] and value != {}}
    return ", ".join(_entry_said(key, kept[key]) for key in sorted(kept, key=lambda key: key not in first)) or _NONE_SAID


def setting_said(value: object) -> str:
    """A setting's value as a person would say it: an unset one ``none``, a stored JSON object in words (``served by
    Anthropic only, no fallback``), anything else as written.

    :param value: The setting's value, as the input stores it.
    :return: The words.
    """
    text = str(value).strip()
    if text in _UNSET:
        return _NONE_SAID
    held = _stored_object(text)
    if held is None:
        return text
    said, cut = held
    return f"{_object_said(said)}, {_CUT_SAID}" if cut else _object_said(said)


def _setting_columns(report_input: ReportInput) -> tuple[list[TableColumn], dict[str, dict[str, TableCell]]]:
    """A column per setting some arm states, the model first, and each arm's cells; then, where a value was put in other
    words than it is stored in, the values as stored."""
    arms = report_input.arms
    settings = list(dict.fromkeys(setting for arm in arms for setting in arm.settings))
    settings.sort(key=lambda setting: setting != _MODEL)
    control = next((arm.settings for arm in arms if arm.role == "control"), {})
    columns = [
        TableColumn(
            key=f"setting:{setting}",
            header=MODEL_HEADER if setting == _MODEL else label_case(_setting_name(report_input, setting)),
        )
        for setting in settings
    ]
    cells: dict[str, dict[str, TableCell]] = {}
    for arm in arms:
        held = {**control, **arm.settings}
        cells[arm.id] = {
            f"setting:{setting}": TableCell(value=setting_said(held[setting]) if setting in held else NOT_STATED)
            for setting in settings
        }
    stored = {
        arm.id: "; ".join(
            f"{_setting_name(report_input, setting)} `{value}`"
            for setting, value in arm.settings.items()
            if _stored_object(str(value).strip()) is not None
        )
        for arm in arms
    }
    if any(stored.values()):
        columns.append(TableColumn(key=_STORED, header=STORED_HEADER))
        for arm_id, said in stored.items():
            cells[arm_id][_STORED] = TableCell(value=said or None)
    return columns, cells


#: The setting naming an arm's model, and the column holding the settings as stored.
_MODEL = "model"
_STORED = "stored"


def _by_aspect_said(held: Iterable[tuple[str, str]]) -> str | None:
    """What was read on each aspect, said once where the aspects agree (``Anthropic``), else each with the aspects it
    holds on (``Google on arrival; Anthropic on queue``); None where nothing was read."""
    places: dict[str, list[str]] = {}
    for aspect, said in held:
        if said:
            places.setdefault(said, []).append(aspect)
    if len(places) <= 1:
        return next(iter(places), None)
    return "; ".join(f"{said} on {listed(aspects)}" for said, aspects in places.items())


def _pricing_columns(
    report_input: ReportInput, aspects: list[Aspect]
) -> tuple[list[TableColumn], dict[str, dict[str, TableCell]]]:
    """What priced each arm's cost, who served its model calls and where its tools spent, over every aspect laid out
    (the one aspect the input reads where none is), each a column where some arm's pricing says it."""

    def served(pricing: Pricing) -> str:
        said = ", ".join(pricing.providers)
        return f"{said}, the rest not recorded" if said and pricing.providers_in_part else said

    readers: dict[str, tuple[str, Callable[[Pricing], str]]] = {
        "served_by": (SERVED_BY_HEADER, served),
        _PRICED: (PRICED_HEADER, lambda pricing: ", ".join(pricing.sources)),
        "tools": (TOOLS_HEADER, lambda pricing: ", ".join(pricing.tool_providers)),
    }
    places: list[tuple[str, str | None]] = [(given_name(one.id, one.name), one.id) for one in aspects] or [("", None)]
    columns: list[TableColumn] = []
    cells: dict[str, dict[str, TableCell]] = {arm.id: {} for arm in report_input.arms}
    for key, (header, read) in readers.items():
        column = {}
        for arm in report_input.arms:
            held = [(name, _pricing(report_input, arm.id, aspect)) for name, aspect in places]
            column[arm.id] = _by_aspect_said((name, read(pricing)) for name, pricing in held if pricing is not None)
        if any(column.values()):
            columns.append(TableColumn(key=key, header=header))
            for arm_id, said in column.items():
                cells[arm_id][key] = TableCell(value=said)
    return columns, cells


def arms_key(report_input: ReportInput, look: PageLook, *, forms: PageForms) -> PageArmsKey:
    """The arms key (this module's account).

    :param report_input: The report input.
    :param look: The page's look.
    :param forms: The page's forms, which state each arm's reasoning share and cost.
    :return: The key, under code's eyebrow and takeaway.
    :raises ValueError: The forms were built from another input.
    """
    forms = forms.checked(report_input)
    arms = report_input.arms
    aspects = _laid_out_aspects(report_input)
    settings, set_cells = _setting_columns(report_input)
    header, costs = _arm_costs(report_input, look, forms)
    costed = not aspects and any(cell.value is not None for cell in costs.values())
    grouped, by_aspect = _aspect_groups(report_input, look, aspects, ("usable", _COST), per=1, forms=forms)
    pricing, priced = _pricing_columns(report_input, aspects)
    present = {
        "served_model": any(arm.served_model and arm.served_model != arm.settings.get(_MODEL) for arm in arms),
        "reasoning": any(arm.reasoning_ratio is not None for arm in arms),
        "usable": not aspects and any(_trials(report_input, arm.id).value is not None for arm in arms),
    }
    keys = [key for key, shown in present.items() if shown]
    columns = [
        *(TableColumn(key=key, header=ARM_HEADERS[key]) for key in ("arm", "role")),
        *(column for column in settings if column.key != _STORED),
        *(TableColumn(key=key, header=ARM_HEADERS[key]) for key in keys),
        *([TableColumn(key=_COST, header=header)] if costed else []),
        *grouped,
        *pricing,
        *(column for column in settings if column.key == _STORED),
    ]
    rows = []
    for arm in arms:
        reasoning = held_figure(f"reasoning_ratio.{arm.id}", report_input) if arm.reasoning_ratio is not None else None
        cells: dict[str, TableCell] = {
            "arm": _chip(look.arm(arm.id)),
            "role": TableCell(value=_role_word(arm)),
            "served_model": TableCell(value=arm.served_model),
            "reasoning": TableCell(value=_said(reasoning, forms)),
            "usable": _trials(report_input, arm.id),
            _COST: _unknown_cost(costs[arm.id]),
            **set_cells[arm.id],
            **by_aspect[arm.id],
            **priced[arm.id],
        }
        rows.append({column.key: cells[column.key] for column in columns})
    table = TableBlock(
        section=WRITER_SECTION,
        name="arms_key",
        title=ARMS_EYEBROW,
        columns=columns,
        # The cost prints its measure's decided text, recorded as it prints.
        rows=forms.as_printed(rows),
        order="in the campaign's arm order",
        total_rows=len(rows),
    )
    return PageArmsKey(eyebrow=ARMS_EYEBROW, takeaway=ARMS_TAKEAWAY, table=table)


def _role_word(arm: Arm) -> str:
    """An arm's role cell: an exploratory campaign's reference by that word, every other arm by its role's."""
    return REFERENCE_ROLE_WORD if arm.reference else ARM_ROLE_WORDS[arm.role]
