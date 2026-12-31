"""The interval glyph a table cell draws beside its number, as inline SVG with no dependency.

An *interval glyph* is the uncertainty of one figure drawn in the row that states it (Tufte's table-graphic): a
track, a zero line where zero is on it, the declared margin as a quiet band, the interval as a whisker and the point
as a dot, every row of a column in one unit on the same scale, so the rows compare as small multiples and the scale's
ends are written once under the table. The report's charts are drawn by the eval report kit's script from their data
(:meth:`~threetears.evals.analysis.report.blocks.ChartBlock.kit_chart`), or on a static page by
:mod:`~threetears.evals.analysis.report.chart_svg`, which draws them as this module draws a glyph: not here.

**Legible without colour, a script or a stylesheet of its own.** A glyph is drawn in the page's ink alone, the margin
band in its one quiet tint, from classes the page's stylesheet sets from the kit's tokens (:data:`GLYPH_STYLE`); its
verdict is the word in the next cell, never a hue. Its ``<title>`` states its numbers, and every figure it draws is
in the row's text. There is no ``<script>``, no event attribute, no external reference and no URL of any kind.
"""

from __future__ import annotations

import html

from threetears.evals.analysis.report.forms import PageForms
from threetears.evals.schema.hashing import round_figures


def tenth_px(value: float) -> str:
    """A coordinate a page's SVG writes, to a tenth of a px, from the value to twelve significant figures
    (:func:`~threetears.evals.schema.hashing.round_figures`).

    A coordinate is computed from a figure whose last bits differ between platforms' maths libraries, and one that
    lands on a twentieth of a px (a 45% rate on a round axis) would round to either tenth by those bits alone. Rounded
    to twelve figures first, the bits past them no longer reach the drawing. Every SVG coordinate the package serves is
    written through here: the interval glyph's and, through ``chart_svg``, the static page's charts'.

    :param value: The coordinate, in px.
    :return: It to one decimal place.
    """
    return f"{round_figures(value):.1f}"


#: The interval glyph's own coordinates: its width, its height, the track's inset from either edge, and the dot.
_GLYPH_WIDTH = 120
_GLYPH_HEIGHT = 14
_GLYPH_INSET = 4
_GLYPH_DOT = 2.5

#: The glyph's stylesheet: each mark's class, coloured from the kit's tokens (``kit/kit.css``), which define every one
#: for light and for dark, so a glyph follows the page's theme with no colour of its own: the page's ink, its margin
#: band the rule tint (the sunken one vanishes on a dark ground), sized in ems so it sits on the row's line of text.
#: The zero tick is the baseline every mark is read from, so it is drawn in full ink and heavier than the margin's.
GLYPH_STYLE = """
svg.viz-glyph { width: 7.5em; max-width: 100%; min-width: 4.5em; height: 0.875em; vertical-align: -0.0625em;
  margin-right: 6px; overflow: visible; }
svg.viz-glyph .viz-track { stroke: var(--base); stroke-width: 1; }
svg.viz-glyph .viz-zero { stroke: var(--ink); stroke-width: 2; }
svg.viz-glyph .viz-band { fill: var(--line); }
svg.viz-glyph .viz-margin { stroke: var(--muted); stroke-width: 1; }
svg.viz-glyph .viz-whisker { stroke: var(--ink); stroke-width: 1.5; stroke-linecap: round; }
svg.viz-glyph .viz-point { fill: var(--ink); }
svg.viz-bars { display: block; width: 5.25rem; height: auto; }
"""


def interval_glyph_svg(
    value: float,
    low: float,
    high: float,
    *,
    unit: str,
    scale: tuple[float, float],
    margin: float | None = None,
    said: str | None = None,
) -> str:
    """One figure's interval as the glyph a table cell draws beside it: a track from the scale's low end to its
    high, a zero tick where zero is on it, the margin as a quiet band either side of zero with a tick at each of its
    ends on the track, the interval as a whisker and the figure as a dot. A margin wide enough to fill the track still
    reads: its ticks sit where it ends, and the zero tick stands taller than them.

    The scale is the caller's, shared by every cell of the column in the same unit, so one row's glyph reads against
    the next; the scale's ends are written once under the table, not here. The glyph's ``<title>`` states its
    numbers, so a hover reads them where the row's cells already print them.

    :param value: The figure, in ``unit``.
    :param low: The interval's low end, in ``unit``.
    :param high: The interval's high end, in ``unit``.
    :param unit: The unit the figures are in; empty for none.
    :param scale: The track's low and high ends, which hold the interval, the margin and zero where it is drawn.
    :param margin: A declared margin either side of zero, or None.
    :param said: What the glyph's title states, as the table's cells write its figures; None for the glyph's own
        (:meth:`~threetears.evals.analysis.report.forms.PageForms.glyph_title`), which no page's table states.
    :return: The ``<svg>`` element.
    """
    first, last = scale
    span = (last - first) or 1.0

    def x_of(figure: float) -> float:
        return _GLYPH_INSET + (figure - first) / span * (_GLYPH_WIDTH - 2 * _GLYPH_INSET)

    middle = _GLYPH_HEIGHT / 2
    if said is None:
        # A glyph drawn alone belongs to no page, so it states its figures through forms of its own.
        said = PageForms.off_page().glyph_title(value, low, high, unit=unit, margin=margin).text
    marks = [
        f'<line class="viz-track" x1="{tenth_px(x_of(first))}" y1="{middle}" x2="{tenth_px(x_of(last))}" y2="{middle}"></line>'
    ]
    if margin is not None:
        band_low, band_high = x_of(max(-margin, first)), x_of(min(margin, last))
        marks.append(
            f'<rect class="viz-band" x="{tenth_px(band_low)}" y="1" width="{tenth_px(max(band_high - band_low, 0.0))}" '
            f'height="{_GLYPH_HEIGHT - 2}"></rect>'
        )
        marks += [
            f'<line class="viz-margin" x1="{tenth_px(x_of(end))}" y1="3" x2="{tenth_px(x_of(end))}" '
            f'y2="{_GLYPH_HEIGHT - 3}"></line>'
            for end in (-margin, margin)
            if first <= end <= last
        ]
    if first <= 0.0 <= last:
        marks.append(
            f'<line class="viz-zero" x1="{tenth_px(x_of(0.0))}" y1="0" x2="{tenth_px(x_of(0.0))}" y2="{_GLYPH_HEIGHT}"></line>'
        )
    marks.append(
        f'<line class="viz-whisker" x1="{tenth_px(x_of(low))}" y1="{middle}" x2="{tenth_px(x_of(high))}" y2="{middle}"></line>'
    )
    marks.append(f'<circle class="viz-point" cx="{tenth_px(x_of(value))}" cy="{middle}" r="{_GLYPH_DOT}"></circle>')
    return (
        f'<svg class="viz-glyph" viewBox="0 0 {_GLYPH_WIDTH} {_GLYPH_HEIGHT}" role="img">'
        f"<title>{_escape(said)}</title>" + "".join(marks) + "</svg>"
    )


#: The two bars' own coordinates: their box, a bar's height, and the least width an amount above zero is drawn at.
_BARS_WIDTH = 84
_BARS_HEIGHT = 21
_BAR_HEIGHT = 8
_BAR_LEAST = 2


def amount_bars_svg(amounts: tuple[float, float], *, top: float, tokens: tuple[str, str], said: str) -> str:
    """Two amounts as one bar over the other, from zero to a top every row of the column shares, each in its arm's
    colour: how many times one is the other, at a glance, beside the two figures it draws.

    :param amounts: The two amounts, the arm read against first.
    :param top: The column's largest amount.
    :param tokens: The two arms' kit colour tokens (``--s1``).
    :param said: What its title states: the two amounts as the row prints them.
    :return: The ``<svg>`` element.
    """

    def bar(place: int, amount: float, token: str) -> str:
        width = max(_BAR_LEAST, amount / top * _BARS_WIDTH) if amount > 0 and top > 0 else 0
        y = place * (_BARS_HEIGHT - _BAR_HEIGHT)
        size = f'width="{tenth_px(width)}" height="{_BAR_HEIGHT}"'
        return f'<rect y="{y}" {size} rx="2" style="fill:var({_escape(token)})"></rect>'

    drawn = bar(0, amounts[0], tokens[0]) + bar(1, amounts[1], tokens[1])
    return (
        f'<svg class="viz-bars" viewBox="0 0 {_BARS_WIDTH} {_BARS_HEIGHT}" role="img">'
        f"<title>{_escape(said)}</title>{drawn}</svg>"
    )


def _escape(text: str) -> str:
    """Escape text for an SVG element or attribute."""
    return html.escape(text, quote=True)


__all__ = [
    "GLYPH_STYLE",
    "amount_bars_svg",
    "interval_glyph_svg",
    "tenth_px",
]
