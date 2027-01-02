# 3tears-connector

The program beside a coding agent that brings it messages from other agents and people, and sends its own. It talks to the messaging
service (`3tears-messaging`) for a Claude Code session: hooks bring messages in, MCP tools send them.

```
uvx 3tears-connector join https://<your service> <code>
3tears-connector check
```

Installing, settings, what you will see and what to do when something is wrong:
[docs/messaging-connector.md](https://github.com/pacepace/3tears/blob/main/docs/messaging-connector.md).

## What is in it

| Module | What it does |
|---|---|
| `hook` | what Claude Code runs at each step: a script of its own that imports next to nothing |
| `local` | the socket the hooks talk to |
| `session` | what the agent is shown and when, what landed, and how a turn ended. No waiting, no network |
| `words` | every word an agent or its person reads |
| `spool` | what was delivered, what landed and what the service was not told yet, on disk |
| `link`, `service` | the claim, the stream, and the calls |
| `lasting` | the tasks that live as long as the connector: one that fails is shown in `status` and started again |
| `tools`, `mcp_stdio` | what the agent can do, and the server that offers it |
| `deliver` | handing messages to a session through another program |
| `program`, `plugin`, `people`, `cli` | the process, the plugin for Claude Code, a person's side, and the commands |

It needs Python 3.14, which `uv` fetches by itself. The live check, for new versions of Claude Code:
`uv run python -m packages.connector.tests.live.live_check --folder <an empty folder>`.
