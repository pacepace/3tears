---
artifact: build-plan
version: 1
scope: suggest-picker
branch: feat/suggest-picker
base: develop
working-branches: []
last_validated: 2026-12-01
depends_on: []
governed_by:
  - artifact: project-preferences
    dispositions:
      - "lockstep family versions, web packages in npm-lockstep-files -> conforms: web/packages/suggest joins the list at the family's version and is not released"
      - "a new public Python name ships in a minor bump -> conforms by having none: no Python package; the checker is a script beside the cases, vendored like the picker"
      - "web package extracted from code already proven in one app -> excepted by the owner, 2026-12-01, for this package"
      - "a failure reaches the caller or an operator -> conforms: a rejected send is `failed`; a body that is not JSON is `not_json`; no message holds typed text"
partition: "serial -- 02 and 03 read the schemas and cases 01 writes; one fresh delegate ports 01 from its files alone"
---

# Build plan: one picker (contract, session, listbox, checker)

## Goals

**Response taken:** Proceed, citing the owner's rulings of 2026-12-01 (`owner-rulings.md`): one picker first; Heresay
validates (done, twice); a throwaway prototype (done, Chromium and Firefox); "3. Yes please" to building it, its plan
shown first. Requirements and design: `docs/suggest-requirements.md`, `docs/suggest-design.md`.

- **Product:** a page with a plain input gets suggestions that never choose the wrong row, from a host that answers in
  any language, and vendored by one file and one hash. No family release.
- **Architecture:** schemas and cases are the source; the JavaScript and the checker are implementations of them. Layers
  are separate and a test holds them so. Nothing is drawn under the person.
- **Constraints:** no dependency, no bundler, no DOM outside the picker; Node 24 for tests (CI), Chromium in CI. Nothing
  reaches `develop`, no PR, no version changes.
- **Tradeoffs accepted (owner):** text tables, local lists and misspellings are step 2. A pre-release until a second,
  different app has used it. The owner's (2026-12-01): the specification's source sits in the web package for step 1 and, ours, moves to
  `packages/suggest` in step 2, since a Python package now would need a version this line cannot take.
- **Base:** `develop` since the owner's yes to merging it in (2026-12-01); it was `feat/suggest`. Still nothing lands there.
- **Decisions made mid-build:** what an answerer sends over HTTP went into `spec.txt` as section 12 (LR-1 in the
  requirements; five rules of it originated here and kept by the owner, 2026-12-01). The checker exits 2, never 0, where it could not check something. It runs on
  Python 3.12 or later, since hosts vendor it. No version is bumped by a session (owner, 2026-12-01).
- **Level:** High for contract, session and picker (a model and a prototype ran). Medium for the checker and for
  anything WebKit or a screen reader would change. Cheapest step that raises it: the owner opens the test page in Safari.

## Build Chunks

### Chunk 01: The contract and the session, and their cases
- **Type:** code
- **Description:** new `web/packages/suggest/spec/` (schemas, cases as JSON lines, the rules in text), and
  new `web/packages/suggest/src/contract.js`, `session.js`. Cases for every row of the answer tables, every event and
  every rule the model proved; the random-sequence model becomes a test with its mutations. Exposed API: the contract.
- **Acceptance criteria:** every case passes; a delegate who has seen only the files ports the contract and session to
  Python and passes with no question left; each question left is a fault in the text and goes back into it.
- **Done when:** 1. `npm test` in `web/` 2. the port passes 3. committed; covered by the branch's cumulative review

### Chunk 02: The picker, and the one file
- **Type:** code
- **Description:** new `web/packages/suggest/src/picker.js`, the generated `picker.bundle.js` held to the sources by a
  test, a page under a strict content policy, and the prototype's tests as the first browser tests (Chromium in CI,
  Firefox here), each rule with its switch. The prototype is deleted once they pass.
- **Visual change:** yes
- **Acceptance criteria:** every rule of the Widgets section has a test that fails without it; the page with its script
  blocked is a plain form; no typed text is in any URL, message or log the tests can see.
- **Done when:** 1. tests in Chromium and Firefox 2. the owner has looked at the page, in Safari if they have it

### Chunk 03: The checker
- **Type:** cumulative-final
- **Description:** new `web/packages/suggest/spec/check.py`, standard library only: it asks a host's route the recorded
  questions and says where an answer breaks the contract, quoting no typed text. A sample route of three kinds of
  answer, one broken each way. README: how a host vendors the file, the hash and the cases.
- **Acceptance criteria:** every breakage of the sample route is named; the checker passes a right answer of each kind;
  Heresay's own rows, redacted, pass or fail for a stated reason (run by Heresay, on its owner's yes).
- **Done when:** 1. tests and suite recorded 2. `/prawduct:critic cumulative`, blocking resolved 3. the branch is pushed
  only on the owner's yes

## Not in this plan
The text rule, local lists, React, native, the Python package, a release, `develop`. The first real screen reader.
