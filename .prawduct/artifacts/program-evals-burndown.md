# Program: burning down the eval backlog

Drawn 2026-12-22 from a triage of all 191 open eval issues against evals/main 728c40d5b. This is a program, not a build
plan: each wave gets its own plan when it starts (`build-plan-evals-burndown-w1.md` is the first). An issue's own "Done
when" is its acceptance. Issue state lives on GitHub; this file only says which wave holds what, and why.

## Position

169 issues are built in six waves, 12 close with nothing to build, 10 are left out with a reason. The order is set by
three facts, not by priority labels:

1. Discodon's report branch (`fix/report-writer-round-b`) rewrites the report, page, analyst and bundle code. About half
   the backlog touches those files, so it waits for that merge.
2. Anything that moves a claim fingerprint stops a host's stored runs pooling with new ones. Those changes ship once,
   together, when Discodon says so: it has a priced claims eval waiting to launch.
3. The structure changes (coordinates, pooling per reading) and the re-root touch most of the package. They go last.

What I would do differently from "burn it all down": stop after wave 3 and look again. Waves 0 to 3 hold the wrong
numbers, false refusals and lost paid answers (#1205's items 3, 4, 6 and 8 ride wave 3a; the rest of it is structure). Wave 5 is refactoring the owner paused, with one result a host
would notice (#1440, #1189: runs stop splitting when an unrelated measure is declared).

## How each wave runs

- A wave has an integration branch off evals/main, held by a dedicated integrator subagent (Opus). Delegates work in
  isolated worktrees on disjoint files and run only the test files they touch.
- Opus takes pieces that need design judgement; Sonnet takes well-specified ones. At most six delegates at once.
- The integrator alone writes the shared files: root `CHANGELOG.md`, `packages/evals/MIGRATIONS.toml`, `api/surface.json`,
  `surface_tiers.json`, the generated surface docs, `schema/versioning.py`. Delegates return their text. Each wave takes
  one core minor and one durable minor at most, however many issues add a stored field.
- The heavy runs happen once per wave, on the merged branch, on the pool. The coordinator runs the Critic, then merges
  the wave into evals/main (owner's standing rule: we merge short of develop, the maintainer merges into develop).
- #1447 is brought up to evals/main when wave 1 lands (owner, 2026-12-23). Later waves reach develop in a later pull request.

## Working with Discodon

- Discodon pins a tag, so nothing changes for it until it moves the pin.
- Before a wave merges, its change list goes to the Discodon session: numbers, refusals, exit codes, wording, stored
  fields, fingerprints, names. Discodon greps its tests against the list and answers. An objection holds that change, not
  the wave.
- No builder touches a file Discodon's branch changes without asking first. The list is that branch's diff against
  evals/main.
- One statistics certification is shared: Discodon says when its tree is final, before it certifies.

## Decisions, by the wave that needs them

The owner accepted the recommendations for waves 1 to 3 on 2026-12-22 (`owner-rulings.md`). Wave 5's are still open.

| Wave | Issue | Question | Recommendation |
|---|---|---|---|
| 1 | #1224 | Does the function under test receive the case's reserved keys (id, stratum, world)? | No, as today; record it and close |
| 1 | #1216 | May the "your runner returns nothing" refusal keep reading the function's source? | Yes, as the one recorded exception |
| 2 | #1588 | May a cell reserve less than its web step's worst case, and skip its last claims if it outgrows that? | Yes, only where the host states an expected size |
| 3a | #1616 | May an out-of-run spend row store its search count (a core schema minor)? | Yes, optional |
| 3a | #1225 | How does a stored campaign reading say an arm answered nothing? | A "not tested" reading with its reason |
| 3b | #1635 | May a paid report go on after one read action breaks? | Yes: the failure is logged and named on the report, and a second one ends it |
| 3b | #1193 | Does the page one approved on 2026-12-22 replace the four-slot first screen? | Yes |
| 3b | #1142 | Do floors and guardrail margins cover U8, and a floor's stated reason U12? | Yes to both, after a one-page reading |
| 3b | #926 | Fix the late-question gap that was only disclosed on 2026-10-23? | Yes, one optional stored field |
| 3b | #1282 | Should engine comparisons give advice? | No: reword the line to say what to read |
| 3b | #1209 | How does a field grader say its values are a closed label set? | An optional `labels=` |
| 3b | #1188 | May cases join a judge template in place before any run has used it? | Yes |
| 3c | #1564 | Who may mark a claim criterion validated? | The host, with its control counts stored and shown as the host's own check |
| 3c | #1335 | Promote the nine types the host ports name to host-contract? | Yes, shapes unchanged |
| 5 | #1195 and the rest | Un-pause the structure work (paused 2026-11-24)? | Decide after wave 3 |
| 5 | #1189 | Does a reading compare only the definitions of the measures it reads? | Yes, with #1440 |
| 5 | #1205 | May detectable effects pool variance across served models? | No |

## Risks

- The branches this rests on are moving: #1447 is approved and may merge at any time, and the report branch has no date.
  If the report branch slips, wave 2 runs before wave 3 as planned and wave 3 waits.
- A wave that changes a certified file needs an 11-hour certification at today's pace. #1522 (wave 1) replaces that with a
  seconds-long check when no number moves, which is why it comes before wave 3a.
- Triage read the code but reproduced nothing. A builder who finds an issue already fixed, or caused otherwise, says so
  and stops.

## Inventory

### Wave 0 land and certify

| Issue | Size | What is left |
|---|---|---|
| #1587 | S | An undetermined claim does not say whether it was ever searched, and an undoubted one never is |
| #1603 | S | A confirmed-share reading over the claims the grader got to check |
| #1576 | S | The statistics certificate can hide a retried failure, or cover an edit it never ran |
| #1561 | M | Flaky test: engine comparisons interrupted and taken up finish whole |
| #1604 | M | Web-skipped caveat is silent when the cap or deadline cuts claims |
| #1536 | S | Flaky test: reads-past-50k alike on both paths[frontier] |
| #1534 | S | Flaky test: readings-match-results aggregates[scaled_two_aspects] |
| #1495 | S | Flaky test: report-forms key walk errors on the pool stall bound |

### Wave 1 free of the report branch

| Issue | Size | What is left |
|---|---|---|
| #1621 | S | An estimate given a case count asks price_largest_call at the plan's count and prices the arm at the hypothetical one |
| #1620 | S | Launch_estimate drops max_metered_calls, so an estimate admits a metered ceiling the launch refuses |
| #1615 | S | A resumed run's LaunchGroup reads spend_mode apparatus whatever the stored run's mode |
| #1622 | S | Spend_by_mode(since=...) lists every run the scope ever stored and filters the window in Python |
| #1617 | S | The web search port's spend unit ("query") is no public name, so a host's search count keys on a copy |
| #1413 | S | Evals pricer: the explanation paths' pre-existing gaps, and the engine-path probe's blind spot |
| #1411 | M | Record on each run whether its results are priced |
| #1627 | S | Archiving a template revision counts as editing it, so a definitions_reset blocks re-grade, second judge and judge repeat of every earlier run |
| #1359 | S | A template_cases set is digested two ways and reads customized |
| #1358 | S | The seed mints a case set over cases an operator archived |
| #1223 | M | Update_template edits a template's measured content in place, and updated_at is the only guard |
| #1176 | S | Evals seed: the presentation fill skips a name for a check the template lacks, or a name already taken, without reporting it |
| #1299 | S | A host measure named like a rubric dimension is not refused, and bars read it as the dimension |
| #1516 | M | One lease primitive for JobLeases and the re-grade guard |
| #1267 | S | Three failure paths of the cut-cell handling in run/runner.py have no test, and a comment misstates the interrupt's context |
| #1274 | S | Serving.md should say which jobs drain on a first cancel and when a second cancel cuts |
| #1633 | S | Job_poll on a refused report leaves out why; the attempt's refusals are read by no action |
| #1636 | S | Flaky test [08bd723c] cancel from another process ends 'lost' |
| #1613 | S | No job test asserts a failed write's unstored-sessions error |
| #1272 | S | A coarse store clock merges two cancels into one without job_cancel saying so, and a pending engine cell reads 'when it is continued' |
| #1392 | S | Schedule declaration fields: read-time constraints and older-build reads are unstated |
| #1485 | M | Campaign writes are serialised within one process only, and a recorded disposition is returned by position |
| #1216 | M | Follow-ups from the newcomer-mistakes package (O1+O3) |
| #1215 | M | Evals quick path: two wiring mistakes the refusal cannot see still score 0% silently (repr answers, a function grader over all-None answers) |
| #1230 | S | Eval takes no per-cell time limit |
| #1266 | M | A second Ctrl+C that lands while an interrupted quick comparison is being filed can leave it unfiled |
| #1277 | S | An on-ramp continuation regrades an earlier trial that holds checks but no stored primary grade |
| #1229 | S | Evals onramp: the scripted stuck run's exit 0 is pinned by no test |
| #1224 | S | Evals quick path: QUESTION: should the function under test receive the case as its author wrote it, reserved keys included? |
| #1281 | S | Under the case floor the rows carry advice the print withholds |
| #1227 | M | An upgrade that adds calls breaks recordings with a misleading message, and RECORD=1 re-records everything |
| #1222 | S | A host's recorded import lists can go stale silently |
| #1590 | M | Paid answers lost on a cancelled review, and four more faults around blind reads and recordings |
| #1573 | S | A blind-read labels file saved by Excel loses its place |
| #1484 | M | The claim read's host door duplicates the blind read's |
| #1234 | S | Blind_read_get does not say a closed read's ratings were left unwritten |
| #1233 | M | Every blind-read answer, get and close loads every read in the scope, and blind_reads_list is unpaged |
| #1235 | M | A model reviewer's rating names no read or served model, and one read's replaces another's |
| #1575 | M | The claims steps carry three copies of their billed model call |
| #1500 | S | The claims web-window bound under-counts NFKC-widened text |
| #1483 | S | Evals tests: a re-grade report's lost web step (LostCriterion.lost = "web") is never asserted |
| #1302 | S | A claims-only eval cannot lead with a claim reading (measure_order gate) |
| #1551 | S | Declare primary readings to scope a decision's comparison family |
| #1298 | S | A host measure declared with no family is described as a phase timing |
| #1290 | S | A reference key's facts dedupe on the whole fact, not claim and source alone |
| #1316 | M | Entity extractor credits a name the reply declines |
| #1522 | L | Statistics certificate goes stale on a moved fingerprint |
| #1184 | S | A cost or latency bar seeded from the skewed interval sits far above the mean |
| #1367 | S | The history compares elapsed-time measures across concurrency |
| #1389 | M | A watched judged measure reads its judges' tiers on every completed run |
| #1390 | S | Evals tests: the promotion fixtures read field accuracy above its declared range |
| #1255 | S | The writer eval kind counts a report writer's package defect as the candidate's error |
| #1256 | S | Campaign_update publishes control_from_run_id as a string, but null clears it |
| #1574 | S | Design.md says the engine has no A/A control |
| #1273 | S | CI's GitHub unit shards run the statistics certification's shards |
| #932 | S | The lease grid's widest cell can lose a lease under -n auto without loadgroup |
| #1200 | S | A fresh run never has an unrecorded identity coordinate |
| #1541 | S | Flaky test: report docs accepted render checks[kairo] |
| #1535 | M | Flaky test: result-reading-fields aggregates-scaled |
| #1532 | S | Flaky test: host-fit render check, no cue at two measures |
| #1531 | S | Flaky test: host-fit render check, crushed key column |
| #1494 | S | Flaky test: report-kit reference r3-classifier render check |

### Wave 2 larger, free of the report branch

| Issue | Size | What is left |
|---|---|---|
| #1481 | M | No MCP read shows a result's graded claims; campaign_export's documents don't reach an MCP client |
| #1144 | L | A supported retention action to delete unreusable runs (and their results/traces) |
| #1466 | M | Claim reading ungrounded_per_unit beside grounded_share |
| #1467 | M | A host-named document rendering joins claim readings' definition |
| #1468 | L | Claim evidence per criterion, so two criteria grade different text in one cell |
| #1325 | M | Publish a claim-grading call plan so hosts stop restating counts |
| #1588 | L | A web budget is refused on its worst case, in the trace and in the reservation |
| #1295 | L | Generalise pairwise judging to candidate kinds, calibrated on the owner's blind preferences |
| #1523 | L | The quick path declares an A/A with Eval(replicate_control=True) |
| #1228 | M | Evals quick path: cases missed on every repeat are neither ranked nor flagged (planted wrong labels were not surfaced) |
| #1333 | M | OpenRouter key budgets match the key pool and reset |
| #1174 | L | Tests: evals suite speed and cacheability (follow-ups from the 2026-11-14 pool survey) |

### Wave 3a wrong numbers, one certification

| Issue | Size | What is left |
|---|---|---|
| #1614 | S | The answered-nothing rule is defined twice in the bundle |
| #1616 | M | One reading of a search and a unit row: the out-of-run ledger and the run summary disagree with spend_by_mode |
| #1225 | M | Follow-ups from the on-ramp package O4 (an untested declared-check edge, contrast tables beside a silent arm, _silent in a loop) |
| #1226 | M | A report over more than 500 trials silently drops the rest and shows false per-case states |
| #1243 | S | The page's Trials table orders a host's cases by a number in their ids, not by their stored place |
| #1279 | S | The advice reads a question's margin in a pass rate's points on a first grader of another range |
| #1206 | S | One owner of each judged contrast's per-case values (re-score share, people-corrected, comparison) |
| #1180 | L | Lost trials: say which verdicts are not bounded, then bound them; count never-started cells as lost |
| #1181 | M | A cost cap should not bias a comparison |
| #1218 | M | Look-count edge cases (resumed runs, overlapping lone arms, re-measures, unorderable times) |
| #1217 | L | The looks rows: a t-test plan does not hold alpha under planner-sized extends, held claims read two-sided rows |
| #1183 | M | A count's interval is unchecked on skewed counts |
| #1185 | S | A spend or time under five cases silently leaves the campaign's measure readings |
| #1186 | M | Backlog from the interval and documentation-claims package |
| #1211 | M | Pass counts built outside pass_count still count graded trials only |
| #1231 | M | The #1208 conversion for the console and the report page: judge agreement as counts, served models labelled, one deciding rule, the interval's case dependence |
| #1208 | S | Blind-read agreement lines lead with a kappa that is 0 by construction when one side gave a single verdict |
| #1254 | M | A page built from a run whose judge was checked through Judge(labels=) says the judge has no human labels |
| #1303 | M | A claims reading with no truth source reads as a clean 0 on re-read |
| #1510 | M | Report a claims_dropped caveat when cells dropped items |
| #1304 | M | Undecided claim share readings give no case-count guidance |
| #1563 | L | Unit rubric dims follow-ups (#1552) |
| #1161 | M | Follow-ups from the wrong-numbers and cost-caps PR (five items left) |

### Wave 3b page and report

| Issue | Size | What is left |
|---|---|---|
| #1632 | S | A report is refused for an arm label that code itself printed on the page, so the analyst cannot mend it |
| #1634 | S | Levers_effects raises UnresolvableReference when only a candidate states a setting, and ends the report |
| #1635 | M | One tool defect ends a paid report; answer the call with an error and go on |
| #1318 | M | Campaign page claim does not link to its evidence |
| #1438 | M | An exploratory campaign can't name its arms, so pages print overlay text |
| #1501 | S | Campaign_disposition's arm cannot be named from the page: label differs, is truncated mid-escape, and no variant key is shown |
| #1247 | S | A written-page family with no aspect reads no looks |
| #1246 | S | No golden covers a plan of looks |
| #1245 | S | A family read several times with no plan prints its bare joint level |
| #1244 | S | Writer keys and analyst facts give a plan of looks' level with no plan check |
| #1242 | S | The page and first line print "case N" for a case whose own id is a bare number, holds whitespace or is long hex |
| #1241 | S | Evals quick path: a host case whose id is a bare number reads like a place on the error line ("case 1042") |
| #1237 | S | Two levers print under one name: a v16 campaign's axis named from its id overrides the host's name |
| #1207 | S | The report input carries re-score noise in the judge's table, and the share's description says it can exceed 1 |
| #1204 | M | Follow-ups from caveats and next steps (S5a-2) |
| #1203 | M | Follow-ups from surface by criteria (V) |
| #1212 | M | Report.aspect modules bind each other's underscore names |
| #1136 | L | Number-forms residue: S5c acceptance lines (one form per measure, role and value) and frozen drawing items |
| #1137 | M | Example pool selects only zero-on-primary trials; no confound check for the reasoning-ratio confound |
| #1142 | L | The report kit's remaining asks of the bundle: U8 and U12 (owner decision), U4, U9, U15 |
| #1193 | L | One default four-slot report on every door, rendered by code with no model |
| #1192 | M | Remedies as typed, invocable next steps in the first screen's what-would-change-it slot |
| #1191 | M | Backlog from the blind read's first slice |
| #1282 | S | An engine comparison's first line opens "No advice:", stating an absence |
| #1280 | S | A campaign page of several aspects opens with no advice |
| #1524 | S | Inspecting one aspect of a multi-aspect campaign hides A/A checks |
| #926 | S | An aspect adopted under a question keeps its source's asked_at, so a late criterion reads as set in advance |
| #1178 | S | A recorded campaign call does not say whether a person or a model made it |
| #1232 | S | A person's campaign call does not record the caller who relayed it |
| #848 | L | The blind read as a package workflow: host door, reviewer check, a clause that reads a person preference (judges A2, R1, E1, E2) |
| #1182 | M | A live simulated user is not a controlled stimulus |
| #1219 | M | The kit schema's descriptions are checked against the model for every field (Measure.unit drifts) |
| #1518 | M | Guidance to products assumes good faith: fix what is measured in advance, make the call from the readings |
| #1188 | M | Backlog from the served-model split and the judge-case revision |
| #1209 | M | Evals quick path: misleading lines an agent met in the on-ramp baseline (case numbering, 0% over no graded trial, a field grader shown as Accuracy, a withheld id, exit 0 with every case failed) |
| #1202 | M | Follow-ups from input-keyed recordings (S4) |
| #1179 | M | Follow-ups to #1173 (unfinished runs) |

### Wave 3c features on the merged report code

| Issue | Size | What is left |
|---|---|---|
| #1324 | L | Code graders report counts, N/A and a per-trial note |
| #1289 | L | The quick path grades against a case's reference key |
| #1564 | L | Calibration state withholds unvalidated claim readings |
| #1517 | L | A declared campaign names its arms by coordinate before any run, so a margin is declared in advance |
| #1171 | L | Page every listing, and let the store answer list membership |
| #1385 | L | Analyses_list hydrates whole analyses; one GIL-held call stalls the host's event loop |
| #1335 | M | Ports name only host-contract or stable types |
| #1327 | M | Stamp omitted-when-empty fields in the JSON schema |
| #657 | L | Nothing predicts an unrun cell or recommends which cell to run next |
| #1268 | M | Public names that only tests call, or that stay on a root only because a test reads them there |

### Wave 4 claim fingerprints, one batch

| Issue | Size | What is left |
|---|---|---|
| #1396 | M | Store the hedge span on GradedClaim so hosts can read caveat variety |
| #1474 | S | Regex upgrade moves verifier fingerprints without verifier change |
| #1339 | M | A wrong-relation contradicts makes a true claim unverifiable |
| #1340 | M | Restatement detection fell to 8 of 12 in paid pass 4 |

### Wave 5 structure, then the re-root

| Issue | Size | What is left |
|---|---|---|
| #1195 | L | Declare coordinates once by extending Sweepable (two steps; pooling through one path first) |
| #1440 | XL | Pool each reading on only the coordinates it depends on |
| #1189 | L | Backlog from #1160 (measure definitions in the measurement context) |
| #1190 | M | Follow-ups to #1062 (fingerprint over the evidence) |
| #1205 | L | Follow-ups from the campaign cells package (#1187) |
| #1024 | L | Arm ids beside labels (one-knob arm named by its lever) and typed stored reasons (S7) |
| #1126 | L | The report input carries the structure fields and the written page reads them (S5a-3, S5b) |
| #1196 | L | Field kinds on stored models, generation-first (after the identity chunks) |
| #1197 | L | Retire the mapped state vocabularies by ratchet |
| #1201 | M | One attest door for stored runs (stored-field unification remains) |
| #1288 | L | A host declares environment-global apparatus facts, stamped on each run and shown in runs_compare |
| #1198 | S | The public surface by criteria: admission test, helper demotion, zero unreached shapes (package V) |
| #1199 | XL | Re-root the public namespace by role in a single cut-over (owner ruling 2026-11-15) |

### Close

| Issue | Size | Why |
|---|---|---|
| #1439 | S | All three proposals and the comment's addition are on evals/main with tests. |
| #1287 | S | The grader it asked for has shipped and is in use, and its follow-ups are filed separately. |
| #1329 | S | Citing by sentence id removed the one-sentence rule this issue is about. |
| #1618 | S | Both proposed parts, the tests and the migration record are on evals/main; close when #1447 merges. |
| #1515 | S | Fixed at its cause, by a commit made after the runs the issue reports. |
| #1408 | S | The work landed with the test-speed line; the remaining measurement belongs on #1174, which tracks evals cacheability. |
| #1393 | S | The doors exist and the owner ruled the verifier stays as it is. |
| #1271 | S | The simulations it describes no longer exist, and the drain is held exactly rather than by rate. |
| #1134 | S | Its rules were overtaken by the 2026-12-10 and 2026-12-22 rulings, and writer-skill changes now go through #1009; close when the luck line merges. |
| #1471 | S | Duplicate of #1561, which is the newer issue with the most sightings. |
| #1152 | S | The follow-up shipped, there is no later sighting recorded, and the next one will name its caller. |
| #1175 | S | Every live item has its own issue. |

### Not planned

| Issue | Size | Why |
|---|---|---|
| #1177 | XL | A tracker: it closes when its children do, and T4 and T5 need paid runs and the owner; only its text can be brought current now. |
| #1013 | XL | The move waits on the re-root cut-over the owner put off and on where a light client can live; the evals-only slice is worth taking whenever providers is open. |
| #1009 | M | Its done-when is a paid campaign that separates; the last one spent $13.69 and read undecided. |
| #1002 | XL | Parked until the owner decides #1194, which itself waits on T4 and T5. |
| #1297 | XL | The owner deferred it as too big to design now, and the calibration data it waits for does not exist. |
| #1296 | XL | It waits on Discodon's capture design, by its own text. |
| #1194 | XL | Its evidence comes from paid runs that have not reported; the owner decided to decide after them. |
| #1117 | S | The owner froze it until the real-campaign track (T5) has run, and its files are the ones the open luck-* branches are rewriting. |
| #996 | XL | Owner ruled 'refuse now, SQL later' (2026-10-27, 2026-10-30) and it needs its own program; take items 3, 5 and the log size separately. |
| #1317 | S | Needs a timing from Discodon's prod store on a pin that has the fixes; the code left to change is #1411 and #1413. |
