import json, re, sys
doc = json.load(open(sys.argv[1]))
texts = []
def walk(o, path=""):
    if isinstance(o, dict):
        for k, v in o.items():
            if k in ("query", "block", "id", "schema", "story", "slot", "weight", "reference", "emphasis", "form"): continue
            walk(v, path + "." + k)
    elif isinstance(o, list):
        for i, v in enumerate(o): walk(v, f"{path}[{i}]")
    elif isinstance(o, str):
        texts.append((path, o))
walk(doc)
keys = set()
for p, t in texts:
    keys.update(re.findall(r"\{[^{}]+\}", t))
    bare = re.sub(r"\{[^{}]+\}", "", t).replace("p95", "")
    if re.search(r"\d", bare): print("DIGIT", p, bare)
print(" ".join(sorted(keys)))
