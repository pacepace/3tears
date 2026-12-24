"""Which refusal a call answers, in what order and how often, and which of its answers a served request proved.

One decision for both seams: :func:`~threetears.interfaces.negotiation.negotiate`, over a client's settings, and
:class:`~threetears.interfaces.negotiation.BodyNegotiation`, over a whole request body. Each keeps only its own test of
whether the refused request carried the setting (a settings field, or a body that changes when the refusal is taught);
everything else is here, so a change to the order or the caps reaches every client at once:

* at most :data:`MAX_RESENDS` resends per call, and each setting answered once;
* a router's "no endpoint" under enforcement answered temperature first, keeping enforcement, and when the next one
  comes, the temperature put back and enforcement dropped, for that call alone;
* a second refusal of a reasoning effort read as the parameter, so a call never walks the effort ladder;
* an effort word refused without naming the word read as the word the request carried;
* a temperature refused while the request reasoned read as a refusal beside reasoning only.
"""

from __future__ import annotations

from dataclasses import dataclass, replace
from typing import Final

from threetears.interfaces.negotiation.refusals import SettingRefusal

__all__ = ["MAX_RESENDS", "Answering", "Carried"]

#: The most times one call is resent for a refused setting. A refused send is not billed, so a call's price ceiling
#: is one request's, but it is not free in time: each refused send can take as long as the caller's own timeout for
#: one request before it is refused, so one call can take up to ``MAX_RESENDS + 1`` request timeouts. The bound holds
#: because a call that reaches it still keeps what its resends proved: a model refusing more settings than one call
#: answers is sent right within ``ceil(settings / MAX_RESENDS)`` calls, and a time ceiling stays the caller's to hold.
MAX_RESENDS: Final = 4

#: The refusals of a reasoning effort: at most two are answered in one call, the second always as the parameter.
_EFFORT_REFUSALS: Final = frozenset({"effort_word", "effort"})


@dataclass(frozen=True, slots=True, kw_only=True)
class Carried:
    """What the refused request carried, as far as the decision needs it.

    :ivar enforced: Whether it was enforced (a strict reply format, or a router's ``require_parameters``).
    :ivar temperature: Whether it carried a temperature.
    :ivar reasons: Whether it asked the model to reason.
    :ivar effort_word: The effort word it carried, or ``None``.
    """

    enforced: bool
    temperature: bool
    reasons: bool
    effort_word: str | None


@dataclass(frozen=True, slots=True)
class Answering:
    """One call's answered refusals, in the order met, and the temperature it dropped on a guess, if it did.

    :ivar refusals: The refusals answered that still stand.
    :ivar guess: A temperature dropped for a router's "no endpoint", which the next such answer puts back.
    :ivar resends: How many times the call was resent.
    """

    refusals: tuple[SettingRefusal, ...] = ()
    guess: SettingRefusal | None = None
    resends: int = 0

    def answer(self, read: SettingRefusal | None, carried: Carried) -> tuple[SettingRefusal, Answering] | None:
        """The refusal to answer ``read`` as, and the call's state once it is answered; ``None`` to raise.

        The caller still checks that the request carried the setting and that answering it changes what is sent,
        and keeps the new state only then.

        :param read: What the reader made of the failure.
        :ptype read: SettingRefusal | None
        :param carried: What the refused request carried.
        :ptype carried: Carried
        :return: The refusal and the state after it, or ``None``.
        :rtype: tuple[SettingRefusal, Answering] | None
        """
        if read is None or self.resends >= MAX_RESENDS:
            return None
        refusals = list(self.refusals)
        guess = self.guess
        answer = read
        if read.setting == "enforcement":
            if not carried.enforced:
                return None
            if carried.temperature and not any(done.setting == "temperature" for done in refusals):
                answer = SettingRefusal("temperature", read.message)
            elif guess is not None:
                # Dropping the temperature alone did not place the request: it was not the temperature. Put it back.
                refusals = [done for done in refusals if done is not guess]
                guess = None
        if answer.setting == "effort_word":
            if any(done.setting in _EFFORT_REFUSALS for done in refusals):
                answer = SettingRefusal("effort", answer.message)
            elif answer.word is None:
                answer = replace(answer, word=carried.effort_word)
        if answer.setting == "temperature" and carried.reasons:
            answer = replace(answer, beside_reasoning=True)
        if any(_same(done, answer) for done in refusals):
            return None
        if read.setting == "enforcement" and answer.setting == "temperature":
            guess = answer
        return answer, Answering(tuple([*refusals, answer]), guess, self.resends + 1)

    def proved_before(self, read: SettingRefusal | None) -> tuple[SettingRefusal, ...]:
        """What the call proved before a refusal it does not answer: :meth:`proved`, when ``read`` is a refusal of a
        setting the call has not answered (the provider moved past every one answered); nothing when the reader
        recognised nothing, or when the provider refused an answered setting again (the first reading was wrong).

        :param read: What the reader made of the failure that ends the call.
        :ptype read: SettingRefusal | None
        :return: The refusals to learn.
        :rtype: tuple[SettingRefusal, ...]
        """
        if read is None or any(
            (done.setting, done.parameter) == (read.setting, read.parameter) for done in self.refusals
        ):
            return ()
        return self.proved()

    def proved(self) -> tuple[SettingRefusal, ...]:
        """What a served request proved: every refusal answered but enforcement, and a temperature dropped on a guess
        only when the request without it alone was the one served.

        :return: The refusals to learn.
        :rtype: tuple[SettingRefusal, ...]
        """
        last = self.refusals[-1] if self.refusals else None
        return tuple(
            refusal
            for refusal in self.refusals
            if refusal.setting != "enforcement" and (refusal is not self.guess or refusal is last)
        )


def _same(done: SettingRefusal, refusal: SettingRefusal) -> bool:
    """Whether ``refusal`` is of a setting the call already answered: the same setting, and for a word or a parameter,
    that one. A temperature refused beside reasoning and one refused without it are two settings."""
    return (done.setting, done.word, done.beside_reasoning, done.parameter) == (
        refusal.setting,
        refusal.word,
        refusal.beside_reasoning,
        refusal.parameter,
    )
