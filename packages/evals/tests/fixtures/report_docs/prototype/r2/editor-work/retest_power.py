from math import sqrt
from statistics import NormalDist
p, gate = 0.971, 0.970
for n in (1200, 3600, 6000, 12000):
    se = sqrt(p * (1 - p) / n)
    print(n, round(se * 100, 3), "pts SE; P(point est < gate | true=97.1%) =", round(NormalDist().cdf((gate - p) / se), 3))
se_needed = (p - gate) / 1.645
print("n for one-sided 95% lower bound >= gate:", round(p * (1 - p) / se_needed**2))
