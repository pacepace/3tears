"""The evidence core's shape is pinned: a core shape cannot change without a minor or a major, as the change is.

``schema/versioning.py`` promises that a core document of this build's major is read, a newer minor of it included,
and that the core ships no upgrader: a core major is a baseline reset. This holds the first promise from both ends: every core type's validation JSON schema
is pinned to a digest under the major and minor recorded here, so a shape change without a version goes red here; and
a frozen corpus of stored core documents, one directory per core major, must keep reading under the current build,
which also catches a validator tightening the JSON schema cannot show (the goal grammar, an ``AfterValidator``).

**When this goes red**, one of these happened:

- **A core shape moved and the version did not.** Any change to a core type's shape is a version, an added
  optional field included. If it is additive only (a new optional field with a default, a new optional
  sub-object, a new member of an open vocabulary, a new doc type) it is a **minor**: bump ``CORE_SCHEMA_MINOR``
  with a ledger line ending in ``MINOR_ADDITIVITY_SENTENCE``, and re-pin the digests and the minor here. Nothing
  else is a minor: anything else is a **major**, which for the core is a baseline reset with no upgrader. Bump
  ``CORE_SCHEMA_VERSION`` and ``CORE_BASELINE_VERSION`` together with a ledger line above them, reset
  ``CORE_SCHEMA_MINOR`` to 0, replace ``tests/fixtures/core_documents/v{N}/`` with ``v{N+1}/`` (a reset refuses and
  deletes every older core document, so no build reads the old corpus), re-pin the digests and the version here, and
  pin the new fixtures (``regenerate_core_fixtures.py``, below). Its release notes tell a host to delete its core
  documents before deploying (``EvalStorage.reset_core``).
- **The version moved and the pins did not.** Re-pin every digest under the new major or minor, even where a
  shape held, so this file states what it was checked under.
- **The version moved and the ledger has no entry for it.** Write the ledger line (a minor's carrying the
  additivity sentence), and for a major move the baseline with it.
- **A frozen fixture stopped reading.** The current build no longer reads a document an older build
  stored at this major. A validator tightened, which is a major (a baseline reset). Never edit the fixture: its
  digest is pinned so it cannot be.
- **A frozen fixture's digest moved.** Someone edited a stored document of the past. Restore it.
- **The core's membership moved.** A type became core or stopped being core; that is a decision about
  what is kept, recorded in ``CORE_DOC_TYPES`` and here together. The eight types people author left the core
  for the durable space at ``.26`` (``tests/test_durable_schema_pins.py``), and their ``.25`` fixtures moved with
  them, unedited, to ``tests/fixtures/durable_documents/v15/``. The campaign followed at durable v16:
  its v15 fixture moved out of this released corpus the same way, unedited, its digest with it. A move is the one
  change a released corpus takes: the file leaves with its bytes, and no other frozen file is touched.

The v15 corpus shipped: v0.93.0 and v0.94.0 hold it, so a store those releases wrote holds v15 documents, and it is
frozen. (The v14 corpus it replaced was the pre-release baseline of ``.21`` to ``.24``, dropped with no upgrader when
``.25`` reset the baseline, since no release reads a pre-release store.) **A released version's corpus is never
regenerated**: it is what an old store holds, and rewriting it would make the test that reads it vouch for the current
build instead of for the stored past. So an additive change (a minor) writes no fixture: bump the minor, re-pin the
digests and ``PINNED_CORE_SCHEMA_MINOR`` here by hand (:func:`core_shape_digest` computes each), and the frozen
corpus must still read. Only a major rebuilds the fixtures, and a major deletes every stored core document of the old
version.

**Regenerating the current corpus** (after a major, or for a version no release shipped) is one command, from the
repo root, which writes
``tests/fixtures/core_documents/v{CORE_SCHEMA_VERSION}/`` from :func:`~packages.evals.tests.stored_models.stored_sample`
and re-pins ``CORE_SHAPE_DIGESTS`` and ``FIXTURE_DIGESTS`` below (it leaves ``PINNED_CORE_SCHEMA_VERSION`` and
``PINNED_CORE_SCHEMA_MINOR`` to the author)::

    uv run python packages/evals/scripts/regenerate_core_fixtures.py

It refuses when a ``v<N>`` directory newer than the current version exists, or when the newest final release's tree
already holds the current version's directory (that corpus shipped), and on an unchanged tree it changes nothing.
"""

from __future__ import annotations

import hashlib
import inspect
import json
import re
from pathlib import Path
from typing import Any

import pytest

from packages.evals.tests.schema_pin_support import keeps, minor_entries, minors_missing_the_sentence
from packages.evals.tests.stored_models import doc_type_of, stored_models
from threetears.evals.schema import versioning
from threetears.evals.schema.base import CoreDocumentModel, EvalBaseModel
from threetears.evals.schema.hashing import canonical_digest
from threetears.evals.schema.versioning import (
    CORE_ADDRESSING_FIELDS,
    CORE_BASELINE_VERSION,
    CORE_DOC_TYPES,
    CORE_SCHEMA_MINOR,
    CORE_SCHEMA_VERSION,
    CORE_VERSION_SPACE,
    MINOR_ADDITIVITY_SENTENCE,
)

#: The ``CORE_SCHEMA_VERSION`` every digest below was taken under.
PINNED_CORE_SCHEMA_VERSION = 15

#: The ``CORE_SCHEMA_MINOR`` every digest below was taken under.
PINNED_CORE_SCHEMA_MINOR = 44

#: Each core type's validation JSON schema, normalised (:func:`core_shape_digest`), by ``doc_type``.
CORE_SHAPE_DIGESTS: dict[str, str] = {
    # Re-taken at 15.44, which lets a run say the most one judge phase asked its cap to hold
    # (``EvalRun.largest_judging_hold_usd``), after 15.43 let a cell's claims say whether anything could check them for truth
    # (``ClaimGrade.truth_sourced``, ``ClaimTally.truth_sourced``), after 15.42 let a run say whether its results are priced (``EvalRun.results_priced``), after 15.41
    # let a claim say a cut left it unchecked (``GradedClaim.web_cut``), after 15.40 let a
    # claim tally say why its undetermined claims are undetermined
    # (``ClaimTally.undetermined_causes``) and the criterion's own skipped nominations
    # (``ClaimJudgeCounts.web_skipped_criterion``), after 15.39 let a claim's grade say a criterion nominated it for the web
    # check (``GradedClaim.nominated_by`` ``criterion``), 15.38 let a cell's claim evidence carry what its unit
    # dimensions' judge must know beside the case material (``ClaimEvidence.unit_material``), 15.37 recorded what
    # each unit-scoped rubric dimension's judge left on each unit (``EvalResult.unit_scores``), 15.36 let an
    # out-of-run ledger row be a search
    # (``OutOfRunSpend.provider_unit``) and 15.35 recorded how a cell's web budget reached its units
    # (``ClaimTally.web_units``); every type's ``schema_minor`` default moved with each. (At 15.34 a sweep's arm gained
    # ``SweepArmArguments.replicate``.)
    "eval_action_job": "952bc90bc3d8bfb22c00655d6e385d0cab085eab92c51f6beeea5e174f0a2316",
    "eval_analysis_attempt": "f5a8ba3eebb9485cd506752644c6a1be99aae0512585eeab97ec189127c1486f",
    "eval_generation_slot": "241cbd19299b64f6b8caa87d8bc8e0c82e9211e13fddc8682c64ed6ae7a20fd5",
    "eval_judge_temperature_check": "c4a399acd1d8842fdc5ef9f516209af0427945f3ba9774c3690d54d7cf663757",
    "eval_launch": "1d31dfe5796ff79dcbda3e11edbc928e415529376718166f59edd3e705fa6d05",
    "eval_out_of_run_spend": "cb94e48b873daf250e531bdf3539fb5026aa8cc881d0b98cb331602fbab75e1b",
    "eval_regrade_guard": "ad70255007e3153a3aae330307fb747c2c0d1cf0b11b5ac7dc0d1cb68126eae7",
    "eval_result": "73278a47ec180f8396bf8cdd72d44b62e32dc1ba137529cfeb0efe51ffcf8212",
    "eval_run": "ff870886012243a0fc325de4de6c005d6a702eb5f0a7a9067cb8d7f30c4a9efe",
    "eval_schedule_fire": "4068c8344dc20a333e820e51fdace1b901d0f0febe7545808bd828c19bf6ba33",
    "eval_second_judge_pass": "1a6f008161a06a7d3b2f71a7b94357a8580df3744af0f347190328993c9769c8",
    "eval_sweep": "1f3f43503aaef3012509ac72b87296b824f30e0d73988519743ac91d8af902ca",
    "eval_trace": "af5b066430a35881347010bd072406611546fa3fc6159e59939d941828d6e01c",
}

#: The fields the store addresses each core type by, pinned: a step may never touch one, so the set moving
#: is a decision about the store, never a side effect.
PINNED_ADDRESSING_FIELDS: dict[str, frozenset[str]] = {
    "eval_run": frozenset(
        {
            "id",
            "doc_type",
            "schema_version",
            "scope_id",
            "status",
            "archived",
            "created_at",
            "cancel_requested_at",
            "cancel_request_reason",
        }
    ),
    "eval_result": frozenset({"id", "doc_type", "schema_version", "scope_id", "eval_run_id", "test_case_id", "model"}),
    "eval_trace": frozenset(
        {
            "id",
            "doc_type",
            "schema_version",
            "scope_id",
            "result_id",
            "eval_run_id",
            "judge_evidence",
            "judged_artifact",
            "claim_evidence",
            "schema_minor",
        }
    ),
    "eval_out_of_run_spend": frozenset(
        {"id", "doc_type", "schema_version", "scope_id", "purpose", "launch_group_id", "template_id", "created_at"}
    ),
    "eval_sweep": frozenset(
        {"id", "doc_type", "schema_version", "scope_id", "cancel_requested_at", "cancel_request_reason"}
    ),
    "eval_generation_slot": frozenset({"id", "doc_type", "schema_version", "scope_id", "campaign_id", "attempt_id"}),
    "eval_regrade_guard": frozenset({"id", "doc_type", "schema_version", "scope_id", "result_id", "holding"}),
    **{
        job_record: frozenset(
            {"id", "doc_type", "schema_version", "scope_id", "cancel_requested_at", "cancel_request_reason"}
        )
        for job_record in ("eval_launch", "eval_second_judge_pass", "eval_judge_temperature_check", "eval_action_job")
    },
    "eval_analysis_attempt": frozenset(
        {
            "id",
            "doc_type",
            "schema_version",
            "scope_id",
            "campaign_id",
            "created_at",
            "cancel_requested_at",
            "cancel_request_reason",
        }
    ),
    "eval_schedule_fire": frozenset(
        {"id", "doc_type", "schema_version", "scope_id", "schedule_id", "state", "day", "due_at"}
    ),
}

#: The frozen corpus: one directory per core version, one stored document per core type.
FIXTURES = Path(__file__).resolve().parent / "fixtures" / "core_documents"

#: A core type that did not exist before some version, by the version it was first stored at: no store holds one
#: from before it, so its frozen corpus starts there. A type that existed and joined the core later is not here —
#: an older store holds it, and its corpus starts at the baseline.
FIRST_STORED_AT: dict[str, int] = {}

#: Each frozen fixture's sha256, so a stored document of the past is never edited.
FIXTURE_DIGESTS: dict[str, str] = {
    "v15/eval_action_job.json": "e60d422e3e3abb8566b70a4aba8045d9edd6db7c59fd2e59195decefa085600a",
    "v15/eval_analysis_attempt.json": "7224e64e5ac9834fe48a1d01b06b14d8385697e166e09e080eabc0a86e6b218c",
    "v15/eval_generation_slot.json": "8247c1c6d36cc4e0194b10c9fec78e3136915d498f0c3954b94716c6f514eb6e",
    "v15/eval_judge_temperature_check.json": "8a10da2dd4533731e201eb4f72a651e0b82b849e97edb4f709e809abe5975563",
    "v15/eval_launch.json": "e747653cad60721d6990e48625b511f4ec35ae532828364fa1ff635e3e148c70",
    "v15/eval_out_of_run_spend.json": "824e42313cdc4e5cc75cf3b5cf03215b42dd69be441c6471023d90b4ac5f94ef",
    # A result's re-grade guard as core 15.30 first stores one: held, its lease a minute from when it was taken.
    "v15/eval_regrade_guard.json": "632e1019d47873c6b260467d1bd26405366bdbda20c3fd09fb7046f8c6eb3f6e",
    "v15/eval_result.json": "667b8ceb1b0971c5a1550bedc2b16c0be976ba96e66ed63bcd3f3dd81ddbff15",
    "v15/eval_run.json": "3d9e6cebeb61e9915790c39553b2f84b5c0377445a61d54e1da43f31b4c7064d",
    # A schedule's slot as core 15.25 first stores one: a daily slot whose launch completed, handed on.
    "v15/eval_schedule_fire.json": "6a2ced73429e4734fd4a16fbb4c9665895378eec8471e1217068e57df21c7965",
    "v15/eval_second_judge_pass.json": "9109dc2d7ba6af78d70e159d4905fc9cb6b1272309bdaa7e7969d74e1f769ca6",
    "v15/eval_sweep.json": "bdc1dbb6e5149fe179b54e87de9707f1d84017aef01610c3d2619290b35dea92",
    "v15/eval_trace.json": "3ae2ac356dbf61a3c651713e95cf04a795c8479a028fc52f3a82ed7d74cb5927",
}

#: Keys whose dict values are maps of names to schemas, not schema nodes: their own keys are field or
#: definition names (a field named ``title`` must survive), and each value is a schema node.
_NAMED_SCHEMAS = frozenset({"properties", "$defs", "definitions", "patternProperties", "dependentSchemas"})

#: Keys whose values are data, not schema nodes, kept exactly as written.
_DATA = frozenset({"default", "const", "enum"})

#: Annotations a schema node carries for a reader, which change no document's validity.
_ANNOTATIONS = frozenset({"description", "title", "examples"})


def _normalised(node: Any) -> Any:
    """``node`` with the reader annotations dropped at schema-node level, and nothing else touched."""
    if isinstance(node, list):
        return [_normalised(item) for item in node]
    if not isinstance(node, dict):
        return node
    kept: dict[str, Any] = {}
    for key, value in node.items():
        if key in _ANNOTATIONS:
            continue
        if key in _NAMED_SCHEMAS and isinstance(value, dict):
            kept[key] = {name: _normalised(schema) for name, schema in value.items()}
        elif key in _DATA:
            kept[key] = value
        else:
            kept[key] = _normalised(value)
    return kept


def core_shape_digest(model: type[EvalBaseModel]) -> str:
    """The digest of a core type's validation JSON schema, without descriptions, titles or examples.

    :param model: A core stored model.
    :ptype model: type[EvalBaseModel]
    :return: A sha256 hex digest; it moves when what the model accepts moves, and not when its prose does.
    :rtype: str
    """
    return canonical_digest(_normalised(model.model_json_schema(mode="validation")))


def _core_models() -> dict[str, type[EvalBaseModel]]:
    """The stored models read in the core's version space: the core base, less the durable types on it."""
    return {
        doc_type_of(model): model
        for model in stored_models()
        if issubclass(model, CoreDocumentModel) and model.version_space is CORE_VERSION_SPACE
    }


def _fixture_files() -> list[Path]:
    return sorted(FIXTURES.glob("v*/*.json"))


# --- the shape -------------------------------------------------------------------------------------


def test_the_pins_were_taken_under_this_build_s_core_version() -> None:
    assert PINNED_CORE_SCHEMA_VERSION == CORE_SCHEMA_VERSION, (
        "CORE_SCHEMA_VERSION moved: re-pin every digest under the new version (see the module docstring)"
    )


def test_the_pins_were_taken_under_this_build_s_core_minor() -> None:
    assert PINNED_CORE_SCHEMA_MINOR == CORE_SCHEMA_MINOR, (
        "CORE_SCHEMA_MINOR moved: re-pin every digest under the new minor (see the module docstring)"
    )


@pytest.mark.parametrize("doc_type", sorted(CORE_SHAPE_DIGESTS))
def test_each_core_shape_matches_its_pin(doc_type: str) -> None:
    """A core type that accepts something new, or refuses something it read, is a bump."""
    model = _core_models()[doc_type]
    assert core_shape_digest(model) == CORE_SHAPE_DIGESTS[doc_type], (
        f"{model.__name__} ({doc_type}) changed shape under core v{CORE_SCHEMA_VERSION}.{CORE_SCHEMA_MINOR}. A core "
        "shape change is a minor (additive only) or a major (with an upgrader), an added optional field included; see "
        "this module's docstring"
    )


def test_an_added_optional_field_moves_a_pin() -> None:
    """The case the pin exists for: an OPTIONAL field joining a core type is a shape change (a minor), and is seen."""
    from pydantic import create_model

    run = _core_models()["eval_run"]
    grown = create_model("EvalRun", __base__=run, added_note=(str | None, None))

    assert core_shape_digest(run) == CORE_SHAPE_DIGESTS["eval_run"]
    assert core_shape_digest(grown) != CORE_SHAPE_DIGESTS["eval_run"]


def test_the_digest_ignores_prose_and_keeps_names() -> None:
    """Descriptions do not move a pin; a field literally named ``title`` and every default do."""
    schema = {
        "title": "M",
        "description": "prose",
        "properties": {"title": {"type": "string", "description": "a field named title"}, "n": {"default": 1}},
    }
    assert _normalised(schema) == {"properties": {"title": {"type": "string"}, "n": {"default": 1}}}


def test_the_core_is_exactly_the_core_models() -> None:
    """Every stored model on the core base is in CORE_DOC_TYPES, and every core type is on the core base."""
    assert set(_core_models()) == CORE_DOC_TYPES
    assert set(CORE_SHAPE_DIGESTS) == CORE_DOC_TYPES


def test_the_addressing_fields_are_pinned_and_are_fields() -> None:
    assert dict(CORE_ADDRESSING_FIELDS) == PINNED_ADDRESSING_FIELDS
    for doc_type, model in _core_models().items():
        missing = CORE_ADDRESSING_FIELDS[doc_type] - set(model.model_fields)
        assert not missing, f"{model.__name__} has no field {sorted(missing)} the store addresses it by"


# --- the version and its chain ---------------------------------------------------------------------

#: A ledger entry, as the comment block above ``CORE_SCHEMA_VERSION`` writes one: ``#: - **v8** — …``.
_LEDGER_ENTRY = re.compile(r"^#: - \*\*v(\d+)\*\*", re.MULTILINE)


def test_the_core_reads_only_its_own_major_and_every_major_has_a_ledger_entry() -> None:
    """The core ships no upgrader: a core major is a baseline reset, so the baseline is the major, explained."""
    source = inspect.getsource(versioning)
    ledger = source[source.index("CORE_BASELINE_VERSION: Final") : source.index("CORE_SCHEMA_VERSION: int =")]
    assert CORE_BASELINE_VERSION == CORE_SCHEMA_VERSION
    assert CORE_VERSION_SPACE.upgraders == ()
    assert CORE_SCHEMA_VERSION in {int(version) for version in _LEDGER_ENTRY.findall(ledger)}


def test_every_core_minor_has_a_ledger_entry_carrying_the_additivity_sentence() -> None:
    """Every minor of this major is explained, and each one asserts in words that an older build reads it right."""
    source = inspect.getsource(versioning)
    ledger = source[source.index("CORE_SCHEMA_VERSION: int =") : source.index("CORE_SCHEMA_MINOR: int =")]

    assert (CORE_SCHEMA_VERSION, 0) in minor_entries(ledger)
    assert not minors_missing_the_sentence(ledger, CORE_SCHEMA_VERSION, CORE_SCHEMA_MINOR)


def test_a_minor_entry_without_the_additivity_sentence_is_named() -> None:
    """The rule above, on a made-up ledger, so it is seen firing while the real one has no minor past the first."""
    words = MINOR_ADDITIVITY_SENTENCE.split(" ")
    ledger = (
        "#: - **v14.0** — the baseline minor.\n"
        f"#: - **v14.1** — a run's optional note. {' '.join(words[:6])}\n"
        f"#:   {' '.join(words[6:])}\n"
        "#: - **v14.2** — a result's optional tag.\n"
    )

    assert minors_missing_the_sentence(ledger, 14, 2) == [2]
    assert minors_missing_the_sentence(ledger, 14, 3) == [2, 3]


# --- the frozen corpus -----------------------------------------------------------------------------


def test_every_core_version_has_a_whole_frozen_corpus() -> None:
    """One stored document per core type, for every version from the baseline (or from the version a type was
    first stored at): what an old store holds."""
    assert all(
        doc_type in CORE_DOC_TYPES and CORE_BASELINE_VERSION < version <= CORE_SCHEMA_VERSION
        for doc_type, version in FIRST_STORED_AT.items()
    )
    for version in range(CORE_BASELINE_VERSION, CORE_SCHEMA_VERSION + 1):
        held = {path.stem for path in (FIXTURES / f"v{version}").glob("*.json")}
        stored_then = {doc_type for doc_type in CORE_DOC_TYPES if FIRST_STORED_AT.get(doc_type, 0) <= version}
        assert held == stored_then, f"v{version}'s frozen corpus holds {sorted(held)}"


def test_no_frozen_fixture_was_edited() -> None:
    found = {
        path.relative_to(FIXTURES).as_posix(): hashlib.sha256(path.read_bytes()).hexdigest()
        for path in _fixture_files()
    }
    assert found == FIXTURE_DIGESTS, "a stored document of the past was edited, added or removed; restore it"


@pytest.mark.parametrize("path", _fixture_files(), ids=lambda path: path.relative_to(FIXTURES).as_posix())
def test_every_frozen_core_document_reads_under_this_build(path: Path) -> None:
    """A core document any earlier build stored still reads, at the current version."""
    document = json.loads(path.read_text(encoding="utf-8"))
    model = _core_models()[document["doc_type"]]

    read = model.from_dict(document)

    assert read.schema_version == CORE_SCHEMA_VERSION  # type: ignore[attr-defined]
    if document["schema_version"] != CORE_SCHEMA_VERSION:
        return
    written = read.to_dict()
    if document.get("schema_minor", 0) == CORE_SCHEMA_MINOR:
        assert written == document, "a document at the current version reads back whole"
        return
    # An older minor of this major: the write stamps this build's minor and adds each later minor's fields at their
    # defaults, and keeps every value the document stored, at every depth.
    assert written["schema_minor"] == CORE_SCHEMA_MINOR
    assert keeps({k: v for k, v in document.items() if k != "schema_minor"}, written), (
        "a document at an older minor of the current major reads back with every stored value"
    )


@pytest.mark.parametrize("path", _fixture_files(), ids=lambda path: path.relative_to(FIXTURES).as_posix())
def test_a_frozen_document_written_before_its_optional_fields_still_reads(path: Path) -> None:
    """A document stored before an optional field existed lacks the key; it reads, with the field's default."""
    document = json.loads(path.read_text(encoding="utf-8"))
    model = _core_models()[document["doc_type"]]
    optional = {name for name, field in model.model_fields.items() if not field.is_required()}
    addressed = CORE_ADDRESSING_FIELDS[document["doc_type"]]

    sparse = {key: value for key, value in document.items() if key not in optional or key in addressed}

    assert model.from_dict(sparse).schema_version == CORE_SCHEMA_VERSION  # type: ignore[attr-defined]
