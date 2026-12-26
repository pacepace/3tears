"""The report's first screen in words: the arms line and the verdict line, both written by code, never by the writer.

**What code's line is for** (``information-architecture.md`` §3.4, owner 2026-12-10). Code has no judgment of
importance, so its line ranks nothing: it states plainly what the evidence shows and makes no claim about what matters
most. The rules below change only to keep a code sentence true, never to rank one reading above another, and they are
no model for the analyst, whose headline is the most important takeaway chosen by judgment. Code's line leads only the
code-only page: a campaign whose analysis has a report document this version reads is served the analyst's page whole
(:func:`~threetears.evals.analysis.service.campaign_report`), its headline first, and this line is not on it.

**The verdict is the first rule that fires**, in this order, and it leads with the result, never a method caveat.
Before any of them, a reading left with no verdict by a run that did not finish, and no failed setup, opens on what
stopped the run (:func:`unfinished_line`, the ``unfinished`` rule): whether there is a verdict to open with is one
decision, :func:`~threetears.evals.analysis.completeness.bundle_has_no_verdict`, which every surface asks.

1. **The setup gate.** An arm lost more than a third of its trials to the test setup, or the arms' loss rates differ
   by more than a third of their trials: the run measured its test setup, not the models, so there is no verdict,
   and the line names the arm, how many it lost, the cause most of them share in words, and the remedy.
2. **One arm.** ``agent passed 31 of 36 trials on 12 cases.`` — its pass rate as the count it is computed over
   (:func:`passed_clause`), the campaign page's lead; then the cases it missed: ``Cases that failed a trial: r08,
   r09, r10.`` An arm split on a coordinate of its identity has no one pass rate, and the line says why. An arm whose
   candidate failed every graded trial without answering says that and the first error, with no pass count and no
   word about its graders (``gloss failed on all 4 cases, so no answer was graded: ...``); arms that all did so each
   say it, and nothing is compared.
3. **Too small.** An arm has fewer than :data:`MIN_CASES` usable cases: which arm passed more trials, and that no
   difference is called; the case floor itself is a caveat line under the scoreboard (:func:`caveat_lines`).
4. **A declared question.** What its contrasts came to on the measure it leads on, in their own verdict words
   (``Accuracy: the evidence leaves v2 and v1 undecided.``), then what else the evidence tells apart.
5. **Exploratory.** ``Exploratory:`` and the same, or with no lead measure ``the evidence leaves v2 and v1 undecided
   on any reading``, never "no difference" and never "not separated", which a first-time reader took for "the same"
   (:func:`~threetears.evals.analysis.style.left_undecided`). Where the aspect holds leads, either line speaks for the
   readings that decide it alone (:func:`_where_undecided`).

A guardrail an arm is not shown safe on is a second sentence, what it means for the decision first: ``v2 may do worse
than v1 on the No invented total score guardrail.``

**An arm not read against the control is never compared with it** (:func:`~threetears.evals.analysis.cells.unread_arms`,
the one question every arm-level reader asks): an arm split on the answering model or on a host measure's definition,
or two arms read under different definitions, or under none recorded. No rule says it passed more or less often, or
that it is undecided; a sentence of its own says it is not compared, and why (:func:`_not_compared`).

**One result, one sentence.** The aspect page's verdict and the quick print's first line print
:attr:`VerdictLine.text`; the exit line opens with :attr:`~VerdictLine.lead`. The page of a campaign of one version on one
aspect says the same decision and figures where it leads on a measure a contrast tested (:func:`led_sentences`, over the
figures :func:`~threetears.evals.analysis.report.aspect.contrasts.contrast_evidence` reads), and the row's own, in the same
form, where it leads on the pass rate (``scorecard.row_sentence`` and ``scorecard.row_figures``). A campaign of more says a
line for each version (:mod:`~threetears.evals.analysis.report.campaign.lead`), and keeps these sentences for what a quick
comparison's bet read.
After the decision, each arm
is the subject of its figures and the interval says what it allows (:func:`interval_words`), never its level, which
the table's header states. Each measure and guardrail is named as the page names it, and a cost is never code's lead
(:func:`is_cost`); where a model writes the headline, a cost leads when it is the takeaway.

**A reading every arm ties on is never the lead, and is not named there** (owner, 2026-12-09 and 2026-12-10): no
contrast on it can tell the arms apart, so a line leading on it would state the obvious in the place of what the
evidence does show. Where each arm passed the same count of the same graded trials (:func:`arms_tie_on_pass_rate`), or
reads a grader's measure, check or judged dimension the same over the same cases (:func:`arms_tie_on`), no contrast on
it can separate them, so the line leads on the next reading listed; where none separates them, it says the evidence
leaves the arms undecided, plainly, never listing what was compared. A tied reading stays in the tables, as data. A tie a
margin settles is none: it answers the question. The advice above the line is never moved by a tie: it reads the
reading fixed in advance (:func:`advised_verdicts`), and where that one ties it says its action alone
(``Advice: keep v1.``).

**No pass count where nothing graded can fail a trial.** An arm whose aspect declares no check and no judged dimension
that counts (:func:`~threetears.evals.analysis.bundle.trials.holds_a_check`, each reading by its declared kind, never the eval's kind nor the values a reading
took) states how many it ran and
that no grader says pass or fail: ``classify ran 3 of 3 cases; no grader here says pass or fail.`` Its readings carry
the means. Two arms under the case floor say the same, with no pass comparison: ``b and a ran 3 cases each; no grader
here says pass or fail; too few cases to call a difference.``
"""

from __future__ import annotations

import math
from collections.abc import Callable, Collection, Iterable, Mapping, Sequence
from dataclasses import dataclass
from functools import partial
from typing import Final, get_args, Literal, NamedTuple, TYPE_CHECKING

from threetears.evals.analysis.bundle.schema import (
    SEPARATED_VERDICTS,
    TRIAL_PASS_NAME,
    AnalysisContextBundle,
    ArmExclusions,
    ArmScoreboard,
    FailCause,
    ComparisonFamily,
    FamilyComparison,
)
from threetears.evals.analysis.bundle.trials import (
    PassCount,
    cases_ended,
    counts_every_trial,
    declared_kind,
    declared_readings,
    holds_a_check,
    listed_readings,
    pass_count,
    reads_answered,
)
from threetears.evals.analysis.quantities import is_money
from threetears.evals.analysis.cells import split_arms, unread_arms
from threetears.evals.analysis.completeness import (
    SETUP_GATE_SHARE,
    bundle_has_no_verdict,
    bundle_stopped_short,
    lost_share,
    setup_failed,
    unfinished_opening,
)
from threetears.evals.analysis.floors import definitions_moved, floor_readings, margin_held
from threetears.evals.analysis.stats import SMALL_N_BAND_FLOOR
from threetears.evals.analysis.style import (
    NO_CLEAR_DIFFERENCE,
    NO_DIFFERENCE_SHOWN,
    left_undecided,
    lost_lead_said,
    measure_name,
)
from threetears.evals.analysis.report.keys.luck import comparison_change, luck_withheld
from threetears.evals.analysis.report.luck_words import (
    HALF_THE_TIME,
    TOO_FEW,
    TOO_FEW_ONE,
    could_be_chance,
)
from threetears.evals.analysis.report.number_forms.fixed import FixedForms
from threetears.evals.analysis.report.words import PASS_RATE, comparison_words, judged_heading
from threetears.evals.kernel.metrics import (
    ACCURACY_MEASURE,
    METRIC_DESCRIPTORS,
)
from threetears.evals.kernel.claims.readings import claim_reading_question
from threetears.evals.kernel.result_condition import CandidateFailureCause, ExclusionCause
from threetears.evals.schema.reading_states import Coordinate

if TYPE_CHECKING:
    from threetears.evals.analysis.report.blocks import Verdict
    from threetears.evals.analysis.report.keys.luck import ChangeLuck

#: The fewest independent cases with a usable trial an arm needs before a rate on it is estimated, charted or
#: compared: below it a t interval is too wide and unstable to read (:data:`~threetears.evals.analysis.stats.SMALL_N_BAND_FLOOR`),
#: so a rate is printed as a count ("1 of 2"), never as a percentage, a difference or an interval.
#:
#: The floor counts independent cases, never trials or repeats. Below it no contrast is tested, the verdict says too
#: few, and no rate (a pass rate, pass^k) is estimated for an arm; a measure's mean is still shown with its interval.
#: A rate floor is read neither broken nor held below it, since both need an interval; a cost floor can still be
#: broken on a cost observed no lower. So a host's seed gate covers every template whose results are compared
#: across arms, whatever its declared reading.
MIN_CASES: Final = SMALL_N_BAND_FLOOR


def under_the_floor(cases: int) -> str:
    """Why a rate on fewer than :data:`MIN_CASES` cases is not tested: ``4 cases, under the 5 a rate needs``."""
    return f"{cases} case{'' if cases == 1 else 's'}, under the {MIN_CASES} a rate needs"


#: Which rule decided the verdict line.
VerdictRule = Literal["setup", "unfinished", "one_arm", "too_small", "declared", "exploratory"]


@dataclass(frozen=True)
class CauseWords:
    """One cause in words: what happened, what a reader does about it, and the two words a table uses."""

    words: str
    remedy: str
    short: str = ""


#: Why a trial was lost, in words, by :data:`~threetears.evals.kernel.result_condition.ExclusionCause`.
#: ``truncated``'s words and remedy name the cap the judge was sent, filled in by :func:`loss_words`.
LOSS_CAUSE_WORDS: Final[dict[str, CauseWords]] = {
    "infra": CauseWords(
        words=(
            "the test setup faulted (a simulator, a tool, the deadline or the judge's call failed), or the provider"
            " declined a call"
        ),
        remedy=(
            "read the lost trials' errors below: fix the part of the setup that faulted, then rerun every arm; a call"
            " the provider declined needs no fix, only a rerun once the provider can serve it (later, or with fewer"
            " calls at once)"
        ),
        short="setup fault",
    ),
    "model_unserved": CauseWords(
        words="the provider does not serve the candidate's model (retired, or not a model id it knows)",
        remedy=(
            "read the lost trials' errors below, which name the model and quote the provider: choose a model it"
            " serves, or wait until it serves this one again, then resume the arm's run"
        ),
        short="model not served",
    ),
    "cost_cap": CauseWords(
        words=(
            "the run's cost cap set its judging aside (the run's stop line says why): it ran whole, and its other"
            " readings count it, but"
            " nothing scored it, so the judged readings leave it out; a trial a check had already failed stays"
            " failed, so the trials left can pass less often than all of them would have"
        ),
        remedy=(
            "re-judge each lost trial (result_regrade with apply), which reads the answer it stored and pays for no candidate"
            " call again; where the stop line says the cap had too little left, give the next launch a higher cost cap"
            " (max_cost_usd), with room for the judging"
        ),
        short="cost cap",
    ),
    "judge_cannot_tell": CauseWords(
        words="the judge said the transcript did not let it score a dimension the trial needs",
        remedy="give the judge the evidence it asked for, or narrow the dimension, then rerun every arm",
        short="judge unsure",
    ),
    "truncated": CauseWords(
        words="the judge's reply was truncated at its output cap ({cap})",
        remedy="raise the judge's max_tokens ({sent}), then rerun {every}",
        short="judge truncated",
    ),
    "pass_unread": CauseWords(
        words="a check a pass is made of here was not read on it",
        remedy=(
            "make the test record every check the pass is made of on each trial it applies to, or declare a pass made"
            " of checks it does record, then rerun {every}"
        ),
        short="pass not read",
    ),
}

#: Why a usable trial failed, in words, by :data:`~threetears.evals.analysis.bundle.schema.FailCause`.
FAIL_CAUSE_WORDS: Final[dict[str, CauseWords]] = {
    "model_failed": CauseWords(
        words="a model the candidate runs failed or refused",
        remedy="read the failed trials' errors below: a different model or provider is the lever",
        short="model failed",
    ),
    "code_raised": CauseWords(
        words=(
            "the candidate's own code raised while handling the reply: usually a bug in that code, though an empty or"
            " malformed reply from its model can set one off"
        ),
        remedy=(
            "read the failed trials' errors below and check the runner's handling of the reply: fix or guard the code"
            " they name, then rerun the arm"
        ),
        short="code raised",
    ),
    "turn_budget": CauseWords(
        words="the host's turn budget ended a turn before it finished",
        remedy="a faster configuration (fewer rounds, less reasoning per round, a quicker model) is the lever",
        short="turn budget",
    ),
    "output_cap": CauseWords(
        words="the candidate's own reply was cut off at its output cap",
        remedy="a higher cap or a lower reasoning setting for the candidate is the lever",
        short="output cap",
    ),
    "check": CauseWords(
        words="a check failed",
        remedy="read the failed checks below",
        short="check",
    ),
    "judged": CauseWords(
        words="failed by the judge, on a judged dimension",
        remedy="read the judge's reasons below",
        short="judge",
    ),
}


def _covers(words: dict[str, CauseWords], values: Sequence[str], what: str) -> None:
    """Refuse, at import, a word table that does not cover exactly the causes it words.

    :raises RuntimeError: The table and the vocabulary disagree.
    """
    if set(words) != set(values):
        raise RuntimeError(f"the report's words for {what} {sorted(words)} do not match the causes {sorted(values)}")


_covers(LOSS_CAUSE_WORDS, get_args(ExclusionCause), "a lost trial")
_covers(FAIL_CAUSE_WORDS, get_args(FailCause), "a failed trial")
if not set(get_args(CandidateFailureCause)) <= set(get_args(FailCause)):
    raise RuntimeError("every candidate failure cause is a way a trial fails, and FailCause leaves one out")


def arm_exclusions(bundle: AnalysisContextBundle) -> dict[str, list[ArmExclusions]]:
    """The bundle's ``exclusions`` by arm: every cell of each arm, one per rig it ran under, in the bundle's order."""
    by_arm: dict[str, list[ArmExclusions]] = {}
    for entry in bundle.exclusions:
        by_arm.setdefault(entry.variant_key, []).append(entry)
    return by_arm


def cap_words(exclusions: Iterable[ArmExclusions] = ()) -> str:
    """The output cap a judge was sent on an arm's truncated trials, as ``N tokens`` — or that it went unreported.

    :param exclusions: The arm's cells' exclusions, whose ``truncated_sent_caps`` and ``truncated_cap_unreported`` say
        what the cut-off judge calls were sent, as their completions reported it.
    :return: The cap in words; never filled from what the run asked for.
    """
    cells = list(exclusions)
    known = [str(cap) for cap in sorted({cap for cell in cells for cap in cell.truncated_sent_caps})]
    unreported = any(cell.truncated_cap_unreported for cell in cells)
    if not known:
        return "its max_tokens not reported by the judge's client"
    said = f"{' or '.join(known)} tokens"
    return said + (", and unreported on some" if unreported else "")


#: The remedy for ``infra`` losses on an arm that measured nothing and whose run failed for it
#: (:func:`measured_nothing`), in place of the rerun the infra remedy offers: a provider that declined every call is a
#: setup to change, not a moment to wait out. The verdict says nothing was measured; this says what to do.
NOTHING_MEASURED_REMEDY: Final = (
    "clear what the lost trials' errors below name (a broken part of the setup, a model no allowed provider serves, or"
    " a rate limit or overload that lasted the run), then rerun {every}"
)

#: The remedy for ``infra`` losses on an arm whose run stopped because the provider refused the calling account
#: (status ``exhausted``). Worded for the arm's run, so it is true of every lost trial it is attached to: the bundle
#: does not say which trial the refusal ended, and the others' errors name their own causes.
ACCOUNT_REFUSED_REMEDY: Final = (
    "this arm's run stopped when the provider refused the account paying for it (out of credit, or its key"
    " refused): top up the account or fix its key, clear anything else the lost trials' errors below name, then"
    " rerun {every}"
)


def arm_run_statuses(bundle: AnalysisContextBundle) -> dict[str, frozenset[str]]:
    """Each arm's member runs' stored statuses, by variant key: ``completed`` for a run ``incomplete_runs`` omits.

    :param bundle: The campaign's evidence.
    :return: The statuses, for every arm the realized design places.
    """
    design = bundle.design
    arms = [*([design.control_arm] if design.control_arm is not None else []), *design.contrasts]
    return {
        placed.variant_key: frozenset(bundle.incomplete_runs.get(run_id, "completed") for run_id in placed.run_ids)
        for placed in arms
    }


def unfinished_line(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> VerdictLine | None:
    """What a page says of the runs of ``bundle`` that did not finish, or None when every run completed
    (:func:`~threetears.evals.analysis.completeness.unfinished_opening`): the line it opens with in place of a verdict where
    they leave none (:func:`~threetears.evals.analysis.completeness.bundle_has_no_verdict`). Nothing in it is a decision,
    so nothing is set in bold.

    :param bundle: The campaign's evidence.
    :param arm: Names an arm by its variant key, as every table of the report does.
    :return: The line, its rule ``unfinished``, or None.
    """
    opening = unfinished_opening(bundle, arm)
    if opening is None:
        return None
    stopped, text = opening
    return VerdictLine(rule="unfinished", text=text, lead=stopped)


def measured_nothing(exclusions: Iterable[ArmExclusions], run_statuses: Iterable[str]) -> bool:
    """Whether an arm measured nothing and its run failed for it: every trial lost to ``infra``, every run ``failed``.

    Read off the run's stored status as well as the losses, so a run a cap, a cancel or the account stopped, and a run
    stored before a run that measured nothing failed, keep their own words.

    :param exclusions: The arm's cells' exclusions (:func:`arm_exclusions`).
    :param run_statuses: The arm's runs' statuses (:func:`arm_run_statuses`).
    :return: True when the arm ran trials, every one was excluded as ``infra``, and every run of it ended ``failed``.
    """
    cells = list(exclusions)
    ran = sum(cell.n_trials for cell in cells)
    statuses = set(run_statuses)
    return statuses == {"failed"} and ran > 0 and sum(cell.by_cause.get("infra", 0) for cell in cells) == ran


def loss_words(
    cause: str, *, exclusions: Iterable[ArmExclusions] = (), arms: int = 2, run_statuses: Iterable[str] = ()
) -> CauseWords:
    """Why trials were lost to ``cause``, in words, with its remedy.

    :param cause: The loss cause.
    :param exclusions: The arm's cells' losses (:func:`arm_exclusions`), which carry the cap a ``truncated`` judge was
        sent.
    :param arms: How many arms the campaign ran, which the remedy names.
    :param run_statuses: The arm's runs' stored statuses (:func:`arm_run_statuses`); none known, the cause's own words.
    :return: The words. A cause this build has no words for is named as itself and says so, rather than taking another
        cause's remedy. ``infra`` on an arm whose run the account stopped takes :data:`ACCOUNT_REFUSED_REMEDY`, and on
        an arm that measured nothing (:func:`measured_nothing`) :data:`NOTHING_MEASURED_REMEDY`, never the rerun.
    """
    cells = list(exclusions)
    worded = LOSS_CAUSE_WORDS.get(cause)
    if worded is None:
        return CauseWords(
            words=f"{cause} (a cause this build has no words for)", remedy="read the lost trials' errors below"
        )
    cap = cap_words(cells)
    sent = f"sent {cap.split(' tokens', 1)[0]}" if " tokens" in cap and cap[0].isdigit() else cap
    every = "both arms" if arms == 2 else "every arm"
    statuses = frozenset(run_statuses)
    remedy = worded.remedy
    # An ``exhausted`` run stopped for the account or for its model; a run its model stopped lost trials to
    # ``model_unserved``, so the account's remedy is only for an arm whose run lost none.
    if (
        cause == "infra"
        and statuses == {"exhausted"}
        and not any(cell.by_cause.get("model_unserved") for cell in cells)
    ):
        remedy = ACCOUNT_REFUSED_REMEDY
    elif cause == "infra" and measured_nothing(cells, statuses):
        remedy = NOTHING_MEASURED_REMEDY
    return CauseWords(
        words=worded.words.format(cap=cap), remedy=remedy.format(sent=sent, every=every), short=worded.short
    )


def cause_short(cause: str) -> str:
    """A loss or failure cause in the two or three words a table uses; a cause this build has no words for, as itself."""
    worded = LOSS_CAUSE_WORDS.get(cause) or FAIL_CAUSE_WORDS.get(cause)
    return worded.short if worded is not None else cause


def fail_words(cause: str) -> CauseWords:
    """Why trials failed for ``cause``, in words, with its remedy; a cause this build has no words for says so."""
    worded = FAIL_CAUSE_WORDS.get(cause)
    if worded is None:
        return CauseWords(words=f"{cause} (a cause this build has no words for)", remedy="read the trials below")
    return worded


class Advised(NamedTuple):
    """The advice line, and the arm whose broken guardrails it opens on.

    :ivar said: The line, its sentences with their closing stops.
    :ivar breached: The variant key of the arm it says to switch to, where that arm breached a guardrail and the line opens
        on it, so the verdict after it does not say so again; None elsewhere.
    """

    said: str
    breached: str | None = None


@dataclass(frozen=True)
class VerdictLine:
    """The verdict as the first screen prints it: which rule fired, and the sentences it wrote.

    :ivar rule: The rule that fired.
    :ivar text: Every sentence: the result, then what else the evidence tells apart and each guardrail an arm is not
        shown safe on. The aspect page and the quick print print it.
    :ivar lead: The result's sentence alone, without its guardrails, which a campaign's page says as its warnings: what that
        page says of an aspect it does not word itself, and what the exit line opens with; ``text`` where the line has one sentence.
    :ivar decisions: Each decision ``text`` says, word for word and in its order, which a page sets in bold while the
        figures it rests on and the guardrails stay regular; none where nothing is decided (one arm's count, a failed
        setup, too few cases).
    :ivar undecided: Whether a decision ``text`` says leaves arms undecided, so its words say so: a led contrast not separated, or no reading telling any arm apart from the control. Read off the
        verdicts, never off the words, so a page links that phrase's definition where the line says it. A led contrast
        the bet read is not one: it says where the arm stands and how strong the evidence is (``graded``).
    :ivar by_luck: Whether a decision ``text`` says is said by how often luck alone would do it, so a page links that
        word's definition and prints the line that explains it.
    :ivar graded: Whether a decision ``text`` says leaves a contrast the bet read undecided, so its words say where the
        arm stands and grade the evidence, and a page links the evidence's definition.
    :ivar advice: What to do, said above ``text`` (the proof) on every first screen: the advice line over the
        contrasts on the reading fixed in advance (:func:`advised_verdicts`,
        :func:`~threetears.evals.analysis.report.aspect.contrasts.contrast_advice`), whatever ``text`` leads on; empty
        where there is none to say. Where it says to switch to an arm that breached a guardrail it opens on the breach,
        which ``text`` then leaves to it.
    :ivar states: The contrasts ``lead`` states, each with what it came to, so that a page saying more beside the line
        neither repeats one nor leaves one out.
    :ivar compares: The versions ``text`` reads against the control, by variant key, each by the name it prints, so that a
        page saying why one is not judged names it as the line does; none where the line compares nothing.
    """

    rule: VerdictRule
    text: str
    lead: str = ""
    decisions: tuple[str, ...] = ()
    undecided: bool = False
    graded: bool = False
    by_luck: bool = False
    advice: str = ""
    states: tuple[Verdict, ...] = ()
    compares: tuple[tuple[str, str], ...] = ()

    @property
    def advised(self) -> str:
        """The first screen's opening: the advice, then the proof, as the page's verdict block and the print say them;
        ``text`` alone where there is no advice."""
        return f"{self.advice} {self.text}" if self.advice else self.text

    def __post_init__(self) -> None:
        if not self.lead:
            object.__setattr__(self, "lead", self.text)


def passed_clause(arm: str, count: PassCount, *, verb: str = "passed") -> str:
    """One arm's pass count as every surface states it, the one owner of that clause: ``reply passed 18 of 20
    cases``, or ``reply passed 40 of 40 trials on 20 cases`` where cases ran more than once; where trials ran that
    nothing graded (a grader that raised, a declined call), the count is every trial that ran and says how many
    were not graded beside it: ``classify passed 7 of 10 cases; 3 were not graded``. The percent and its interval are
    the scorecard's, over the graded trials: a sentence carries at most three figures
    (:data:`~threetears.evals.analysis.style.MAX_NUMERALS`). Where the candidate failed every graded trial without
    answering (the runner raised on each), there is no pass to count and nothing a grader read: the clause says it
    failed on all of them and gives the first error, ``gloss failed on all 4 cases, so no answer was graded: the
    runner raised KeyError: 'word'``. The console's first line, a page's lead, an aspect fold's heading and a
    listing's line all say it through this.

    :param arm: The arm, as the page names it.
    :param count: Its count, read off the census
        (:func:`~threetears.evals.analysis.bundle.trials.pass_count`).
    :param verb: What the count counts: ``passed``, or ``answered`` where nothing graded can fail a trial and the
        count is of the trials answered (:func:`~threetears.evals.analysis.bundle.trials.reads_answered`).
    :return: The clause, with no closing stop.
    """
    lost = count.ungraded
    if count.none_answered:
        # Every graded trial failed with no answer for a grader to read (the runner raised on each): no pass count
        # says that, and no statement about the graders either. How many it failed on, and the error, once.
        on = f"{count.graded_cases} case{'' if count.graded_cases == 1 else 's'}"
        if count.graded == count.graded_cases:
            every = f"all {on}" if count.graded_cases > 1 else f"its {on}"
        else:
            every = f"all {count.graded} trials on {on}"
        more = f" ({lost} more {'was' if lost == 1 else 'were'} not graded)" if lost else ""
        # The error in its own words, on the clause's one line (an error may run over several), the function under
        # test called the runner, as the package's docs teach it (`llms.txt`), where its words name it the candidate.
        said = _runner_words(" ".join(count.candidate_error.split())).rstrip(".") if count.candidate_error else ""
        error = f": {said}" if said else ""
        return f"{arm} failed on {every}{more}, so no answer was graded{error}"
    trials, cases = (count.ran, count.cases) if lost else (count.graded, count.graded_cases)
    said = (
        f"{arm} {verb} {count.passed} of {cases} cases"
        if trials == cases
        else f"{arm} {verb} {count.passed} of {trials} trials on {cases} cases"
    )
    if not lost:
        return said
    were = "was" if lost == 1 else "were"
    if count.ran == count.cases:
        return f"{said}; {lost} {were} not graded"
    return f"{said}; {lost} trial{'' if lost == 1 else 's'} {were} not graded"


def arms_tie_on_pass_rate(bundle: AnalysisContextBundle) -> bool:
    """Whether every arm ties on the pass rate: each passed the same count of the same graded trials on the same cases,
    so no contrast or pair on it can separate them, and no headline leads on it or names it (owner, 2026-12-09 and
    2026-12-10, a declared campaign and an exploratory one alike). The rule the campaign's lead and an aspect's fold
    ask of the pass rate; :func:`arms_tie_on` asks it of a grader's reading.

    Not a tie, so the rate keeps its place: a count differs, however little; a margin settles it (an arm's pass rate is
    shown no worse than the control's by more than the margin, the reading a change's row calls ``within_margin``,
    :func:`~threetears.evals.analysis.floors.margin_held`, or a contrast on it reads separated or equivalent), which
    answers the question asked; nothing graded can fail a trial; or the arms are not compared at all
    (:func:`_arms_compared`).

    :param bundle: The aspect's evidence.
    :return: True where every arm ties on it.
    """
    # Each arm's pooled count is one figure only where its cells are read as one arm against the control.
    if not _arms_compared(bundle) or _not_read(bundle):
        return False
    if not holds_a_check(bundle) or _settled(bundle, "trial", TRIAL_PASS_NAME):
        return False
    boards = bundle.scoreboard
    counts = [pass_count(bundle, board) for board in boards]
    if any(count.graded == 0 for count in counts):
        return False
    if len({(count.passed, count.graded, count.graded_cases) for count in counts}) > 1:
        return False
    control = _control_key(bundle)
    return control is None or not any(
        margin_held(bundle, control, board.variant_key) for board in boards if board.variant_key != control
    )


def arms_tie_on(bundle: AnalysisContextBundle, measure: str) -> bool:
    """Whether every arm ties on a grader's measure, check or judged dimension: every contrast on it reads both its arms
    the same over the same cases, every arm in one of them (on a check, equal counts over equal graded trials), so no
    contrast on it can separate them and no headline leads on it or names it (owner, 2026-12-10). The rule a verdict
    line's lead asks of each reading it could lead on (:func:`_lead_measure`); :func:`arms_tie_on_pass_rate` asks it of
    the pass rate.

    Not a tie, so the reading keeps its place: a mean differs, however little (only a reading that cannot vary is
    passed over, never one that differs by noise); a contrast on it reads separated or equivalent, which answers the
    question asked; or the arms are not compared at all (:func:`_arms_compared`).

    :param bundle: The aspect's evidence.
    :param measure: The reading's key.
    :return: True where every arm ties on it.
    """
    if not _arms_compared(bundle) or _not_read(bundle) or _settled(bundle, None, measure):
        return False
    comparisons = _compared_on(bundle, None, measure)
    compared = {cell.variant_key for comparison in comparisons for cell in (comparison.control, comparison.contrast)}
    return compared == {board.variant_key for board in bundle.scoreboard} and all(map(_reads_alike, comparisons))


def _arms_compared(bundle: AnalysisContextBundle) -> bool:
    """Whether the aspect's arms are compared at all, which a tie needs before it can be one: two or more ran, every run
    finished (:func:`~threetears.evals.analysis.completeness.bundle_stopped_short`), the test setup did not fail and
    every arm has the case floor. Each predicate asks too, itself, that every arm is read against the control
    (:func:`_not_read`: none split across cells, under another test setup, or answering no graded trial)."""
    boards = bundle.scoreboard
    if len(boards) < 2 or bundle_stopped_short(bundle) is not None or setup_failed(bundle):
        return False
    return all(board.usable_cases >= MIN_CASES for board in boards)


def _compared_on(bundle: AnalysisContextBundle, reading: str | None, name: str) -> list[FamilyComparison]:
    """Every contrast on one reading, across the aspect's families: ``trial`` the pass rate, None any grader's."""
    return [
        comparison
        for family in bundle.multiple_comparisons.families
        for comparison in family.comparisons
        if comparison.name == name and (comparison.reading == "trial") is (reading == "trial")
    ]


def _settled(bundle: AnalysisContextBundle, reading: str | None, name: str) -> bool:
    """Whether a contrast on one reading reads separated or equivalent (:data:`SEPARATED_VERDICTS`): what it settles
    answers the question asked, so it is no tie."""
    return any(comparison.verdict in SEPARATED_VERDICTS for comparison in _compared_on(bundle, reading, name))


def _reads_alike(comparison: FamilyComparison) -> bool:
    """Whether a contrast reads both its arms the same over the same cases, every case either carries read: a mean
    equal to within the float error of summing the same values in another order, never a sampling difference, since a
    count that differs by one moves a mean by far more."""
    ours, theirs = comparison.control, comparison.contrast
    if ours.mean is None or theirs.mean is None or ours.n_left_out or theirs.n_left_out:
        return False
    return ours.n_cases == theirs.n_cases and math.isclose(ours.mean, theirs.mean, rel_tol=1e-9, abs_tol=1e-12)


#: How a recorded error names the function under test, and the word the package's docs teach for it.
_CANDIDATE_NAMED: Final = ("the candidate ", "the runner ")


def _runner_words(error: str) -> str:
    """A recorded error as a line this module writes says it: ``the candidate raised ...`` as ``the runner raised
    ...``, the word ``llms.txt`` teaches; any other error as recorded."""
    stored, taught = _CANDIDATE_NAMED
    return taught + error.removeprefix(stored) if error.startswith(stored) else error


#: Whose failure a recorded error was, by the role it was recorded under, as an ungraded trial's reason says it.
_FAILED_ROLE_WORDS: Final[dict[str, str]] = {
    "candidate": "the runner failed",
    "test setup": "the test setup failed",
    "judge": "the judge's call failed",
    "runner": "the engine failed",
}


def ungraded_sentence(count: PassCount, case_name: Callable[[str], str], *, arm: str | None = None) -> str:
    """`` Not graded: c0, c1, c2 (`the grader right raised TypeError: ...`).`` — after :func:`passed_clause`, the
    cases of the trials nothing graded, the first :data:`_MISSES_NAMED` by name and a count of the rest (``and
    others`` where the evidence names only some of them), and why, in
    the words the run recorded and whose failure it was: a grader's own error as it reads (``the grader right
    raised ...``), a judge's as ``the judge's call failed`` (its error names dimensions by stored ids no page prints),
    any other with its role (``the test setup failed: ...``), and where no trial's error is held, the census's cause in
    plain words. A sentence of its own so the count before it keeps its figures (``Not graded on
    b:`` where ``arm`` names the arm among several); empty where none was lost.

    :param count: The arm's count.
    :param case_name: Names a case by its id.
    :param arm: The arm's name, where the sentence stands among several arms'.
    :return: The sentence, with a leading space and its closing stop, or empty.
    """
    if not count.ungraded:
        return ""
    on = f" on {arm}" if arm is not None else ""
    if count.ungraded_role == "judge":
        # A judge's error names its dimensions by their stored ids, which no page prints: whose failure it was is said,
        # and the error itself stays on the trial's own record.
        why = _FAILED_ROLE_WORDS["judge"]
    elif count.ungraded_error is not None:
        grader_s = count.ungraded_role == "test setup" and count.ungraded_error.startswith("the grader ")
        whose = "" if grader_s else f"{_FAILED_ROLE_WORDS.get(count.ungraded_role or '', 'it failed')}: "
        # An error's message may run over several lines, and a line of the verdict is a line of the page.
        why = f"{whose}`{' '.join(count.ungraded_error.split())}`"
    elif count.ungraded_causes:
        why = f"because {loss_words(count.ungraded_causes[0]).words}"
    else:
        return ""
    if not count.ungraded_cases:
        return f" Not graded{on}: {why}."
    cases = count.ungraded_cases
    shown = [case_name(case) or case for case in cases[:_MISSES_NAMED]]
    more = f", and {len(cases) - _MISSES_NAMED} more" if len(cases) > _MISSES_NAMED else ""
    if count.ungraded_cases_in_part:
        # Fewer lost trials are held than were lost, so how many more cases there are is not known.
        more = " and others"
    return f" Not graded{on}: {', '.join(shown)}{more} ({why})."


def not_graded_words(count: PassCount, ungraded: int | None = None) -> str:
    """``3 not graded``, or ``6 trials not graded`` where cases ran more than once: a cell's note beside a count over
    the graded trials, from the same count as :func:`passed_clause`; empty where every trial was graded.

    :param count: The arm's count.
    :param ungraded: How many of its trials nothing graded on the reading the cell is over, where that is one grader's
        and not the pass rate; None for the pass rate's, the count's own.
    :return: The words, or empty.
    """
    lost = count.ungraded if ungraded is None else ungraded
    if not lost:
        return ""
    if count.ran == count.cases:
        return f"{lost} not graded"
    return f"{lost} trial{'' if lost == 1 else 's'} not graded"


def ungraded_sentences(
    bundle: AnalysisContextBundle,
    arm: Callable[[str], str],
    case_name: Callable[[str], str],
    *,
    ahead: Sequence[tuple[str, str]] = (),
    headings: Mapping[str, str] | None = None,
    counted: bool = True,
) -> str:
    """For each arm of a comparison with trials nothing graded, that its figures are over its graded trials and how
    many were not (``a's figures are over its graded trials: 3 of 10 were not graded.``), or that it has none, then
    which and why
    (:func:`ungraded_sentence`); empty where every trial was graded. Every comparison's verdict line and a page's lead
    on a compared aspect say it through this. An arm that a call or an advised switch favours, and that lost more of its
    trials than the other, says instead what its rate would be had they failed (:func:`_lost_leads`).

    :param bundle: The aspect's evidence.
    :param arm: Names an arm by its variant key.
    :param case_name: Names a case by its id.
    :param ahead: On a choice, whose pairs no comparison of the bundle holds, each arm a pair puts ahead and the other, by
        variant key.
    :param headings: What the page calls each reading, by its measure, where its comparison is of one.
    :param counted: Whether to count each arm's and say which they are; False where the caller counts them over more than
        this aspect, and only what an arm's rate would be had they failed, or that it has none, is left to say.
    :return: The sentences, each with a leading space and its closing stop, or empty.
    """
    counts = {board.variant_key: pass_count(bundle, board) for board in bundle.scoreboard}
    short = {key for key, count in counts.items() if count.ungraded and count.graded}
    leads = _lost_leads(bundle, arm, short, ahead=ahead, headings=headings or {}) if short else {}
    said = ""
    for board in bundle.scoreboard:
        count = counts[board.variant_key]
        if count.ungraded and (counted or board.variant_key in leads or not count.graded):
            lost = count.ungraded
            said += (
                f" {leads[board.variant_key]}"
                if board.variant_key in leads
                else (
                    f" {arm(board.variant_key)}'s figures are over its graded trials: {lost} of {count.ran} "
                    f"{'was' if lost == 1 else 'were'} not graded."
                    if count.graded
                    else f" {arm(board.variant_key)} has no graded trial."
                )
            )
            if counted or not count.graded:
                said += ungraded_sentence(count, case_name, arm=arm(board.variant_key))
    return said


def _lost_leads(
    bundle: AnalysisContextBundle,
    arm: Callable[[str], str],
    short: Collection[str],
    *,
    ahead: Sequence[tuple[str, str]],
    headings: Mapping[str, str],
) -> dict[str, str]:
    """For each arm of ``short`` that a call or an advised switch on a yes/no reading favours, and that lost more of its
    trials than the arm it is read against, what its rate would be had they failed
    (:func:`~threetears.evals.analysis.style.lost_lead_said`): one sentence an arm, of the reading the question is asked on
    where that favours it. None where the two rates print alike."""
    favoured: list[tuple[str, str, FamilyComparison | None]] = [(first, second, None) for first, second in ahead]
    rows = [one for family in bundle.multiple_comparisons.families for one in family.comparisons]
    for one in sorted(rows, key=lambda one: (one.advice is None, one.reading != "trial" and not one.whole_pass)):
        control, contrast = one.control.variant_key, one.contrast.variant_key
        if one.verdict in ("improved", "equivalent") or one.advice == "switch":
            favoured.append((contrast, control, one))
        if one.verdict == "regressed":
            favoured.append((control, contrast, one))
    said: dict[str, str] = {}
    for key, other, comparison in favoured:
        if key not in short or key in said:
            continue
        whole = comparison is None or comparison.reading == "trial" or comparison.whole_pass
        measure = None if comparison is None or whole else comparison.name
        rate = next((one for one in floor_readings(bundle, other, key).rates if one.measure == measure), None)
        if rate is None or not rate.candidate_n:
            continue
        (fewer, lost), of, ran = rate.lost, rate.control_ran, rate.candidate_ran
        if lost * of <= fewer * ran:
            continue
        graded = rate.candidate_passed / rate.candidate_n
        if rate.samples and rate.samples[1]:
            graded = math.fsum(rate.samples[1]) / len(rate.samples[1])
        shares = (graded, rate.candidate_passed / (rate.candidate_n + lost))
        if comparison is not None and not whole and not comparison.higher_is_better:
            shares = (1.0 - shares[0], 1.0 - shares[1])
        now, failed = (FixedForms().share(share).text for share in shares)
        if now != failed:
            said[key] = lost_lead_said(
                arm(key),
                arm(other),
                lost=((lost, ran), (fewer, of)),
                rates=(now, failed),
                reading=None if measure is None else headings.get(measure) or measure_name(measure),
            )
    return said


def interval_words(
    arm: str,
    low: float,
    high: float,
    *,
    amount: Callable[[float], str],
    unit: str = "",
    higher_is_better: bool = True,
    named: str = "The interval",
) -> str:
    """What an interval on an arm's change from the control allows, in a reader's words, the arm the subject: ``The
    interval allows v2 to be as much as 19.7 points worse or 17.8 better.`` where it reaches both sides of zero,
    ``The interval puts qwen3.8-flash between 3.4 and 10.8 points worse.`` where it lies on one side. Never a level:
    the page states each once, elsewhere. An interval reaching both sides never reads as "the same".

    :param arm: The arm, as the page names it.
    :param low: The interval's low end, on the change's ruler (points for a rate).
    :param high: Its high end.
    :param amount: A change's size as the sentence states it, unsigned.
    :param unit: What follows the sizes once, `` points`` for a rate; empty where ``amount`` carries the unit.
    :param higher_is_better: The reading's direction: a rise is better where True.
    :param named: What the sentence calls the interval, its subject: ``The likely range`` for the one luck is read by.
    :return: The sentence, with its closing stop.
    """
    worse_end, better_end = (low, high) if higher_is_better else (high, low)
    sign = 1 if higher_is_better else -1
    if sign * worse_end >= 0:
        return f"{named} puts {arm} {_between(low, high, amount)}{unit} better."
    if sign * better_end <= 0:
        return f"{named} puts {arm} {_between(low, high, amount)}{unit} worse."
    worse = amount(worse_end)
    counted = unit.removesuffix("s") if worse == "1" else unit
    return f"{named} allows {arm} to be as much as {worse}{counted} worse or {amount(better_end)} better."


def _between(low: float, high: float, amount: Callable[[float], str]) -> str:
    """The sizes an interval on one side of zero runs over: ``between 3 and 47``, or ``up to 47`` where its near end leaves
    zero out and rounds to it."""
    near, far = sorted((abs(low), abs(high)))
    return f"up to {amount(far)}" if near and amount(near) == "0" else f"between {amount(near)} and {amount(far)}"


def is_cost(measure: str, bundle: AnalysisContextBundle) -> bool:
    """Whether a measure is a cost: money, or on the cost merit axis, as the aspect's catalog describes it. A cost is
    never what a result leads on.

    :param measure: The measure's key.
    :param bundle: The aspect's evidence, whose catalog describes it.
    :return: True for a cost.
    """
    described = bundle.measure_catalog.get(measure) or METRIC_DESCRIPTORS.get(measure)
    return described is not None and (described.merit_axis == "cost" or is_money(described.unit or ""))


def _first_listed(bundle: AnalysisContextBundle, tested: Iterable[str], order: Sequence[str]) -> str | None:
    """The reading fixed before any result is seen: the first ``order`` lists (an aspect design's ``measure_order``,
    which an eval files in the order it lists its graders) that a contrast tested and that is no cost; with no order
    listed, the classifier's accuracy where no question is asked of the aspect; None where neither names one. The
    advice always reads it (:func:`advised_verdicts`), so its promise (it says switch at most one time in three on an
    arm that is not better) is a promise about a reading chosen in advance.

    :param bundle: The aspect's evidence.
    :param tested: The measures a contrast tested, by key (never the pass rate, ``trial``).
    :param order: The graders' measures, in the order listed; empty where none is listed.
    :return: The measure's key, or None.
    """
    held = set(tested)
    if not order:
        return None if bundle.question_declared or ACCURACY_MEASURE not in held else ACCURACY_MEASURE
    listed = listed_readings(order, bundle.measure_catalog)
    return next((name for name in listed if name in held and not is_cost(name, bundle)), None)


def _lead_measure(bundle: AnalysisContextBundle, tested: Iterable[str], order: Sequence[str]) -> str | None:
    """The measure a result leads on: the first listed (:func:`_first_listed`) of those every arm does not tie on
    (:func:`arms_tie_on`), so a tied one is passed over for the next one listed. Never the advice's reading where they
    differ: that one is fixed in advance, this one is chosen after a tie is seen, which only a lead may do.

    :param bundle: The aspect's evidence.
    :param tested: The measures a contrast tested, by key (never the pass rate, ``trial``).
    :param order: The graders' measures, in the order listed; empty where none is listed.
    :return: The measure's key, or None.
    """
    return _first_listed(bundle, [name for name in set(tested) if not arms_tie_on(bundle, name)], order)


def led_sentences(
    bundle: AnalysisContextBundle,
    verdicts: Sequence[Verdict],
    order: Sequence[str],
    *,
    asked: bool,
    on: str = "",
    evidence: Callable[[Verdict], str | None] | None = None,
    also: Sequence[str] = (),
    words: Callable[[Verdict], str] | None = None,
) -> list[str]:
    """The result's sentence for each arm on the measure it leads on (:func:`_lead_measure`), in its verdict's words:
    ``Accuracy: the evidence leaves v2 and v1 undecided.`` A contrast the question does not ask, where one is asked,
    is marked a lead. Empty where no contrast was tested on a lead measure.

    :param bundle: The aspect's evidence.
    :param verdicts: The aspect's typed verdicts, worded as its page words them.
    :param order: The graders' measures, in the order listed.
    :param asked: Whether a question is asked, so a contrast outside it is marked a lead.
    :param on: Where it was read, said after the measure's name (`` on billing``) on a page of several aspects.
    :param evidence: The figures each verdict rests on, as sentences (both arms' readings, the change and its
        interval, and for an undecided one the cases that would settle it), said after its decision; None says the
        decision alone.
    :param also: What else the evidence tells apart, said after the last arm's decision, before its figures.
    :param words: What the page's first lines say each verdict came to
        (:func:`~threetears.evals.analysis.report.aspect.contrasts.contrast_lead`); None says its own words.
    :return: One decision per arm, each with its closing stop and its figures after it.
    """
    led = led_verdicts(bundle, verdicts, order)
    said = []
    for index, verdict in enumerate(led):
        came_to = verdict.words if words is None else words(verdict)
        decision = f"{verdict.heading}{on}: {came_to}{'' if verdict.aspect is not None or not asked else ', a lead'}"
        if also and index == len(led) - 1:
            decision += f"; also {'; '.join(also)}"
        figures = evidence(verdict) if evidence is not None else None
        said.append(f"{decision}." + (f" {figures}" if figures else ""))
    return said


class SaidBy(NamedTuple):
    """What the decisions a lead says of its led contrasts turn on, which picks the word it links the definition of.

    :ivar by_luck: Whether one is said by how often luck alone would do it. One a bet read is said by its bet.
    :ivar undecided: Whether one leaves two versions undecided.
    :ivar graded: Whether one a bet read and left open has its evidence graded instead.
    """

    by_luck: bool
    undecided: bool
    graded: bool


def led_said_by(bundle: AnalysisContextBundle, led: Sequence[Verdict]) -> SaidBy:
    """What the decisions on the contrasts a lead leads on turn on, whichever surface says them.

    :param bundle: The aspect's evidence.
    :param led: The contrasts it leads on (:func:`led_verdicts`).
    """
    read = [(verdict, graded_contrast(bundle, verdict)) for verdict in led]
    return SaidBy(
        by_luck=any(verdict.luck is not None and not by_bet for verdict, by_bet in read),
        undecided=any(verdict.outcome == "not_separated" and not by_bet for verdict, by_bet in read),
        graded=any(verdict.outcome == "not_separated" and by_bet for verdict, by_bet in read),
    )


def graded_contrast(bundle: AnalysisContextBundle, verdict: Verdict) -> bool:
    """Whether the bet read the contrast ``verdict`` states, so its evidence is graded: read off the bundle's comparison,
    never off the verdict's words."""
    found = _comparison_of(bundle, verdict)
    return found is not None and found.evidence_better is not None


def is_pass_rate(bundle: AnalysisContextBundle, verdict: Verdict) -> bool:
    """Whether a contrast is of the pass rate itself, or of the one check that makes a pass, whose rate is the same: what a
    campaign's scorecard lays out."""
    found = _comparison_of(bundle, verdict)
    return found is not None and (found.reading == "trial" or found.whole_pass)


def _contrast_of(verdict: Verdict) -> tuple[str | None, ...]:
    """Which comparison a contrast verdict is of: every coordinate that tells two apart, the test setup among them, as one
    version may be read on several. Two copies of one verdict may differ in what a page has added since."""
    return verdict.aspect, verdict.reading, verdict.name, verdict.variant_key, verdict.apparatus_class_id


def comparison_finder(
    bundle: AnalysisContextBundle,
) -> Callable[[Verdict], tuple[FamilyComparison, ComparisonFamily] | None]:
    """What finds the comparison a contrast's verdict was read from, and its family: the one way from a verdict to its
    figures, so that no surface prints one test setup's beside another's verdict.

    :param bundle: The aspect's evidence.
    :return: From a contrast verdict to both; None where no family holds it.
    """
    tested: dict[tuple[str | None, ...], tuple[FamilyComparison, ComparisonFamily]] = {
        (family.aspect, one.reading, one.name, one.contrast.variant_key, one.contrast.apparatus_class_id): (one, family)
        for family in bundle.multiple_comparisons.families
        for one in family.comparisons
    }
    return lambda verdict: tested.get(_contrast_of(verdict))


def besides_verdicts(
    bundle: AnalysisContextBundle, verdicts: Sequence[Verdict], led: Sequence[Verdict]
) -> list[Verdict]:
    """Every contrast verdict a result does not say, a cost after every other: where one shows something a page must say it,
    or not claim that nothing else is shown. None where the test setup failed, which leaves no reading a verdict: a cost or a
    score counts no lost trials of its own, so nothing else would hold it back.

    :param bundle: The aspect's evidence.
    :param verdicts: The aspect's typed verdicts.
    :param led: Those the result says; empty where it leads on the pass rate, whose contrasts are then left out.
    :return: Each of them, whatever it came to.
    """
    if setup_failed(bundle):
        return []
    # By the comparison and not its measure: a line may say one version's on it and leave out another's.
    said = {_contrast_of(verdict) for verdict in led}
    found = [
        verdict
        for verdict in verdicts
        if verdict.kind == "contrast"
        and _contrast_of(verdict) not in said
        and (said or not is_pass_rate(bundle, verdict))
    ]
    return sorted(found, key=lambda verdict: is_cost(verdict.name, bundle))


def led_verdicts(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict], order: Sequence[str]) -> list[Verdict]:
    """The contrast verdicts on the measure a result leads on (:func:`_lead_measure`)."""
    contrasts = [verdict for verdict in verdicts if verdict.kind == "contrast" and verdict.reading != "trial"]
    lead = _lead_measure(bundle, (verdict.name for verdict in contrasts), order)
    return [verdict for verdict in contrasts if verdict.name == lead]


def advised_verdicts(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict], order: Sequence[str]) -> list[Verdict]:
    """The contrast verdicts the advice reads: those on the reading fixed in advance (:func:`_first_listed`), whatever
    the lead passes over as tied. Every surface that advises reads these, never :func:`led_verdicts`. None where the test
    setup failed: there is no verdict to act on."""
    if setup_failed(bundle):
        return []
    contrasts = [verdict for verdict in verdicts if verdict.kind == "contrast" and verdict.reading != "trial"]
    fixed = _first_listed(bundle, (verdict.name for verdict in contrasts), order)
    return [verdict for verdict in contrasts if verdict.name == fixed]


def verdict_line(
    bundle: AnalysisContextBundle,
    arm: Callable[[str], str],
    *,
    case_name: Callable[[str], str] | None = None,
    verdicts: Sequence[Verdict] = (),
    order: Sequence[str] = (),
    evidence: Callable[[Verdict], str | None] | None = None,
    advice: Callable[[Sequence[Verdict]], Advised | None] | None = None,
    words: Callable[[Verdict], str] | None = None,
) -> VerdictLine:
    """The verdict line, by the first rule that fires (the module docstring's order).

    :param bundle: The campaign's evidence.
    :param arm: Names an arm by its variant key, as every table of the report does.
    :param case_name: Names a case by its id, as the cases table does; its id where None. One arm's line names the
        cases it missed by it.
    :param verdicts: The aspect's typed verdicts as its page words them, whose words a comparison's line prints, so
        it reads as every other surface does; none reads the bundle's contrasts in their verdict words alone.
    :param order: The graders' measures, in the order the eval lists them (``AspectDesign.measure_order``), which a
        comparison's line leads on the first of (:func:`_lead_measure`).
    :param evidence: The figures each lead verdict rests on, said after its decision (:func:`led_sentences`); None
        says the decision alone.
    :param advice: The advice over the contrasts on the reading fixed in advance (:func:`advised_verdicts`), said above
        the line (:attr:`VerdictLine.advice`) whatever the line leads on; None, or one that says none, leaves the line
        without.
    :param words: What the line says each lead verdict came to (:func:`led_sentences`); None says its own words.
    :return: The rule and its sentences.
    """
    boards = bundle.scoreboard
    unfinished = unfinished_line(bundle, arm)
    if not boards and unfinished is None:
        return VerdictLine(rule="exploratory", text="No trial ran, so there is nothing to decide.")
    # A failed setup is no verdict either, and names what lost the trials and the remedy, so it keeps its own line.
    if boards and (setup := _setup_gate(bundle, arm)) is not None:
        return VerdictLine(rule="setup", text=setup)
    if unfinished is not None and bundle_has_no_verdict(bundle):
        return unfinished
    if len(boards) == 1:
        (board,) = boards
        if unread_arms(bundle.cells, board.variant_key):
            # Its trials are two cells' (two answering models, or two definitions): no one pass rate is the arm's.
            result = f"{arm(board.variant_key)} has no one pass rate: {_split_why(bundle, board.variant_key)}."
            return VerdictLine(rule="one_arm", text=result, lead=result)
        result = f"{_one_arm(bundle, board, arm, graded=holds_a_check(bundle))}."
        named = case_name or (lambda case: case)
        count = pass_count(bundle, board)
        # Where it failed every case without answering, the line has said so: naming each case again says nothing.
        missed = "" if count.none_answered else _missed_cases(bundle, named)
        return VerdictLine(rule="one_arm", text=result + ungraded_sentence(count, named) + missed, lead=result)
    declared_question = bundle.question_declared
    # Every figure below is over the graded trials: an arm that lost any says so, and which, beside them; and where
    # nothing graded can fail a trial, an arm that failed to answer some says how many it answered.
    headings = {one.name: one.heading for one in verdicts}
    ungraded = ungraded_sentences(bundle, arm, case_name or (lambda case: case), headings=headings)
    ungraded += answered_sentences(bundle, arm)
    answered = [board for board in boards if board.usable]
    if answered and all(pass_count(bundle, board).none_answered for board in answered):
        # No arm gave an answer a grader read (each runner raised on every case): there is nothing to compare, and
        # each arm's own clause says what failed, as one arm's line does.
        lead = "" if declared_question else "Exploratory: "
        failed = " ".join(f"{passed_clause(arm(board.variant_key), pass_count(bundle, board))}." for board in answered)
        return VerdictLine(rule="too_small", text=lead + failed + ungraded)
    # An arm that failed every case without answering is compared with nothing (:func:`_not_read`): no verdict on it,
    # or on any arm against it where it is the control, is said; its own sentence says what failed.
    silent = answered_nothing(bundle)
    if silent:
        control = _control_of(bundle)
        verdicts = [
            verdict
            for verdict in verdicts
            if verdict.variant_key not in silent and (control not in silent or verdict.kind == "bar")
        ]
    read = _read_against_control(bundle)
    compares = tuple((key, arm(key)) for key in read)
    if any(board.usable_cases < MIN_CASES for board in boards):
        lead = "" if declared_question else "Exploratory: "
        # A breach is decided on however few cases, so it is said before the difference that is not.
        breaches = [breach_said(bundle, board.variant_key, arm(board.variant_key)) for board in boards]
        broken = "".join(f"{breach}. " for breach in breaches if breach is not None)
        few = lead + _too_small(bundle, arm)
        return VerdictLine(rule="too_small", text=broken + few + ungraded, lead=few, compares=compares)
    rule: VerdictRule = "declared" if declared_question else "exploratory"
    prefix = "" if declared_question else "Exploratory: "
    # The advice reads the reading fixed in advance, whatever the lead below passes over as tied.
    advised = advised_verdicts(bundle, verdicts, order)
    opening = (advice(advised) if advice is not None and advised else None) or Advised("")
    advised_said = opening.said
    if verdicts:
        if led := led_verdicts(bundle, verdicts, order):
            others = _also(bundle, verdicts, {verdict.heading for verdict in led})
            led_as = partial(led_sentences, bundle, verdicts, order, asked=declared_question, words=words)
            result = " ".join(led_as(evidence=evidence))
            text = " ".join(led_as(evidence=evidence, also=others))
            # each decision alone, its closing stop off, as the line says it before its figures (or its "; also")
            decisions = tuple(said.removesuffix(".") for said in led_as())
            turns = led_said_by(bundle, led)
            return VerdictLine(
                rule=rule,
                text=prefix
                + text
                + ungraded
                + _guardrail_sentences(verdicts, said_of=opening.breached)
                + _not_compared_sentences(bundle, arm),
                lead=result,
                decisions=decisions,
                undecided=turns.undecided,
                graded=turns.graded,
                by_luck=turns.by_luck,
                advice=advised_said,
                states=tuple(led),
                compares=compares,
            )
    apart = _told_apart(bundle, verdicts, asked=declared_question)
    said = _in_words(apart) if verdicts else _separated(bundle, arm, asked=declared_question)
    costs_only = bool(apart) and all(is_cost(verdict.name, bundle) for verdict in apart)
    not_compared = _not_compared_sentences(bundle, arm)
    # Whether the line says no reading tells any arm apart from the control (:func:`_undecided`).
    undecided = True
    tied = ""
    closest: Verdict | None = None
    if said and costs_only and read:
        # A cost is never the lead on its own: what the evidence leaves undecided first, then the cost. Only where
        # some arm is read against the control: an arm never compared with it is not undecided.
        opening_said, closest = _undecided(bundle, arm, verdicts, _where_undecided(bundle, but_cost=True))
        result = f"{opening_said}; " + "; ".join(said)
    elif said:
        result, undecided = "; ".join(said), False
    elif declared_question and not any(family.aspect is not None for family in bundle.multiple_comparisons.families):
        result, undecided = "The declared question is untested", False
    elif read and (leaning := _leaning_costs(bundle, verdicts)):
        opening_said, closest = _undecided(bundle, arm, verdicts, _where_undecided(bundle, but_cost=True))
        result = f"{opening_said}; " + "; ".join(_in_words(leaning))
        apart = leaning
    elif read:
        result, closest = _undecided(bundle, arm, verdicts, _where_undecided(bundle))
        if advised_said and len(advised) == 1 and evidence is not None and arms_tie_on(bundle, advised[0].name):
            # The advice says the action alone on a tie, so the counts and the range it rests on follow here.
            tied = f" {evidence(advised[0]) or ''}".rstrip()
    else:
        # Every arm is apart from the control: nothing was compared, so nothing is undecided either, and the line is
        # why (an arm's name is never capitalised as a sentence's opening word would be).
        result, undecided, not_compared = not_compared.strip().removesuffix("."), False, ""
    if declared_question and read:
        result = result[:1].upper() + result[1:]
    # Every arm not read against the control is said to be, and why, whatever else the line says (its own text, where
    # nothing else was compared, already is that).
    guardrails = (
        _guardrail_sentences(verdicts, said_of=opening.breached)
        if verdicts
        else "".join(f" {line}" for line in guardrail_lines(bundle, arm))
    ) + not_compared
    return VerdictLine(
        rule=rule,
        text=f"{prefix}{result}.{tied}{ungraded}{guardrails}",
        lead=f"{result}.{tied}",
        decisions=(result,),
        undecided=undecided,
        by_luck=undecided and _least_lucky(bundle, verdicts) is not None,
        advice=advised_said,
        states=(*([closest] if closest is not None else ()), *apart),
        compares=compares,
    )


def answered_sentences(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> str:
    """`` v2 answered 8 of 12 cases.`` for each arm that failed to answer some trial where nothing graded can fail one
    (:func:`~threetears.evals.analysis.bundle.trials.reads_answered`), so its line never reads as every case answered;
    an arm that answered none says so in its own clause. Empty elsewhere."""
    if not reads_answered(bundle):
        return ""
    said = ""
    for board in bundle.scoreboard:
        if unread_arms(bundle.cells, board.variant_key):
            # Split across cells, it has no one count; its own sentence says it is not compared, and why.
            continue
        count = pass_count(bundle, board)
        if sum(board.failed.values()) and not count.none_answered:
            said += f" {passed_clause(arm(board.variant_key), count, verb='answered')}."
    return said


def caveat_lines(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> list[str]:
    """What qualifies the verdict, said under the scoreboard in normal weight: never bold, never first.

    :param bundle: The campaign's evidence.
    :param arm: Names an arm by its variant key.
    :return: The lines: today, that an arm is under the case floor. A "too few" line says what is withheld and why, in
        the reader's terms, never a bare count: under the floor no interval is estimated, so a rate is shown as a
        count and no gap between the arms is sized.
    """
    small = [board for board in bundle.scoreboard if board.usable_cases < MIN_CASES]
    if not small:
        return []
    named = ", ".join(f"{arm(board.variant_key)} {board.usable_cases}" for board in small)
    return [
        f"Usable cases: {named}. Under {MIN_CASES} independent cases a rate is shown as a count, and whether the "
        "arms' gap holds on more cases is not estimated."
    ]


#: The count, beside a claim reading's arm's own, of the cells only its criterion's ground step lost: the cells its
#: groundedness readings lost beyond the ones its truth readings lost, said apart since they cost no truth reading.
_GROUND_LOST: Final = "n_ground_lost"

#: The one count that is of claims, not of cells: those the extraction dropped.
_DROPPED_CLAIMS: Final = "n_claims_dropped"

#: The page's line for each way a claim criterion's cells are not what they appear, by the count on a claim reading's
#: arm that raises it: ``{criterion}`` the criterion, ``{who}`` each arm with its cells (``3 cells of v2``) or, for the
#: dropped ones, its claims (``3 claims of v2``). The
#: caveat list's claim kinds (:mod:`~threetears.evals.analysis.caveats`), said on the page under the scoreboard.
_CLAIM_LINES: Final[tuple[tuple[str, str], ...]] = (
    ("n_claim_lost", "Claim grading lost {who} on {criterion}, so its readings there rest on the cells it graded."),
    (
        _GROUND_LOST,
        "The ground step of {criterion} lost {who}, so its grounded share and its share of claims the grader's reply "
        "could not place rest on the cells it kept there; its truth readings keep them.",
    ),
    (
        "n_claim_pending",
        "The claims on {criterion} are not yet known for {who}: each waits on its stored grade, which is no loss.",
    ),
    (
        "n_claim_unread",
        "The claim reader of {criterion} could not read {who}, so the readings derived from it rest on the cells it "
        "read.",
    ),
    (
        "n_claim_silent",
        "The candidate said nothing in {who} on {criterion}, so its claim readings there rest on the cells it spoke in; "
        "a silent cell is no loss and never reads as 0 false claims.",
    ),
    (
        "n_claim_unchecked",
        "Nothing on record checked whether the claims on {criterion} are true in {who}: no key fact, case document or "
        "web search. Its false claims there read as not checked, never as 0. Give the cases evidence, or the "
        "criterion a web search, and run again.",
    ),
    (
        _DROPPED_CLAIMS,
        "Claim grading dropped {who} on {criterion}, since the words it quoted for each did not match the output, so "
        "none was checked and its false claims there may be undercounted.",
    ),
    (
        "n_web_skipped",
        "The web check of {criterion} left claims unchecked in {who}: each reads unverifiable, never false, so its false "
        "claims there may be undercounted.",
    ),
    (
        "n_web_unstored",
        "A re-grade of {criterion} found no stored web check for some claims in {who}, and searched nothing: each "
        "reads unverifiable, never false, so its false claims there may be undercounted; only a new run checks them.",
    ),
    (
        "n_web_lost",
        "The web check of {criterion} failed in {who}: its undecided claims read unverifiable, never false, so its "
        "false claims there may be undercounted.",
    ),
    (
        "n_web_replayed",
        "The web checks of {criterion} read a recording in {who}, never a live search: what the web decided there is "
        "what the recorded pages said.",
    ),
)


def claim_caveat_lines(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> list[str]:
    """What qualifies a claim criterion's readings, said under the scoreboard: a line for each criterion whose cells
    were lost, lost its ground step alone, are pending, went unread by its claim reader, said nothing, had nothing able
    to check their claims, had claims dropped by the extraction, or had claims the web left unchecked (past its budget, or, in a re-grade from what was stored, with no stored check), naming
    each arm.

    Each count is an arm's most over the criterion's readings, so a cell is named once however many readings it
    touches; a cell whose ground step alone was lost is named apart from one the criterion lost, since it costs the
    groundedness readings and no truth reading.

    :param bundle: The campaign's evidence.
    :param arm: Names an arm by its variant key.
    :return: The lines, criterion by criterion in name order, each kind in :data:`_CLAIM_LINES`' order; none where
        nothing holds.
    """
    counted: dict[tuple[str, str], dict[str, int]] = {}
    # A ground step's loss costs the groundedness readings alone: those cells are counted apart from the criterion's.
    ground: dict[tuple[str, str], dict[str, int]] = {}
    for measure in bundle.judged_measures:
        if measure.instrument is None:
            continue
        grounded = (
            claim_reading_question(measure.name, criterion=measure.instrument) == f"{measure.instrument}.grounded"
        )
        for field, _ in _CLAIM_LINES:
            if field == _GROUND_LOST:
                continue
            for judged in measure.arms:
                into = ground if grounded and field == "n_claim_lost" else counted
                held = into.setdefault((measure.instrument, field), {})
                held[judged.variant_key] = max(held.get(judged.variant_key, 0), getattr(judged, field))
    for (criterion, _), by_arm in ground.items():
        whole = counted.get((criterion, "n_claim_lost"), {})
        counted[criterion, _GROUND_LOST] = {key: n - whole.get(key, 0) for key, n in by_arm.items()}
    order = {board.variant_key: at for at, board in enumerate(bundle.scoreboard)}
    # A criterion whose readings are withheld with nothing missing but pending cells: the backlog is the reason.
    withheld = {measure.instrument for measure in bundle.judged_measures if measure.withheld is not None}
    other_missing = {
        measure.instrument
        for measure in bundle.judged_measures
        if any(
            arm.n_claim_lost or arm.n_claim_silent or arm.n_claim_unread or arm.n_claim_unchecked
            for arm in measure.arms
        )
    }
    backlogged = withheld - other_missing
    lines: list[str] = []
    for criterion in sorted({instrument for instrument, _ in counted}):
        for field, line in _CLAIM_LINES:
            held = {key: n for key, n in counted.get((criterion, field), {}).items() if n}
            if not held:
                continue
            ranked = sorted(held, key=lambda key: order.get(key, len(order)))
            noun = "claim" if field == _DROPPED_CLAIMS else "cell"
            who = ", ".join(f"{held[key]} {noun if held[key] == 1 else f'{noun}s'} of {arm(key)}" for key in ranked)
            said = line.format(criterion=criterion, who=who)
            if field == "n_claim_pending" and criterion in backlogged:
                # Pending is missing data the withholding test counts: an uneven backlog withholds, and settles.
                said += _PENDING_WITHHELD
            lines.append(said)
    return lines


#: Added to the pending line where the criterion's readings are withheld and its pending cells are all that is missing:
#: the arms wait on their grades unevenly, which withholds the readings until the backlog settles.
_PENDING_WITHHELD: Final = (
    " The arms wait unevenly, so its readings are withheld until the backlog settles, which it does on its own."
)


def _control_key(bundle: AnalysisContextBundle) -> str | None:
    """The control's variant key, when it ran."""
    control = bundle.design.control_arm.variant_key if bundle.design.control_arm is not None else None
    return control if any(board.variant_key == control for board in bundle.scoreboard) else None


def _control_of(bundle: AnalysisContextBundle) -> str:
    """The arm the others are read against: the control where it ran, else the scoreboard's first arm."""
    return _control_key(bundle) or bundle.scoreboard[0].variant_key


def _open_contrasts(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict]) -> list[Verdict]:
    """The contrasts left undecided, a cost's aside, and those a bet read, whose words grade its
    evidence."""
    return [
        verdict
        for verdict in verdicts
        if verdict.kind == "contrast"
        and verdict.outcome == "not_separated"
        and not is_cost(verdict.name, bundle)
        and not graded_contrast(bundle, verdict)
    ]


def _least_lucky(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict]) -> Verdict | None:
    """The undecided contrast luck is least likely to give (:func:`_open_contrasts`): what a line with no reading decided
    leads on. None where none holds a luck figure."""
    held = [verdict for verdict in _open_contrasts(bundle, verdicts) if verdict.luck is not None]
    return min(held, key=lambda verdict: verdict.luck or 0.0, default=None)


def _graded_contrasts(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict]) -> list[Verdict]:
    """The contrasts a quick comparison's bet reads and leaves open."""
    return [
        verdict
        for verdict in verdicts
        if verdict.kind == "contrast" and verdict.outcome == "not_separated" and graded_contrast(bundle, verdict)
    ]


def _changes(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict]) -> list[ChangeLuck | None]:
    """What each contrast comes to by its luck, as its row reads it; None where it holds none."""
    return [
        comparison_change(bundle, one) if (one := _comparison_of(bundle, said)) is not None else None
        for said in verdicts
    ]


def _comparison_of(bundle: AnalysisContextBundle, said: Verdict) -> FamilyComparison | None:
    """The comparison a contrast's verdict was read from; None where no family holds it."""
    found = comparison_finder(bundle)(said)
    return None if found is None else found[0]


def _leaning_costs(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict]) -> list[Verdict]:
    """Each cost left undecided that luck is unlikely to give, or that changed by the same amount on every case, which no
    test can set against luck, as its row says it: a line that said no reading differs would deny it."""

    def leans(verdict: Verdict) -> bool:
        if verdict.luck is not None:
            return not could_be_chance(verdict.luck)
        found = _comparison_of(bundle, verdict)
        return found is not None and luck_withheld(bundle, found) == "constant"

    return [
        verdict
        for verdict in verdicts
        if verdict.kind == "contrast"
        and verdict.outcome == "not_separated"
        and is_cost(verdict.name, bundle)
        and leans(verdict)
        and not graded_contrast(bundle, verdict)
    ]


def _undecided(
    bundle: AnalysisContextBundle, arm: Callable[[str], str], verdicts: Sequence[Verdict], where: str
) -> tuple[str, Verdict | None]:
    """What a line says where no reading is called, ``where`` naming the readings, and the one contrast it states, if
    any: the reading luck is least
    likely to give and what it comes to, since "undecided" beside a luck of 2% says less than is known; where none
    holds a luck figure, that the evidence leaves them undecided (:func:`_left_undecided`).

    What it says of every reading holds of each row: too few cases to tell only where every one says so, and no clear
    difference only where none reads undecided or over too few, nor, on a quick comparison, ahead or behind, which its
    rows say of a gap that could be chance."""
    least, held_open = _least_lucky(bundle, verdicts), _open_contrasts(bundle, verdicts)
    graded = [] if held_open else _graded_contrasts(bundle, verdicts)
    read = _changes(bundle, held_open or graded)
    named, control = [arm(key) for key in _read_against_control(bundle)], arm(_control_of(bundle))
    if read and all(change is not None and change.too_few and not change.undecided for change in read):
        cases = max(change.cases or 0 for change in read if change is not None)
        few = TOO_FEW_ONE if cases == 1 else TOO_FEW.format(cases=cases)
        return f"{few} {' or '.join(named)} from {control}{where}", None
    if graded:
        apart = [
            (change.luck, verdict)
            for change, verdict in zip(read, graded, strict=True)
            if change is not None and change.pending and not (change.level or change.too_few or change.undecided)
        ]
        least = min(apart, key=lambda one: one[0])[1] if apart else None
    if least is None or (not graded and (least.luck or 0.0) >= HALF_THE_TIME):
        unsaid = least is None and not (graded and all(change is not None and change.level for change in read))
        if unsaid or any(change is None or change.undecided or change.too_few for change in read):
            return _left_undecided(bundle, arm) + where, None
        if len(named) == 1:
            return f"{NO_CLEAR_DIFFERENCE} between {named[0]} and {control}{where}", None
        return f"{NO_CLEAR_DIFFERENCE} from {control} for {' or '.join(named)}{where}", None
    closest = f"The closest to shown is {least.heading}: {least.words}"
    return f"{NO_DIFFERENCE_SHOWN}{where}. {closest}", least


def _where_undecided(bundle: AnalysisContextBundle, *, but_cost: bool = False) -> str:
    """Which readings a line saying none tells an arm apart speaks of, every one but a cost where ``but_cost``. Where the
    aspect holds leads, the readings that decide it alone: a lead is called nothing, however clear its gap, so a line
    that spoke for it would deny the row that shows it."""
    if bundle.multiple_comparisons.exploratory is not None:
        decided = [
            comparison
            for family in bundle.multiple_comparisons.families
            for comparison in family.comparisons
            if not (but_cost and is_cost(comparison.name, bundle))
        ]
        if decided and all(comparison.reading == "trial" or comparison.whole_pass for comparison in decided):
            return " on the pass rate"
        if not but_cost:
            return " on any reading that decides it"
    if but_cost:
        return " on every reading but cost"
    return " on any reading the question asks" if bundle.question_declared else " on any reading"


def _left_undecided(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> str:
    """That the evidence tells no arm apart from the control, the arms by name, the control last:
    ``the evidence leaves v2 and v1 undecided`` (:func:`~threetears.evals.analysis.style.left_undecided`). Never
    "no difference", and never "nothing separated": an undecided contrast claims none. Only the arms read against the
    control are named (:func:`_read_against_control`), and the caller asks only where one is: an arm never compared with it
    is not undecided."""
    return left_undecided([arm(key) for key in _read_against_control(bundle)], arm(_control_of(bundle)))


def _not_read(bundle: AnalysisContextBundle) -> list[str]:
    """The arms not read against the control, in the scoreboard's order
    (:func:`~threetears.evals.analysis.cells.unread_arms`, the one question every arm-level reader asks): one of the
    two is split on a coordinate of its identity, or the two share no test setup; or one of the two failed every case
    without answering (:func:`answered_nothing`), so there is nothing of it to compare."""
    control = _control_of(bundle)
    moved = definitions_moved(bundle)
    silent = answered_nothing(bundle)
    return [
        board.variant_key
        for board in bundle.scoreboard
        if board.variant_key != control
        and (
            control in silent
            or board.variant_key in silent
            or unread_arms(bundle.cells, control, board.variant_key, definitions_moved=moved)
        )
    ]


def answered_nothing(bundle: AnalysisContextBundle) -> frozenset[str]:
    """The arms whose candidate failed every graded trial without answering (``PassCount.none_answered``), by variant
    key: no grader read an answer of theirs, so nothing is compared with them, no contrast against them is tested, and
    every reading of theirs reads :data:`NOTHING_GRADED`, never 0%. The one decision the first line, the page's
    contrasts and readings tables, the scorecard and the quick print's exit code all read."""
    return frozenset(board.variant_key for board in bundle.scoreboard if pass_count(bundle, board).none_answered)


#: What a reading of an arm that graded no answer (:func:`answered_nothing`) says in place of its figure, on the console
#: and on every table of the page alike: a rate over no graded answer is not 0%.
NOTHING_GRADED: Final = "none (no answer was graded)"


def _read_against_control(bundle: AnalysisContextBundle) -> list[str]:
    """The arms read against the control, in the scoreboard's order: every other arm but those :func:`_not_read`."""
    control = _control_of(bundle)
    apart = set(_not_read(bundle))
    return [board.variant_key for board in bundle.scoreboard if board.variant_key not in apart | {control}]


#: Why an arm split on a coordinate of its identity has no one figure, by the coordinate: its trials are two cells'.
_SPLIT_WHY: Final[dict[Coordinate, str]] = {
    "served_model": (
        "its trials were answered by more than one model, or by one no response named, so they are read per model"
    ),
    "measure_definition": (
        "its trials were read under more than one definition of a host measure, or under none recorded, so they are "
        "read per definition"
    ),
}


def _split_why(bundle: AnalysisContextBundle, key: str) -> str:
    """Why the arm ``key``, split on a coordinate of its identity, has no one figure: the first coordinate it is
    split on, in the order :data:`~threetears.evals.schema.reading_states.Coordinate` lists them."""
    on = split_arms(bundle.cells).get(key, {})
    coordinate = next(coordinate for coordinate in get_args(Coordinate) if coordinate in on)
    return _SPLIT_WHY[coordinate]


def _not_compared(bundle: AnalysisContextBundle, arm: Callable[[str], str], key: str) -> str:
    """Why the arm ``key`` is not compared with the control, as a sentence: ``next is not compared with pinned: its
    trials were read under more than one definition of a host measure, or under none recorded, so they are read per
    definition.``

    :param bundle: The aspect's evidence.
    :param arm: Names an arm by its variant key.
    :param key: An arm not read against the control (:func:`~threetears.evals.analysis.cells.unread_arms`).
    :return: The sentence, with its closing stop.
    """
    control = _control_of(bundle)
    split = split_arms(bundle.cells)
    if control in split:
        why = f"{arm(control)}'s " + _split_why(bundle, control).removeprefix("its ")
    elif key in split:
        why = _split_why(bundle, key)
    else:
        why = (
            "the two were read under different definitions of a host measure, or under none recorded, so they share "
            "no test setup"
        )
    return f"{arm(key)} is not compared with {arm(control)}: {why}."


def _not_compared_sentences(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> str:
    """`` next is not compared with pinned: ...`` — one sentence per arm not read against the control
    (:func:`_not_compared`); empty where every arm is. An arm that failed every case without answering
    (:func:`answered_nothing`) says that once, by name, and that nothing is compared with it, in place of a sentence for
    each arm it leaves uncompared."""
    silent = answered_nothing(bundle)
    said = "".join(
        f" {passed_clause(arm(board.variant_key), pass_count(bundle, board))}. Nothing is compared with "
        f"{arm(board.variant_key)}."
        for board in bundle.scoreboard
        if board.variant_key in silent
    )
    if _control_of(bundle) in silent:
        return said
    return said + "".join(f" {_not_compared(bundle, arm, key)}" for key in _not_read(bundle) if key not in silent)


def _one_arm(bundle: AnalysisContextBundle, board: ArmScoreboard, arm: Callable[[str], str], *, graded: bool) -> str:
    """One arm's pass count over every trial that ran (:func:`passed_clause`); where nothing graded can fail a trial
    (``graded`` False), how many it ran and that no grader says pass or fail, with no pass count, which would count
    trials nothing judged: its readings carry what was measured."""
    if not board.usable:
        if set(board.lost) == {"pass_unread"}:
            return f"{arm(board.variant_key)} ran {board.ran} trials, each missing a check a pass is made of here"
        return f"{arm(board.variant_key)} ran {board.ran} trials, all lost to the test setup"
    count = pass_count(bundle, board)
    if count.none_answered:
        # Whatever its graders are, none read an answer: what failed is the runner, which the clause says.
        return passed_clause(arm(board.variant_key), count)
    if not graded:
        if sum(board.failed.values()):
            # It failed to answer some: how many it answered is what the line can say, never that it ran them all.
            return f"{passed_clause(arm(board.variant_key), count, verb='answered')}; {_no_check_words(bundle)}"
        if board.ran == board.cases:
            ran = f"{arm(board.variant_key)} ran {board.usable} of {board.ran} cases"
        else:
            ran = f"{arm(board.variant_key)} ran {board.usable} of {board.ran} trials on {board.usable_cases} cases"
        return f"{ran}; {_no_check_words(bundle)}"
    return passed_clause(arm(board.variant_key), count)


def _no_check_words(bundle: AnalysisContextBundle) -> str:
    """That no grader here says pass or fail, and, where a declared reading's kind is unstated (:func:`~threetears.evals.analysis.bundle.trials.declared_kind`:
    it scored on no trial), that it is read as no check: ``no grader here says pass or fail; slug scored on no trial,
    so it is read as no check``."""
    unstated = [name for name in declared_readings(bundle) if declared_kind(bundle, name) == "unstated"]
    if not unstated:
        return "no grader here says pass or fail"
    read = "it is" if len(unstated) == 1 else "they are"
    return f"no grader here says pass or fail; {', '.join(unstated)} scored on no trial, so {read} read as no check"


#: How many missed cases one arm's line names before it counts the rest.
_MISSES_NAMED = 5


def _missed_cases(bundle: AnalysisContextBundle, case_name: Callable[[str], str]) -> str:
    """`` Cases that failed a trial: crash, both.`` — the cases one arm failed on at least one usable trial, in the
    trials' order, the first :data:`_MISSES_NAMED` by name and a count of the rest, a sentence of its own so the
    count line before it keeps its three figures; empty where it failed on none, or where the bundle does not say how
    every trial ended (:func:`~threetears.evals.analysis.bundle.trials.counts_every_trial`)."""
    if not counts_every_trial(bundle):
        return ""
    missed = cases_ended(bundle, "failed")
    if not missed:
        return ""
    shown = [case_name(case) or case for case in missed[:_MISSES_NAMED]]
    more = f", and {len(missed) - _MISSES_NAMED} more" if len(missed) > _MISSES_NAMED else ""
    return f" Cases that failed a trial: {', '.join(shown)}{more}."


def _also(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict], led: set[str]) -> list[str]:
    """What else the evidence tells apart, beside the measure a result leads on: each other contrast shown better or
    worse, in its verdict's words, a cost after every other reading."""
    found = [
        verdict
        for verdict in verdicts
        if verdict.kind == "contrast" and verdict.outcome in _DIRECTIONAL and verdict.heading not in led
    ]
    found.sort(key=lambda verdict: is_cost(verdict.name, bundle))
    return _in_words(found)


def _told_apart(bundle: AnalysisContextBundle, verdicts: Sequence[Verdict], *, asked: bool) -> list[Verdict]:
    """The contrasts shown better or worse, a cost after every other reading.

    :param bundle: The aspect's evidence.
    :param verdicts: The aspect's typed verdicts.
    :param asked: Whether the aspect declares a question, whose family alone is read.
    :return: The verdicts.
    """
    found = [
        verdict
        for verdict in verdicts
        if verdict.kind == "contrast" and verdict.outcome in _DIRECTIONAL and (verdict.aspect is not None or not asked)
    ]
    return sorted(found, key=lambda verdict: is_cost(verdict.name, bundle))


def _in_words(verdicts: Sequence[Verdict]) -> list[str]:
    """Each contrast in its verdict's words (``Accuracy: v2 shown better than v1``), those that read the same said once."""
    return list(dict.fromkeys(f"{verdict.heading}: {verdict.words}" for verdict in verdicts))


#: How a result's line says what a guardrail an arm is not shown safe on means for the decision, by its decision, the
#: breached first: on the verdict line, the aspect page's contrasts and the campaign's warnings alike.
GUARDRAIL_SAID: dict[str, str] = {
    "breached": "{arm} breaches {named}",
    "undecided": "{arm} may do worse than {control} on {named}",
}


def _guardrail_sentences(verdicts: Sequence[Verdict], *, said_of: str | None) -> str:
    """`` v2 may do worse than v1 on the No invented total score guardrail.`` — one sentence per arm and decision,
    each guardrail named as the page heads it; empty when every guardrail held. The breaches of ``said_of``, an arm's
    variant key, are left out: the advice before these opens on them (:func:`breach_said`)."""
    said = []
    for decision, template in GUARDRAIL_SAID.items():
        by_arm: dict[tuple[str, str], list[str]] = {}
        for verdict in verdicts:
            if verdict.kind == "guardrail" and verdict.outcome == decision:
                if decision == "breached" and verdict.variant_key == said_of:
                    continue
                names = by_arm.setdefault((verdict.arm, verdict.control or ""), [])
                if verdict.heading not in names:
                    names.append(verdict.heading)
        for (name, control), headings in by_arm.items():
            said.append(" " + template.format(arm=name, control=control, named=_guardrails_named(headings)) + ".")
    return "".join(said)


def _too_small(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> str:
    """Which arm passed more of its usable trials than the control, in words, and that no difference is called; where
    nothing graded can fail a trial (:func:`~threetears.evals.analysis.bundle.trials.holds_a_check`), how many cases each arm ran and that no grader says pass
    or fail, with no pass comparison, which would compare trials nothing judged. An arm not read against the control
    (:func:`_not_read`) is left out: its own sentence says why."""
    control = _control_of(bundle)
    boards = {board.variant_key: board for board in bundle.scoreboard}
    reference = boards[control]
    apart = set(_not_read(bundle))
    if not holds_a_check(bundle):
        ordered = [board for board in bundle.scoreboard if board.variant_key not in apart | {control}] + [reference]
        names = [arm(board.variant_key) for board in ordered]
        apart_said = _not_compared_sentences(bundle, arm)
        if len(ordered) == 1:
            return apart_said.strip()
        # Every case that ran is the count; the trials nothing graded are said apart (:func:`ungraded_sentences`).
        if len({board.cases for board in ordered}) == 1:
            ran = f"{', '.join(names[:-1])} and {names[-1]} ran {reference.cases} cases each"
        else:
            ran = ", ".join(f"{name} ran {board.cases} cases" for name, board in zip(names, ordered, strict=True))
        return f"{ran}; {_no_check_words(bundle)}; too few cases to call a difference." + apart_said

    def share(board: ArmScoreboard) -> float:
        return board.passed / board.usable if board.usable else 0.0

    said = []
    for board in bundle.scoreboard:
        if board.variant_key == control or board.variant_key in apart:
            continue
        compared = (
            "more often than"
            if share(board) > share(reference)
            else "less often than"
            if share(board) < share(reference)
            else "as often as"
        )
        said.append(f"{arm(board.variant_key)} passed {compared} {arm(control)}")
    apart_said = _not_compared_sentences(bundle, arm)
    if not said:
        return apart_said.strip()
    return "; ".join(said) + "; too few cases to call a difference." + apart_said


def guardrail_name(bundle: AnalysisContextBundle, name: str, reading: str) -> str:
    """A guardrail as every surface names it, as its verdict heads it: a judged dimension by
    :func:`~threetears.evals.analysis.report.words.judged_heading`, a goal check by its declared name else its
    expression, any other measure by its reader name.

    :param bundle: The aspect's evidence, whose catalog and check names name it.
    :param name: The guardrail's measure key or judged dimension.
    :param reading: ``judged`` for a judged dimension; anything else reads a measure.
    :return: The name.
    """
    if reading == "judged":
        return judged_heading(name)
    described = bundle.measure_catalog.get(name)
    return measure_name(
        name, described.reader_name if described is not None else None, declared=bundle.check_name(name)
    )


def guardrail_lines(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> list[str]:
    """What each guardrail an arm is not shown safe on means for the decision, one sentence per arm and decision,
    read off the bundle's guardrail checks: ``v2 may do worse than v1 on the No invented total score guardrail.``

    :param bundle: The aspect's evidence.
    :param arm: Names an arm by its variant key.
    :return: The sentences, the breached first; none where every guardrail held.
    """
    said = []
    for decision, template in GUARDRAIL_SAID.items():
        by_arm: dict[tuple[str, str], list[str]] = {}
        for check in bundle.guardrails.checks:
            if check.decision == decision:
                heading = guardrail_name(bundle, check.name, check.reading)
                names = by_arm.setdefault((arm(check.contrast.variant_key), arm(check.control.variant_key)), [])
                if heading not in names:
                    names.append(heading)
        for (name, control), headings in by_arm.items():
            said.append(template.format(arm=name, control=control, named=_guardrails_named(headings)) + ".")
    return said


def breach_said(bundle: AnalysisContextBundle, variant_key: str, arm: str) -> str | None:
    """Every guardrail an arm breached, in the words every other surface says a breach in: ``v2 breaches the Safe score
    guardrail``.

    :param bundle: The aspect's evidence.
    :param variant_key: The arm.
    :param arm: The arm, as the page names it.
    :return: The words, with no closing stop; None where it breached none.
    """
    named = list(
        dict.fromkeys(
            guardrail_name(bundle, check.name, check.reading)
            for check in bundle.guardrails.checks
            if check.decision == "breached" and check.contrast.variant_key == variant_key
        )
    )
    return GUARDRAIL_SAID["breached"].format(arm=arm, named=_guardrails_named(named)) if named else None


def _guardrails_named(headings: Sequence[str]) -> str:
    """Guardrails named in a sentence: ``the No leak score guardrail``, ``the A and B guardrails``."""
    listed = headings[0] if len(headings) == 1 else f"{', '.join(headings[:-1])} and {headings[-1]}"
    return f"the {listed} guardrail{'' if len(headings) == 1 else 's'}"


def _setup_gate(bundle: AnalysisContextBundle, arm: Callable[[str], str]) -> str | None:
    """The setup gate's sentences, or None when no arm lost too many trials and the arms lost alike."""
    if not setup_failed(bundle):
        return None
    boards = [board for board in bundle.scoreboard if board.ran]
    over = [board for board in boards if lost_share(board) > SETUP_GATE_SHARE]
    named = over or [max(boards, key=lost_share)]
    named = sorted(named, key=lambda board: (-lost_share(board), arm(board.variant_key)))
    exclusions = arm_exclusions(bundle)
    statuses = arm_run_statuses(bundle)

    def nothing(board: ArmScoreboard) -> bool:
        return measured_nothing(exclusions.get(board.variant_key, ()), statuses.get(board.variant_key, ()))

    # Said once: in the lead when no arm measured anything, else on each arm that measured nothing.
    every_arm = all(nothing(board) for board in boards)
    parts = []
    causes: set[str] = set()
    remedies: list[str] = []
    for board in named:
        lost = sum(board.lost.values())
        cause = max(sorted(board.lost), key=lambda name: board.lost[name])
        said = loss_words(
            cause,
            exclusions=exclusions.get(board.variant_key, ()),
            arms=len(boards),
            run_statuses=statuses.get(board.variant_key, ()),
        )
        most = "all" if board.lost[cause] == lost else "most"
        alone = " Its run failed before it measured a trial." if nothing(board) and not every_arm else ""
        short = "has no pass or fail on" if cause == "pass_unread" else "lost"
        parts.append(
            f"{arm(board.variant_key)} {short} {lost} of {board.ran} trials, {most} because {said.words}.{alone}"
        )
        causes.add(cause)
        if said.remedy not in remedies:
            remedies.append(said.remedy)
    apart = (
        []
        if over
        else ["The arms lost different shares of their trials, so their losses differ too much to compare them."]
    )
    lead = "The test setup failed: it measured the setup instead of the models"
    if causes == {"pass_unread"}:
        lead = "Too few trials have a pass or fail to compare the arms on"
    if every_arm:
        lead = "The test setup failed or the provider declined every call, so every trial was lost"
    return " ".join([f"{lead}.", *parts, *apart, f"Fix: {'; '.join(remedies)}."])


#: The contrast verdicts the verdict line names as one arm better than the other: the directional ones. Narrower than
#: :data:`~threetears.evals.analysis.bundle.schema.SEPARATED_VERDICTS` by design: an ``equivalent`` verdict settles a
#: comparison but names no better arm, so this line does not say it.
_DIRECTIONAL = ("improved", "regressed")


def _separated(bundle: AnalysisContextBundle, arm: Callable[[str], str], *, asked: bool) -> list[str]:
    """Each contrast that separated from the control, in words, both arms by label:
    ``v2 shown better than v1 on <reading>``, a lower-is-better reading's better end in brackets after it. ``asked`` reads
    only the question's family; otherwise every family."""
    said = []
    for family in bundle.multiple_comparisons.families:
        if asked and family.aspect is None:
            continue
        for comparison in family.comparisons:
            # A contrast against an arm that answered nothing is untested in the bundle, so it is never said here.
            if comparison.verdict in _DIRECTIONAL:
                heading = bundle.measure_catalog.get(comparison.name)
                reading = measure_name(
                    comparison.name,
                    heading.reader_name if heading is not None else None,
                    declared=bundle.check_name(comparison.name),
                )
                if comparison.reading == "judged":
                    reading = judged_heading(comparison.name, bundle.judged_label(comparison.name))
                elif comparison.reading == "trial":
                    reading = PASS_RATE
                words = comparison_words(
                    comparison.verdict,
                    arm(comparison.contrast.variant_key),
                    arm(comparison.control.variant_key),
                    higher_is_better=comparison.higher_is_better,
                )
                line = f"{reading}: {words}"
                if line not in said:
                    said.append(line)
    return said


__all__ = [
    "Advised",
    "breach_said",
    "answered_nothing",
    "answered_sentences",
    "besides_verdicts",
    "comparison_finder",
    "graded_contrast",
    "is_cost",
    "is_pass_rate",
    "led_said_by",
    "led_verdicts",
    "under_the_floor",
    "FAIL_CAUSE_WORDS",
    "GUARDRAIL_SAID",
    "ACCOUNT_REFUSED_REMEDY",
    "LOSS_CAUSE_WORDS",
    "NOTHING_MEASURED_REMEDY",
    "MIN_CASES",
    "SETUP_GATE_SHARE",
    "CauseWords",
    "caveat_lines",
    "claim_caveat_lines",
    "VerdictLine",
    "VerdictRule",
    "arm_exclusions",
    "arm_run_statuses",
    "cap_words",
    "cause_short",
    "fail_words",
    "guardrail_lines",
    "guardrail_name",
    "interval_words",
    "led_sentences",
    "advised_verdicts",
    "loss_words",
    "measured_nothing",
    "unfinished_line",
    "lost_share",
    "passed_clause",
    "arms_tie_on",
    "arms_tie_on_pass_rate",
    "not_graded_words",
    "ungraded_sentence",
    "ungraded_sentences",
    "verdict_line",
]
