"""
reading a typed yes or no.

a person often answers an approval or a yes/no question by typing. the rule is
strict on purpose: a reply made only of yes-words gives yes, one made only of
no-words gives no, and anything else gives ``None`` -- unclear, so nothing
changes and the person is asked again. politeness around them ("go ahead,
please") is allowed; any other word is not, because it may turn the meaning
round ("don't run it") or set a condition ("yes, if the tests pass").
"""

from __future__ import annotations

import re
from typing import Final

__all__ = [
    "read_yes_no",
]

#: words that say yes.
_APPROVE_WORDS: Final[frozenset[str]] = frozenset(
    {"approve", "approved", "yes", "y", "go", "ok", "okay", "confirm", "confirmed", "proceed", "run"}
)

#: words that say no.
_DENY_WORDS: Final[frozenset[str]] = frozenset(
    {"deny", "denied", "no", "nope", "n", "stop", "cancel", "reject", "rejected", "abort"}
)

#: words that change nothing beside a yes or a no. none may deny, doubt or set a condition.
_FILLER_WORDS: Final[frozenset[str]] = frozenset(
    {"please", "thanks", "ahead", "and", "do", "it", "this", "that", "now"}
)

#: phrases that change nothing either, and whose words alone could ("run it after that", "you run it").
_FILLER_PHRASES: Final[re.Pattern[str]] = re.compile(r"\bthank you\b|\bafter all\W*$")

#: punctuation stripped from each word's ends before it is looked up.
_STRIP: Final[str] = ".,!?:;\"'()"


def read_yes_no(text: str) -> bool | None:
    """
    read typed words as yes, no, or neither.

    every word has to be a yes-word or a no-word, or one that changes nothing beside them. a question is neither.

    :param text: what the person typed
    :ptype text: str
    :return: ``True`` for only yes-words, ``False`` for only no-words, ``None`` for anything else
    :rtype: bool | None
    """
    said = _FILLER_PHRASES.sub(" ", text.lower())
    words = {word.strip(_STRIP) for word in said.split()} - _FILLER_WORDS - {""}
    result: bool | None = None
    if words and "?" not in text:
        if words <= _APPROVE_WORDS:
            result = True
        elif words <= _DENY_WORDS:
            result = False
    return result
