"""What a page says of an aspect's A/A check: an arm set up twice, read against its first set-up as a check of the test
setup (:mod:`threetears.evals.analysis.aa_check`).

One owner for the words, so the first screen's line, an aspect's own methods line and the campaign's Test setup row
state one result alike. The check is stated whatever it came to: an A/A that is ``met`` says the setup was shown level,
and every other result says it was not, which is what the first screen carries.

Each check names a reading (``measure:cost``, ``judged:tone``, ``trial:passed``), the arms it speaks for
(``covers_arms``) and its result with the reason a result is not decided. Checks of one result, reason and coordinate
that speak for the same arms are one sentence, naming their readings.
"""

from __future__ import annotations

from collections.abc import Callable, Sequence
from typing import Final

from threetears.evals.analysis.bundle.schema import AnalysisContextBundle
from threetears.evals.analysis.checks import Check
from threetears.evals.analysis.style import judged_name, measure_name_of

__all__ = ["aa_checks_of", "aa_opens", "aa_replayed", "aa_sentences", "aa_separated"]

#: What a result that decides nothing came to, by its reason: the cause, said as what the page tells the reader.
_NOT_READ: Final[dict[str | None, str]] = {
    None: "an arm set up twice neither separated from itself nor read level with it, so the setup is not shown level",
    "too_few": "too few cases to read an arm set up twice against itself, so the setup is not shown level",
    "identity_unrecorded": "a side of the pair left what it ran on unrecorded, so the two are not matched and the "
    "setup is not shown level",
    "replayed": "both set-ups replayed a recording, so there was no setup to check",
}


def aa_separated(check: Check) -> bool:
    """Whether the check separated: an arm set up twice read differently from itself."""
    return check.result == "not_met" and check.reason == "identical_arms_separated"


def aa_checks_of(bundle: AnalysisContextBundle) -> list[Check]:
    """The aspect's A/A checks: its checks of the rig, the one filter every surface reads them through."""
    return [check for check in bundle.checks if check.against == "identical_arms"]


def aa_replayed(check: Check) -> bool:
    """Whether the check could not be made because both set-ups replayed a recording."""
    return check.state is not None and check.state.reason == "replayed"


def aa_opens(bundle: AnalysisContextBundle) -> bool:
    """Whether any of the aspect's A/A checks is anything but ``met``: what the first screen carries.

    :param bundle: The aspect's evidence.
    :return: True where at least one did not show the setup level.
    """
    return any(check.result != "met" for check in aa_checks_of(bundle))


def _reading(bundle: AnalysisContextBundle, reading: str | None) -> str | None:
    """A check's reading as the page names it; None for a check that read none."""
    if reading is None:
        return None
    kind, _, name = reading.partition(":")
    if kind == "judged":
        return judged_name(name)
    if kind == "trial":
        return "pass rate"
    return measure_name_of(bundle, name)


def _listed(items: Sequence[str]) -> str:
    return items[0] if len(items) == 1 else f"{', '.join(items[:-1])} and {items[-1]}"


def _says(check: Check) -> str:
    """What one check's result is, in the page's words."""
    if check.result == "met":
        return "an arm set up twice read level with itself, so the setup is shown level"
    if aa_separated(check):
        return "an arm set up twice read differently from itself, so the setup alone moves the reading"
    if check.reason == "not_recorded":
        if check.reading is None:
            return "the arm set up twice has no first set-up to be read against, so there is nothing to compare"
        return "it was launched in another launch group than the arm set up twice, so the check does not speak for it"
    if check.reason == "split":
        return "the arm's first set-ups ran under a rig that differs in more than the replicate, so they are not read"
    if check.reason == "identity_unrecorded" and check.coordinate is not None:
        return f"{_NOT_READ['identity_unrecorded']} (on {check.coordinate.replace('_', ' ')})"
    if aa_replayed(check):
        return _NOT_READ["replayed"]
    return _NOT_READ.get(check.reason, _NOT_READ[None])


def aa_sentences(bundle: AnalysisContextBundle, arm: Callable[[str], str], *, aspect: str | None = None) -> list[str]:
    """An aspect's A/A check in full, one sentence per result: what it came to, on which readings, for which arms.

    :param bundle: The aspect's evidence, whose checks of the rig are stated.
    :param arm: Names an arm by its variant key.
    :return: The sentences, ``met`` ones first, then the separated, then the rest; none where no arm was set up twice.
    """
    # Checks that read alike (one thing said, for the same arms) are one sentence naming their readings.
    groups: dict[tuple[str, tuple[str, ...]], tuple[Check, list[str]]] = {}
    for check in aa_checks_of(bundle):
        _, readings = groups.setdefault((_says(check), tuple(check.covers_arms)), (check, []))
        if (reading := _reading(bundle, check.reading)) is not None and reading not in readings:
            readings.append(reading)
    ordered = sorted(groups.values(), key=lambda held: (held[0].result != "met", not aa_separated(held[0])))
    said: list[str] = []
    for check, readings in ordered:
        on = f" on {_listed(readings)}" if readings else ""
        arms = [arm(variant) for variant in check.covers_arms]
        covering = f" It covers {_listed(arms)}." if arms else ""
        said.append(f"The A/A check{on}: {_says(check)}.{covering}")
    return said
