"""The verbatim check: a quoted stretch is found in its text through the fold, and its offsets slice the original.

Each character class the fold forgives is driven on its own (curly quotes, dashes, the soft hyphen, zero-width
characters, the no-break space, case, whitespace runs, a decomposed accent, a case fold that expands), each asserting
that the offsets returned slice the original text, typography and all. What it never forgives is held too: a changed
word, a blank needle, a match from or to the middle of a fold unit, and an elided quote. An ellipsis the text itself
holds is found like any other character (revision 1 refused it, which made such a stretch impossible to quote). The
fold reads Unicode's classes, so a French or Japanese text's quotation marks and dashes fold as an English one's. Its
identity is a digest of its revision, its classes and the Unicode version: changing any moves it, and it is pinned.
An excerpt is found with every space dropped, and is still one unbroken stretch.
"""

from __future__ import annotations

import unicodedata
from typing import Any
from dataclasses import replace

import pytest

from threetears.evals.kernel.claims import verbatim
from threetears.evals.kernel.claims.verbatim import VERBATIM_FOLD, excerpt_span, verbatim_span
from threetears.evals.schema.hashing import canonical_digest


def _slice(needle: str, haystack: str) -> str | None:
    span = verbatim_span(needle, haystack)
    return None if span is None else haystack[span[0] : span[1]]


@pytest.mark.parametrize(
    ("needle", "haystack", "original"),
    [
        pytest.param(
            "the guide's favourite",
            "Then came the guide’s favourite room.",
            "the guide’s favourite",
            id="curly-apostrophe",
        ),
        pytest.param(
            'called it "the long hall"',
            "Locals called it “the long hall” for years.",
            "called it “the long hall”",
            id="curly-double-quotes",
        ),
        pytest.param(
            "built 1890-1894 by Orsk",
            "The Varn Bridge, built 1890–1894 by Orsk, still stands.",
            "built 1890–1894 by Orsk",
            id="en-dash",
        ),
        pytest.param(
            "the bridge - and the mill",
            "There was the bridge — and the mill.",
            "the bridge — and the mill",
            id="em-dash",
        ),
        pytest.param(
            "a cooperative venture",
            "It began as a co­operative venture.",
            "a co­operative venture",
            id="soft-hyphen",
        ),
        pytest.param(
            "the Varn Bridge",
            "Cross the Varn​ Bridge at dusk.",
            "the Varn​ Bridge",
            id="zero-width-space",
        ),
        pytest.param(
            "Lisbon",
            "Through Lis‍bon and on.",
            "Lis‍bon",
            id="zero-width-joiner",
        ),
        pytest.param(
            "a 12 km walk",
            "It is a 12 km walk.",
            "a 12 km walk",
            id="no-break-space",
        ),
        pytest.param(
            "the varn bridge OPENED",
            "And the Varn Bridge opened in 1894.",
            "the Varn Bridge opened",
            id="case",
        ),
        pytest.param(
            "opened in 1894",
            "The bridge opened  \n\t in   1894, late.",
            "opened  \n\t in   1894",
            id="whitespace-runs",
        ),
        pytest.param(
            "  opened in 1894 ",
            "The bridge opened in 1894.",
            "opened in 1894",
            id="needle-ends-trimmed",
        ),
        pytest.param(
            "café by the river",
            "The café by the river opened first.",
            "café by the river",
            id="decomposed-accent",
        ),
        pytest.param(
            "the strasse",
            "Down the Straße to the square.",
            "the Straße",
            id="expanding-case-fold",
        ),
        pytest.param(
            '"Harrow" d\'Ann Lee',
            "le livre «Harrow» d\u2019Ann Lee",
            "«Harrow» d\u2019Ann Lee",
            id="guillemets-and-an-elided-name",
        ),
        pytest.param(
            '"Harrow"',
            "das Buch \u201eHarrow\u201c",
            "\u201eHarrow\u201c",
            id="german-low-quote",
        ),
        pytest.param("'Harrow'", "\u300cHarrow\u300d", "\u300cHarrow\u300d", id="cjk-corner-brackets"),
        pytest.param("1890-1894", "1890\u20111894", "1890\u20111894", id="non-breaking-hyphen"),
        pytest.param("１９７９年", "1979年に入社した", "1979年", id="full-width-digits"),
    ],
)
def test_each_forgiven_class_is_found_and_its_offsets_slice_the_original(
    needle: str, haystack: str, original: str
) -> None:
    span = verbatim_span(needle, haystack)

    assert span is not None
    start, end = span
    assert haystack[start:end] == original
    assert haystack.index(original) == start


def test_the_first_match_is_the_one_returned() -> None:
    haystack = "It opened in 1894. The other opened in 1894 too."

    assert verbatim_span("opened in 1894", haystack) == (3, 17)


@pytest.mark.parametrize(
    ("needle", "haystack"),
    [
        pytest.param("opened in 1895", "The bridge opened in 1894.", id="a-changed-word"),
        pytest.param("opened, in 1894", "The bridge opened in 1894.", id="added-punctuation"),
        pytest.param("   ", "The bridge opened in 1894.", id="blank"),
        pytest.param("", "The bridge opened in 1894.", id="empty"),
        pytest.param("the stras", "Down the Straße.", id="ends-inside-a-unit"),
        pytest.param("cafe", "The café opened.", id="drops-a-combining-mark"),
    ],
)
def test_what_is_not_verbatim_is_not_found(needle: str, haystack: str) -> None:
    assert verbatim_span(needle, haystack) is None


@pytest.mark.parametrize(
    ("needle", "haystack"),
    [
        pytest.param("opened \u2026 1894", "The bridge opened in 1894.", id="unicode-ellipsis-eliding"),
        pytest.param("opened ... 1894", "The bridge opened in 1894.", id="three-stops-eliding"),
    ],
)
def test_an_elided_quote_is_not_found(needle: str, haystack: str) -> None:
    assert verbatim_span(needle, haystack) is None


@pytest.mark.parametrize(
    ("needle", "haystack", "original"),
    [
        pytest.param(
            "opened\u2026 in 1894", "The bridge opened\u2026 in 1894.", "opened\u2026 in 1894", id="unicode-ellipsis"
        ),
        pytest.param(
            "opened... in 1894", "The bridge opened\u2026 in 1894.", "opened\u2026 in 1894", id="as-three-stops"
        ),
        pytest.param("opened... in 1894", "The bridge opened... in 1894.", "opened... in 1894", id="three-stops"),
    ],
)
def test_an_ellipsis_the_text_holds_is_found_like_any_other_character(
    needle: str, haystack: str, original: str
) -> None:
    span = verbatim_span(needle, haystack)

    assert span is not None
    assert haystack[span[0] : span[1]] == original


#: The fold's identity on this build's classes and Unicode database, produced by ``VerbatimFold.identity`` itself. It
#: moves with an edited class or a Python whose Unicode data differs: that is a new definition, written here on purpose.
_PINNED_FOLD = "verbatim-fold-v4:8f03e507ffcc"


def test_the_folds_identity_is_pinned_and_moves_with_each_class_and_the_revision() -> None:
    assert VERBATIM_FOLD.identity == _PINNED_FOLD, f"pinned at Unicode {unicodedata.unidata_version}"
    moved = {
        replace(VERBATIM_FOLD, quote_categories=frozenset({"Pi"})).identity,
        replace(VERBATIM_FOLD, quotation_property="Dash").identity,
        replace(VERBATIM_FOLD, dash_categories=frozenset()).identity,
        replace(VERBATIM_FOLD, removed_categories=frozenset({"Cf", "Mn"})).identity,
        replace(VERBATIM_FOLD, revision="verbatim-fold-v5").identity,
    }
    assert VERBATIM_FOLD.identity not in moved
    assert len(moved) == 5


def test_the_folds_identity_moves_with_the_unicode_data_regex_draws_word_edges_from(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """``regex`` names no Unicode version: the data it draws word boundaries from stands for one, so an upgrade that
    moves a boundary moves the fold's identity, and every identity that reads it."""
    before = VERBATIM_FOLD.identity
    monkeypatch.setattr(verbatim, "regex_unicode_data", lambda: "0" * 64)

    assert VERBATIM_FOLD.identity != before


def test_the_unicode_data_regex_draws_word_edges_from_is_digested_once_per_process(
    monkeypatch: pytest.MonkeyPatch,
) -> None:
    """Every claim fingerprint reads the fold's identity several times, and the data it digests cannot change under
    a running process: it is digested once, however often the identity is read."""
    digests: list[object] = []

    def counted(value: Any) -> str:
        digests.append(value)
        return canonical_digest(value)

    monkeypatch.setattr(verbatim, "canonical_digest", counted)
    verbatim.regex_unicode_data()
    digests.clear()

    for _ in range(3):
        assert verbatim.regex_unicode_data() == verbatim.regex_unicode_data()
        _ = VERBATIM_FOLD.identity

    assert all("ALetter" not in value for value in digests if isinstance(value, dict)), "the data is digested again"
    assert len(digests) == 3, "one digest per identity read, of the fold's own classes"


def test_a_changed_class_changes_what_matches() -> None:
    kept = replace(VERBATIM_FOLD, removed_categories=frozenset())

    assert VERBATIM_FOLD.span("cooperative", "a co\u00adoperative") is not None
    assert kept.span("cooperative", "a co\u00adoperative") is None


@pytest.mark.parametrize(
    ("needle", "haystack", "original"),
    [
        pytest.param("Ann Lee", "It is Ann Lee's book.", "Ann Lee", id="apostrophe-after"),
        pytest.param("Ann Lee", "le livre d\u2019Ann Lee parut", "Ann Lee", id="elided-before"),
        pytest.param("東京", "東京都に住む", "東京", id="han-inside-a-longer-run"),
        pytest.param("北京", "我住在北京市", "北京", id="chinese-han-inside-a-longer-run"),
        pytest.param("アン・リー", "アン・リーは1979年に入社した", "アン・リー", id="katakana-run"),
        pytest.param("1.5 million", "It cost $1.5 million.", "1.5 million", id="a-whole-number"),
    ],
)
def test_a_needle_starting_and_ending_on_word_edges_is_found(needle: str, haystack: str, original: str) -> None:
    """Unicode's default word boundaries: an apostrophe between letters is an edge, since the fold makes it a
    quotation mark, and a run of Han ideographs breaks between every two."""
    span = verbatim_span(needle, haystack)

    assert span is not None and haystack[span[0] : span[1]] == original


@pytest.mark.parametrize(
    ("needle", "haystack"),
    [
        pytest.param("3", "It won 13 awards.", id="a-digit-inside-a-number"),
        pytest.param("1980", "a record of the 1980s", id="a-year-inside-a-decade"),
        pytest.param("5 million", "It cost $1.5 million.", id="inside-a-decimal"),
        pytest.param("79", "It opened in 1979.", id="the-end-of-a-year"),
        pytest.param("legal", "The merger was illegal.", id="inside-a-word"),
        pytest.param("Lee", "She moved to Leeds.", id="a-word's-start"),
        pytest.param("he", "Then the band split.", id="inside-the"),
        pytest.param("now here", "It led nowhere.", id="a-space-the-text-lacks"),
    ],
)
def test_a_needle_inside_a_longer_word_or_number_is_not_found(needle: str, haystack: str) -> None:
    """A separator inside a number joins it, so a part of a number is no number the text states."""
    assert verbatim_span(needle, haystack) is None


def test_an_excerpt_ends_on_its_segments_word_edges() -> None:
    assert excerpt_span("legal", "The merger was illegal.") is None
    assert excerpt_span("Lee moved", "Ann Lee moved to Leeds.") == (4, 13)


@pytest.mark.parametrize(
    ("excerpt", "segment", "kept"),
    [
        pytest.param(
            'He said "the bound volume" appeared in 1931',
            "He said \u201cthe bound volume\u201d appeared in 1931.",
            "He said \u201cthe bound volume\u201d appeared in 1931",
            id="curly-quotes",
        ),
        pytest.param(
            "appeared in 1931-from Lantern",
            "It appeared in\n  1931 \u2014 from Lantern Works.",
            "appeared in\n  1931 \u2014 from Lantern",
            id="a-space-more-or-less",
        ),
    ],
)
def test_an_excerpt_is_found_with_its_spaces_dropped_and_its_offsets_slice_the_segment(
    excerpt: str, segment: str, kept: str
) -> None:
    span = excerpt_span(excerpt, segment)

    assert span is not None and segment[span[0] : span[1]] == kept


def test_an_excerpt_is_still_one_unbroken_stretch() -> None:
    assert excerpt_span("appeared in 1931 from Lantern Works", "It appeared in 1931, from Lantern Works.") is None
