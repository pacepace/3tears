"""PROVISIONAL. The cut a cell's claims are counted under, and the one owner of the evidence that cut gives (#1439).

A cell has one claim evidence (``EvalTrace.claim_evidence``), cut by its kind into segments and units under a named cut
(``ClaimEvidence.segmentation``), and its result records the cut its tallies are counted under
(``EvalResult.claim_cut``). Where a re-measure re-cut the cell, the trace keeps the evidence its grade graded, so the
grade's evidence digest stays true, and the result's cut records each segment's unit and tags under the new cut. Every
reader that counts a stored cell again (a re-measure, a re-judge, settling a pending row, the quick path's cells) reads
the evidence through :func:`counted_evidence`, so none of them counts a re-cut cell under the cut it was graded under.
"""

from __future__ import annotations

from threetears.evals.schema.models import ClaimCut, ClaimEvidence, CutSegment, EvidenceDocument

__all__ = ["counted_evidence", "cut_of", "recorded_cut"]


def cut_of(evidence: ClaimEvidence) -> ClaimCut:
    """The cut a cell graded under its own evidence is counted under: the evidence's, with no segment moved.

    :param evidence: The cell's claim evidence, as its kind rendered it.
    :return: The cut.
    """
    return ClaimCut(segmentation=evidence.segmentation)


def recorded_cut(stored: ClaimEvidence, recut: ClaimEvidence) -> ClaimCut:
    """The cut a re-measure records for a cell the host cut again: the new cut's name, and each segment's unit and tags.

    A cut moves which unit each segment belongs to and its tags, never the segments: the stored grade's claims sit in
    segments by position, so the segments, their text, the documents and the session record must be the stored ones.

    :param stored: The cell's claim evidence as the trace stores it, which its grade graded.
    :param recut: The same evidence under the new cut, as the host's re-cut answered it (validated as evidence: its
        units numbered 0..n-1 with no gap).
    :return: The cut to record on the result.
    :raises ValueError: The re-cut added, dropped or reordered a segment, changed a segment's text (each named), or
        changed the documents or the session record: the host's defect. A document's text map
        (``EvidenceDocument.source``) is no part of the comparison: it is provenance, a re-cut that differs from the
        stored evidence in its maps alone changes no document, and the trace keeps the map it stores, since a cut
        stores no documents.
    """
    if len(recut.segments) != len(stored.segments):
        raise ValueError(
            f"the host's re-cut into {recut.segmentation!r} holds {len(recut.segments)} segment(s), and the evidence "
            f"cut under {stored.segmentation!r} holds {len(stored.segments)}: a re-cut moves units and tags, never "
            "the segments the grade's claims sit in"
        )
    if moved := [
        place for place, (now, was) in enumerate(zip(recut.segments, stored.segments)) if now.text != was.text
    ]:
        raise ValueError(
            f"the host's re-cut into {recut.segmentation!r} changed the text of segment(s) {moved}: a re-cut moves "
            "units and tags, never the segments the grade's claims sit in"
        )
    if (_unmapped(recut), recut.session) != (_unmapped(stored), stored.session):
        raise ValueError(
            f"the host's re-cut into {recut.segmentation!r} changed the cell's documents or session record: a re-cut "
            "moves units and tags alone"
        )
    return ClaimCut(
        segmentation=recut.segmentation,
        segments=tuple(CutSegment(unit=segment.unit, tags=dict(segment.tags)) for segment in recut.segments),
    )


def _unmapped(evidence: ClaimEvidence) -> tuple[EvidenceDocument, ...] | None:
    """``evidence``'s documents without their text maps, as a re-cut's are compared with the stored ones."""
    if evidence.documents is None:
        return None
    return tuple(document.model_copy(update={"source": None}) for document in evidence.documents)


def counted_evidence(cut: ClaimCut | None, evidence: ClaimEvidence) -> ClaimEvidence:
    """The claim evidence a cell's tallies are counted under: the trace's own, or the trace's under the cut a re-measure
    recorded.

    :param cut: The cut the result records (``EvalResult.claim_cut``); None for a result stored before cuts were,
        which is counted under its trace's evidence as it was graded.
    :param evidence: The cell's claim evidence as the trace stores it.
    :return: The evidence to count, list a view from and derive readings from.
    :raises ValueError: The cut names another cut than the evidence's and records no segments to place, places a
        number of segments other than the evidence's (the two were not stored together), or places units not numbered
        0..n-1 with no gap.
    """
    if cut is None:
        return evidence
    if cut.segments is None:
        if cut.segmentation != evidence.segmentation:
            raise ValueError(
                f"the result's claims are counted under the cut {cut.segmentation!r}, which records no segments, and "
                f"its trace's evidence is cut under {evidence.segmentation!r}"
            )
        return evidence
    if len(cut.segments) != len(evidence.segments):
        raise ValueError(
            f"the result's cut {cut.segmentation!r} places {len(cut.segments)} segment(s), and its trace's evidence "
            f"holds {len(evidence.segments)}"
        )
    # Validated whole, as evidence: the units a cut places are held to 0..n-1 with no gap, as a kind's are.
    # The documents are handed over as the instances the stored read gave, never dumped and read again: read again
    # outside that read, a value only a newer minor knows (a text map's decoder) would be refused, and a field it kept
    # would be lost.
    return ClaimEvidence.model_validate(
        {
            **evidence.model_dump(mode="python", exclude={"documents"}),
            "documents": evidence.documents,
            "segmentation": cut.segmentation,
            "segments": [
                {**segment.model_dump(mode="python"), "unit": placed.unit, "tags": dict(placed.tags)}
                for segment, placed in zip(evidence.segments, cut.segments, strict=True)
            ],
        }
    )
