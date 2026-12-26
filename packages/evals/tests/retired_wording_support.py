"""The wordings and the rules this package's own text no longer states, for the tests that hold its words, skill,
exemplars and guides.

:data:`RETIRED_UNDECIDED` is how an undecided reading was once said. Each says less than a luck figure does, and a reader takes most of them for "the same". The pattern is English and reads
only text this package writes: a document a model wrote is never matched against it, since a host writes in its own
language and how a sentence is worded is the editor's to judge.

:data:`RETIRED_RULES` is what "better" and "worse" once meant (the owner replaced it on 2026-12-24): one correction per
candidate, gains apart from drops, by the test a floor is read with, and a late criterion that costs nothing. With it go
the words a gap's strength was said in, and the level a heading stated, which the owner replaced on 2026-12-25: a gap that
is called is "shown", "likely" stands beside "not shown", and a range of changes is headed by its name. A guide or an
instruction that still says so tells a reader what the code no longer does.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["RETIRED_RULES", "RETIRED_UNDECIDED"]

RETIRED_UNDECIDED: Final = re.compile(
    r"(?:cannot|can['’]t|could not|couldn['’]t) (?:be )?t(?:ell|old)\b(?:[^.;:]{0,120}?\s)?apart\b"
    r"|\bnot (?:be )?told apart\b|\bnone is told apart\b|\b(?:not|nothing) separated\b|\bseparated from zero\b",
    re.IGNORECASE,
)

#: Each retired rule by the words its sentence cannot do without, matched in text whose lines are joined.
RETIRED_RULES: Final[tuple[str, ...]] = (
    # What was corrected together: each candidate on its own, its gains apart from its drops.
    r"\bno correction across (?:candidates|arms)\b|\bnot corrected across arms\b",
    r"\bone (?:error rate|(?:holm )?family) per candidate\b|\bholm runs again per candidate\b",
    r"\bcandidate's aspects are one holm family\b",
    r"\bgains and (?:its )?drops,? (?:apart|are each)\b|\bshown wrongly at most 2\.5%",
    # Which test called a gap: the one a floor is read by, on one interval.
    r"\bstricter test (?:calls no difference|makes no call|has not decided|call it)\b",
    r"\bon the same bounded interval\b|\binterval every rate contrast reads\b",
    r"\bbefore it is shown worse\b",
    r"\bsize is for the stricter test\b",
    # What a luck figure was: one comparison's own, beside a verdict that could disagree with it.
    r"\bper comparison and uncorrected\b|\bnot the engine's verdict\b",
    r"\bzero exactly when the luck is under 10%",
    r"\bnothing was tested, so every comparison is a lead\b",
    # What an interval's heading stated, and what a criterion named late cost.
    r"\bwhat (?:a|the|its) (?:family's )?intervals hold at together\b|\bstates the joint guarantee\b",
    r"\bdisclosed, not demoted\b|\bnever demoted\b",
    # Which readings the trials the setup lost were bounded on.
    r"\baspect page's contrasts (?:do not|read the trials)\b",
    # How strongly a gap was said: three bands of luck, a tag for each, and a verdict with no word for what it rests on.
    r"\bunder 1% is clear\b|\b1(?:%? to |–)10% (?:is )?likely\b",
    r"\((?:clear|likely)\)",
    r"\b(?:is|as) clearly (?:better|worse)\b|\ba likely difference\b",
    r"`(?:\w+: )?v2 (?:better|worse) than v1\b",
    # What a heading stated of its intervals.
    r"\bheading states the level (?:its intervals are|each interval is) read at\b",
    # What decides where no question is asked: each aspect's pass rate, and not nothing.
    r"\b(?:every (?:reading|finding)|everything here) is (?:a lead|\[?exploratory)\b",
    # What page one says with no control: a pair of versions can be shown better, and no line beside it takes that back.
    r"\brerun has to confirm\b",
)
