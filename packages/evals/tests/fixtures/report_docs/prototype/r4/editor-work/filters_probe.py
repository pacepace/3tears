# Editor scratch (round 2): does any filter round a price per point to whole dollars?
from packages.evals.tests.analyst_support import fixture_inputs
from threetears.evals.analysis.report.figure_keys import render
held = fixture_inputs()["r4"]
names = {a.id: a.id for a in held.arms}
for f in ["", "|usd", "|int", "|abs|usd", "|abs|int"]:
    for k in ["price.f64.prod.persona.monthly_per_point", "price.f64.prod.persona.monthly_cost_gap"]:
        t = "{" + k + f + "}"
        try:
            print(t, "->", render(t, held, names))
        except Exception as e:
            print(t, "-> REFUSED", e)
