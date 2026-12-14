# Editor scratch: what the price frontier looks like if a gated option re-enters.
# Inputs read from the snapshot via the editor tool (cost_per_1k, persona contrasts vs prod, volume).
vol_k = 12_000_000 / 1000
cost = {"prod": 2.10, "f64": 1.47, "f16": 1.21, "cor": 1.62}
persona = {"prod": 0.0, "f64": -6.1, "f16": -7.4, "cor": -2.2}
monthly = {a: c * vol_k for a, c in cost.items()}
def step(a, b):
    return (monthly[b] - monthly[a]) / (persona[b] - persona[a])
for a, b in [("f64", "prod"), ("f16", "f64"), ("f16", "prod"), ("f64", "cor"), ("cor", "prod")]:
    print(f"{a}->{b}: +${monthly[b]-monthly[a]:,.0f}/mo for {persona[b]-persona[a]:+.1f} pts = ${step(a,b):,.0f} per point-month")
def best(p, arms):
    return max(arms, key=lambda a: p * persona[a] - monthly[a])
for arms in (["prod", "f64"], ["prod", "f64", "f16"], ["prod", "f64", "cor"]):
    seen = []
    for p in range(0, 5001, 10):
        b = best(p, arms)
        if not seen or seen[-1][1] != b:
            seen.append((p, b))
    print(arms, "best from price:", seen)
