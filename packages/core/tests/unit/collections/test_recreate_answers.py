"""the writer's answer to an ask, read once into its typed outcome (``recreate_answers.recreate_answer``)."""

from __future__ import annotations

import pytest
from threetears.core.collections.recreate_answers import RecreateAnswer, RecreateOutcome, recreate_answer


@pytest.mark.parametrize(
    ("text", "read"),
    [
        ("present", RecreateAnswer(RecreateOutcome.PRESENT)),
        ("no_writer", RecreateAnswer(RecreateOutcome.NO_WRITER)),
        (
            "recovering: rebuilding from L3: 1 of 2 tables read",
            RecreateAnswer(RecreateOutcome.RECOVERING, "rebuilding from L3: 1 of 2 tables read"),
        ),
        ("rebuilding from L3: 1 of 2", RecreateAnswer(RecreateOutcome.UNRECOGNISED, "rebuilding from L3: 1 of 2")),
        ("unrecognised: anything", RecreateAnswer(RecreateOutcome.UNRECOGNISED, "unrecognised: anything")),
        ("", RecreateAnswer(RecreateOutcome.UNRECOGNISED, "")),
    ],
)
def test_an_answer_is_read_once_into_its_outcome_and_its_detail(text: str, read: RecreateAnswer) -> None:
    """Flips if an answer's word is not read into its typed outcome with what follows it kept as the detail, or if a
    word this version does not know is read as another word's outcome rather than ``unrecognised`` with its text
    whole."""
    assert recreate_answer(text) == read
