---
schema: 1
type: fix
scope: claude-agent-sdk-sonnet-5-6
date: 2026-12-22
title: models: claude-agent-sdk 0.2.201, whose bundled CLI knows claude-sonnet-5-6
---
The `claude-cli` extra requires `claude-agent-sdk>=0.2.201,<0.3`, and the root lock moves from 0.2.163 to 0.2.201.
Every call on `claude-sonnet-5-6` through the subscription route logged `[claude-code:unrecognized_model]`, because
the CLI bundled with 0.2.163 (2.1.286) does not know the model. 0.2.201's CLI (2.1.354) is the first that does:
the string `claude-sonnet-5-6` is in its binary, and 0.2.200's (2.1.353) has none.

- `pyproject.toml`: the cooldown exemption for the SDK admits 0.2.201 (published 2026-12-21T20:18Z) and nothing newer.
- `packages/models/pyproject.toml`: the floor, and the comment's verified versions.
- The private SDK surface (`_claude_sdk_internals.PRIVATE_SURFACE`, the transport's module `anyio`) was read in
  0.2.201's `client.py`, `_internal/query.py`, `_internal/sdk_mcp_bridge.py` and `_internal/transport/subprocess_cli.py`:
  unchanged. `tests/enforcement/_underscore_exemptions.txt` names the versions.
- 0.2.201 dropped the `claude -v` probe. `test_the_sdk_starts_its_cli_through_its_module_global_anyio` asserted the
  probe's spawn line; it now asserts every spawn in the transport goes through the module's `anyio`, and none through
  asyncio or the stdlib.
- The live Claude CLI batch gains a thinking-off case: each schema shape, invoked and streamed, on the pool with
  `thinking={"type": "disabled"}` on `claude-sonnet-5-6`, must answer in its schema. The subscription model sends
  that as `--thinking disabled` (the SDK's `ThinkingConfigDisabled`); the model refuses it at every effort, and CLI
  2.1.354 retries without the thinking field ("the API refused thinking:{type:'disabled'} for model ... Sending the
  request again without the thinking field", read from the bundled binary). The release gate proves the retry, and
  reads each pooled CLI's arguments and environment from `/proc`: `--thinking=disabled`, `--effort=low`,
  `CLAUDE_CODE_EFFORT_LEVEL=low`.
- The subscription model sends effort `low` (`_EXPLICIT_NO_THINKING_EFFORT`, the lowest the CLI takes) to a call whose
  caller passed `thinking={"type": "disabled"}` itself and named no effort; it sent `high`. A deliberate
  subscription-route rule: the CLI cannot be asked for no thinking on a model that refuses `disabled` (it drops the
  field and the model thinks at the effort sent), so the cheapest effort stands in. No per-model fact is read. A call
  that gives no thinking at all keeps `high`, as on the API route; thinking on with no effort keeps `high`; a named
  effort is kept. `CLAUDE_CODE_EFFORT_LEVEL` carries the same word. Tests in `test_claude_cli_api_parity.py`,
  mutation-checked: explicit disabled back to `high` fails 2; the default read from the defaulted thinking (every
  call at `low`) fails 1; a named effort ignored fails 4; `low` for every call fails 2.
- Each pooled CLI start logs its thinking and effort at DEBUG ("A pooled Claude CLI's thinking and effort");
  `test_claude_cli_pool.py` checks it, and fails when the effort is dropped from the line.
- The pool no longer sets `CLAUDE_AGENT_SDK_SKIP_VERSION_CHECK`, and `test_claude_cli_start_skips_version_check.py`
  is gone. It kept the SDK from spawning `claude -v` on the event loop; 0.2.201 spawns no probe, and the flag would
  only hide the warning that a CLI is too old to report its version, which such a CLI should give.
- Not run here: `scripts/test-live-claude-cli.sh` needs `CLAUDE_CODE_OAUTH_TOKEN`; the release workflow runs it on
  the tag.

## Consumer note
A host on the `claude-cli` extra resolves claude-agent-sdk 0.2.201 or newer. A host with a 14-day `exclude-newer`
cooldown needs the same `claude-agent-sdk` exemption, or its lock cannot resolve 0.2.201 until 2027-01-04. Only a
subscription call that passes `thinking={"type": "disabled"}` and names no effort moves, from `high` to `low`: in
metallm, the cheap stages (`services/model_answer.py`); its other calls give no thinking and keep `high`. Name
`effort="high"` to keep the old effort with thinking off.
