import json, re, sys
R = json.load(open(sys.argv[1]))
texts = []
def walk(o, path):
    if isinstance(o, str):
        if path.split(".")[-1] in ("query","block","id","slot","form","schema","snapshot_id","weight","story") : return
        texts.append((path, o))
    elif isinstance(o, dict):
        for k, v in o.items():
            if k == "query": continue
            walk(v, f"{path}.{k}")
    elif isinstance(o, list):
        for i, v in enumerate(o): walk(v, f"{path}[{i}]")
walk(R, "")
allowed = re.compile(r"Open-70B|p50|p95|1k|report-doc/1")
keys = set()
for p, t in texts:
    ks = re.findall(r"\{([^{}]+)\}", t)
    keys.update(k for k in ks if not k.startswith("arm:"))
    bare = re.sub(r"\{[^{}]+\}", "", t)
    bare = allowed.sub("", bare)
    if re.search(r"\d", bare): print("TYPED DIGIT:", p, "::", bare)
print("\n".join(sorted(keys)), file=open(sys.argv[2], "w"))
