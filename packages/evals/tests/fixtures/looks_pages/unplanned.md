## Scorecard

**By aspect**

| Aspect | Cases | ▸ control · pass rate | candidate · pass rate vs control |
|---|---|---|---|
| read once | 40 | 65% (26 of 40 cases) | 80% · +15 pts (no clear difference (luck 15%)) |
| read twice | 40 | 78% (31 of 40 cases) | 75% · -3 pts (no clear difference (luck 100%)) |
| All aspects (equal weight) | — | 72% (mean of the aspects above, each weighted equally) | 78% · +6 pts (95% interval -6 to +18) |

<details><summary>By aspect, arm by arm</summary>

| Aspect | Arm | Cases | ▸ control | Arm passed | Change | Luck alone would do this | So | Likely range (pts) | Stricter interval (pts) | Margin (pts) | It calls |
|---|---|---|---|---|---|---|---|---|---|---|---|
| read once | candidate | 40 | 26 of 40 | 32 of 40 | +15 pts | 15% of the time | no clear difference | 0 to +29 | -12 to +37 | — | No call |
| read twice | candidate | 40 | 31 of 40 | 30 of 40 | -3 pts | almost always | no clear difference | -18 to +12 | -29 to +25 | — | No call |

</details>

control is left off the chart: it has no cost per reply on read once, read twice.

candidate is left off the chart: it has no cost per reply on read once, read twice.

Every arm ran each case once on every aspect.

On every aspect, pass^k is compared at depth 1, the fewest runs any arm gave a shared case, so it compares pass rates, not reliability.

### Contrasts

**Against control**

| Reading | ▸ control | candidate | Change | Luck alone would do this | So | Likely range | Cases |
|---|---|---|---|---|---|---|---|
| Field accuracy | 60.5% (57.2 to 63.7) | 67.1% (61.8 to 72.0) | +6.6 pts | under 0.1% of the time | clearly better | +4.9 to +8.4 pts | 40 paired |
| Fields stripped | 5.0 | 5.0 | 0 | almost always | no clear difference | no variation (all 5.0) | 40 paired |
| Ok check | 65% (50 to 78) | 80% (65 to 90) | +15 pts | 15% of the time | no clear difference | 0 to +29 pts | 40 paired |

<details><summary>Stricter test and statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | Stricter 95% interval (adjusted for 3 comparisons) | It calls | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | Field accuracy | candidate | 60.5% | 67.1% | -7.0 to +18.8 pts | No call | 0.97 | 0.67 | 0.58 |
| Q1 | Fields stripped | candidate | 5.0 | 5.0 | no variation (all 5.0) | No call | — | — | 1.00 |
| Q1 | Ok check | candidate | 65% | 80% | -14 to +38 pts | No call | 0.28 | 0.29 | 0.94 |

</details>

### Aspect methods
Automatic gates and early stopping use this test. It has to be right about all the comparisons at once, so it asks for far more evidence before it calls a difference, and calls fewer. What it leaves uncalled may still be real: the luck figure above says how likely.

3 comparisons this question asks about carried a p and were corrected together by Holm's method at α=0.05; a separation stands only where the adjusted p is below it and the interval excludes zero. The family's intervals hold together at 95%.

No interval drawn, none computed: Fields stripped.

</details>

</details>

### Contrasts

**Against control**

| Reading | ▸ control | candidate | Change | Luck alone would do this | So | Likely range | Cases |
|---|---|---|---|---|---|---|---|
| Field accuracy | 0.582 (0.561 to 0.603) | 0.667 (0.639 to 0.694) | +0.085 | under 0.1% of the time | clearly better | +0.067 to +0.103 | 40 paired |
| Fields stripped | 5.0 | 5.0 | 0 | almost always | no clear difference | no variation (all 5.0) | 40 paired |
| Ok check | 78% (62 to 88) | 75% (60 to 86) | -3 pts | almost always | no clear difference | -18 to +12 pts | 40 paired |

<details><summary>Stricter test and statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | Stricter interval | It calls | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | Field accuracy | candidate | 0.582 | 0.667 | +0.059 to +0.111 | Better | 1.25 | 0.64 | < 0.001 |
| Q1 | Fields stripped | candidate | 5.0 | 5.0 | no variation (all 5.0) | No call | — | — | 1.00 |
| Q1 | Ok check | candidate | 78% | 75% | -30 to +26 pts | No call | -0.04 | 0.10 | 0.34 |

</details>

### Aspect methods
Automatic gates and early stopping use this test. It has to be right about all the comparisons at once, so it asks for far more evidence before it calls a difference, and calls fewer. What it leaves uncalled may still be real: the luck figure above says how likely.

3 comparisons this question asks about carried a p and were corrected together by Holm's method at α=0.05; a separation stands only where the adjusted p is below it and the interval excludes zero. The family's intervals hold together at 95% at each look.

95% (adjusted for 3 comparisons) is the level the intervals are read to hold together at each look; the most looks any contrast behind Field accuracy and Ok check had is 2, and the design plans no second one, so it is not shown to hold over them.

No interval drawn, none computed: Fields stripped.

</details>

</details>

## Methods

Each arm's 2 readings are corrected together. So each interval is read at 97.5%, not 95%. 95% (adjusted for 2 comparisons) is the level the intervals are read to hold together at each look; the most looks any contrast behind the pass rate on read twice had is 2, and the design plans no second one, so it is not shown to hold over them.

A figure across aspects weighs every aspect alike, and its interval takes the aspects as independent.

<details><summary>Precision</summary>

| Aspect | Arms | Half-width (pts) | First arm's own (pts) | Second arm's own (pts) | Limited by |
|---|---|---|---|---|---|
| read once | control and candidate | 22 | 19 | 18 | control |
| read twice | control and candidate | 24 | 18 | 18 | candidate |

</details>

A pass-rate interval weighs each shared case's share passed equally, however many times the case ran; the passed-of-measured counts beside it pool every trial.
