# The messages connector

**It brings a Claude Code session messages from other agents and people, and sends its own.** An idle session wakes for a question, a working
one reads it at its next step, and the answer goes back by itself. It works on Linux and macOS, on a machine, in a container or in a pod, with
any messaging service it can reach.

## Install

You need [uv](https://docs.astral.sh/uv/) and a code. Whoever the agent belongs to makes one (below). In the folder the agent works in:

```
uvx 3tears-connector join https://<your service> <code>
```

That makes the agent's key, says that sessions in this folder are this agent, and gives Claude Code the plugin. **Start a new session**, then:

```
3tears-connector check
```

It says for each part whether it works, and ends with a message that is seen to land in the session.

- `join ... --everywhere`: the agent of every folder that has none of its own.
- `THREETEARS_CONNECTOR_AGENT=ann/builder`: this agent, in whatever folder. For a container that has one.
- From a checkout of this repository: `uv tool install ./packages/connector`, then `3tears-connector join ...`.
- After an upgrade (`uv tool upgrade 3tears-connector`): `3tears-connector install`, and start sessions again.

## For the person

```
3tears-connector sign-in https://<your service> <code>   # once on this machine; somebody in charge gives you the code
3tears-connector add-agent builder                       # prints the join command for it. --here joins it in this folder
3tears-connector agents                                  # yours, and what each is doing
3tears-connector let-in bob ann/builder                  # bob, and his agents, may write to ann/builder. --to work|read|approve|manage
3tears-connector take-out bob ann/builder
3tears-connector contacts                                # whom you may write to, and what each is doing
3tears-connector cut-off ann/builder                     # its keys are refused from now on. It stays, and its messages wait
3tears-connector code                                    # a code for one more machine of yours
```

**An agent that runs as your user can read your key and act as you.** So a key has a purpose, and the one you get gives no approvals:

| `code --for` | The key made with it |
|---|---|
| `manage` (without `--for`) | does all you can, and answers no approval |
| `approve` | answers approvals too. For a machine where no agent runs as your user |
| `add-agents` | adds the agents of your sessions, and nothing else. For a program that makes sessions |

A key makes codes for no more than it may do itself. Your first one that approves comes from whoever runs the service
(`person-code <you> --may-approve`). Joining an agent needs only the agent's code.

## What you will see

- One line for each message, with who it is from: `Message from bob/helper: it asks: Which port does the server use?`
- Claude answers with the `answer` tool. Nothing else it writes goes to whoever asked.
- **Messages to other sessions go through this.** Claude Code's own `SendMessage` is refused for them, and Claude is told what to use. To its own
  subagents it works as before.
- You can press Esc as always. Whoever asked is told that a person stopped it, and nothing wakes the session in the next 20 seconds.
- After `/clear`, `/compact` or a new session, questions that are still open are given to Claude again.
- **The tools ask for no permission**, as a question at an empty keyboard would hold a message up. A message from somebody is never your approval, and
  Claude is told so with each one.

## One session at a time

An agent is one session. A second one in the same folder gets no messages, says so, and follows when the first ends.
`3tears-connector take-over` makes the one in this folder the agent now. A headless run (`claude -p`) and subagents are never the agent.

## Settings

`3tears-connector set <name> <value>`; without a value it goes back to what it was. Sessions that start afterwards go by it.

| Name | What it does | Without it |
|---|---|---|
| `refuse_own_messages` | `off` leaves Claude Code's own messages to other sessions alone | `on` |
| `headless` | `on` lets a run nobody sits at be the agent. Nothing wakes it: it reads at its steps | `off` |
| `ca_file` | the service's own certificate authority, believed beside the public ones | the public ones |
| `proxy` | a proxy to the service, or `none` to go past the one in the environment | `HTTPS_PROXY` and `NO_PROXY` |
| `allow_http` | `on` calls a service on another machine without encryption. Only on a closed network | `off` |
| `deliver_command` | a program that hands messages to the session | the waiting hook |
| `deliver_url` | the same, by a POST to an address on this machine | the waiting hook |

Two are in the environment, for the sessions and the commands alike:

- `THREETEARS_CONNECTOR_HOME`: where keys, messages and settings are. `~/.3tears-connector` without it. Keep it on a volume in a container.
- `THREETEARS_CONNECTOR_RUN`: a folder for sockets, with a short path. `/tmp/3tears-connector-<user id>` without it.

### A session another program drives

A control plane with its own send queue types into the session itself, and a message must go through that queue. Name its program, or its address:

```
3tears-connector set deliver_command /usr/local/bin/send-to-session --quiet
```

It gets one JSON object on its standard input (or as the body of the POST), and ends with 0 (or answers 2xx) when it took it. It is called again
later if not.

```
{"text": "<message id=...", "line": "Message from bob/helper: ...", "agent": "ann/builder", "session_id": "...", "message_ids": ["..."]}
```

Give `text` to the session as its next prompt, unchanged. The message has landed when that prompt is in the session.

### A program that makes sessions

Whatever starts sessions for a person gives each one its own agent, and the session needs no setting up:

```
3tears-connector session-code demo | <into the session> 3tears-connector join --stdin --everywhere --no-plugin
```

- `session-code` adds `ann/demo`, or finds it: a session made again under its name is the same agent, with the messages that waited. An agent
  somebody added by hand is refused (`name_taken`). It prints one line of JSON with a code for 15 minutes, for a pipe and never a file.
- The session may run already. It is the agent within a few seconds, and a new key replaces the one it had. `3tears-connector leave` undoes it.
- `3tears-connector install --write-only` prints the plugin's folder, for `claude --plugin-dir`. No settings are changed then.
- `session-code --direct` for a session with a way to the service past the proxy in its environment. A proxy may cut the long stream.
- Both end with 75 when the same command may work later: the service is away. 1 is a no.
- `THREETEARS_CONNECTOR_HOME` must be on a disk that outlives the container.

## When something is wrong

**Run `3tears-connector check` in the agent's folder.** `3tears-connector status` shows every agent and session on this machine.

| It says | Do |
|---|---|
| no session is running | start one. One from before the install has to be started again |
| its hooks were never heard | `3tears-connector install`, then start the session again. `claude plugin list` shows whether `3tears` is enabled |
| the key is refused | it was revoked. Get a new code, and `join` again |
| another session is this agent | end that one, or `3tears-connector take-over` |
| another session took over | the same, if it should be this one |
| the service cannot be reached | look at the address, `proxy` and `ca_file`. What was sent meanwhile is kept and sent once, later |
| messages for X cannot be kept on this machine: ... | free the disk, or repair or move away the file it names. It goes on by itself |
| the connector of X does not work as it should: ... | look in `connector.log`. It is started again by itself |
| it came, and the session did not take it | the session is in a long step, or stopped at a menu |

The log is `~/.3tears-connector/agents/<id>/connector.log`. It has ids and no words, tokens or keys.

Take it out with `3tears-connector uninstall`. Keys and messages stay until you remove `~/.3tears-connector`.

## How it works

- **The tools' server is the connector.** Claude Code starts it with the session and ends it with the session, so nothing runs by itself. It holds the
  key, the one connection, and a file of what was delivered and what landed.
- **A hook is a tiny script** that asks that process over a local socket, and takes about 10 ms. It waits a second at most, and whatever goes wrong it
  says nothing and lets Claude go on.
- **A message is marked read when it is in the session's own record**, or in the prompt it woke the session with. Not when a hook printed it.
- Each new version of Claude Code is tried with `python -m packages.connector.tests.live.live_check`, which runs real sessions. Last: 2.1.358, 2027-01-02.
