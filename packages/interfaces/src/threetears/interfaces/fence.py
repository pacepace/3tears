"""A fence around text somebody else wrote, where it is put in front of a model.

Both tags carry the nonce, and a fence's tag inside the text is disarmed: planted text cannot close its own fence, whether or
not it guesses the nonce. What the fence means is said beside it, in words that fit where it is used:
``threetears.langgraph.fence`` has the rule for material a model is to reason about, and the messaging connector the words for
what another agent asks.
"""

from __future__ import annotations

import hashlib
import re
import secrets
from collections.abc import Iterable

__all__ = ["fence", "mint_nonce", "nonce_for", "planted_tags"]


def mint_nonce() -> str:
    """a random fence tag; one per turn, or per block a turn does not assemble.

    :return: sixteen hex characters
    :rtype: str
    """
    return secrets.token_hex(8)


def nonce_for(text: str) -> str:
    """a fence tag derived from the material, the same every time it is rendered.

    :param text: the material the fence will carry
    :ptype text: str
    :return: sixteen hex characters
    :rtype: str
    """
    return hashlib.sha256(text.encode()).hexdigest()[:16]


def _tags(names: Iterable[str]) -> re.Pattern[str]:
    """an opening or closing tag of any of some names, however it is spaced or cased.

    :param names: the names
    :ptype names: Iterable[str]
    :return: the pattern
    :rtype: re.Pattern[str]
    """
    return re.compile(rf"<(\s*/?\s*(?:{'|'.join(map(re.escape, names))}))", re.IGNORECASE)


def planted_tags(text: str, *, tag: str, also: Iterable[str] = ()) -> int:
    """how many tags a text holds that :func:`fence` would disarm: somebody may be trying to end the fence early.

    :param text: the material
    :ptype text: str
    :param tag: the fence's tag
    :ptype tag: str
    :param also: more tags that are disarmed
    :ptype also: Iterable[str]
    :return: how many
    :rtype: int
    """
    return len(_tags((tag, *also)).findall(text))


def fence(nonce: str, text: str, *, tag: str, also: Iterable[str] = ()) -> str:
    """wrap one piece of material in a fence.

    :param nonce: what both tags carry
    :ptype nonce: str
    :param text: the material
    :ptype text: str
    :param tag: the fence's tag
    :ptype tag: str
    :param also: more tags the material may not hold, as those of the frame around the fence
    :ptype also: Iterable[str]
    :return: the fenced text, any such tag inside it disarmed
    :rtype: str
    """
    inert = _tags((tag, *also)).sub(r"&lt;\1", text)
    return f"<{tag} nonce={nonce}>\n{inert}\n</{tag} nonce={nonce}>"
