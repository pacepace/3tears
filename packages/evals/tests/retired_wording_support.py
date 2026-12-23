"""The undecided wordings this package's own text no longer uses, for the tests that hold its words, skill and exemplars.

Each says less than a luck figure does, and a reader takes most of them for "the same". The pattern is English and reads
only text this package writes: a document a model wrote is never matched against it, since a host writes in its own
language and how a sentence is worded is the editor's to judge.
"""

from __future__ import annotations

import re
from typing import Final

__all__ = ["RETIRED_UNDECIDED"]

RETIRED_UNDECIDED: Final = re.compile(
    r"(?:cannot|can['’]t|could not|couldn['’]t) (?:be )?t(?:ell|old)\b(?:[^.;:]{0,120}?\s)?apart\b"
    r"|\bnot (?:be )?told apart\b|\bnone is told apart\b|\b(?:not|nothing) separated\b|\bseparated from zero\b",
    re.IGNORECASE,
)
