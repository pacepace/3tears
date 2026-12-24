"""One comparison, continued: a quick-path comparison run again over more cases runs only the cases added.

A newcomer adds cases to a comparison and runs it again, as often as they like, with nothing declared (owner ruling,
2026-11-17). Each paired contrast on a declared range is read by the mixture bet over the cases in the order they were
added, and that bet keeps its error over every reading only while it is ONE process: a case already run keeps the
values it ran with, and a reading after more cases is the same capital read later. Running every case again on each
run would draw a new process each time, and the readings of several processes do not share one bound.

So an :class:`~threetears.evals.quick.contract.Eval` comparison run into a store that holds a comparison it filed
before under the same name, in the same scope, continues it when nothing but the cases' tail has changed: the stored
results of every case already run are read again as they ran, only the cases appended after them run, and the new
campaign holds every arm's runs of both. Whether it is the same comparison is read from stored facts only
(:class:`EarlierComparison`):

- the eval's name and scope, which find the comparison (the newest campaign the quick path filed under that name);
- each arm, by the name, model and levers its run was launched under; by everything it sends where it is a
  ``Model.prompt`` runner, and the outputs graded where it is a log (:mod:`threetears.evals.quick.ran`), so an arm
  edited is another arm; and by the variant key and measurement context
  its new run is stamped with (:func:`~threetears.evals.analysis.bundle.observations.variant_key_of_run`,
  ``EvalRun.context_key``), which hold the graders' and the judge's definitions;
- the repeats per case, the graders in their order, the guardrails' margins, the question and its margin;
- every case already run, at its place: the case set's address (``_template_id``) over the cases first run, and each
  stored case's content, label and name at its place, so a case removed, moved or edited is seen.

A launch of it that did not finish (a cost cap, a replay miss, an interrupt, whoever chose it and whatever they had
seen) is kept as it ran: every result it recorded counts, and a continuation runs only the cells no launch recorded,
every case's missing arms and repeats as well as the cases no arm reached, then the cases appended. A row that
records no answer runs again, by the one rule the engine's take-up reads
(:func:`~threetears.evals.kernel.result_condition.runs_again`): a cell cut while it ran (a second interrupt, or a
shutdown), a call the account refused, a model the provider did not serve. No recorded answer is ever drawn again, and raising the cap and running
again finishes the comparison.

**The bet reads a committed order.** Before any answer is seen, each launch's new cases are shuffled once by their ids
and appended (:func:`~threetears.evals.analysis.bundle.trials.committed_order`); a case left unfinished keeps its place.
Each launch plays its cells case by case in that order, every arm and repeat of a case together. The bet reads the
longest prefix of the order whose every case is recorded on every arm and repeat
(:func:`~threetears.evals.analysis.bundle.trials.bet_places`). So every reading is a prefix of one sequence fixed in
advance, and Ville's inequality covers the bet's running maximum at every prefix: a reading taken at any time, chosen
by someone who watched any cells, keeps its error, however fast or slow each arm answers short of a cell's deadline,
and whether or not its speed follows its answers. (A cell that reaches its deadline is recorded excluded, and where the
slow arm is slow when wrong, that exclusion follows the answer.)

**An interrupt drains.** The first interrupt of a comparison starts no further cell and lets the cells running finish
and record, then files the comparison; a second cuts at once, and the cells it cut run again in a continuation, which
its sentence counts, as a running total (:func:`continued_sentence`), and so does its family's disclosure on the page
and in the bundle: a cut cell drawn again can lean the bet where a slow answer is a wrong one, so the number is said.
In a terminal the second interrupt arrives as ``KeyboardInterrupt``, raised wherever the loop's thread is: in the
comparison's own task, where it cuts as a second cancel does and is raised itself once the comparison is filed; or in
the loop's wait or another task, whence it leaves the loop and ``asyncio.run`` cancels every task, which cuts, and the
comparison is filed before that interrupt is reported. One that lands once every cell has run, while the judge's
examples are graded, ends that grading and files the comparison too.

Anything else starts a NEW comparison, which runs every case and says so in one sentence naming what changed
(:func:`new_comparison_sentence`). A comparison continued says so too (:func:`continued_sentence`), and says how to start
afresh: a new name, or another scope or store.

**An edited arm runs every case again, on every arm**, the control's too, though its answers are stored and its content
is unchanged. The edit was made by someone who has read them. Where every version is equally good and the first edit
looked better by luck, a second read against the same stored control "won" again about 30 times as often as one read
against a control run afresh (2.8% against 0.09%, 24 cases at three repeats), because the luck that flattered the first
is still in it. And the bet's error is stated over an order fixed before any answer of either side was seen.

**What cannot be known is said, never assumed.** A plain function's code is not all it depends on, so a change to it
does not start a new comparison by itself: the comparison continues, and :func:`code_since` opens its print and its
page with what changed, how many cases ran before, and how to run it afresh, and no gate over it passes. Where a file it
may depend on was edited, and the edit may be none to it, they open by saying it is not known, with that file's name,
and the gate is decided by its verdicts. What grades the answers is compared both ways, so a tool or a grader's function
added or taken away is a change as an edited one is. What a judge is shown (its ``case_material``) decides its verdicts
as its rubric does, so an edit to it, or giving or removing it, starts a new comparison. A record that is missing is
neither "changed" nor "the same". A run stored before runs recorded their arms never joins a ``Model.prompt`` arm or a
log, whose content is now known and was not then (:func:`_unrecorded_sentence`), as a run that froze no template digest
joins no cell; for a function, whose code is only ever partly known, the comparison continues and opens by saying it is
not known. So it does where a run's record was read by an earlier version's rules, or where a function's source is not to
be found.
"""

from __future__ import annotations

import json
import math
from collections.abc import Callable, Iterable, Mapping, Sequence
from dataclasses import dataclass
from typing import Any, Literal

from threetears.evals.analysis.bundle.comparisons import redrawn_sentence
from threetears.evals.analysis.bundle.trials import RedrawnCells
from threetears.evals.analysis.bundle.observations import variant_key_of_run
from threetears.evals.analysis.campaigns import list_campaigns
from threetears.evals.kernel.campaign import CodeSince
from threetears.evals.kernel.candidate_kind import QUICK_PATH_FILER, QUICK_PATH_KINDS
from threetears.evals.kernel.host import EvalHost
from threetears.evals.kernel.result_condition import runs_again
from threetears.evals.quick.ran import listed, moved, names_known, ran_of, what_moved
from threetears.evals.quick.source import ITSELF
from threetears.evals.run.reads import list_results
from threetears.evals.schema import EvalRun


@dataclass(frozen=True)
class EarlierArm:
    """One arm of a stored comparison: how its runs were launched, and its runs in the order they ran.

    :ivar launched_as: The arm's name as its runs carry it (``None`` for an arm named by its model), its candidate
        model, and its levers, as JSON.
    :ivar run_ids: Its runs, oldest first: the comparison's first launch, then each continuation's.
    :ivar variant_key: The variant key its results are stamped with.
    :ivar context_key: Its first run's measurement context key.
    :ivar declared: What its first run froze of the graders' declarations (``EvalRun.declared_measures`` and
        ``declared_margins``), as JSON.
    :ivar ran: What each of its runs recorded of the runner that answered it and the functions that graded it
        (:mod:`threetears.evals.quick.ran`), run for run; ``None`` for a run stored before runs recorded it.
    :ivar cases: The cases each of its runs held, run for run.
    """

    launched_as: tuple[str | None, str, str]
    run_ids: tuple[str, ...]
    variant_key: str | None
    context_key: str | None
    declared: str
    ran: tuple[Mapping[str, Any] | None, ...] = ()
    cases: tuple[tuple[str, ...], ...] = ()


@dataclass(frozen=True)
class EarlierComparison:
    """The comparison the quick path filed last under one name in one scope, as its stored campaign and runs hold it.

    :ivar campaign_id: Its campaign.
    :ivar declared_at: When its design and control were fixed (its campaign's ``declared_at``), which a continuation
        keeps: nothing a continuation may change is part of the design.
    :ivar template_id: The case set every run of it ran.
    :ivar first_cases: How many cases its first launch held: the case set's address is over these.
    :ivar case_ids: Every case its launches held, in the order they were first launched, whether or not it ran.
    :ivar k: Repeats per case.
    :ivar control: The control arm's ``launched_as``.
    :ivar arms: Each arm, keyed by ``launched_as``.
    :ivar design: What its campaign declared that a continuation must declare alike: the graders in order, the
        guardrails' margins, latency under test and the question, as JSON.
    :ivar margin: The question's margin, a share of 0 to 1; ``None`` declares none.
    :ivar undo: How hard the question declared switching to be to undo (``Aspect.undo``): ``easy`` where it declared
        none.
    :ivar unrun: The cases of :attr:`case_ids` that no arm ran (a launch stopped or was cancelled before it reached
        them), in that order.
    :ivar unfinished: The cases of :attr:`case_ids` missing a cell on some arm, at some repeat, in that order: the
        :attr:`unrun` cases and the ones a stopped launch reached on some arms or repeats only. A continuation runs
        each one's missing cells alone, counting the cells its arms' runs (:attr:`EarlierArm.run_ids`) recorded as
        done, then the cases appended.
    :ivar incomplete: How many of :attr:`unfinished` some arm ran: a continuation runs only their missing cells.
    :ivar launches: Each launch's cases, in launch order, as its runs hold them: what the committed order is derived
        from (:func:`~threetears.evals.analysis.bundle.trials.committed_order`).
    """

    campaign_id: str
    declared_at: str | None
    template_id: str
    first_cases: int
    case_ids: tuple[str, ...]
    k: int
    control: tuple[str | None, str, str]
    arms: Mapping[tuple[str | None, str, str], EarlierArm]
    design: str
    margin: float | None
    undo: Literal["easy", "hard"] = "easy"
    unrun: tuple[str, ...] = ()
    unfinished: tuple[str, ...] = ()
    incomplete: int = 0
    launches: tuple[tuple[str, ...], ...] = ()


def launched_as(arm: str | None, model: str, levers: Mapping[str, Any] | None) -> tuple[str | None, str, str]:
    """How an arm is launched, as the identity a continuation compares: its name, its model and its levers."""
    return arm, model, canonical_json(dict(levers or {}))


def canonical_json(value: Any) -> str:
    """``value`` as sorted, compact JSON: the one spelling two stored facts are compared in."""
    return json.dumps(value, sort_keys=True, separators=(",", ":"), default=str)


def design_facts(
    measure_order: Sequence[str],
    guardrail_margins: Mapping[str, float],
    measure_latency: bool,
    question: str | None,
) -> str:
    """What a comparison declares that a continuation must declare alike, as JSON: graders in order, guardrails'
    margins, latency under test and the question. Its margin is compared beside it (:func:`same_margin`)."""
    return canonical_json(
        {
            "measure_order": list(dict.fromkeys(measure_order)),
            "guardrail_margins": dict(sorted(guardrail_margins.items())),
            "measure_latency": bool(measure_latency),
            "question": question or "",
        }
    )


def same_margin(stored: float | None, given: float | None) -> bool:
    """Whether a comparison's stored margin (its share of 0 to 1, read back from the points its campaign stores) is the
    one ``given`` now: both none, or one share to within float rounding."""
    if stored is None or given is None:
        return stored is given
    return math.isclose(stored, given, rel_tol=1e-9, abs_tol=1e-12)


def earlier_comparison(
    host: EvalHost, scope_id: str, name: str, launched_as_run: Callable[[EvalRun], tuple[str | None, str, str]]
) -> EarlierComparison | None:
    """The comparison the quick path filed last under ``name`` in ``scope_id``, or ``None`` where there is none to
    continue: none filed, one of a single arm, or one whose runs are not one quick-path case set run alike launch by
    launch. Every launch is kept, finished or not: a cell that holds a result is recorded, and the cases missing a
    cell on some arm are :attr:`EarlierComparison.unfinished`. Reads the store.

    :param host: The host whose store is read.
    :param scope_id: The scope.
    :param name: The eval's name, which its campaign's subject is.
    :param launched_as_run: How a stored run's arm was launched (:func:`launched_as` of its arm's name, model and
        levers), read by the module that writes a run's arm name
        (:func:`~threetears.evals.quick.one_call.launched_as_run`).
    :return: The comparison, or ``None``.
    """
    filed = [
        campaign
        for campaign in list_campaigns(host.storage, scope_id, subject_id=name, archived=False)
        if campaign.created_by == QUICK_PATH_FILER and len(campaign.aspects) == 1
    ]
    if not filed:
        return None
    campaign = max(filed, key=lambda each: (each.created_at, each.id))
    (aspect,) = campaign.aspects
    runs = [run for run_id in aspect.run_ids if (run := host.storage.load_eval_run(run_id, scope_id)) is not None]
    if len(runs) != len(aspect.run_ids) or not runs:
        return None
    runs.sort(key=lambda run: (run.created_at, run.id))
    if (
        len({run.template_id for run in runs}) != 1
        or runs[0].template_id is None
        or len({run.k_runs for run in runs}) != 1
        or any(run.candidate_kind not in QUICK_PATH_KINDS for run in runs)
    ):
        return None
    grouped: dict[tuple[str | None, str, str], list[EvalRun]] = {}
    for run in runs:
        grouped.setdefault(launched_as_run(run), []).append(run)
    if len(grouped) < 2:
        return None
    # One launch is every arm's run at one index, each over the same cases.
    launches = {len(held) for held in grouped.values()}
    if len(launches) != 1:
        return None
    (n_launches,) = launches
    if any(len({tuple(held[index].test_case_ids) for held in grouped.values()}) != 1 for index in range(n_launches)):
        return None
    by_arm: dict[tuple[str | None, str, str], EarlierArm] = {}
    case_lists: list[tuple[str, ...]] = []
    # The repeats each arm recorded of each case, over all its runs: a cell that holds a result was recorded, whether
    # its launch finished or not, and is never run again.
    repeats: dict[tuple[str | None, str, str], dict[str, set[int]]] = {}
    for key, held in grouped.items():
        results = {run.id: list_results(host.storage, run.id, scope_id) for run in held}
        ran_on_arm = repeats.setdefault(key, {})
        for each in results.values():
            for result in each:
                # A row that records no answer runs again: its cell is not recorded.
                if runs_again(result):
                    continue
                ran_on_arm.setdefault(result.test_case_id, set()).add(result.k_iteration)
        # A run its launch stopped before it ran anything holds no result to read a variant from.
        variants = {variant_key_of_run(each) for each in results.values() if each}
        if len(variants) != 1:
            return None
        first = held[0]
        by_arm[key] = EarlierArm(
            launched_as=key,
            run_ids=tuple(run.id for run in held),
            variant_key=next(iter(variants)),
            context_key=first.context_key,
            declared=canonical_json(
                {
                    "measures": {
                        name: declared.model_dump(mode="json") for name, declared in first.declared_measures.items()
                    },
                    "margins": first.declared_margins,
                }
            ),
            ran=tuple(ran_of(run) for run in held),
            cases=tuple(tuple(run.test_case_ids) for run in held),
        )
        # Each case once, where it was first launched: a later launch holds the cases an earlier one left short.
        case_lists.append(tuple(dict.fromkeys(case_id for run in held for case_id in run.test_case_ids)))
    # Every arm's launches held every case, in one order: a comparison whose arms held other cases is not one to
    # extend.
    if len(set(case_lists)) != 1:
        return None
    control_variant = next((arm.variant_key for arm in campaign.arms if arm.role == "control"), None)
    control = next((key for key, arm in by_arm.items() if arm.variant_key == control_variant), None)
    if control is None:
        return None
    design = aspect.design
    k = runs[0].k_runs
    ran = {case for on_arm in repeats.values() for case in on_arm}
    every_repeat = set(range(1, k + 1))
    unfinished = tuple(
        case for case in case_lists[0] if any(on_arm.get(case, set()) != every_repeat for on_arm in repeats.values())
    )
    return EarlierComparison(
        campaign_id=campaign.id,
        declared_at=campaign.declared_at,
        template_id=runs[0].template_id,
        first_cases=len(grouped[control][0].test_case_ids),
        case_ids=case_lists[0],
        k=k,
        control=control,
        arms=by_arm,
        design=design_facts(
            design.measure_order if design is not None else (),
            {entry.dimension: entry.margin for entry in design.guardrail_margins} if design is not None else {},
            design.measure_latency if design is not None else False,
            campaign.question or None,
        ),
        margin=None if aspect.margin is None else aspect.margin / 100,
        undo="hard" if aspect.undo == "hard" else "easy",
        unrun=tuple(case for case in case_lists[0] if case not in ran),
        unfinished=unfinished,
        incomplete=sum(1 for case in unfinished if case in ran),
        launches=tuple(tuple(grouped[control][index].test_case_ids) for index in range(n_launches)),
    )


#: What a result's footer calls a store kept in memory for one run (``store=":memory:"``): it is gone when the run ends.
MEMORY_WHERE = "memory (this process only)"

#: What the print says under a comparison's first line in place of
#: :data:`~threetears.evals.analysis.bundle.comparisons.REREAD_SENTENCE` when its runs were kept in memory: nothing is
#: there to continue, so running it again is a new comparison. The one owner of the sentence.
UNKEPT_SENTENCE = (
    "Kept in memory, so running it again re-runs every case as a new comparison: to add cases and read it again "
    "with its error kept, keep its runs in a store (store= a file)."
)


def continued_sentence(
    already: int, added: int, unreached: int = 0, incomplete: int = 0, redrawn: RedrawnCells = RedrawnCells()
) -> str:
    """What a continued comparison's print says of how it ran: the cases read again as they ran, the cases that ran
    now (``unreached`` of them held by a launch that stopped before it reached them, and ``incomplete`` reached by one
    on some arms or repeats only, whose missing cells alone ran), how many of its cells recorded no answer and run again
    (``redrawn``, a running total over every run of it, this launch's included, and the cut ones among it, counted by
    :func:`~threetears.evals.analysis.bundle.trials.redrawn_cells` as the page counts them and said by
    :func:`~threetears.evals.analysis.bundle.comparisons.redrawn_sentence`), what of an edit is noticed, and how to
    start a new comparison instead. The one owner of the sentence."""
    if not added:
        ran = "no case was added, so nothing ran"
    elif unreached or incomplete:
        held = [
            f"{unreached} held by a run that stopped before it reached {'them' if unreached != 1 else 'it'}"
            if unreached
            else "",
            f"{incomplete} it reached on only some arms or repeats, whose missing ones alone ran" if incomplete else "",
        ]
        ran = f"{added} case{'s' if added != 1 else ''} ran, {' and '.join(part for part in held if part)}"
    else:
        ran = f"{added} new case{'s' if added != 1 else ''} ran"
    again = f" {redrawn_sentence(*redrawn)}" if redrawn.any else ""
    return (
        f"Continues the comparison run before under this name: its {already} case{'s' if already != 1 else ''} already "
        f"run {'are' if already != 1 else 'is'} read as {'they' if already != 1 else 'it'} ran, and {ran}.{again} An edit to "
        "what a Model.prompt arm sends starts a new comparison. An edit to a function, a runner's or a grader's, does "
        "not: the first line says so where the function is known to have changed, and names the file you edited where that "
        "is not known. An edit to a file it opens is not noticed. To start afresh, give the eval a new name, or run it in "
        "another scope or store."
    )


def new_comparison_sentence(changed: str) -> str:
    """What a comparison's print says when it could not continue the one run before under its name: what changed, and
    that every case ran. The one owner of the sentence.

    :param changed: What changed, as a clause (``"the arms changed"``, ``"case 3 was edited, moved or removed"``).
    """
    return (
        f"A new comparison: {changed} since the comparison run before under this name, so every case ran and the "
        "earlier readings are not continued."
    )


def _unrecorded_sentence(arms: Sequence[str]) -> str:
    """What a comparison's print says when the one run before under its name recorded nothing of what these arms sent
    or were graded on, so nothing shows they are the same: every case ran. The one owner of the sentence."""
    return (
        f"A new comparison: the one run before under this name did not record the content of {listed(arms)}, so nothing "
        "shows it is unchanged; every case ran and the earlier readings are not continued."
    )


def runners_changed(
    earlier: EarlierComparison,
    now: Mapping[tuple[str | None, str, str], tuple[str, Sequence[Mapping[str, Any]]]],
    graded_by: Mapping[str, Mapping[str, Any]],
) -> str | None:
    """Why ``earlier`` is not continued where the package holds what an arm is: an arm that sends something else now, or
    whose logged outputs moved, a judge whose model or settings did, or what it is shown, or one of them whose earlier runs
    recorded nothing; ``None`` where each is the one that ran, and for a function's code, which :func:`code_since` says.

    :param earlier: The comparison.
    :param now: Each arm, by how it was launched: its name for a reader, and what it is now, as each of its earlier runs
        would record it (:func:`~threetears.evals.quick.ran.record_of`).
    :param graded_by: What else the answers come through now, by what a reader calls it.
    :return: The sentence a new comparison prints, or ``None``.
    """
    unrecorded: list[str] = []
    moved: list[str] = []
    ran = [
        (name, None if stored is None else stored["runner"], record)
        for key, (name, records) in now.items()
        for stored, record in zip(earlier.arms[key].ran, records, strict=True)
    ]
    came_or_went: list[str] = []
    for stored in earlier.arms[earlier.control].ran:
        if stored is None:
            ran += [(name, None, record) for name, record in graded_by.items()]
            continue
        for name in dict.fromkeys([*graded_by, *stored["graded_by"]]):
            then, record = stored["graded_by"].get(name), graded_by.get(name)
            if then is not None and record is not None:
                ran.append((name, then, record))
            elif then is None and not names_known(stored):
                ran.append((name, None, record or {}))
            elif "shown" in (held := then or record or {}):
                came_or_went.append(f"{name} was {'added' if then is None else 'removed'}")
            elif "asked" in held:
                came_or_went.append(f"whether {name}'s client states what it asks changed")
    for name, then, record in ran:
        if then is None:
            if "code" not in record and "shown" not in record:
                unrecorded.append(name)
        elif (what := what_moved(then, record)) is not None:
            moved.append(f"{name}'s {what}")
    if moved or came_or_went:
        edited = [f"{listed(list(dict.fromkeys(moved)))} changed"] if moved else []
        return new_comparison_sentence(listed([*edited, *dict.fromkeys(came_or_went)]))
    return _unrecorded_sentence(list(dict.fromkeys(unrecorded))) if unrecorded else None


def _code_of(record: Mapping[str, Any]) -> tuple[Mapping[str, Mapping[str, Any]] | None, bool]:
    """A function's code as a run recorded it, a grader's or what writes what a judge is shown, ``None`` where it could
    not be read; and whether the record is of a function's code at all."""
    kept = next((part for part in ("code", "shown") if part in record), None)
    return (None, False) if kept is None else (record[kept], True)


def _some(words: Sequence[str]) -> str:
    """The first few of ``words`` listed, and how many more there are."""
    return listed(words) if len(words) <= 4 else f"{', '.join(words[:3])} and {len(words) - 3} more"


def _named(names: Iterable[str]) -> str:
    """The names edited, in parentheses, less a function itself or a file's nameless statements; empty for none."""
    named = [name for name in names if name != ITSELF]
    return f" ({_some(named)})" if named else ""


def _edits(files: Mapping[tuple[str, str], Mapping[str, None]]) -> str:
    """What happened to the files a function may depend on, as a clause: ``prompts.py was edited``."""
    clauses = []
    for how in dict.fromkeys(how for how, _ in files):
        those = {file: names for (was, file), names in files.items() if was == how}
        named = [f"{file}{_named(names)}" if how == "edited" else file for file, names in those.items()]
        clauses.append(f"{_some(named)} {'was' if len(named) == 1 else 'were'} {how}")
    return listed(clauses)


def code_since(
    earlier: EarlierComparison,
    runners: Mapping[tuple[str | None, str, str], tuple[str, Mapping[str, Any]]],
    graded_by: Mapping[str, Mapping[str, Any]],
    n_cases: int,
) -> CodeSince | None:
    """What is known of the code a continued comparison's earlier cases ran on, and what opens its print and page, and
    leads its gate, of it: known to have changed, or not known; ``None`` where nothing that can reach it was edited. A
    function that came to grade the answers, or no longer does, is a change. A function that may depend on a file edited
    since is not known, with that file's name, and so is one whose code was not recorded, was read by an earlier version's
    rules, or is not to be found. The one owner of the sentence.

    :param earlier: The comparison continued.
    :param runners: Each arm, by how it was launched: its name for a reader, and its record now.
    :param graded_by: What else the answers come through now, by what a reader calls it (``the grader right``).
    :param n_cases: How many cases the comparison holds now.
    :return: What is known, with its sentence, or ``None``.
    """
    unrun = set(earlier.unrun)
    changed: dict[str, dict[str, None]] = {}
    came_or_went: dict[str, None] = {}
    # What was edited, added or removed of the files each function may depend on past what changed it, by its names.
    beside: dict[str, dict[tuple[str, str], dict[str, None]]] = {}
    unrecorded: dict[str, None] = {}
    before: set[str] = set()
    before_an_edit: set[str] = set()
    # Each arm's runner, then what graded them all, which every arm's run of a launch records alike.
    held = [(key, "runner", {name: record}) for key, (name, record) in runners.items()]
    for key, part, functions in [*held, (earlier.control, "graded_by", graded_by)]:
        arm = earlier.arms[key]
        for stored, cases in zip(arm.ran, arm.cases, strict=True):
            if not (ran := set(cases) - unrun):
                continue
            recorded: Mapping[str, Mapping[str, Any]] | None = None
            if stored is not None:
                recorded = stored[part] if part == "graded_by" else dict.fromkeys(functions, stored[part])
            for whose in dict.fromkeys([*functions, *(recorded or {})]):
                if recorded is not None and (
                    whose not in functions or (whose not in recorded and stored is not None and names_known(stored))
                ):
                    came_or_went[f"{whose} was {'removed' if whose in recorded else 'added'}"] = None
                    before |= ran
                    continue
                code, known = _code_of(functions[whose])
                if not known:
                    continue
                was = None if recorded is None or whose not in recorded else _code_of(recorded[whose])[0]
                # A definition read on one side alone, the other's being installed code, shows no edit.
                if was is None or code is None or (ITSELF in was["pieces"]) != (ITSELF in code["pieces"]):
                    unrecorded[whose] = None
                    continue
                if pieces := moved(was["pieces"], code["pieces"]):
                    changed.setdefault(whose, {}).update(dict.fromkeys(pieces))
                    before |= ran
                for file in moved(was["files"], code["files"]):
                    then, now = was["files"].get(file, {}), code["files"].get(file, {})
                    if names := moved(then, now):  # a file with nothing in it that may reach the function is no matter
                        how = "added" if file not in was["files"] else "edited" if file in code["files"] else "removed"
                        beside.setdefault(whose, {}).setdefault((how, file), {}).update(dict.fromkeys(names))
                        before_an_edit |= ran

    def which(ran: set[str]) -> str:
        return f"these {len(ran)} cases" if len(ran) == n_cases else f"{len(ran)} of these {n_cases} cases"

    if changed or came_or_went:
        edited = [f"{whose}'s code{_named(pieces)}" for whose, pieces in changed.items()]
        said = listed([*([f"{listed(edited)} changed"] if edited else []), *came_or_went])
        as_it_was = "as it was" if len(before) == n_cases else "as it was and as it is now, together"
        return CodeSince(
            state="changed",
            said=f"{said} after {which(before)} ran, and they were not run or graded again: the advice and every figure "
            f"here are about the code {as_it_was}. To test it as it is now, give the eval a new name (name=).",
        )
    if not beside and not unrecorded:
        return None
    whose_edits: dict[str, list[str]] = {}
    for whose, files in beside.items():
        whose_edits.setdefault(_edits(files), []).append(whose)
    sentences = [
        f"Not known whether {listed(names)} changed: {edits} after {which(before_an_edit)} ran."
        for edits, names in whose_edits.items()
    ]
    if unrecorded:
        sentences.append(
            f"Not known whether {listed([*unrecorded])} changed since these cases ran: the code was not recorded then as "
            "this version reads it, or its source cannot be found."
        )
    return CodeSince(
        state="not_known",
        said=f"{' '.join(sentences)} If it did, the advice and figures here are about the code as it was: to test it as it "
        "is now, give the eval a new name (name=).",
    )


__all__ = [
    "MEMORY_WHERE",
    "UNKEPT_SENTENCE",
    "EarlierComparison",
    "canonical_json",
    "code_since",
    "continued_sentence",
    "design_facts",
    "earlier_comparison",
    "launched_as",
    "new_comparison_sentence",
    "runners_changed",
    "same_margin",
]
