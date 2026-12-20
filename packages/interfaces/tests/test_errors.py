"""An error that crosses a process boundary as itself (:mod:`threetears.interfaces.errors`)."""

from __future__ import annotations

import pickle

from threetears.interfaces.errors import PicklesWhole, sendable_error


class _Refused(PicklesWhole, ValueError):
    def __init__(self, table: str, why: str) -> None:
        super().__init__(f"{table}: refused, {why}")
        self.table = table
        self.why = why


class _Unrebuildable(ValueError):
    def __init__(self, table: str, why: str) -> None:
        super().__init__(f"{table}: refused, {why}")


def test_an_error_that_pickles_whole_is_rebuilt_with_its_type_text_and_attributes() -> None:
    """Flips if the rebuild calls ``__init__`` with the message (it takes two facts) or drops an attribute."""
    rebuilt = pickle.loads(pickle.dumps(_Refused("facts", "misshapen")))
    assert type(rebuilt) is _Refused
    assert (str(rebuilt), rebuilt.args) == ("facts: refused, misshapen", ("facts: refused, misshapen",))
    assert (rebuilt.table, rebuilt.why) == ("facts", "misshapen")


def test_an_error_that_round_trips_is_sent_as_itself() -> None:
    error = _Refused("facts", "misshapen")
    assert sendable_error(error) is error
    plain = KeyError("k")
    assert sendable_error(plain) is plain


def test_an_error_that_pickles_but_cannot_be_rebuilt_is_sent_as_its_text() -> None:
    """Flips if only the pickling is checked: this one pickles, and fails where it is rebuilt."""
    sent = sendable_error(_Unrebuildable("facts", "misshapen"))
    assert type(sent) is RuntimeError
    assert str(sent) == "_Unrebuildable: facts: refused, misshapen"
