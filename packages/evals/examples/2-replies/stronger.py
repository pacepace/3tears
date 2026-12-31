"""Rung 2, once more: does a stronger judge catch more? The same replies, words and labels, one tier up.

Run ``python -m threetears.evals examples/2-replies/stronger.py``. It replays the replies ``replies.py`` drafted and
``recordings/judge_stronger.jsonl``. Recorded, as its cost fields say: 128 judge calls on claude-sonnet-5-5, $0.6568,
at Anthropic's published rates.
"""

from replies import CRITERIA, EXAMPLES, policy_and_email, reply

from threetears.evals import Eval, Judge, Model

stronger = Judge(
    Model("claude-sonnet-5-5", provider="anthropic", recording="recordings/judge_stronger.jsonl"),
    CRITERIA,
    examples=EXAMPLES,
    labels="labels.csv",
    case_material=policy_and_email,
)
stronger_eval = Eval("emails.jsonl", runner=reply, grader=[stronger], k=2, name="replies-stronger")
