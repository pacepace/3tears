## Scorecard

**By aspect**

| Aspect | Cases | ▸ control · pass rate | candidate · pass rate vs control |
|---|---|---|---|
| kept | 40 | 78% (31 of 40 cases) | 75% · -3 pts (no sign of a difference (luck 100%)) |
| not shown kept | 40 | 78% (31 of 40 cases) | 75% · -3 pts (no sign of a difference (luck 100%)) |
| All aspects (equal weight) | — | 78% (mean of the aspects above, each weighted equally) | 75% · -3 pts (95% interval -15 to +10) |

<details><summary>By aspect, arm by arm</summary>

| Aspect | Arm | Cases | ▸ control | Arm passed | Change | Luck alone would do this | So | Likely range (pts) | Stricter interval (pts) | Margin (pts) | It calls |
|---|---|---|---|---|---|---|---|---|---|---|---|
| kept | candidate | 40 | 31 of 40 | 30 of 40 | -3 pts | almost always | no sign of a difference | -18 to +12 | -31 to +27 | — | No call |
| not shown kept | candidate | 40 | 31 of 40 | 30 of 40 | -3 pts | almost always | no sign of a difference | -18 to +12 | -31 to +27 | — | No call |

</details>

control is left off the chart: it has no cost per reply on kept, not shown kept.

candidate is left off the chart: it has no cost per reply on kept, not shown kept.

Every arm ran each case once on every aspect.

On every aspect, pass^k is compared at depth 1, the fewest runs any arm gave a shared case, so it compares pass rates, not reliability.

## kept

no sign of a difference between candidate and control (luck alone would do this almost always).

<details><summary>kept in full</summary>

control (control) vs candidate · kept · 1 Nov 2026 · 40 cases × 1 repeat

**Scoreboard**

| Arm | Ran | Usable | Passed | Failed by check | Failed by judge | Cost per 1,000 replies |
|---|---|---|---|---|---|---|
| ▸ control | 40 | 40 | 31 | 9 | 0 | — |
| candidate | 40 | 40 | 30 | 10 | 0 | — |

### Contrasts

**Against control**

| Reading | ▸ control | candidate | Change | Luck alone would do this | So | Likely range | Cases |
|---|---|---|---|---|---|---|---|
| Field accuracy | 58.2% (56.1 to 60.3) | 66.7% (63.9 to 69.4) | +8.5 pts | under 0.1% of the time | clearly better | +6.7 to +10.3 pts | 40 paired |
| Fields stripped | 5.0 | 5.0 | 0 | almost always | no sign of a difference | no variation (all 5.0) | 40 paired |
| Ok check | 78% (62 to 88) | 75% (60 to 86) | -3 pts | almost always | no sign of a difference | -18 to +12 pts | 40 paired |

<details><summary>Stricter test and statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | Stricter 95% interval (adjusted for 3 comparisons) | It calls | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | Field accuracy | candidate | 58.2% | 66.7% | -7.1 to +21.9 pts | No call | 1.25 | 0.64 | 0.32 |
| Q1 | Fields stripped | candidate | 5.0 | 5.0 | no variation (all 5.0) | No call | — | — | 1.00 |
| Q1 | Ok check | candidate | 78% | 75% | -33 to +29 pts | No call | -0.04 | 0.10 | 0.32 |

</details>

### Aspect methods
Automatic gates and early stopping use this test. It has to be right about all the comparisons at once, so it asks for far more evidence before it calls a difference, and calls fewer. What it leaves uncalled may still be real: the luck figure above says how likely.

3 comparisons this question asks about carried a p and were corrected together by Holm's method at α=0.025; a separation stands only where the adjusted p is below it and the interval excludes zero. Each interval is at 99.17%, so the family's intervals hold together at 95% over the 2 looks its design plans, where each look's cases were fixed before its data; where cases were added as a reading asked, that holds only as far as the caveat on looks says.

No interval drawn, none computed: Fields stripped.

</details>

</details>

### Contrasts

**Against control**

| Reading | ▸ control | candidate | Change | Luck alone would do this | So | Likely range | Cases |
|---|---|---|---|---|---|---|---|
| Field accuracy | 0.582 (0.561 to 0.603) | 0.667 (0.639 to 0.694) | +0.085 | under 0.1% of the time | clearly better | +0.067 to +0.103 | 40 paired |
| Fields stripped | 5.0 | 5.0 | 0 | almost always | no sign of a difference | no variation (all 5.0) | 40 paired |
| Ok check | 78% (62 to 88) | 75% (60 to 86) | -3 pts | almost always | no sign of a difference | -18 to +12 pts | 40 paired |

<details><summary>Stricter test and statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | Stricter interval | It calls | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | Field accuracy | candidate | 0.582 | 0.667 | +0.056 to +0.114 | Better | 1.25 | 0.64 | < 0.001 |
| Q1 | Fields stripped | candidate | 5.0 | 5.0 | no variation (all 5.0) | No call | — | — | 1.00 |
| Q1 | Ok check | candidate | 78% | 75% | -33 to +29 pts | No call | -0.04 | 0.10 | 0.31 |

</details>

### Aspect methods
Automatic gates and early stopping use this test. It has to be right about all the comparisons at once, so it asks for far more evidence before it calls a difference, and calls fewer. What it leaves uncalled may still be real: the luck figure above says how likely.

3 comparisons this question asks about carried a p and were corrected together by Holm's method at α=0.025; a separation stands only where the adjusted p is below it and the interval excludes zero. Each interval is at 99.17%, so the family's intervals hold together at 95% over the 2 looks its design plans, where each look's cases were fixed before its data; where cases were added as a reading asked, that holds only as far as the caveat on looks says.

95% (adjusted for 3 comparisons) is the level the intervals are read to hold together over the 2 looks the design plans; it holds where each look's cases were fixed before its results, and is not shown where a look's cases were sized from an earlier reading, which is not shown to keep it for Field accuracy.

No interval drawn, none computed: Fields stripped.

</details>

</details>

## Methods

Each arm's 2 readings are corrected together. So each interval is read at 98.8%, not 95%. For any one arm, the chance of being wrongly shown better on some aspect is at most 2.5%, and likewise for wrongly shown worse.

A figure across aspects weighs every aspect alike, and its interval takes the aspects as independent.

<details><summary>Precision</summary>

| Aspect | Arms | Half-width (pts) | First arm's own (pts) | Second arm's own (pts) | Limited by |
|---|---|---|---|---|---|
| kept | control and candidate | 24 | 18 | 18 | candidate |
| not shown kept | control and candidate | 24 | 18 | 18 | candidate |

</details>

A pass-rate interval weighs each shared case's share passed equally, however many times the case ran; the passed-of-measured counts beside it pool every trial.
