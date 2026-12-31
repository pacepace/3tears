"""Example cards: what the failures look like, a card per example the query selects.

The cards are the examples the query selects (:func:`~threetears.evals.analysis.report.rows.query_rows`: the arms,
strata and aspect it keeps, the first ``limit``, in the input's order), so the cards are the ones the section's
headline speaks of. Each card's meta line holds the trial and the case (mono, as ids a reader can look up), the
aspect by its reader name where the input holds more than one (so a block over two aspects' failures says which each
is), the stratum or task by its reader name, the arm as its chip, the failure class as a pill where the example names one, and
the repeat; then the case's input and what it expected, where the example carries them; then the judge's reason, or
code's line saying none was recorded; then the excerpt.

An input is what the case asked, in its own words. The world state a host wrote into it
(:func:`~threetears.evals.analysis.asked.asked_parts`) is named by its parts, never printed.
"""

from __future__ import annotations

import json
import re
from typing import Final, NamedTuple

from threetears.evals.analysis.asked import asked_parts
from threetears.evals.analysis.report.charts import (
    ExampleCard,
    ExampleField,
    ExampleMetaArm,
    ExampleMetaStatus,
    ExampleMetaText,
    ExamplesChart,
)
from threetears.evals.analysis.report.parts.charting import ChartContext, Drawn, KindResolver, chart_block
from threetears.evals.analysis.report.parts.words import (
    EXPECTED_TERM,
    INPUT_TERM,
    NO_REASON,
    REPEAT_TEMPLATE,
    WORLD_STATE_TERM,
)
from threetears.evals.analysis.report_input import Example
from threetears.evals.analysis.style import humanize

__all__ = ["RESOLVERS"]

#: The most fields one input or expectation gives a card: the few that say what the case was.
_FIELDS_SHOWN = 4

#: The longest a field's value reads before it is cut at a word.
_VALUE_CHARS = 80

#: The mark a cut value ends on.
_CUT = "…"

#: How deep a JSON value is read: past it a value says nothing a card has room for, and reads as the mark of a cut.
_DEPTH_READ = 8

#: What stands between JSON's tokens.
_BLANK = " \t\r\n"

#: What of a number may be left behind where a cut ended it: ``59.…`` reads as 59 and may be 59.9139.
_NUMBER_MARKS = "0123456789+-.eE" + _CUT

#: Half of a character written as two escapes, which a cut can leave alone and no page can print.
_LONE_SURROGATE = re.compile("[\ud800-\udfff]")

#: The longest escape a cut can end inside: ``\\u201`` is five characters of six.
_ESCAPE_CUT = 5

#: JSON's words, any of which a cut can end inside.
_LITERALS = ("true", "false", "null", "NaN", "Infinity", "-Infinity")

#: Read where no JSON value stands.
_NOTHING: Final = object()

#: A string may hold a line break as written, which a host's text does.
_DECODER = json.JSONDecoder(strict=False)


def _elided(text: str) -> str:
    """A value cut at a word where it runs past :data:`_VALUE_CHARS`, the cut marked."""
    text = " ".join(text.split())
    if len(text) <= _VALUE_CHARS:
        return text
    cut = text[:_VALUE_CHARS].rsplit(" ", 1)[0] or text[:_VALUE_CHARS]
    return cut.rstrip(" ,;:") + _CUT


def _said(value: object) -> str:
    """A JSON value as a reader says it: a scalar as it is, a list as its items, an object as its pairs."""
    if isinstance(value, str):
        # A string holding JSON (a payload stored as text) reads as what it holds.
        opened = _opened(value)
        if opened is None or opened.after or not opened.value:
            return _LONE_SURROGATE.sub("", value)
        return _said(opened.value)
    if value is None:
        return ""
    if isinstance(value, bool):
        return "yes" if value else "no"
    if isinstance(value, list):
        return ", ".join(said for item in value if (said := _said(item)))
    if isinstance(value, dict):
        return "; ".join(
            f"{humanize('dimension', str(key))} {said}" for key, item in value.items() if (said := _said(item))
        )
    return str(value)


def _past(text: str, at: int, marks: str) -> int:
    """The first place from ``at`` that holds none of ``marks``."""
    while at < len(text) and text[at] in marks:
        at += 1
    return at


def _partial(text: str) -> str:
    """A JSON string the text ends inside, from after its quote: as far as it reads, its cut marked."""
    kept = text.rstrip(_BLANK + _CUT)
    for dropped in range(min(_ESCAPE_CUT, len(kept)) + 1):
        try:
            said, _ = _DECODER.raw_decode(f'"{kept[: len(kept) - dropped]}"')
        except json.JSONDecodeError:
            # NOSILENT: the cut ended inside an escape; one character less may read.
            continue
        return f"{said}{_CUT}"
    return kept + _CUT


def _scalar(text: str, at: int) -> tuple[object, int, bool]:
    """The JSON string, number or word at ``at``, where reading stopped, and whether it is whole. The text is an excerpt
    cut where the snapshot was frozen, so its last value may be partial: a string is kept as far as it goes, and a cut
    number or word is no value (``16…`` may be 165000)."""
    try:
        value, end = _DECODER.raw_decode(text, at)
    except json.JSONDecodeError:
        # NOSILENT: a value cut short is what an excerpt ends on; what of it reads is returned as not whole.
        if text[at : at + 1] == '"':
            return _partial(text[at + 1 :]), len(text), False
        left = text[at:].rstrip(_CUT)
        return _NOTHING, len(text) if any(word.startswith(left) for word in _LITERALS) else at, False
    if isinstance(value, int | float) and not isinstance(value, bool) and not text[end:].strip(_NUMBER_MARKS):
        return _NOTHING, len(text), False
    return value, end, True


def _read(text: str, at: int, depth: int = 0) -> tuple[object, int, bool]:
    """The JSON value at ``at`` as far as it reads, where reading stopped, and whether it is whole: an object or a list
    cut short, at any depth, is what it held up to the cut."""
    at = _past(text, at, _BLANK)
    opens = text[at : at + 1]
    if opens not in ("{", "["):
        return _scalar(text, at)
    if depth == _DEPTH_READ:
        try:
            _, end = _DECODER.raw_decode(text, at)
        except json.JSONDecodeError:
            # NOSILENT: cut short this deep, so nothing after it reads either.
            return _NOTHING, at, False
        return _CUT, end, True
    pairs: dict[str, object] = {}
    items: list[object] = []
    held: object = pairs if opens == "{" else items
    at += 1
    while True:
        at = _past(text, at, _BLANK + ",")
        if text[at : at + 1] == ("}" if opens == "{" else "]"):
            return held, at + 1, True
        key: object = ""
        if opens == "{":
            key, at, whole = _scalar(text, at)
            at = _past(text, at, _BLANK)
            if not whole or not isinstance(key, str) or text[at : at + 1] != ":":
                return held, at, False
            at += 1
        value, at, whole = _read(text, at, depth + 1)
        if value is not _NOTHING:
            if opens == "{":
                pairs[str(key)] = value
            else:
                items.append(value)
        if not whole:
            return held, at, False


class _Opened(NamedTuple):
    """A text that opens on JSON: the object or list as far as it reads, the text after it, and whether it is whole."""

    value: dict[str, object] | list[object]
    after: str
    whole: bool


def _opened(text: str) -> _Opened | None:
    """A text that opens on a JSON object or list, whole or cut short; None for any other, prose that only looks like
    one included (``{customer} asked for a refund``, ``[1] as the note says``)."""
    text = text.strip()
    if not text.startswith(("{", "[")):
        return None
    value, at, whole = _read(text, 0)
    after = text[at:].strip(_BLANK + _CUT)
    if isinstance(value, list):
        return _Opened(value, "", whole) if value and not after else None
    if not isinstance(value, dict) or not (value or whole):
        return None
    # What follows an object that stopped reading part-way is more of it, never the case's own words.
    return _Opened(value, text[at:].strip() if whole and after else "", whole)


def _readable_fields(term: str, text: str) -> list[ExampleField]:
    """What a case gave or expected, as fields a reader reads. A text that opens on a JSON object (a world, a payload),
    whole or cut short where the snapshot was frozen, is what follows it, then its key and value pairs: the first few
    with something to say, each key by its reader name and each long value cut at a word, never the JSON itself. A list
    is one field of its items; any other text is one field, as it is. A text that opens on ``{`` and yields no pair
    (prose, ``{customer} asked for a refund``) is that one field too, so an input never vanishes from its card; only an
    object that reads whole and says nothing (``{}``) gives none.

    :param term: The field's term, ``Input`` or ``Expected``, which a pair's key follows.
    :param text: The case's input or expectation, as the example carries it.
    :return: The fields; none for a text with nothing to say.
    """
    if not text.strip():
        return []
    opened = _opened(text)
    if opened is None:
        return [ExampleField(term=term, text=text)]
    if isinstance(opened.value, list):
        return [ExampleField(term=term, text=_elided(_said(opened.value)) or text)]
    fields = [ExampleField(term=term, text=opened.after)] if opened.after else []
    held = [(key, _elided(said)) for key, value in opened.value.items() if (said := _said(value).strip())]
    fields += [
        ExampleField(term=f"{term} · {humanize('dimension', key)}", text=said) for key, said in held[:_FIELDS_SHOWN]
    ]
    return fields if fields or opened.whole else [ExampleField(term=term, text=text)]


def _input_fields(text: str) -> list[ExampleField]:
    """What a case asked, as fields in its own order: its words, part by part (a part under a heading by its name, a
    heading with nothing under it as the words it is), and the world state it came with, named by its parts and never
    printed. An input with no state, or that is whole and nothing else, reads as any text does
    (:func:`_readable_fields`)."""
    parts = asked_parts(text)
    if not any(part.state for part in parts):
        return _readable_fields(INPUT_TERM, text)
    # A case that is JSON under headings and nothing else asked in it, so its fields are what there is to read. Cut
    # short, it may have asked in words the cut took, so its state is named and never passed off as the question.
    asked_in_json = all(part.state and not part.cut for part in parts)
    fields: list[ExampleField] = []
    named: list[str] = []
    for part, after in zip(parts, [*parts[1:], None], strict=True):
        said = part.body.strip()
        if part.state:
            # A part that reads as no field comes back as it is.
            read = [
                field
                for field in _readable_fields(f"{INPUT_TERM} · {part.name}", said if asked_in_json else "")
                if field.text != said
            ]
            fields += read
            if not read:
                named.append(part.name)
            if named and (after is None or not after.state):
                fields.append(ExampleField(term=WORLD_STATE_TERM, text=", ".join(named)))
                named = []
        elif said:
            fields += _readable_fields(f"{INPUT_TERM} · {part.name}" if part.name else INPUT_TERM, said)
        elif part.name:
            fields.append(ExampleField(term=INPUT_TERM, text=part.name))
    return fields


def _place(context: ChartContext, stratum: str, aspect: str | None) -> str:
    """A stratum's or task's reader name, whichever the example's id names; a stratum on the example's aspect."""
    if any(held.id == stratum for held in context.report_input.strata):
        return context.look.reader("stratum", stratum, aspect=aspect)
    if any(held.id == stratum for held in context.report_input.tasks):
        return context.look.reader("task", stratum)
    return humanize("dimension", stratum)


def _card(context: ChartContext, example: Example) -> ExampleCard:
    meta: list[ExampleMetaText | ExampleMetaStatus | ExampleMetaArm] = []
    meta += [ExampleMetaText(text=one, mono=True) for one in (example.trial, example.case) if one]
    if example.aspect and len(context.report_input.aspects) > 1:
        meta.append(ExampleMetaText(text=context.look.reader("aspect", example.aspect)))
    if example.stratum:
        meta.append(ExampleMetaText(text=_place(context, example.stratum, example.aspect)))
    if example.arm is not None and example.arm in context.look.arms:
        look = context.look.arm(example.arm)
        meta.append(ExampleMetaArm(tag=look.tag, label=look.name, color=look.token))
    elif example.arm is not None:
        meta.append(ExampleMetaText(text=example.arm))
    if example.outcome:
        meta.append(ExampleMetaStatus(status="bad", label=humanize("dimension", example.outcome)))
    if example.repeat is not None:
        meta.append(ExampleMetaText(text=REPEAT_TEMPLATE.format(repeat=example.repeat)))
    fields = _input_fields(example.input) if example.input else []
    fields += _readable_fields(EXPECTED_TERM, example.expected) if example.expected else []
    return ExampleCard(
        meta=meta or None,
        fields=fields or None,
        reason=example.reason or NO_REASON,
        excerpt=example.excerpt or None,
    )


def _examples(context: ChartContext) -> Drawn:
    if context.query.source != "examples":
        raise context.refuse("example cards draw examples")
    examples = [row.item for row in context.rows() if isinstance(row.item, Example)]
    if not examples:
        raise context.refuse("it selects no example to draw")
    return Drawn(chart_block(context, ExamplesChart(cards=[_card(context, example) for example in examples])))


#: The kinds this module resolves.
RESOLVERS: dict[str, KindResolver] = {"examples": _examples}
