"""the rules a TearsTool's hand-written JSON schema cannot say: which arguments a call may give together.

A JSON schema says which arguments a call must give (``required``); it has no plain way to say "at least one of
these", "never these two together" or "this one needs that one" that every provider accepts, so a tool whose body
refuses such a call tells the model the call is valid until the model sends it. A tool declares each such rule once,
as :attr:`~threetears.tool_contract.tool.TearsTool.argument_rules`: :meth:`TearsTool.run` refuses a call that breaks
one before the tool runs, naming the arguments to give, and :func:`with_argument_rules` writes each rule into the
description of every argument it names, which is what the model reads. No JSON-schema keyword is added, so no
provider is sent a schema of a different shape.

An argument counts as given when it is present and is not ``None``, a blank string, an empty list or an empty object:
a model sends ``""`` or ``[]`` for an argument it means to leave out, and every body these rules replace read it so.
"""

from __future__ import annotations

import copy
from collections.abc import Iterable, Mapping
from dataclasses import dataclass
from typing import Any, Literal

__all__ = [
    "ArgumentRule",
    "argument_given",
    "at_least_one_of",
    "needs",
    "never_together",
    "with_argument_rules",
]

#: what a rule asks of a call: one of its fields at least, at most one of them, or the second whenever the first
RuleKind = Literal["at_least_one", "never_together", "needs"]


def argument_given(value: object) -> bool:
    """whether a call gave an argument: present and not ``None``, a blank string, an empty list or an empty object.

    :param value: the argument's value, ``None`` when the call left it out
    :ptype value: object
    :return: whether it counts as given
    :rtype: bool
    """
    if value is None:
        return False
    if isinstance(value, str):
        return bool(value.strip())
    if isinstance(value, list | tuple | dict):
        return bool(value)
    return True


def _listed(fields: Iterable[str], last: str) -> str:
    """``a``, ``a and b``, ``a, b and c``: the fields as a sentence names them.

    :param fields: the field names
    :ptype fields: Iterable[str]
    :param last: the word before the last name (``and`` / ``or``)
    :ptype last: str
    :return: the names in a phrase
    :rtype: str
    """
    names = list(fields)
    return names[0] if len(names) == 1 else f"{', '.join(names[:-1])} {last} {names[-1]}"


@dataclass(frozen=True)
class ArgumentRule:
    """one rule over which arguments a call gives together; build it with the functions below.

    :ivar kind: ``at_least_one`` (give one of ``fields`` or more), ``never_together`` (give at most one of
        ``fields``) or ``needs`` (give the rest of ``fields`` whenever the first is given)
    :ivar fields: the arguments the rule is over, at least two, as the schema names them
    """

    kind: RuleKind
    fields: tuple[str, ...]

    def __post_init__(self) -> None:
        """refuse a rule over fewer than two distinct fields: it says nothing a schema could not.

        :raises ValueError: when ``fields`` names fewer than two distinct arguments
        """
        if len(set(self.fields)) < 2 or len(set(self.fields)) != len(self.fields):
            raise ValueError(f"an argument rule is over two or more distinct arguments, not {self.fields!r}")

    @property
    def sentence(self) -> str:
        """the rule as the description of each argument it names says it.

        :return: one sentence
        :rtype: str
        """
        if self.kind == "at_least_one":
            return f"Give at least one of {_listed(self.fields, 'and')}."
        if self.kind == "never_together":
            if len(self.fields) == 2:
                return f"Give {self.fields[0]} or {self.fields[1]}, never both."
            return f"Give at most one of {_listed(self.fields, 'and')}."
        return f"Give {_listed(self.fields[1:], 'and')} with {self.fields[0]}."

    def described_on(self) -> tuple[str, ...]:
        """the arguments whose description carries :attr:`sentence`: every field, or for ``needs`` the first.

        :return: the field names
        :rtype: tuple[str, ...]
        """
        return self.fields[:1] if self.kind == "needs" else self.fields

    def refusal(self, arguments: Mapping[str, Any]) -> str | None:
        """what is wrong with a call under this rule, or ``None`` when the call keeps it.

        :param arguments: the call's arguments
        :ptype arguments: Mapping[str, Any]
        :return: what the call gave and what to give instead, or ``None``
        :rtype: str | None
        """
        given = [field for field in self.fields if argument_given(arguments.get(field))]
        if self.kind == "at_least_one" and not given:
            return f"none of {_listed(self.fields, 'or')} was given. {self.sentence}"
        if self.kind == "never_together" and len(given) > 1:
            return f"{_listed(given, 'and')} were given together. {self.sentence}"
        if self.kind == "needs" and self.fields[0] in given:
            missing = [field for field in self.fields[1:] if field not in given]
            if missing:
                return f"{self.fields[0]} was given without {_listed(missing, 'or')}. {self.sentence}"
        return None


def at_least_one_of(*fields: str) -> ArgumentRule:
    """a call gives one of ``fields`` or more.

    :param fields: the arguments, two or more
    :ptype fields: str
    :return: the rule
    :rtype: ArgumentRule
    """
    return ArgumentRule("at_least_one", fields)


def never_together(*fields: str) -> ArgumentRule:
    """a call gives at most one of ``fields``.

    :param fields: the arguments, two or more
    :ptype fields: str
    :return: the rule
    :rtype: ArgumentRule
    """
    return ArgumentRule("never_together", fields)


def needs(field: str, *others: str) -> ArgumentRule:
    """a call that gives ``field`` gives every one of ``others`` too.

    :param field: the argument that needs the others
    :ptype field: str
    :param others: the arguments it needs, one or more
    :ptype others: str
    :return: the rule
    :rtype: ArgumentRule
    """
    return ArgumentRule("needs", (field, *others))


def with_argument_rules(input_schema: Mapping[str, Any], rules: Iterable[ArgumentRule]) -> dict[str, Any]:
    """``input_schema`` with each rule's sentence ending the description of every argument it is described on.

    The schema is copied, never changed. A description that already carries the sentence is left as it is, so
    applying the rules twice changes nothing.

    :param input_schema: a tool's JSON schema for its arguments
    :ptype input_schema: Mapping[str, Any]
    :param rules: the tool's argument rules
    :ptype rules: Iterable[ArgumentRule]
    :return: the schema the model is shown
    :rtype: dict[str, Any]
    :raises ValueError: when a rule names an argument the schema does not declare
    """
    schema = copy.deepcopy(dict(input_schema))
    properties: dict[str, Any] = schema.get("properties") or {}
    for rule in rules:
        unknown = [field for field in rule.fields if field not in properties]
        if unknown:
            raise ValueError(f"the rule {rule.sentence!r} names {unknown}, which the schema does not declare")
        for field in rule.described_on():
            described = str(properties[field].get("description") or "").rstrip()
            if rule.sentence not in described:
                properties[field]["description"] = f"{described} {rule.sentence}".strip()
    return schema
