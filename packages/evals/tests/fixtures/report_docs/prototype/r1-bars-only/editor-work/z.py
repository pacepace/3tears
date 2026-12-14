import math
# two-sample z for gaps using the snapshot's own 95% half-widths, independence assumed
rows = {
 "billing L-M": (94,92,1.1,1.1), "trouble L-M": (93,88,1.6,1.6), "persona L-M": (91,88,1.5,1.5),
 "research L-M": (92,89,1.4,1.4), "specul L-M": (90,89,1.8,1.8),
 "persona O-M": (90,88,1.5,1.5), "trouble resolves M-O": (90,82,4.4,5.6), "trouble escalates M-O": (95,90,3.2,4.4),
}
for k,(a,b,ha,hb) in rows.items():
    se = math.hypot(ha/1.96, hb/1.96); print(k, a-b, round((a-b)/se,2))
