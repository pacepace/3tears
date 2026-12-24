"""Rung 3b: is the cheaper setting good enough? Ask for "no worse", and say how much worse you would accept.

compare.py's better prompt, at high reasoning effort (the control) and at low, which costs about half as much. Replays
``recordings/invoices-high.jsonl`` and ``recordings/invoices.jsonl``. As recorded on deepseek/deepseek-v4-flash at high
effort: 180 calls, $0.0188 (the recording's own cost_usd fields, summed).
"""

from invoice import V2, Invoice, whole_invoice

from threetears.evals import Eval, Model

high = Model("deepseek/deepseek-v4-flash", max_tokens=8192, effort="high", recording="recordings/invoices-high.jsonl")
low = Model("deepseek/deepseek-v4-flash", max_tokens=8192, effort="low", recording="recordings/invoices.jsonl")

within_margin = Eval(
    "invoices.jsonl",
    runner={"high": high.prompt(V2, Invoice), "low": low.prompt(V2, Invoice)},
    question="Is low effort no worse than high at reading a whole invoice?",
    margin=0.05,  # fixed before the run: at most 5 more invoices in 100 for a person to correct
    grader=[whole_invoice],
    name="margin",
)
