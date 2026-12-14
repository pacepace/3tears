# Editor scratch (round 2): render every prose string of report.json through the figure-key renderer, and list keys.
import json, sys
from packages.evals.tests.analyst_support import fixture_inputs
from threetears.evals.analysis.report.figure_keys import render, keys_in, literal_numbers

doc = json.load(open(sys.argv[1]))
held = fixture_inputs()["r4"]
names = {a.id: a.id for a in held.arms}

def walk(node, path):
    if isinstance(node, dict):
        for k, v in node.items():
            yield from walk(v, f"{path}.{k}")
    elif isinstance(node, list):
        for i, v in enumerate(node):
            yield from walk(v, f"{path}[{i}]")
    elif isinstance(node, str):
        yield path, node

for path, text in walk(doc, "$"):
    if "query" in path or path.endswith((".block", ".slot", ".id", ".weight", ".schema", ".story", ".form", ".emphasis", ".reference")):
        continue
    try:
        out = render(text, held, names)
        lits = literal_numbers(text, held)
        print(f"{path}: {out}" + (f"   [LITERALS {[text[a:b] for a,b in lits]}]" if lits else ""))
    except Exception as e:
        print(f"{path}: REFUSED {type(e).__name__}: {e}")
