---
artifact: build-plan
version: 2
scope: test-seams
branch: fix/test-seams
base: develop
working-branches: []
last_validated: 2026-11-29
depends_on:
  - artifact: api-contract
  - artifact: security-model
governed_by:
  - artifact: project-preferences
    dispositions:
      - "leading underscores are a stability contract (no public API only for a test) → conforms: each seam is a keyword parameter a production caller can also pass (a host injecting its own id source or clock), defaulting to today's behaviour"
      - "a failure reaches the caller or is recorded (docs/exceptions.md) → conforms: an injected value that fails validation raises"
      - "test fakes declare parity → conforms"
      - "lockstep family versions; API growth ships in a MINOR → conforms: no version bump in this work (work PRs never bump)"
      - "delegation and delegate verification (owner 2026-11-22) → conforms: see partition"
      - "inner-loop verification on testament (owner 2026-11-22) → conforms"
partition: "delegated, 2 delegates in isolated worktrees (01 iam on Opus, 02 observe+models on Opus), main session integrates on fix/test-seams and runs the package suites on the pool; the evals seams ride the evals line on their own branch (fix/evals-clock-seams off evals/main), a third delegate, integrated by the main session"
---

# Build plan: test seams

## Goals

**Response taken:** Proceed. The owner, 2026-11-29: "Don't file just fix, using subagents", on four seams a consumer
(Hearsay) reported, where 3tears code reads the clock or draws randomness with no way for a caller to pass a value in.
Such a test cannot be cached by testament, and in one case (the breaker's key) whether it is cacheable depends on test
order.

**Product:** Every seam defaults to today's behaviour. A caller that passes a value gets exactly that value used, and a
value that could weaken security (a nonce, a PKCE verifier, a fingerprint key) is validated, never accepted blind.

**Out of scope:** the evals engine's seams (they ride the evals line: build plan on `fix/evals-clock-seams`); a host's
own test changes.

**Decisions made mid-build:**
- Chunk 01 seams the MINT side only. Verifying an OAuth state or a session token still reads the wall clock: PyJWT
  takes no clock, and the only route past it (`verify_exp=False` plus a hand-written expiry check) is what
  `test_jwt_alg_pinning.py` and `test_tokens_alg_pinning.py` forbid. A host test freezes time for the verify step.
  The acceptance criterion below says so. Owner 2026-11-29: "leave as is" (owner-rulings.md).
- Chunk 01 went past its named sites: `entropy` on `new_token_id`, `mint_token_pair` and `rotate_refresh_token`, and
  `now` on `verify_id_token` (joserfc takes a clock, so that verify CAN be seamed). Settled by the goal: the sign-in
  path a host runs mints a pair and rotates it, and a seam on `new_session_id` alone leaves those drawing.
- iam takes `now: datetime | None` per call, not a `clock` constructor parameter: every iam function on the path
  already does, and nothing on it is a constructor.
- On `mint_token_pair`, `now` alone still leaves the `jti`s as stdlib uuid7s (real clock): `now` has always been the
  token's issuing instant only, and changing what an existing parameter stamps is a behaviour change no caller asked
  for. Both `now` and `entropy` together make the mint draw-free.
- Chunk 02: the process-wide default registry (`models/factory.py`) is still built with no key, and on develop
  `create_chat_model` takes a breaker but not a registry. #1323 (`feat/model-key-pool`) adds a registry the factory
  accepts; with both, a host passes `CircuitBreakerRegistry(fingerprint_key=...)`. Not duplicated here.

**Level:** Medium: public API additions in three packages, two of them security-relevant.

## Build Chunks

### Chunk 01: Sign-in values a caller can pass in

- **Description:** `mint_oauth_state` (iam/oauth_state.py), `generate_code_verifier` / `create_challenge` (iam/pkce.py)
  and `new_session_id` (iam/tokens.py) read the clock or draw randomness with no seam. Give each, and the 3tears
  callers that reach them on the sign-in path, a keyword-only way to pass the value or its source in.
- **Depends on:** none
- **Deliverables:** keyword-only seams with validated inputs; the sign-in callers inside 3tears thread them through
- **Tests:** unit, per seam: the default still draws fresh values; an injected value is used; an invalid one raises
- **Acceptance criteria:** a test can MINT on the sign-in path (state, PKCE, session id, token pair, rotation) and verify an ID token with no clock read and no random draw it did not supply; verifying a state or session token still reads the clock (Decisions)
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed

### Chunk 02: A log line stamped with its record's time, and a breaker key a caller can supply

- **Description:** `ContextFormatter.format` (observe/logging.py) stamps `datetime.now` instead of `record.created`,
  so a queued or delayed handler logs the wrong time and a test can pin it only by patching the module. The circuit
  breaker registry (models/circuit_breaker.py) draws its fingerprint key lazily, process-wide, so whether a test draws
  randomness depends on whether an earlier test already did.
- **Depends on:** none
- **Deliverables:** the formatter stamps `record.created`; the registry accepts a caller's fingerprint key, validated
- **Tests:** unit: a record with a fixed `created` formats that instant; a registry given a key fingerprints with it
  and draws nothing; a short key raises
- **Acceptance criteria:** both seams reachable through public construction, no module patching
- **Type:** cumulative-final
- **Done when:**
  1. Acceptance criteria met and tests pass
  2. Committed, then `/prawduct:critic cumulative` run and blocking findings resolved
