"""One measure prints one way across a campaign's pages (number rule 1, owner ruling on set scope): the toy host's
field accuracy, a host's fraction on 0 to 1 (``value_range=(0, 1)``, no unit), is a rate on its code page, so its
written page reads it as a rate too, ``78%``, never the bare proportion ``0.78`` (rule 4: a rate carries its ``%``), in
whole percents since its interval, that of a mean on a declared range (``stats.reading_mean_interval``), is that wide.
"""

from __future__ import annotations

import asyncio
from functools import cache

from packages.evals.tests.hot_path_support import campaign_id_of, toyhost_doc_capture, toyhost_from
from packages.evals.tests.ops_support import TOYHOST_SCOPE, ops_fixture
from threetears.evals.ops import report_read


@cache
def _written() -> str:
    """The toy campaign's written page, as Markdown: its report generated and stored, then read."""
    documents = asyncio.run(toyhost_doc_capture())
    host, campaign_id = toyhost_from(documents), campaign_id_of(documents)
    return report_read(host, campaign_id, TOYHOST_SCOPE, format="markdown", trials="table").body


@cache
def _code() -> str:
    """The same campaign's code page, as Markdown."""
    fixture = ops_fixture()
    return report_read(fixture.host.eval_host, fixture.campaign.id, TOYHOST_SCOPE, format="markdown").body


def test_field_accuracy_reads_as_a_rate_on_the_written_page() -> None:
    (row,) = [line for line in _written().splitlines() if line.startswith("| A · 256tok | $20.00 |")]
    assert "| 78% | 68 to 85% |" in row, row
    assert "0.78" not in _written()


def test_field_accuracy_prints_the_same_text_on_the_written_and_the_code_page() -> None:
    (code,) = [line for line in _code().splitlines() if line.startswith("| Field accuracy | 256tok |")]
    assert "| 78% | 68 to 85% |" in code, code
    (written,) = [line for line in _written().splitlines() if line.startswith("| A · 256tok | $20.00 |")]
    assert "| 78% | 68 to 85% |" in written, written


def test_a_cost_per_reply_reads_on_one_ruler_across_the_code_page() -> None:
    """One money measure, one ruler on the page: the toy campaign's two cents a reply read per 1,000 replies in the
    scorecard's bars and on the aspect's own scoreboard and bars alike (``$20.00``), never ``$0.02`` beside it."""
    lines = _code().splitlines()
    assert any(
        line.startswith(
            "| extract_invoice_fields | 256tok | Measuring spend, all roles, per 1,000 replies | at most $25.00 | $20.00 |"
        )
        for line in lines
    ), lines
    assert any(line.endswith("| Cost per 1,000 replies |") for line in lines)
    assert not any("$0.02 " in line for line in lines)
