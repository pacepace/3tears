"""Rung 3d: the gate in CI. ``python ci.py`` runs guardrail.py's eval, writes the report for the reviewer, says what the
gate failed on, and exits 0 only when every run finished and the gate did not fail (here 4: the guardrail is undecided)."""

import asyncio

from guardrail import invoices

if __name__ == "__main__":
    result = asyncio.run(invoices.run())
    print(result)  # the advice and the proof, then each arm's readings
    print(result.gate().render())  # what the gate failed on, then what the evidence left undecided
    result.write("report")  # report.html for the reviewer, beside report.md, campaign.json and the bundle
    raise SystemExit(result.exit_code())  # not gate().failed alone, which passes a run that did not finish
