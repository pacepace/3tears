## Scorecard

**By aspect**

| Aspect | Cases | ▸ control · pass rate | candidate · pass rate vs control |
|---|---|---|---|
| kept | 40 | 78% (31 of 40 cases) | 75% · -3 pts (no clear difference (luck 100%)) |
| not shown kept | 40 | 78% (31 of 40 cases) | 75% · -3 pts (no clear difference (luck 100%)) |
| All aspects (equal weight) | — | 78% (mean of the aspects above, each weighted equally) | 75% · -3 pts (95% interval -15 to +10) |

<details><summary>By aspect, arm by arm</summary>

| Aspect | Arm | Cases | ▸ control | Arm passed | Change | Luck alone would do this | So | Likely range (pts) | Interval it is called on (pts) | Margin (pts) | Called |
|---|---|---|---|---|---|---|---|---|---|---|---|
| kept | candidate | 40 | 31 of 40 | 30 of 40 | -3 pts | almost always | no clear difference | -18 to +12 | -28 to +23 | — | No call |
| not shown kept | candidate | 40 | 31 of 40 | 30 of 40 | -3 pts | almost always | no clear difference | -18 to +12 | -28 to +23 | — | No call |

</details>

control is left off the chart: it has no cost per reply on kept, not shown kept.

candidate is left off the chart: it has no cost per reply on kept, not shown kept.

Every arm ran each case once on every aspect.

On every aspect, pass^k is compared at depth 1, the fewest runs any arm gave a shared case, so it compares pass rates, not reliability.

## kept

no clear difference between candidate and control (luck alone would do this almost always).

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
| Ok check | 78% (62 to 88) | 75% (60 to 86) | -3 pts | almost always | no clear difference | -18 to +12 pts | 40 paired |

<details><summary>Calls and statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | 95% interval (adjusted for 4 comparisons) | Called | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | Ok check | candidate | 78% | 75% | -28 to +23 pts | No call | -0.04 | 0.10 | 1.00 |

</details>

**Exploratory readings against control**

| Reading | ▸ control | candidate | Change | Luck alone would do this | So | Likely range | Cases |
|---|---|---|---|---|---|---|---|
| Field accuracy | 0.582 (0.561 to 0.603) | 0.667 (0.639 to 0.694) | +0.085 | under 0.1% of the time | clearly better | +0.067 to +0.103 | 40 paired |
| Fields stripped | 5.0 | 5.0 | 0 | almost always | no clear difference | no variation (all 5.0) | 40 paired |

<details><summary>Exploratory: statistics</summary>

| Question | Reading | Arm | Control mean | Arm mean | Interval | Called | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| exploratory | Field accuracy | candidate | 0.582 | 0.667 | +0.060 to +0.109 | No call: a lead, which this aspect is not decided on | 1.25 | 0.64 | — |
| exploratory | Fields stripped | candidate | 5.0 | 5.0 | no variation (all 5.0) | No call: a lead, which this aspect is not decided on | — | — | — |

</details>

### Aspect methods
Automatic gates read these calls. They have to be right about all the comparisons at once and at every look, so they ask for more evidence than one comparison read alone. What is left uncalled may still be real: the luck figure above says how likely.

The question is decided on the primary readings its design declared (Pass rate) alone; every other reading is a lead, which keeps its own figures and decides nothing. The campaign is decided on 4 comparisons, corrected together by Holm's method, 1 of them here: one is called better or worse only where luck alone would give a gap this big on any of them in at most 5% of campaigns whose versions behave alike. This is look 2 of the 2 its design planned, each of which may spend an even share of that 5%. Each interval leaves out zero exactly where its row is called better or worse.

95% is the level each lead's interval is read to hold over the 2 looks the design plans; it holds where each look's cases were fixed before its results, and is not shown where a look's cases were sized from an earlier reading, which is not shown to keep it for Field accuracy.

These readings are leads, which this aspect is not decided on. Each keeps its own figures and its own luck; none is corrected with another or called better or worse, so a difference among them is one for a later question to ask. Each interval is at 97.5%, read on its own.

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

| Question | Reading | Arm | Control mean | Arm mean | Interval | Called | Hedges' g | Pairing r | Adjusted p |
|---|---|---|---|---|---|---|---|---|---|
| Q1 | Field accuracy | candidate | 0.582 | 0.667 | +0.056 to +0.114 | Better | 1.25 | 0.64 | < 0.001 |
| Q1 | Fields stripped | candidate | 5.0 | 5.0 | no variation (all 5.0) | No call | — | — | 1.00 |
| Q1 | Ok check | candidate | 78% | 75% | -28 to +23 pts | No call | -0.04 | 0.10 | 1.00 |

</details>

### Aspect methods
Automatic gates read these calls. They have to be right about all the comparisons at once and at every look, so they ask for more evidence than one comparison read alone. What is left uncalled may still be real: the luck figure above says how likely.

The question is decided on the primary readings its design declared (Field accuracy, Fields stripped, Ok check, Pass rate) alone; every other reading is a lead, which keeps its own figures and decides nothing. The campaign is decided on 4 comparisons, corrected together by Holm's method, 3 of them here: one is called better or worse only where luck alone would give a gap this big on any of them in at most 5% of campaigns whose versions behave alike, which is not shown to hold over the looks taken. This is look 2 of the 2 its design planned, each of which may spend an even share of that 5%. Each interval leaves out zero exactly where its row is called better or worse.

95% (adjusted for 4 comparisons) is the level the calls of better and worse are held to together over the 2 looks the design plans; it holds where each look's cases were fixed before its results, and is not shown where a look's cases were sized from an earlier reading, which is not shown to keep it for Field accuracy.

No interval drawn, none computed: Fields stripped.

</details>

</details>

## Methods

The campaign is decided on 4 comparisons, corrected together. So each interval is read at 99.17%, not 95%. 95% (adjusted for 4 comparisons) is the level the calls of better and worse are held to together over the 2 looks the design plans; it holds where each look's cases were fixed before its results, and is not shown where a look's cases were sized from an earlier reading, which is not shown to keep it for Field accuracy on not shown kept.

A figure across aspects weighs every aspect alike, and its interval takes the aspects as independent.

<details><summary>Precision</summary>

| Aspect | Arms | Half-width (pts) | First arm's own (pts) | Second arm's own (pts) | Limited by |
|---|---|---|---|---|---|
| kept | control and candidate | 24 | 18 | 18 | candidate |
| not shown kept | control and candidate | 24 | 18 | 18 | candidate |

</details>

A pass-rate interval weighs each shared case's share passed equally, however many times the case ran; the passed-of-measured counts beside it pool every trial.
