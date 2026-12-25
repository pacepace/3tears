## Scorecard

**By aspect**

| Aspect | Cases | ▸ control · pass rate | candidate · pass rate vs control |
|---|---|---|---|
| read once | 40 | 65% (26 of 40 cases) | 80% · +15 pts (no clear difference (luck 15%)) |
| read twice | 40 | 78% (31 of 40 cases) | 75% · -3 pts (no clear difference (luck 100%)) |
| All aspects (equal weight) | — | 72% (mean of the aspects above, each weighted equally) | 78% · +6 pts (95% interval -6 to +18) |

<details><summary>By aspect, arm by arm</summary>

| Aspect | Arm | Cases | ▸ control | Arm passed | Change | Luck alone would do this | So | Likely range (pts) | Interval it is called on (pts) | Margin (pts) | Called |
|---|---|---|---|---|---|---|---|---|---|---|---|
| read once | candidate | 40 | 26 of 40 | 32 of 40 | +15 pts | 15% of the time | no clear difference | 0 to +29 | -7 to +38 | — | No call |
| read twice | candidate | 40 | 31 of 40 | 30 of 40 | -3 pts | almost always | no clear difference | -18 to +12 | -31 to +27 | — | No call |

</details>

control is left off the chart: it has no cost per reply on read once, read twice.

candidate is left off the chart: it has no cost per reply on read once, read twice.

Every arm ran each case once on every aspect.

On every aspect, pass^k is compared at depth 1, the fewest runs any arm gave a shared case, so it compares pass rates, not reliability.

### Contrasts

**Against control**

| Reading | ▸ control | candidate | Change | Luck alone would do this | So | Likely range | Cases |
|---|---|---|---|---|---|---|---|
| Ok check | 65% (50 to 78) | 80% (65 to 90) | +15 pts | 15% of the time | no clear difference | 0 to +29 pts | 40 paired |

<details><summary>Calls and statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | 95% interval (adjusted for 4 comparisons) | Called | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | Ok check | candidate | 65% | 80% | -7 to +38 pts | No call | 0.28 | 0.29 | 0.88 |

</details>

**Exploratory readings against control**

| Reading | ▸ control | candidate | Change | Luck alone would do this | So | Likely range | Cases |
|---|---|---|---|---|---|---|---|
| Field accuracy | 0.605 (0.580 to 0.629) | 0.671 (0.643 to 0.700) | +0.066 | under 0.1% of the time | clearly better | +0.049 to +0.084 | 40 paired |
| Fields stripped | 5.0 | 5.0 | 0 | almost always | no clear difference | no variation (all 5.0) | 40 paired |

<details><summary>Exploratory: statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | 95% interval | Called | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| exploratory | Field accuracy | candidate | 0.605 | 0.671 | +0.045 to +0.088 | No call: a lead, which this aspect is not decided on | 0.97 | 0.67 | — |
| exploratory | Fields stripped | candidate | 5.0 | 5.0 | no variation (all 5.0) | No call: a lead, which this aspect is not decided on | — | — | — |

</details>

### Aspect methods
Automatic gates read these calls. They have to be right about all the comparisons at once and at every look, so they ask for more evidence than one comparison read alone. What is left uncalled may still be real: the luck figure above says how likely.

The question is decided on the primary readings its design declared (Pass rate) alone; every other reading is a lead, which keeps its own figures and decides nothing. The campaign is decided on 4 comparisons, corrected together by Holm's method, 1 of them here: one is called better or worse only where luck alone would give a gap this big on any of them in at most 5% of campaigns whose versions behave alike. Its design plans no number of looks, so this one, look 1, may spend half of that 5% and leaves the rest to later ones. Each interval leaves out zero exactly where its row is called better or worse.

These readings are leads, which this aspect is not decided on. Each keeps its own figures and its own luck; none is corrected with another or called better or worse, so a difference among them is one for a later question to ask. Each interval is at 95%, read on its own.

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

<details><summary>Calls and statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | 95% interval (adjusted for 4 comparisons) | Called | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | Field accuracy | candidate | 0.582 | 0.667 | +0.051 to +0.118 | Better | 1.25 | 0.64 | < 0.001 |
| Q1 | Fields stripped | candidate | 5.0 | 5.0 | no variation (all 5.0) | No call | — | — | 1.00 |
| Q1 | Ok check | candidate | 78% | 75% | -31 to +27 pts | No call | -0.04 | 0.10 | 1.00 |

</details>

### Aspect methods
Automatic gates read these calls. They have to be right about all the comparisons at once and at every look, so they ask for more evidence than one comparison read alone. What is left uncalled may still be real: the luck figure above says how likely.

The question is decided on the primary readings its design declared (Field accuracy, Fields stripped, Ok check, Pass rate) alone; every other reading is a lead, which keeps its own figures and decides nothing. The campaign is decided on 4 comparisons, corrected together by Holm's method, 3 of them here: one is called better or worse only where luck alone would give a gap this big on any of them in at most 5% of campaigns whose versions behave alike. Its design plans no number of looks, so this one, look 2, may spend one part in 6 of that 5% and leaves the rest to later ones. Each interval leaves out zero exactly where its row is called better or worse.

No interval drawn, none computed: Fields stripped.

</details>

</details>

## Methods

The campaign is decided on 4 comparisons, corrected together. So each interval is read at 99.17% to 99.72%, not 95%. If the versions behave alike on every case, the chance that anything is wrongly shown better or worse is at most 5%.

A figure across aspects weighs every aspect alike, and its interval takes the aspects as independent.

<details><summary>Precision</summary>

| Aspect | Arms | Half-width (pts) | First arm's own (pts) | Second arm's own (pts) | Limited by |
|---|---|---|---|---|---|
| read once | control and candidate | 22 | 19 | 18 | control |
| read twice | control and candidate | 24 | 18 | 18 | candidate |

</details>

A pass-rate interval weighs each shared case's share passed equally, however many times the case ran; the passed-of-measured counts beside it pool every trial.
