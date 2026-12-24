"""Rung 3a: changing a prompt? Compare it with the one you run today, on what the app must get right.

Two prompts read 30 invoices (clean, multi-currency, noisy OCR); the first is the control.
``python -m threetears.evals examples/3-invoices/compare.py`` replays ``recordings/invoices.jsonl`` offline, and
``THREETEARS_EVALS_RECORD=1`` with ``OPENROUTER_API_KEY`` set records it again. As recorded on deepseek/deepseek-v4-flash:
180 calls, $0.0105 (the recording's own cost_usd fields, summed).
"""

from invoice import V1, V2, Invoice, whole_invoice

from threetears.evals import Eval, Model

model = Model("deepseek/deepseek-v4-flash", max_tokens=8192, effort="low", recording="recordings/invoices.jsonl")

compare = Eval(
    "invoices.jsonl",  # each case's stratum splits every reading by kind of invoice in the report
    runner={"v1": model.prompt(V1, Invoice), "v2": model.prompt(V2, Invoice)},  # the first key is the control
    question="Does v2 read a whole invoice right more often than v1?",  # asked before the run
    # The first grader decides the question. The fields after it decide nothing: they show where a change came from.
    grader=[whole_invoice, "currency", "number", "due", "total"],
    name="compare",
)
