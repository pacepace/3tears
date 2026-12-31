"""What a report says of the runs that did not finish: one line on what is missing because of them, and the rest in Method.

A reader deciding something needs to know that evidence is missing and how much, never a run's id or its record's words.
So the line above the headline counts the runs and the results they left out, and Method lists each run with why it
ended. Where nothing is missing, a run that stopped after its last result changes nothing a reader relies on: there is
then no line above the headline, and Method says so. What the pipeline withholds because of them is its own rule
(:mod:`~threetears.evals.analysis.completeness`), which this changes nothing of.
"""

from __future__ import annotations

from collections import Counter

from threetears.evals.analysis.report.doc_page.words import (
    NOTHING_MISSING,
    RESULTS_MISSING,
    RESULTS_UNKNOWN,
    RUN_ENDED,
    RUNS_ENDED,
    RUNS_LISTED,
    RUNS_REMEDY,
)
from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.analysis.report.keys.names import arms_shown
from threetears.evals.analysis.report.parts.appendix_words import listed
from threetears.evals.analysis.report.parts.look import PageLook
from threetears.evals.analysis.report.words import label_case
from threetears.evals.analysis.report_input import ReportInput, StoppedRuns
from threetears.evals.analysis.run_ending import runs_ended

__all__ = ["stopped_method", "stopped_said"]


def _sentence(held: StoppedRuns, look: PageLook, forms: PageForms, *, several: bool) -> str:
    """What stopped an aspect's runs and what is missing: ``Four top-up runs stopped at their cost cap; one result of
    120 is missing.``"""
    on = f"{look.reader('aspect', held.aspect).lower()} " if several else ""
    ended = [
        (RUN_ENDED if count == 1 else RUNS_ENDED).format(
            count=forms.count_in_words(count), on=on if place == 0 else "", how=runs_ended(status, one=count == 1)
        )
        for place, (status, count) in enumerate(Counter(run.status for run in held.runs).items())
    ]
    if held.planned is None or held.missing is None:
        left = RESULTS_UNKNOWN
    elif not held.missing:
        left = NOTHING_MISSING.format(planned=forms.count(held.planned).text)
    else:
        left = RESULTS_MISSING["one" if held.missing == 1 else "many"].format(
            missing=forms.count_in_words(held.missing), planned=forms.count(held.planned).text
        )
    return f"{label_case(listed(ended))}; {left}."


def stopped_said(report_input: ReportInput, look: PageLook, forms: PageForms) -> str:
    """The line above the headline: what stopped and what is missing because of it, an aspect a sentence.

    :param report_input: The report input the document was written from.
    :param look: The page's look, whose reader names it uses.
    :param forms: The page's forms.
    :return: The line; empty where every run finished, or nothing is missing. An input built before the runs were counted
        says what it holds, a sentence a run.
    """
    held, several = report_input.caveats.stopped, len(report_input.aspects) > 1
    if not held:
        return arms_shown(" ".join(report_input.caveats.unfinished), report_input)
    return " ".join(_sentence(one, look, forms, several=several) for one in held if one.missing != 0)


def stopped_method(report_input: ReportInput, look: PageLook, forms: PageForms) -> str:
    """What Method says of the same runs: each by its id and why it ended, and what to do where results are missing.

    :param report_input: The report input the document was written from.
    :param look: The page's look.
    :param forms: The page's forms.
    :return: The entry's text; empty where no run stopped short, or the input does not count them.
    """
    said: list[str] = []
    for held in report_input.caveats.stopped:
        said.append(_sentence(held, look, forms, several=len(report_input.aspects) > 1))
        runs = [
            f"{run.run} ({(run.ended_because or runs_ended(run.status, one=True)).rstrip('.')})" for run in held.runs
        ]
        said.append(RUNS_LISTED.format(runs="; ".join(runs)))
    if any(held.missing != 0 for held in report_input.caveats.stopped):
        said.append(RUNS_REMEDY)
    return " ".join(said)
