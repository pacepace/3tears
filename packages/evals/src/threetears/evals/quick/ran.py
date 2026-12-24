"""What an arm ran and what graded it, as far as the package can tell: what each run records of it, and what moved.

A comparison run again under its name reads the cases it ran as they ran (:mod:`threetears.evals.quick.continuation`),
which is right only while each arm is the version that answered them. So every run a comparison launches records, on its
own payload, what its arm was (:func:`record_of`):

- **a** :meth:`Model.prompt <threetears.evals.providers.Model.prompt>` **runner**: everything it sends, whole, since the
  package holds it (the template, the system message, the answer's schema, the model and its settings);
- **a** :class:`~threetears.evals.quick.logged.Log`: a digest of the outputs its cases were graded on;
- **a plain function**: a digest of each piece of its code (:mod:`threetears.evals.quick.source`): the function, each
  name it uses of its own file, and what it was built with, each as written; a piece whose source is not to be found is
  recorded as not read. That is less than all a function depends on, so a change found is a fact and none found is no
  promise.

What grades it is recorded alike: a judge's model by what it asks, and a function, or a tool the runner acts through, by
its code. A function that writes what a judge is shown is recorded apart (:func:`shown_record`), since an edit to it is
an edit to what the judge is asked.

**Only digests of what is written are recorded, never what a process holds**, so a key taken from the environment, a run
id or the hour a file was imported is neither an edit nor in the store.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping, Sequence
from typing import Any

from threetears.evals.quick.answer import Answer
from threetears.evals.quick.source import Loaded, asked_of, pieces_moved, pieces_of
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.logs import contain, get_logger
from threetears.evals.schema.models import EvalRun

log = get_logger(__name__)

#: Where a run carries what its arm ran and what graded it, on its ``host_payload``.
RAN_KEY = "ran"

#: How this version reads code, stated on what a run records. A record stating another, or none, was read by other rules,
#: so its pieces are held to nothing: it is not known whether that code changed (:func:`ran_of`).
_READ_AS = 2


def record_of(answerer: object, loaded: Loaded | None = None) -> dict[str, Any]:
    """What a run records of what answered or graded it: ``{"asked": ...}`` for a ``Model.prompt`` runner or a judge's
    ``Model``, else ``{"code": ...}``, ``None`` where its source cannot be read. ``loaded`` is what the process has loaded,
    where one run records several."""
    asked = asked_of(answerer)
    return {"code": _code_digests(answerer, loaded)} if asked is None else {"asked": asked}


def shown_record(function: object, loaded: Loaded | None = None) -> dict[str, Any]:
    """What a run records of a function that writes what a judge is shown (its ``case_material``): ``{"shown": ...}``, its
    code as :func:`record_of` reads a function's, ``None`` where its source cannot be read. Apart from a grader's code,
    since what a judge is shown decides its verdicts as its rubric does: an edit to it is another judge."""
    return {"shown": _code_digests(function, loaded)}


def log_record(outputs: Mapping[str, Sequence[Answer]], cases: Iterable[str], k: int) -> dict[str, Any]:
    """What a run records of a log's outputs: a digest of the ones its ``cases`` are graded on, the first ``k`` of
    each, so an output logged for a case added later moves nothing."""
    graded = {
        case: [[each.value, each.model, each.served_model, each.cost_usd] for each in outputs.get(case, ())[:k]]
        for case in cases
    }
    return {"logged": canonical_digest(graded)}


def ran_payload(ran: Mapping[str, Any]) -> dict[str, Any]:
    """What a run carries on its ``host_payload`` of what its arm ran and what graded it, under this module's key."""
    return {RAN_KEY: {**ran, "read_as": _READ_AS}}


def ran_of(run: EvalRun) -> Any:
    """What a stored run recorded of what it ran (:func:`ran_payload`); ``None`` for a run stored before runs did. Code
    read by another version's rules is given as not known, never compared: the same function reads otherwise under these,
    so a difference is no edit. What a prompt sends and what a log held are the same under every version."""
    return _as_read_now((run.host_payload or {}).get(RAN_KEY))


def _as_read_now(ran: Any) -> Any:
    """A run's record with the code another version's rules read given as not known (:func:`ran_of`)."""
    if not isinstance(ran, Mapping) or ran.get("read_as") == _READ_AS:
        return ran

    def unread(record: Mapping[str, Any]) -> dict[str, Any]:
        return {part: None if part in ("code", "shown") else held for part, held in record.items()}

    return {
        "runner": unread(ran["runner"]),
        "graded_by": {name: unread(record) for name, record in ran["graded_by"].items()},
        "read_as": ran.get("read_as"),
    }


def names_known(ran: Mapping[str, Any]) -> bool:
    """Whether a run's record names everything its answers came through as this version does, so that one missing from it
    was added since."""
    return ran.get("read_as") == _READ_AS


def _code_digests(function: object, loaded: Loaded | None) -> dict[str, str] | None:
    """A digest of each piece of ``function``'s code (:func:`~threetears.evals.quick.source.pieces_of`); ``None`` where its
    own source cannot be read, which is never a reason not to run it."""
    try:
        return pieces_of(function, loaded)
    except Exception as exc:
        contain(exc, log=log, what="reading a runner's or a grader's code failed; it is recorded as not known")
        return None


#: What each part of what a ``Model.prompt`` runner sends is called where it changed.
_ASKED_WORDS = {
    "template": "prompt",
    "system": "system message",
    "schema": "answer schema",
    "model": "model",
    "settings": "model settings",
}


def what_moved(then: Mapping[str, Any], now: Mapping[str, Any]) -> str | None:
    """What of a runner, or of a judge's model, moved between two records of it, in words, where the package holds what it
    is; ``None`` where nothing did, or where both are a function's code (:func:`pieces_moved`). What a judge is shown moved where the code
    that writes it did."""
    if then == now or ("code" in then and "code" in now):
        return None
    if "shown" in then and "shown" in now:
        known = then["shown"] is not None and now["shown"] is not None
        return "code" if known and pieces_moved(then["shown"], now["shown"]) else None
    if "asked" in then and "asked" in now:
        was, is_now = then["asked"], now["asked"]
        return listed([word for part, word in _ASKED_WORDS.items() if was.get(part) != is_now.get(part)] or ["prompt"])
    return "logged outputs" if "logged" in then and "logged" in now else "runner"


def listed(words: Sequence[str]) -> str:
    """``a``, ``a and b``, ``a, b and c``."""
    return words[0] if len(words) == 1 else f"{', '.join(words[:-1])} and {words[-1]}"


__all__ = [
    "listed",
    "log_record",
    "names_known",
    "ran_of",
    "ran_payload",
    "record_of",
    "shown_record",
    "what_moved",
]
