---
artifact: build-plan
version: 1
scope: evals-replay-temperature
branch: evals/replay-temperature-1659
last_validated: 2026-12-23
---

# Build plan: a recording refuses a client stating another temperature

## Goals

Issue #1659. A recording holds one model at one temperature, and three gaps let a client at another temperature use
it: `RECORD=missing` pays for a call and then refuses it, a held call is served across temperatures, and the paid,
refused call is missing from the run's spend. The owner, 2026-12-23, asked whether a plain replay should refuse a
client at another temperature too, although that can turn a host's passing offline run red: yes
(`.prawduct/owner-rulings.md`, "seven asks"). It serves the owner's goal for this line: evals whose numbers are of the
model and settings they name.

Three shapes were built and reverted in the burn-down wave (`c8c4e1669`, `c025ebb16`, `c50b7972f`); the issue lists
what each broke. This plan's shape, and what it decides (each an inference of the builder's, for the review to show):

- **Refused as a call is asked, never as the client is built.** A `Model` handed to `Clients` is a settings template
  that sends nothing, whatever temperature it states; the models derived from it send. So the check runs at the top
  of every call, in every mode (replay, `RECORD=missing`, `RECORD=1` over a file this run already wrote), before a
  held call is served and before anything is sent.
- **Inside `noting_misses`.** The refusal is a `RecordingRefused`, raised where a replay miss is, so a runner that
  catches it still fails its cell.
- **What "another temperature" is.** The client states one (not `None`), the file's calls were sent at one (not
  `None`), and they differ. The temperature compared is the one the client would send, after a model that takes none
  has had it dropped.
- **A client stating none is held to the file.** Over a held call it is served; that is what a recording replayed by
  code that names no temperature has always done. About to send a call the file lacks, over a file sent at a
  temperature, it is refused before sending: its answer would carry no temperature and be refused once paid.
- **A client stating one over a file sent with none is not refused up front.** Whether the provider takes the
  setting is known only by sending (a declined setting is sent again without it), so the file may be its own.
- **A call paid and then refused is in the run's spend.** The refusal carries the paid completion
  (`RecordingRefused.paid`) and the `Model` notes it, once: a recorder that noted it itself counted it twice under a
  client that reports its own spend.
- **The recorder is told the temperature; it reads no attribute** (decided at the review, 2026-12-23). A host client
  may hold one temperature and send another, and reading an attribute named `temperature` refused such a client its
  own recording. `record`, `record_missing` and `replay` take `temperature=`, as they take `settings=`; told nothing,
  a recorder behaves as it did. Left open, and said in the changelog: a `Model` wrapped in a recorder by hand is told
  nothing unless the caller passes it; a judge's paid, refused call is not in the spend; two clients at two
  temperatures built on one file that holds nothing yet (the second pays once before it is refused).
- **The check reads what the client holds, never the file again** (decided at the second review round). Two ways of
  looking at the file before a call were built and removed: re-reading it replaced what a client recording only what
  is missing had held, and reading only its temperature left a second client's ask numbers as they are on
  `evals/main`, which the review then read as a regression. A third shape, refusing nothing up front once the
  file's size had moved, switched the refusal off whenever another client wrote the file, and was removed too.
  Known and left: a recording client that holds calls of a file another client then removes or replaces is refused
  on what it held. Two clients recording one file
  is its own defect on `evals/main` (one cell asking one prompt through both replays out of order), filed apart.

## Chunks

Review: one cumulative over the chunk (`cumulative-final`).

### Chunk 01: The refusal, the spend, and what a host reads

- `packages/evals/src/threetears/evals/testing/recorded_completions.py`: the temperature the recorder is told its
  client asks for (`record`, `record_missing` and `replay` take `temperature=`) is checked at each
  call; the unsendable call of a client stating none is refused before it is sent; a paid call the file then refuses
  rides on the refusal (`RecordingRefused.paid`).
- `packages/evals/src/threetears/evals/providers/model.py`: a model tells its recorder the temperature it asks for,
  and notes a paid, refused call as spend.
- Tests, each through `Eval.run` or `quick.files.main` where the issue asks: the three numbered gaps; the `Clients`
  template flow completing a recording under `RECORD=missing`, the template stating a temperature and stating none;
  a caught refusal still fails the run; a client stating none replays a file sent at a temperature.
- Records: `CHANGELOG.md` (what a host sees, and the upgrade note for a replay that now refuses),
  `packages/evals/MIGRATIONS.toml` if the host contract moves, the module docstring, `docs` pages that describe
  recording, `packages/evals/api/surface.json` and the reference page regenerated.

Done when: the named tests pass and fail without the change; `packages/evals` and `tests/enforcement/` are green on
the pool; lint and typecheck clean; the cumulative Critic has no blocking finding. Then it is offered to Discodon and
the owner for the merge into `evals/main`.
