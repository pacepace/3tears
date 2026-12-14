# editor arithmetic: frontier under per-call vs per-task cost basis
d = {
 "atlas-m.off.r0":(1.0,94.0,1.539),"atlas-m.off.r1":(1.06,96.4,1.599),"atlas-m.low.r0":(1.6,96.6,1.469),
 "atlas-m.low.r1":(1.655,97.92,1.504),"atlas-m.high.r0":(3.4,97.7,1.43),"atlas-m.high.r1":(3.477,98.66,1.452),
 "brisk-s.off.r0":(0.18,91.1,1.579),"brisk-s.off.r1":(0.196,94.6,1.668),"brisk-s.low.r0":(0.288,95.3,1.492),
 "brisk-s.low.r1":(0.302,97.15,1.539),"brisk-s.high.r0":(0.612,96.6,1.442),"brisk-s.high.r1":(0.633,97.96,1.476),
 "nano-xs.off.r0":(0.03,81.0,1.698),"nano-xs.off.r1":(0.036,88.5,1.888),"nano-xs.low.r0":(0.048,87.9,1.559),
 "nano-xs.low.r1":(0.054,92.7,1.68),"nano-xs.high.r0":(0.102,91.3,1.479),"nano-xs.high.r1":(0.111,94.8,1.566),
}
V=4_000_000
def frontier(cost):
    pts=sorted(d, key=lambda a:(cost(a), -d[a][1]))
    # lower convex hull for "best at some price": iterate
    best=[pts[0]]
    cur=pts[0]
    while True:
        cands=[a for a in d if d[a][1]>d[cur][1] and cost(a)>cost(cur)]
        if not cands: break
        nxt=min(cands,key=lambda a:(cost(a)-cost(cur))/(d[a][1]-d[cur][1]))
        best.append(nxt); cur=nxt
    return best
for name,cost in [("per call",lambda a:d[a][0]),("per task",lambda a:d[a][0]*d[a][2])]:
    f=frontier(cost); print(name, f)
    for a,b in zip(f,f[1:]):
        g=d[b][1]-d[a][1]; gap=(cost(b)-cost(a))*V/1000
        print(f"  {a}->{b}: gain {g:.2f} gap ${gap:,.0f}/mo per point ${gap/g:,.0f}")
    print("  cost order:", sorted(d,key=cost)[:10])
