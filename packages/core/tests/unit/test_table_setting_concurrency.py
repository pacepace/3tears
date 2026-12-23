"""``register_table_setting``: a setting's check and its store are one step, so racing declarations cannot both pass.

A process holds one value of a table's setting, and a second declaration of another value refuses: keys registered
under one value would let through, under the other, the reads that skip rows. Threads declaring conflicting values at
once, each looking before another stored, would all pass that refusal. The look and the store are taken together, so
exactly one of them keeps its value and every other one refuses. Every writer of the keys takes the same lock, so a
table's keys registered beside a setting's keys are never stored over.
"""

from __future__ import annotations

import sys
import threading

from threetears.interfaces.keyed.keys import (
    TableKey,
    declarations,
    register_table_keys,
    register_table_setting,
    restore_declarations,
)

#: threads declaring at once, each a value of its own, so every pair of them conflicts
_THREADS = 8

#: settings of another table declared before the race. WHY: the look at the settings reads every one held, so with
#: these it runs long enough for the interpreter to hand over between one thread's look and its store; with none
#: held the look is a few microseconds and a lock-free store all but never loses a declaration
_FILLER = 2000

#: rounds of the race, the declarations put back between them. WHY 200: with the look and the store apart (the lock
#: removed), 192 of 200 rounds let more than one declaration pass at ``_FILLER`` 2000, and 32 of 200 at 1000
#: (measured 2026-12-23), so even at the lower rate 200 rounds miss it with odds below one in ten to the fifteenth
_ROUNDS = 200

#: the interpreter's thread switch interval during the race (seconds): tiny, so a thread hands over the interpreter
#: inside the look, which the default 5 ms all but never does
_SWITCH_INTERVAL = 1e-6


def _race(table: str) -> tuple[list[int], list[int], list[object]]:
    """``_THREADS`` threads, released together, each declaring ``table``'s setting with its own value.

    :param table: the table they declare
    :ptype table: str
    :return: the values whose declarations passed, those refused, and the values the table is declared with after
    :rtype: tuple[list[int], list[int], list[object]]
    """
    start = threading.Barrier(_THREADS)
    passed: list[int] = []
    refused: list[int] = []

    def declare(value: int) -> None:
        start.wait()
        try:
            register_table_setting(table, "names_unique", value)
        except ValueError:
            refused.append(value)
        else:
            passed.append(value)

    threads = [threading.Thread(target=declare, args=(value,)) for value in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    kept = [
        held for relation, name, held in declarations().settings if relation == (None, table) and name == "names_unique"
    ]
    return passed, refused, kept


def test_conflicting_declarations_at_once_keep_one_value_and_refuse_every_other() -> None:
    """every round keeps exactly one value, the one whose declaration passed, and refuses all the others."""
    before = declarations()
    interval = sys.getswitchinterval()
    rounds: list[tuple[list[int], list[int], list[object]]] = []
    try:
        for number in range(_FILLER):
            register_table_setting("filler", f"setting_{number}", True)
        filled = declarations()
        sys.setswitchinterval(_SWITCH_INTERVAL)
        for _ in range(_ROUNDS):
            rounds.append(_race("raced"))
            restore_declarations(filled)
    finally:
        sys.setswitchinterval(interval)
        restore_declarations(before)

    wrong = [
        (number, passed, refused, kept)
        for number, (passed, refused, kept) in enumerate(rounds)
        if len(passed) != 1 or len(refused) != _THREADS - 1 or kept != passed
    ]
    assert not wrong, f"{len(wrong)} of {_ROUNDS} rounds kept more than one declaration: {wrong[:5]}"


#: keys registered before the keys race, so each writer's read of the keys runs long enough to be handed over inside
_KEY_FILLER = 2000


def _keys_race(round_number: int) -> set[tuple[str, str]]:
    """``_THREADS`` threads released together, half registering a table's keys, half a setting with its keys.

    :param round_number: the round, which names its tables
    :ptype round_number: int
    :return: the (table, column) of every key the threads registered that is not held after
    :rtype: set[tuple[str, str]]
    """
    start = threading.Barrier(_THREADS)
    asked = {(f"keys_{round_number}_{n}", f"c{n}") for n in range(_THREADS)}

    def register(number: int) -> None:
        table, column = f"keys_{round_number}_{number}", f"c{number}"
        start.wait()
        if number % 2:
            register_table_keys(table, (TableKey((column,)),))
        else:
            register_table_setting(table, "names_unique", True, (TableKey((column,)),))

    threads = [threading.Thread(target=register, args=(number,)) for number in range(_THREADS)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join(timeout=10)
    held = {(relation[1], key.columns[0]) for relation, key in declarations().keys}
    return asked - held


def test_keys_and_a_setting_s_keys_registered_at_once_are_all_kept() -> None:
    """Flips if one writer of the keys reads them before another stored and stores over it: every key of every
    round is held after, whichever function registered it."""
    before = declarations()
    interval = sys.getswitchinterval()
    lost: list[set[tuple[str, str]]] = []
    try:
        register_table_keys("key_filler", (TableKey((f"filler_{n}",)) for n in range(_KEY_FILLER)))
        sys.setswitchinterval(_SWITCH_INTERVAL)
        for number in range(_ROUNDS):
            missing = _keys_race(number)
            if missing:
                lost.append(missing)
    finally:
        sys.setswitchinterval(interval)
        restore_declarations(before)
    assert not lost, f"{len(lost)} of {_ROUNDS} rounds lost keys: {lost[:5]}"
