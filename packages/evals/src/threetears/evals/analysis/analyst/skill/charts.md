# The block catalog

Each claim carries one block. Choose the one that answers the claim's question most directly. Then test it: if the values flipped, would the claim have to change? If not, the block isn't evidence for the claim. `block_catalog` returns the current kinds with their query fields. `block_render` lets you try one before committing to it.

**Page one's table already shows the compared measures with their luck.** A claim's block shows what that table can't: what a gap is made of, where it sits, what it looks like. A block that redraws the table's rows is cut with its claim.

**A table and prose are always available.** When no chart kind fits the data, a table states the figures and a sentence states the finding. That is often the clearest choice for few numbers.

| Kind | The question it answers | Needs from the data | Misleads when |
|---|---|---|---|
| `forest` | How much did each option change against the control, and does the interval clear the margin? | A change and interval per option, one unit, one level; the margin if one was declared | Confirmatory readings and corrected contrasts share one chart; the margin band is read as the verdict and the size is left out |
| `bars` | How big is each option on one magnitude (cost, error rate, tasks passed)? | One value per row in one unit; a declared budget for a reference line | The axis doesn't start at zero; a rate near its ceiling is drawn as a pass rate instead of a failure rate from zero |
| `diverging_bars` | Where, across strata or levers, is a difference positive or negative, and how large? | A signed difference per row; intervals if any row is read as excluding zero | Uncorrected stratum deltas are read as confirmed; rows that could be chance are drawn as strongly as clear ones |
| `dot_interval` | Where does each option's rate sit against a floor, with its uncertainty? | A rate and interval per row; the floor's criterion | The gap is a few points and bars from zero would hide it (use this, not bars), or it shows no interval and the reader assumes certainty |
| `lines` | How does a measure move along an ordered axis: turn depth, version, date, input length? | Ordered categories; values per series; bands on at most two series | The x axis has no order; too many series each carry a band |
| `scatter_frontier` | Which options trade one measure against another, and which are on the frontier? | Two measures per option; a floor or price line where declared | The reader reads slope as value across unlike scales; never swap it for a dual-axis chart |
| `gate_scatter` | Which options land inside two gates at once, and how far inside? | Two gated measures per option, both thresholds | An option just inside a corner is read as safely in; its intervals belong in the tooltip or Watch |
| `range_bars` | How do latency distributions compare against a budget? | p50 and p95 (or similar) per option | A mean alone is shown, or the tail was shortened by declining work |
| `gate_matrix` | Which option passes which criteria in which task, and what binds? | Per task and option: status and the binding reason; cost | A cross-cutting aspect is read per task; the reader assumes routing to the cheapest cell is allowed |
| `lattice` | How do two crossed factors combine? Is there an interaction? | A full grid of factor levels with one metric, cost and status per tile | The grid is incomplete; a main-effect summary would read better and the tiles add noise |
| `heatmap` | Which cells of a target matrix are weak? | A value and n per cell; a cell floor | Cells have very different n and shading treats them alike; one overall number would hide the weak cell (this is the remedy) |
| `diff_heatmap` | Where do two configurations differ, cell by cell? | Two configurations over the same cells | The difference is within noise everywhere but saturates anyway; check the neutral band |
| `confusion` | What kind of errors does a classifier make? | Row-normalized counts per label axis | The matrix is too large for a phone; labels are ambiguous to humans too (state agreement in Method) |
| `examples` | What do failures actually look like? | Trials with stratum, arm, judge reason and excerpt | Cards are chosen to dramatize; pick them from where the loss concentrates and say how |
| `table` | Exact figures a reader will look up or compare across many columns | Any rows | It replaces a chart whose shape is the finding |
| prose | One fact that needs no picture | A figure key | It carries several numbers a table would hold better |

## Sources the analyses feed

Some blocks draw what an analysis computed, not a stored figure. `block_catalog` lists each source's kinds and parameters; these are the ones to reach for:

| Source | Draws | Use it for |
|---|---|---|
| `compare` | Two named arms' difference on one measure, overall and per slice, with its interval (paired where a contrast pairs them, else unpaired) | A claim that one option beats another when there is no control, or the control isn't one of them |
| `settle` | `settle_cases` rows: distance to the line, cases needed one- and two-sided, how often today's size reads the wrong way | Watch and next steps: what a re-run must look like to decide a thin clearance |
| `levers` | What one setting buys between arms differing in it alone, and where that effect reverses | Factorial sweeps: the lever and its interaction, instead of reading a lattice by eye |
| `bar_reads` | Each arm's reading against a declared bar, with its interval and the bar's line | A bar the question treats as the condition |
| `prices` | The price frontier's steps, price per point with its interval | The trade between cost and quality |

A `lattice` over configs also draws from the arms' own settings when the snapshot holds no configs rows but two or more settings cross fully.

An interval marked **computed** was computed here from a rate's count, not stated by the pipeline; on a repeated design it errs wide. Say "computed" when you cite one.

## Mechanics that keep a chart honest

- **One unit and one interval system per chart, with the level printed.** A 95% reading and a family-corrected contrast belong in separate charts.
- **Log axes when a measure spans more than about ten times,** and the caption says so.
- **A reference line sits only at a declared threshold,** read where the chart reads. A line at a convenient value looks like a rule nobody set.
- **Small multiples only where the kind draws panels,** sharing axes so the eye compares like with like.
- **One identity per arm for the whole page:** the same color and tag everywhere, the control marked. Color is never the only cue.
- **Exploratory rows are leads.** Bold only the rows that are clear.
- **Every chart's figures are in the appendix.** Hover is never the only way to read a value.

## Fitting the block to the claim

- **A claim about a gap draws the gap.** "Costs more than", "beats", "falls behind": draw the difference between the arms (`compare`, a `forest` over `contrasts`, `diverging_bars`), paired where a contrast pairs them, not each arm's level. A percent or a multiple beside the gap comes from the same basis as the gap. Where no key states it on that basis, state the gap, and log a `capability_gap`.
- **A claim about why a cost differs draws what it is made of:** each arm's cost by source, or the rate of the thing it did more of.
- **One change is never a chart.** A `forest`, `diverging_bars` or `dot_interval` that would draw a single row is refused. State that change in the prose, or in a table; to draw one gap between two arms, use `compare`.
- **Effects with intervals are drawn with them.** A lattice or bars of point estimates hides which effects are clear.
- **The claim's figure is in its block,** and so is the figure of every arm it compares. If it isn't, change the block or the claim.
- **A caption describes only what its block draws.** Name a bold row, a band or an overall row only if `block_render` shows it there.

When two kinds both fit, choose the one whose most visible feature is your claim: a forest makes the interval against a line most visible, bars the magnitude. When the kind you want doesn't exist, use a table and call `capability_gap`.
