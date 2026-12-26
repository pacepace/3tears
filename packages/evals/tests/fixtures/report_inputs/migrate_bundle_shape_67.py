"""Move what a file froze to aspect bundle shape 67, campaign bundle shape 5 and report input schema 2, and check it.

These shapes call every row a campaign is decided on together (owner ruling, 2026-12-24), and a change's row is its
aspect's contrast on the pass rate: one interval, one level, one figure and one word, with whether the drop is shown
within the margin beside it. A frozen file is evidence of the build that froze it, so nothing is tested again: every
contrast keeps the call, the interval and the figure it was frozen with, and only what a row holds is read again, off
the contrast the file holds beside it. So a row whose own test and its contrast had disagreed changes its word:

- each aspect bundle's ``schema_version`` becomes 67, and each family that holds a comparison says what it was decided on,
  every reading its question asked about (``decided_by`` ``asked``): that is the rule that corrected it. Nothing else of
  it moves;
- an input whose contrasts hold luck says it as its campaign calls them: a contrast corrected with others holds the
  corrected figure, the interval it was called on and how many were corrected together (``luck``, ``luck_range``,
  ``luck_over``), its family ``decides``, and every other contrast is a ``lead``;
- each row of a campaign's readings, and of an input's, copies its contrast on the pass, or on the one check a pass is,
  whose delta is the row's change: ``interval``, ``confidence``, ``p`` and
  ``p_holm`` in place of ``gain_*`` and ``drop_*``, and ``better`` or ``worse`` where its contrast is ``improved`` or
  ``regressed``. A row that was neither reads ``within_margin`` or ``unclear``; ``within_margin`` says on every row
  whether its nominal interval lies wholly above minus its margin;
- that contrast says so too, wherever its campaign is decided on it: one called worse keeps its verdict and says
  ``within_margin``, and one called nothing becomes ``equivalent``, as this build types it, so a row and its contrast have
  one word;
- each of those rows says why it reads as it does in this build's words, off the evidence beside it
  (:func:`~threetears.evals.analysis.campaign_readings.reading_reason`), and an input's row what its campaign's says; an
  input with no such campaign beside it says no reason;
- a campaign's readings say how many comparisons its aspects' families held (``family_size``), and drop the level and
  the count of a plan's looks, which each aspect's family states;
- the campaign bundle's ``schema_version`` becomes 5, and an input's ``schema`` ``report-input/2``.

A row no contrast is beside is refused, and the file is frozen again from its campaign instead; but an input that leaves
its undecided contrasts out may hold a row called nothing beside none, which then states no interval.

An input's digest moves, and with it the snapshot id that hashes it, wherever the file records either; a campaign's
fingerprint covers its readings, so it moves wherever it is recorded.

It takes a whole campaign bundle, a report input, a stored analysis record (``{"analysis": ..., ...}``), a writer case
(``{"format": "writer-case/1", "snapshot": ...}``) or a captured store (a JSON list of stored documents), and leaves a
writer case's bundle of an earlier shape than 66 as it stands: no build reads it, and its input is what the case is.
Before it writes, the script reads every moved part back as this build does. Run from the repository root::

    uv run python -m packages.evals.tests.fixtures.report_inputs.migrate_bundle_shape_67 <file.json | file.json.gz>...

A file is written in the serialization it was read in, and one that holds nothing to move is refused.
"""

from __future__ import annotations

import gzip
import json
import math
import sys
from collections.abc import Mapping, Sequence
from pathlib import Path
from typing import Any

from threetears.evals.analysis import AnalysisContextBundle
from threetears.evals.analysis.bundle.schema import evidence_digest
from threetears.evals.analysis.campaign_bundle import CampaignBundle
from threetears.evals.analysis.campaign_readings import AspectReading, reading_reason
from threetears.evals.analysis.stats import SIGNIFICANCE_ALPHA
from threetears.evals.analysis.report_input import ReportInput, report_input_document_digest
from threetears.evals.kernel.report_snapshot import report_snapshot_id

__all__ = ["main", "migrate"]

Document = dict[str, Any]

#: The shapes and the schema this reads, and those it writes.
_FROM_ASPECT, _TO_ASPECT = 66, 67
_FROM_CAMPAIGN, _TO_CAMPAIGN = 4, 5
_FROM_INPUT, _TO_INPUT = "report-input/1", "report-input/2"

#: What a row held for the two directions it was tested in.
_BY_DIRECTION = frozenset(
    f"{direction}_{field}" for direction in ("gain", "drop") for field in ("interval", "confidence", "p", "p_holm")
)

#: What a contrast's verdict calls the row that copies it.
_CALLED = {"improved": "better", "regressed": "worse"}


def _beside(
    row: Document, compared: Sequence[tuple[Any, str, Mapping[str, Any]]]
) -> list[tuple[Any, Mapping[str, Any]]]:
    """The contrasts a row could copy, each with what holds it: those on the pass, else those on a check whose delta is
    the row's change."""
    on_pass = [(held, one) for held, kind, one in compared if kind == "trial"]
    return on_pass or [
        (held, one)
        for held, _, one in compared
        if one.get("delta") is not None and math.isclose(100 * one["delta"], row["change"], abs_tol=1e-9)
    ]


def _row(row: Document, contrast: Mapping[str, Any], confidence: float | None, *, with_p: bool) -> Document:
    """One row as its contrast calls it, in points."""
    margin, within = row.get("margin"), row.get("within_interval")
    held = margin is not None and within is not None and within[0] > -margin
    interval = contrast.get("interval")
    moved = {key: value for key, value in row.items() if key not in _BY_DIRECTION}
    moved["reading"] = _CALLED.get(contrast["verdict"]) or ("within_margin" if held else "unclear")
    moved["interval"] = None if interval is None else [100 * interval[0], 100 * interval[1]]
    moved["confidence"] = None if interval is None else confidence
    moved["p_holm"] = contrast.get("p_adjusted")
    if with_p:
        moved["p"] = contrast.get("p_raw")
    if with_p or held:
        moved["within_margin"] = held
    return moved


def _within(contrast: Document) -> Document:
    """A contrast as this build types it where its row's drop is shown within the margin."""
    if contrast["verdict"] == "regressed":
        return {**contrast, "within_margin": True}
    if contrast["verdict"] != "not_separated":
        return contrast
    typed = {key: value for key, value in contrast.items() if key != "not_separated_reason"}
    return {**typed, "verdict": "equivalent"}


def _marked(contrasts: Sequence[Document], inside: Sequence[Mapping[str, Any]]) -> list[Document]:
    """The contrasts, each that a row within its margin copies typed so (:func:`_within`)."""
    return [_within(one) if any(one is held for held in inside) else one for one in contrasts]


def _worded(aspect: Document, contrast: Mapping[str, Any]) -> AnalysisContextBundle:
    """The aspect's evidence as the row's reason is read from it. The old shape called a check that is the whole pass
    without marking it so, and its corrected p came from another test than its interval, so one at 5% or less could sit
    beside an interval that reaches zero: read as marked, and as luck, the reason is what the row's own interval says."""
    uncalled = contrast["verdict"] not in _CALLED and contrast.get("p_adjusted") is not None
    luck = 1.0 if uncalled and contrast["p_adjusted"] <= SIGNIFICANCE_ALPHA else contrast.get("p_raw")
    said = {**contrast, "whole_pass": contrast["reading"] != "trial", "p_raw": luck}
    families = [
        {**family, "comparisons": [said if one is contrast else one for one in family["comparisons"]]}
        for family in aspect["multiple_comparisons"]["families"]
    ]
    return AnalysisContextBundle.from_dict(
        {**aspect, "multiple_comparisons": {**aspect["multiple_comparisons"], "families": families}}
    )


def _campaign_readings(
    readings: Document, aspects: Sequence[Document], arms: Sequence[Document]
) -> tuple[Document, list[Document]]:
    """A campaign's readings at shape 5, each row read off its aspect's contrast on the pass, with why it reads so; and
    its aspects, each such contrast saying with its row that the drop is within the margin."""
    evidence = {aspect["aspect"]: aspect for aspect in aspects}
    control = next((arm["label"] for arm in arms if arm["role"] == "control"), "")
    families = {aspect["aspect"]: aspect["multiple_comparisons"]["families"] for aspect in aspects}
    rows = []
    inside = []
    for row in readings.get("readings") or []:
        compared = [
            (family, one["reading"], one)
            for family in families[row["aspect"]]
            for one in family["comparisons"]
            if one["contrast"]["variant_key"] == row["arm"]
        ]
        found = _beside(row, compared)
        if len(found) != 1:
            raise SystemExit(f"row {row['arm']!r} on {row['aspect']!r} has {len(found)} contrasts; freeze it again")
        ((family, one),) = found
        called = _row(row, one, family.get("interval_level"), with_p=True)
        inside += [one] if called["within_margin"] else []
        said = reading_reason(
            AspectReading.model_validate(called), _worded(evidence[row["aspect"]], one), control_label=control
        )
        rows.append({**called, "reason": said.stored()})
    moved = {key: value for key, value in readings.items() if key not in ("look_alpha", "planned_looks")}
    moved["readings"] = rows
    moved["family_size"] = len(readings.get("pairs") or []) or sum(
        family["family_size"] for held in families.values() for family in held
    )
    return moved, [_typed(aspect, inside) for aspect in aspects]


def _typed(aspect: Document, inside: Sequence[Mapping[str, Any]]) -> Document:
    """An aspect bundle with each contrast its campaign is decided on, and shows within the margin, typed so."""
    compared = aspect["multiple_comparisons"]
    families = [
        {**family, "comparisons": _marked(family["comparisons"], inside)} if family.get("decided_by") else family
        for family in compared["families"]
    ]
    return {**aspect, "multiple_comparisons": {**compared, "families": families}}


def _aspect(bundle: Document) -> Document:
    if bundle.get("schema_version") != _FROM_ASPECT:
        raise SystemExit(f"an aspect bundle is at shape {bundle.get('schema_version')}, not {_FROM_ASPECT}")
    compared = bundle["multiple_comparisons"]
    families = [
        {**family, "decided_by": "asked"} if family.get("family_size") else family for family in compared["families"]
    ]
    return {
        **bundle,
        "schema_version": _TO_ASPECT,
        "multiple_comparisons": {**compared, "families": families},
    }


def _as_called(data: Document, inside: Sequence[Mapping[str, Any]]) -> Document:
    """An input's contrasts, each holding the luck its campaign calls it by, and each its campaign shows ``inside`` the
    margin typed so; as it is where it holds no luck."""
    if not any(one.get("luck") is not None for one in data["contrasts"]):
        return data
    families = {family.get("aspect"): family for family in data.get("contrast_families") or []}

    def called(one: Document) -> Document:
        family = families.get(one.get("aspect")) or families.get(None)
        if one.get("luck") is None or one.get("p_adjusted") is None or family is None:
            return one
        own = {"luck": one["p_adjusted"], "luck_range": one.get("interval"), "luck_over": family["family_size"]}
        return {**one, **own}

    def lead(one: Document) -> Document:
        return {**one, "lead": True}

    return {
        **data,
        "contrasts": [called(one) for one in _marked(data["contrasts"], inside)],
        **{key: [lead(one) for one in data[key]] for key in ("exploratory", "descriptive") if key in data},
        "contrast_families": [
            {**family, "decides": True} if family.get("family_size") else family for family in families.values()
        ],
    }


def _campaign(data: Document) -> Document:
    """A whole campaign bundle at shape 5."""
    if data.get("schema_version") != _FROM_CAMPAIGN:
        raise SystemExit(f"a campaign bundle is at shape {data.get('schema_version')}, not {_FROM_CAMPAIGN}")
    readings, aspects = _campaign_readings(
        data["readings"], [_aspect(aspect) for aspect in data["aspects"]], data["arms"]
    )
    moved = {**data, "schema_version": _TO_CAMPAIGN, "readings": readings, "aspects": aspects}
    CampaignBundle.from_dict(moved)
    return moved


def _level(contrast: Mapping[str, Any], families: Sequence[Mapping[str, Any]]) -> float | None:
    """The level an input's contrast states, or its one family does, as a share."""
    said = contrast.get("level") or (families[0].get("level") if len(families) == 1 else None)
    return None if said is None else float(str(said).rstrip("%")) / 100


def _whys(
    rows: Sequence[Document], aspect: str, before: Sequence[Document], after: Sequence[Document]
) -> list[str | None]:
    """Why each of an input's rows on an aspect reads as it does: what its campaign's row says now, where the input's rows
    say in turn what that aspect's rows said before; None where they do not."""
    said = [(old["reason"], new["reason"]) for old, new in zip(before, after, strict=True) if old["aspect"] == aspect]
    if [row.get("why") for row in rows] != [old for old, _ in said]:
        return [None] * len(rows)
    return [new for _, new in said]


def _input(data: Document, before: Sequence[Document] = (), after: Sequence[Document] = ()) -> Document:
    """A report input at schema 2, each row read off the input's contrast on the pass. ``before`` and ``after`` are its
    campaign's rows as frozen and as moved, whose reasons its own rows say."""
    if data.get("schema") != _FROM_INPUT:
        raise SystemExit(f"a report input is of schema {data.get('schema')!r}, not {_FROM_INPUT!r}")
    aspects = []
    inside = []
    for aspect in data["aspects"]:
        rows = []
        held = aspect.get("readings") or []
        for row, why in zip(held, _whys(held, aspect["id"], before, after), strict=True):
            compared = [
                (None, str(one.get("kind")), one)
                for one in data["contrasts"]
                if one["arm"] == row["arm"] and one.get("aspect") in (None, aspect["id"])
            ]
            found = _beside(row, compared)
            if len(found) != 1 and (found or row["reading"] in ("better", "worse")):
                raise SystemExit(f"row {row['arm']!r} on {aspect['id']!r} has {len(found)} contrasts; freeze it again")
            contrast = found[0][1] if found else {"verdict": "untested"}
            level = _level(contrast, data.get("contrast_families") or [])
            called = _row(row, contrast, level, with_p=False)
            inside += [contrast] if called.get("within_margin") else []
            rows.append({**called, **({"why": why} if "why" in row else {})})
        aspects.append({**aspect, "readings": rows} if "readings" in aspect else aspect)
    moved = _as_called({**data, "schema": _TO_INPUT, "aspects": aspects}, inside)
    ReportInput.model_validate(moved)
    return moved


def _snapshot(snapshot: Document) -> tuple[Document, dict[str, str]]:
    """A report snapshot with its input and its bundle moved, and each id and digest of it that moved with them."""
    moved = dict(snapshot)
    bundle, rows = snapshot.get("bundle"), []
    if bundle is not None and bundle.get("schema_version") == _FROM_CAMPAIGN:
        moved["bundle"] = _campaign(bundle)
        moved["bundle_fingerprint"] = CampaignBundle.from_dict(moved["bundle"]).fingerprint()
        rows = [held["readings"].get("readings") or [] for held in (bundle, moved["bundle"])]
    moved["report_input"] = _input(snapshot["report_input"], *rows)
    moved["report_input_digest"] = report_input_document_digest(moved["report_input"])
    moved["id"] = report_snapshot_id(snapshot["campaign_id"], moved["report_input_digest"])
    kept = ("id", "report_input_digest", "bundle_fingerprint")
    return moved, {str(snapshot[key]): str(moved[key]) for key in kept if snapshot.get(key) != moved.get(key)}


def _analysis(stored: Document) -> Document:
    """A stored analysis with its frozen bundles, its frame and the fingerprints over them moved."""
    held = stored["campaign_bundle"]
    if held.get("schema_version") != _FROM_CAMPAIGN:
        raise SystemExit(f"an analysis's frame is at shape {held.get('schema_version')}, not {_FROM_CAMPAIGN}")
    readings, bundles = _campaign_readings(
        held["readings"], [_aspect(aspect["bundle"]) for aspect in stored["aspects"]], held["arms"]
    )
    aspects = [
        {**aspect, "bundle": bundle, "bundle_fingerprint": evidence_digest(bundle)}
        for aspect, bundle in zip(stored["aspects"], bundles, strict=True)
    ]
    fingerprints = {aspect["label"]: aspect["bundle_fingerprint"] for aspect in aspects}
    frame = {
        **held,
        "schema_version": _TO_CAMPAIGN,
        "readings": readings,
        "aspects": [{**entry, "fingerprint": fingerprints[entry["aspect"]]} for entry in held["aspects"]],
    }
    whole = CampaignBundle.from_frame(frame, [AnalysisContextBundle.from_dict(aspect["bundle"]) for aspect in aspects])
    generation = {
        **stored["generation"],
        "bundle_fingerprint": whole.fingerprint(),
        "bundle_schema_version": _TO_ASPECT,
    }
    return {**stored, "aspects": aspects, "campaign_bundle": frame, "generation": generation}


def _renamed(value: Any, names: Mapping[str, str]) -> Any:
    """``value`` with every id and digest in ``names`` where it stands in a text, each as it now is."""
    if isinstance(value, dict):
        return {key: _renamed(item, names) for key, item in value.items()}
    if isinstance(value, list):
        return [_renamed(item, names) for item in value]
    if isinstance(value, str):
        for old, new in names.items():
            value = value.replace(old, new)
    return value


def _store(documents: Sequence[Document]) -> list[Document]:
    """A captured store with each stored analysis and report snapshot moved, and what named a snapshot naming it still."""
    moved: list[Document] = []
    names: dict[str, str] = {}
    for document in documents:
        if document.get("doc_type") == "eval_report_snapshot":
            snapshot, renamed = _snapshot(document)
            names.update(renamed)
            moved.append(snapshot)
        elif document.get("doc_type") == "eval_analysis":
            moved.append(_analysis(document))
        else:
            moved.append(document)
    return [_renamed(document, names) for document in moved]


def migrate(data: Document | list[Document]) -> Document | list[Document]:
    """One file's document with everything it froze moved.

    :param data: A campaign bundle, a report input, an analysis record, a writer case or a captured store.
    :return: It, moved.
    :raises SystemExit: It holds a shape this does not read, or a row with no contrast beside it.
    """
    if isinstance(data, list):
        return _store(data)
    if "analysis" in data:
        return {**data, "analysis": _analysis(data["analysis"])}
    if "snapshot" in data:
        return {**data, "snapshot": _snapshot(data["snapshot"])[0]}
    return _input(data) if "schema" in data else _campaign(data)


def _read(path: Path) -> tuple[Any, int | None, bool, bool]:
    """A file's document, its indent (None for compact), whether it escaped every character past ASCII, and whether it
    ends in a newline."""
    raw = path.read_bytes()
    text = (gzip.decompress(raw) if path.suffix == ".gz" else raw).decode("utf-8")
    lines = text.splitlines()
    indent = None if len(lines) < 2 else len(lines[1]) - len(lines[1].lstrip(" "))
    return json.loads(text), indent, text.isascii(), text.endswith("\n")


def _write(path: Path, data: Any, *, indent: int | None, ascii_only: bool, newline: bool) -> None:
    """Write a document in the serialization it was read in; a gzipped one at level 9 with no timestamp."""
    separators = (",", ":") if indent is None else None
    text = json.dumps(data, indent=indent, separators=separators, ensure_ascii=ascii_only) + ("\n" if newline else "")
    if path.suffix == ".gz":
        path.write_bytes(gzip.compress(text.encode("utf-8"), compresslevel=9, mtime=0))
    else:
        path.write_text(text, encoding="utf-8")


def main(paths: list[str]) -> None:
    """Migrate each file in place, once what it moved reads back.

    :param paths: The files.
    """
    for name in paths:
        path = Path(name)
        before, indent, ascii_only, newline = _read(path)
        after = migrate(before)
        _write(path, after, indent=indent, ascii_only=ascii_only, newline=newline)
        print(f"{path}: moved")


if __name__ == "__main__":
    main(sys.argv[1:])
