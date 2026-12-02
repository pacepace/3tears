"""
reading a typed yes or no.

a person often answers an approval or a yes/no question by typing. the rule is
strict on purpose: only yes-words gives yes, only no-words gives no, and both,
neither or anything else gives ``None`` -- ambiguous, so nothing changes and the
person is asked again. a reply that merely mentions "run" next to "don't" is
not an approval.
"""

from __future__ import annotations

from typing import Final

__all__ = [
    "read_yes_no",
]

#: words that say yes. a reply that carries one of these and no deny word reads as yes.
_APPROVE_WORDS: Final[frozenset[str]] = frozenset(
    {"approve", "approved", "yes", "y", "go", "ok", "okay", "confirm", "confirmed", "proceed", "run"}
)

#: words that say no. a reply that carries one of these and no approve word reads as no.
_DENY_WORDS: Final[frozenset[str]] = frozenset(
    {"deny", "denied", "no", "n", "stop", "cancel", "reject", "rejected", "abort"}
)

#: punctuation stripped from each word's ends before it is looked up.
_STRIP: Final[str] = ".,!?:;\"'()"


def read_yes_no(text: str) -> bool | None:
    """
    read typed words as yes, no, or neither.

    lowercases the text, splits it on whitespace, strips punctuation from each
    word's ends, and looks every word up in the approve words and
    the deny words.

    :param text: what the person typed
    :ptype text: str
    :return: ``True`` for only yes-words, ``False`` for only no-words, ``None`` for both or neither
    :rtype: bool | None
    """
    words = {word.strip(_STRIP) for word in text.lower().split()}
    says_yes = bool(words & _APPROVE_WORDS)
    says_no = bool(words & _DENY_WORDS)
    result: bool | None = None
    if says_yes != says_no:
        result = says_yes
    return result
