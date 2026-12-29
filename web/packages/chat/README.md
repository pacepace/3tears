# @3tears/web-chat

A chat's turns as an ordered list of parts, the same while a turn streams and after a reload: the
model's reasoning, its answer text, each tool call (its arguments, status and result), and any part
the app adds (the person's message, a note, a picture). Every part has a stable id, so nothing shown
is ever replaced or moved: a later step of a turn only adds below.

- **The app draws everything.** No components, no styling: the package hands over the parts and the
  actions that change them; how reasoning folds, how a tool row looks, is the app's.
- **Framework-free core.** Plain ES modules with no dependencies and no build step. A React hook is a
  separate, optional entry (`/react`; React is a peer dependency of that entry only).
- **Versioned with 3tears.** Same version as the Python packages, released by the same tag.

Extracted from samhla's chat page, built to the shape metallm's chat already keeps (its reply
"rounds": each round's text stays where it streamed, the tools it called under it, then the next
round's text; `api/src/services/reply_rounds.py` there).

## Install

```bash
npm install @3tears/web-chat
```

## Use

```js
import { useChatTurns } from "@3tears/web-chat/react";

const turns = useChatTurns();
socket.onmessage = (e) => {
  const frame = JSON.parse(e.data);
  if (frame.type === "stream") turns.apply(frame.content);   // an event, or its JSON text
};
send = (text) => turns.addLocal({ kind: "user", text });       // shown at once; the server's copy takes its place
reload = async () => turns.settle(await history());            // nothing on screen jumps
turns.parts.map((p) => <Part key={p.id} part={p} />);          // the app's own drawing
```

Without React: `applyEvent(parts, event)`, `applyEvents`, `addLocal(parts, part)`, `settle(shown, saved)`
and `parseEvent(raw)` are pure functions over arrays.

## Parts

`{ id, kind, ... }`. The core gives meaning to three kinds; any other is the app's, carried as it comes.

| Kind | Fields | Shown as (the app decides) |
|---|---|---|
| `reasoning` | `text` | the model's thinking, folded by default |
| `text` | `text` | the answer |
| `tool` | `name`, `args`, `status` (`TOOL_STATUSES`: `running`, `done`, `failed`, `waiting`, `stopped`), `result`, `seconds` | one compact row that opens to what it was asked and what came back |

`local: true` marks a part the page added itself (`addLocal`).

## Events

What the server streams, one per piece (as an object, or as its JSON text on a transport whose stream
carries strings, such as `threetears.channels`' WebSocket `stream` frame):

| Event | Effect |
|---|---|
| `{ event: "part", part }` | a new part goes at the end, or takes the place of the page's own `local` part of the same kind and text; a known id gets the fields added, where it is |
| `{ event: "delta", id, kind, text }` | more text for a `reasoning` or `text` part, made at the end when new |
| `{ event: "update", id, set }` | fields added to a part (a tool's status, result, time); an unknown id is ignored |

**Ids are the contract.** The server gives each part the id it will have in the stored history, so a
reload settles onto the same parts: a model message's text `"<message id>:text"` and reasoning
`"<message id>:reasoning"`, a tool call its call id, the app's parts ids derived from what they
come from (a tool's picture `"<call id>:sheet:<n>"`). `settle(shown, saved)` takes the saved order
and fields, keeps every object that did not change, keeps parts the history has no copy of where they
were, and lets a `local` part give way to its saved twin.

## How the family's apps use it

| App | Imports | Server side |
|---|---|---|
| **samhla** (React, Vite) | `useChatTurns` on its chat page; its own components draw reasoning, tool rows, answers, notes, sheets and questions | its agent turn emits these events over the channels WebSocket's `stream` frames, and its history route returns the same parts |
| **metallm** (next) | `applyEvent`/`settle` in its conversation store in place of `streamingRounds`/`withTool`/`roundDispatched`; its `ReplySteps`, `ReplyRounds` and reasoning `<details>` draw the parts | its `round_dispatched`, `service_tool_calling` and `reasoning_token` frames become `part`/`delta`/`update` events; a message's saved `rounds` become its parts |

## The socket

The page's WebSocket to a `threetears.channels` server: opened at the app's URL, reopened with a growing
wait (1 s, doubling, at most 15 s) when it drops, the server's heartbeat `ping` answered with `pong` (a
page that answers nothing is closed as gone), and each frame parsed and handed to the app by its type.

A page left open for days (a phone tab) keeps running the build it loaded, while the server moves on.
Each time the socket opens (a server restart drops it), the page compares its own module scripts with
the ones the server's copy of the page names now (fetched past every cache; a bundler names them by
their content's hash). When they differ the page is `stale`, and it reloads as soon as the app's
`reload.when()` says it is safe: no turn running for this page, nothing typed. A page that reloaded for a
build and still is not on it does not reload again.

```js
import { socketUrl } from "@3tears/web-chat";
import { useChatSocket } from "@3tears/web-chat/react";

const socket = useChatSocket(ready ? socketUrl("/api/v1/ws") : null, {
  onOpen: () => line.refresh(),                                  // what runs and waits now
  onStream: (f) => turns.apply(f.content),
  onResponse: (f) => finishTurn(f),
  onError: (f) => showProblem(f.message),
  onFrame: (f) => line.apply(f),                                 // turn_line and the app's own frames
}, { reload: { when: () => !busy && !composer.value.trim() } });
socket.status;                                                   // connecting, connected, reconnecting, stopped
socket.send({ type: "message", content: text }) || showOffline(); // false: it went nowhere
```

Without React: `openChatSocket(url, handlers, options)` returns `{ send, stop, status, stale }`.
`reload.build` replaces how builds are told apart (`{ current(), latest() }`, two strings; null is "can't
tell"); the default is `pageBuild()`. Also `retryDelay(tries)`, `buildOf(html)`, `parseFrame(text)`.

| Handler | Called with |
|---|---|
| `onOpen()` | every (re)open: ask what is current, the page may have been away |
| `onStatus(status)` | `connecting`, `connected`, `reconnecting`, `stopped` |
| `onConnected`, `onStream`, `onResponse`, `onError` | the frame of that type |
| `onFrame` | any other frame (`turn_line`, the app's own) |
| `onStale()` | the server's pages are a newer build (once) |
| `onClose(event, attempt)` | each socket's close (`code`, `reason`, `wasClean`) and its number, from 1; return `false` to reopen no more (a close code that says retrying is pointless), and the status becomes `stopped` |

## The turn line

While a turn runs, the person can keep typing: each message waits, and can be taken back until it is
taken. When the turn ends (finished, failed or stopped), everything still waiting goes together, in
the order sent, as the next turn. Stop ends only the running turn; what waits stays and runs next.
The server side is `threetears.conversations`' `TurnLine`, whose events reach the page as `turn_line`
frames.

```js
import { useTurnLine } from "@3tears/web-chat/react";

const line = useTurnLine(conversationId, (frame) => socket.send(JSON.stringify(frame)));
socket.onmessage = (e) => line.apply(e.data) || turns.apply(e.data);   // a line frame, else a turn event
useEffect(() => line.refresh(), [conversationId]);                       // what waits now, after (re)opening
line.busy && <button onClick={line.stop} disabled={line.stopping}>Stop</button>;
line.waiting.map((m) => <Waiting key={m.message_id} text={m.text} onTakeBack={() => line.takeBack(m.message_id)} />);
```

Without React: `applyLineFrame(state, frame, conversationId)` from `IDLE`, `markStopping(state)`,
`parseLineFrame(raw)`, and the frames a page sends: `stopFrame`, `takeBackFrame`, `waitingFrame`.

| Frame `kind` | Effect on the line |
|---|---|
| `queued` | its messages join the end of `waiting` (once each) |
| `taken_back`, `taken` | its messages leave `waiting` |
| `started` | `busy` |
| `stopped`, `ended`, `failed` | not `busy`, not `stopping` |
| `waiting` | a snapshot: `busy` and `waiting` as the server has them |
