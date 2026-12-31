"""A campaign's page, one module per part of it, laid out by :mod:`.page`.

- :mod:`.page` — :func:`~.page.build_campaign_report`: the parts in reading order, one call each, then one fold per
  aspect.
- :mod:`.lead` — what the page opens on: what it leads on for each aspect, and a line for each version where it compares
  more than one reading.
- :mod:`.warnings` — what warns, under the answer: one line per arm for the bars it misses, the floors it breaks and
  the guardrails it is not shown safe on.
- :mod:`.provenance` — the question, each report-wide caveat once, and Design & provenance.
- :mod:`.scorecard` — code's readings by the campaign's kind: a change's table and what would settle it, a choice's
  pairs and frontier, a measurement's measures, every kind's bars, and what each aspect's fold says code read.
- :mod:`.depth_blocks` — how deep each arm ran, pass^k at the common depth, the opt-in model, and what limits each
  comparison's interval.
- :mod:`.aggregate` — figures across aspects; none yet.
- :mod:`.answer_blocks` — where the campaign's report is (a report document, an analysis this version no longer reads,
  or none written), and the person's call.
- :mod:`.also_graded` — each check no pass is made of, once, over the aspects that graded it.
- :mod:`.aa_words` — what a page says of an arm set up twice as a check of the test setup.
- :mod:`.measure_kinds` — which measures the scorecard reads as rates, which as money, and which it shows at all.
- :mod:`.names` — what the page calls an aspect.
- :mod:`.common` — what several parts share: the arms' names, a floor by its key, a rate by its name, a change in
  points.

:mod:`threetears.evals.analysis.report.campaign_page` re-exports the page's public names.
"""
