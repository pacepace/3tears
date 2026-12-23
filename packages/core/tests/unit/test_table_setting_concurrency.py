"""``register_table_setting``: a setting's check and its store are one step, so two racing declarations cannot both pass.

A process holds one value of a table's setting, and a second declaration of another value refuses: keys registered
under one value would let through, under the other, the reads that skip rows. Two threads declaring conflicting
values at once, each looking before either stored, would both pass that refusal. The look and the store are taken
together, so exactly one of them refuses and one value is kept.
"""

from __future__ import annotations

import threading
import time
from typing import Any

import pytest

from threetears.interfaces.keyed import keys
from threetears.interfaces.keyed.keys import declarations, register_table_setting, restore_declarations


def test_two_conflicting_declarations_at_once_refuse_exactly_once(monkeypatch: pytest.MonkeyPatch) -> None:
    """the look at the settings is slowed so that, were the look and the store apart, both threads would look at an
    empty registry before either stored."""
    looked = keys._settings_with  # noqa: SLF001

    def slow(*args: Any) -> Any:  # noqa: ANN401
        time.sleep(0.05)
        return looked(*args)

    monkeypatch.setattr(keys, "_settings_with", slow)
    before = declarations()
    start = threading.Barrier(2)
    refused: list[ValueError] = []

    def declare(value: bool) -> None:
        start.wait()
        try:
            register_table_setting("raced", "names_unique", value)
        except ValueError as error:
            refused.append(error)

    threads = [threading.Thread(target=declare, args=(value,)) for value in (True, False)]
    try:
        for thread in threads:
            thread.start()
        for thread in threads:
            thread.join(timeout=10)
        kept = [held for relation, name, held in declarations().settings if relation == (None, "raced")]
    finally:
        restore_declarations(before)

    assert len(refused) == 1, refused
    assert len(kept) == 1, kept
