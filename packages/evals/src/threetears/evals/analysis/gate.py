"""The CI gate: fail a build on the verdicts a caller names, read from a report's typed verdicts.

A gate reads :attr:`~threetears.evals.analysis.report.model.Report.verdicts` — the typed verdicts every printed
verdict is rendered from — never the words. The caller names the outcomes that fail it (``fail_on``), as
tokens:

- ``regressed``: a contrast shown worse than the control.
- ``strong-evidence-worse``: a contrast on a score the advice is read on, not decided, whose advice is to keep the
  control and whose evidence that the arm is worse is strong over every arm compared (``Verdict.strong_evidence_worse``).
  A yes/no reading gives it only for an arm whose trials a case are too uneven to count luck in, which the bet for scores
  reads. The bet on a yes/no question leans neither way, so a drop its evidence shows is a verdict of worse.
- ``not-separated`` and ``untested``: a contrast the evidence could not decide.
- ``breached``: a guardrail shown worse than the control by more than its margin.
- ``undecided-guardrail``: a guardrail neither shown held nor breached.
- ``missed``: a bar a cell is shown to fall short of.
- ``undecided-bar``: a bar a cell is not shown to clear or miss (``undecided``, ``no_interval``, ``no_data``).

**The default fails on ``regressed``, ``strong-evidence-worse``, ``breached`` and ``undecided-guardrail``**
(:data:`DEFAULT_FAIL_ON`). A regression and a breach are what a change must not ship with. On a score, strong evidence that
the arm is worse, short of the proof, fails too: the first screen then says to keep the control and that the evidence is strong,
and a build that passed under it would say the opposite. Chance alone gives any of the arms evidence that strong at most
one time in ten where all are identical to the control, however often it is read: the more arms, the more evidence each
needs. Advice to keep the control on anything weaker fails nothing: a tie keeps
it too. A guardrail is what the candidate must never get
worse on, and an undecided one is not known to be safe, so it fails too: a gate that passed it would read
"not shown unsafe" as "safe". Any other contrast that is not separated is not a regression the evidence shows, so it
fails only when named; add ``not-separated`` and ``untested`` to require every arm be shown improved or
equivalent.

**Undecided is never a pass.** A verdict outside ``fail_on`` that the evidence did not decide — a contrast not
separated or untested, a guardrail or bar undecided — leaves the gate ``undecided``, not ``passed``; it does not
fail the build, because the caller did not name it, and the gate says how many it is. ``passed`` means every
verdict gated was decided and none failed. A gate over no verdict at all is ``undecided``: nothing was shown.

**A drop shown, and shown to be inside the margin the campaign accepts, fails nothing** (owner ruling, 2026-12-24). Such a
contrast's outcome is the margin's, ``equivalent``, and its words say both: ``v2 shown worse than v1, within the margin``. A drop
not shown to be inside it fails. A quick comparison's question with a margin is read the same way, and its advice too.

**A spent plan is never a pass.** Where an aspect was looked at more often than its design plans (``Verdict.past_plan``)
nothing on it can be called better or worse, so no regression could show. Each of its verdicts that fails nothing counts as
undecided, and the gate says that the plan is spent and what to run instead. Where not every look could be counted
(``Verdict.looks_at_least``) more may have been taken than are known, and the gate says that.

**Results about other code are never a pass.** Where a runner's or a grader's code is known to have changed after cases
the verdicts read ran (:class:`~threetears.evals.kernel.campaign.CodeSince`, ``changed``), the gate is ``failed``
whatever the verdicts and whatever ``fail_on`` names: they say nothing of the code as it is. Where it is only not known,
the verdicts decide, and the gate says it is not known.
"""

from __future__ import annotations

from collections.abc import Iterable, Sequence
from dataclasses import dataclass
from typing import Literal, get_args

from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.model import Verdict
from threetears.evals.kernel.campaign import CodeSince
from threetears.evals.kernel.text_block import one_line

#: An outcome a gate can fail on; see the module docstring.
GateToken = Literal[
    "regressed",
    "strong-evidence-worse",
    "not-separated",
    "untested",
    "breached",
    "undecided-guardrail",
    "missed",
    "undecided-bar",
]

#: Every token, in the order the module docstring lists them.
GATE_TOKENS: tuple[GateToken, ...] = get_args(GateToken)

#: What a gate fails on when the caller names nothing: a regression, strong evidence of one, a breached guardrail, and a
#: guardrail not shown held.
DEFAULT_FAIL_ON: tuple[GateToken, ...] = ("regressed", "strong-evidence-worse", "breached", "undecided-guardrail")

#: What a gate came to: ``failed`` (a verdict named in ``fail_on``, or code known to have changed since its cases ran), ``undecided`` (none failed, and some verdict
#: was not decided, or there was none), ``passed`` (every verdict decided, none failing).
GateOutcome = Literal["passed", "failed", "undecided"]

#: Each verdict's token, by kind and outcome; a decided outcome no gate fails on (improved, equivalent, held,
#: cleared) has none.
_TOKEN_OF: dict[tuple[str, str], GateToken] = {
    ("contrast", "regressed"): "regressed",
    ("contrast", "not_separated"): "not-separated",
    ("contrast", "untested"): "untested",
    ("guardrail", "breached"): "breached",
    ("guardrail", "undecided"): "undecided-guardrail",
    ("bar", "missed"): "missed",
    ("bar", "undecided"): "undecided-bar",
    ("bar", "no_interval"): "undecided-bar",
    ("bar", "no_data"): "undecided-bar",
}

#: The tokens that are an absence of a decision rather than a decided failure.
_UNDECIDED_TOKENS: frozenset[GateToken] = frozenset(
    {"not-separated", "untested", "undecided-guardrail", "undecided-bar"}
)


def _verdict_tokens(verdict: Verdict) -> frozenset[GateToken]:
    """The gate tokens a verdict counts under: its outcome's, with ``strong-evidence-worse`` beside it where the evidence
    is that strong; none for a decided outcome no gate fails on.

    :param verdict: The verdict.
    :return: Its tokens.
    """
    token = _TOKEN_OF.get((verdict.kind, verdict.outcome))
    strong: tuple[GateToken, ...] = ("strong-evidence-worse",) if verdict.strong_evidence_worse else ()
    return frozenset((*strong, *(() if token is None else (token,))))


def parse_fail_on(text: str) -> tuple[GateToken, ...]:
    """A comma-separated ``--fail-on`` list as tokens, refusing one that is no token.

    :param text: ``"regressed,breached"``.
    :return: The tokens, in the order given, each once.
    :raises ValueError: A name that is no token, or an empty list.
    """
    names = [name.strip() for name in text.split(",") if name.strip()]
    if not names:
        raise ValueError(f"name at least one outcome to fail on: {', '.join(GATE_TOKENS)}")
    return _refuse_unknown_tokens(names)


def _refuse_unknown_tokens(names: Iterable[str]) -> tuple[GateToken, ...]:
    """The names as gate tokens, each once, in order.

    :raises ValueError: A name that is no token.
    """
    given = list(dict.fromkeys(names))
    if unknown := [name for name in given if name not in GATE_TOKENS]:
        raise ValueError(
            f"{', '.join(map(repr, unknown))} is no outcome a gate fails on; the outcomes are {', '.join(GATE_TOKENS)}"
        )
    return tuple(name for name in GATE_TOKENS if name in given)


@dataclass(frozen=True)
class GateResult:
    """What a gate read and what it came to.

    :ivar fail_on: The tokens it failed on.
    :ivar gated: Every verdict it read, after any filter by reading.
    :ivar failures: The verdicts a token of ``fail_on`` names.
    :ivar undecided: The verdicts outside ``fail_on`` that the evidence did not decide, or that were read past the looks
        their design plans.
    :ivar code_since: What is known of the code the verdicts' cases ran on, where it is known to have changed since, which
        fails the gate, or is not known; ``None`` where there is nothing to say of it.
    """

    fail_on: tuple[GateToken, ...]
    gated: tuple[Verdict, ...]
    failures: tuple[Verdict, ...]
    undecided: tuple[Verdict, ...]
    code_since: CodeSince | None = None

    @property
    def code_changed(self) -> bool:
        """Whether the code its verdicts are about is known to have changed since, so that it fails whatever they are."""
        return self.code_since is not None and self.code_since.state == "changed"

    @property
    def outcome(self) -> GateOutcome:
        """``failed``, ``undecided`` or ``passed``; see :data:`GateOutcome`."""
        if self.failed:
            return "failed"
        if self.undecided or not self.gated:
            return "undecided"
        return "passed"

    @property
    def failed(self) -> bool:
        """Whether a verdict named in ``fail_on`` occurred, or the code it is about has changed: what a build fails on."""
        return bool(self.failures) or self.code_changed

    @property
    def passed(self) -> bool:
        """Whether every verdict gated was decided and none failed. Never true with an undecided verdict."""
        return self.outcome == "passed"

    def render(self) -> str:
        """The gate as a few lines for a terminal: the outcome, then each failure, each undecided verdict and each version
        it passes for being inside the margin accepted that a reader has something to weigh of (it is shown worse, its margin
        was set after the results, or it breaks a floor), each naming its aspect where the gate read more than one. One that fails
        on code that changed since its cases ran leads with that and what to do; one where that is not known says so under
        its outcome, as one over a plan of looks that is spent does, and one over looks that could not all be counted.

        :return: The text, without a trailing newline.
        """
        lines = [self._outcome_line()]
        lines.extend(f"  {one_line(said)}" for said in (*self._spent_plans(), *self._uncounted_looks()))
        if self.code_since is not None and not self.code_changed:
            lines.append(f"  {one_line(self.code_since.said)}")
        lines.extend(f"  failed: {self._line(verdict)}" for verdict in self.failures)
        lines.extend(f"  undecided: {self._line(verdict)}" for verdict in self.undecided)
        lines.extend(
            f"  accepted: {self._line(verdict)}{despite}"
            for verdict in self.gated
            if (despite := _accepted_despite(verdict)) or verdict.shown_worse
        )
        return "\n".join(lines)

    def _line(self, verdict: Verdict) -> str:
        """One verdict as the gate prints it (:func:`_line`), its aspect named where the gate read more than one."""
        aspects = {one.aspect for one in self.gated if one.aspect is not None}
        return _line(verdict, on=verdict.aspect if len(aspects) > 1 else None)

    def _spent_plans(self) -> list[str]:
        """What a plan of looks that is spent leaves a gate unable to say, and what to run instead; none where none is."""
        spent = dict.fromkeys(verdict.past_plan for verdict in self.gated if verdict.past_plan is not None)
        return [
            f"the plan of looks is spent ({taken} taken, {planned} planned): nothing read since can be called better or "
            "worse; ask the question again of a new campaign"
            for taken, planned in spent
        ]

    def _uncounted_looks(self) -> list[str]:
        """That some looks could not be counted, with the fewest there can have been; none where every one was."""
        least = dict.fromkeys(one.looks_at_least for one in self.gated if one.looks_at_least is not None)
        return [
            f"not every look was counted (at least {taken} taken), so more may have been taken than the level allows for"
            for taken in least
        ]

    def _outcome_line(self) -> str:
        """The first line :meth:`render` prints."""
        named = ", ".join(self.fail_on)
        if self.code_since is not None and self.code_changed:
            return f"gate FAILED: {self.code_since.said}"
        if not self.gated:
            return f"gate undecided: no verdict to read (fail on {named}), so nothing was shown either way"
        return {
            "failed": f"gate FAILED: {len(self.failures)} of {len(self.gated)} verdict(s) are ones it fails on ({named})",
            "undecided": (
                f"gate undecided: none of {len(self.gated)} verdict(s) is one it fails on ({named}), and "
                f"{len(self.undecided)} were not decided, which is not a pass"
            ),
            "passed": f"gate passed: all {len(self.gated)} verdict(s) decided, none it fails on ({named})",
        }[self.outcome]

    def why(self) -> str | None:
        """Why the gate failed, in one line and the report's words: the code that changed, where it did, then each
        failing verdict, ``; `` between them.

        :return: ``failed on guardrail No invented total score, v2 vs v1: undecided: ...``; None when it did not fail.
        """
        if not self.failed:
            return None
        verdicts = "; ".join(self._line(verdict) for verdict in self.failures)
        if self.code_since is not None and self.code_changed:
            return f"failed: {self.code_since.said}" + (f" It also failed on {verdicts}" if verdicts else "")
        return f"failed on {verdicts}"


def _accepted_despite(verdict: Verdict) -> str:
    """What a reader of a version inside the margin accepted has to weigh beside it: that its margin was set once results
    could be seen, and a floor the arm breaks all the same. Neither fails the gate; the page says both. Empty for any other
    verdict, and where neither holds."""
    late = verdict.margin_after_results and verdict.outcome == "equivalent"
    after = ", a margin set after the results" if late else ""
    floor = verdict.breaks_floor
    return after + (
        f"; it breaks the {PageForms.off_page().declared(floor).text}-point floor" if floor is not None else ""
    )


def _line(verdict: Verdict, *, on: str | None = None) -> str:
    """One verdict as a gate prints it: what, whose, against what, and the report's words; a contrast whose words
    name both arms (``v2 shown worse than v1``) is not told whose twice. ``on`` is its aspect, where that is to be named."""
    what = {"contrast": "", "bar": f"bar {verdict.threshold} on ", "guardrail": "guardrail "}[verdict.kind]
    strong = ", with strong evidence that it is worse" if verdict.strong_evidence_worse else ""
    heading = verdict.heading if on is None else f"{verdict.heading} on {on}"
    # prose-canary: allow — Verdict.words is the sentence code rendered from the verdict, not a model's
    if verdict.kind == "contrast" and verdict.words.startswith(f"{verdict.arm} "):
        return f"{what}{heading}: {verdict.words}{strong}"
    against = f" vs {verdict.control}" if verdict.control is not None else ""
    return f"{what}{heading}, {verdict.arm}{against}: {verdict.words}{strong}"


def gate_verdicts(
    verdicts: Sequence[Verdict],
    *,
    fail_on: Iterable[str] = DEFAULT_FAIL_ON,
    readings: Iterable[str] | None = None,
    code_since: CodeSince | None = None,
) -> GateResult:
    """Gate a report's typed verdicts: fail on the outcomes named, and never pass one the evidence left undecided.

    :param verdicts: The verdicts, as a report carries them (:attr:`Report.verdicts`).
    :param fail_on: The tokens to fail on (:data:`GATE_TOKENS`); the default is :data:`DEFAULT_FAIL_ON`.
    :param readings: Only the verdicts on these readings, by key (``"accuracy"``) or as the report heads them
        (``"Accuracy"``); ``None`` gates every verdict.
    :param code_since: What is known of the code the verdicts' cases ran on, as their campaign holds it
        (:attr:`~threetears.evals.kernel.campaign.EvalCampaign.code_since`): known to have changed, it fails.
    :return: The gate's result.
    :raises ValueError: A ``fail_on`` name that is no token, or a ``readings`` name no verdict carries.
    """
    tokens = _refuse_unknown_tokens(fail_on)
    gated = list(verdicts)
    if readings is not None:
        wanted = set(readings)
        known = {verdict.name for verdict in gated} | {verdict.heading for verdict in gated}
        if unknown := sorted(wanted - known):
            raise ValueError(
                f"no verdict is on {', '.join(map(repr, unknown))}; the readings are "
                f"{', '.join(sorted({verdict.name for verdict in gated})) or 'none'}"
            )
        gated = [verdict for verdict in gated if verdict.name in wanted or verdict.heading in wanted]
    failures = [verdict for verdict in gated if _verdict_tokens(verdict) & set(tokens)]
    undecided = [
        verdict
        for verdict in gated
        if not (held := _verdict_tokens(verdict)) & set(tokens)
        and (held & _UNDECIDED_TOKENS or verdict.past_plan is not None)
    ]
    return GateResult(
        fail_on=tokens, gated=tuple(gated), failures=tuple(failures), undecided=tuple(undecided), code_since=code_since
    )


__all__ = [
    "DEFAULT_FAIL_ON",
    "GATE_TOKENS",
    "GateOutcome",
    "GateResult",
    "GateToken",
    "gate_verdicts",
    "parse_fail_on",
]
