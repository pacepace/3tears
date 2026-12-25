---
schema: 1
type: feature
scope: web-chat-on-close
date: 2026-12-24
title: "@3tears/web-chat hears each socket's close and can stop reconnecting for it"
closes: []
---
`openChatSocket` dropped every socket's close event and always reopened, so an app whose server closes a socket with a
code that means "do not come back" (a revoked identity) had to wrap the WebSocket constructor to see the code, which
tied it to the package's internal ordering. The new `onClose(event, attempt)` handler hears each close (`code`,
`reason`, `wasClean`) and the socket's number, from 1, before any reopen; returning `false` reopens no more, and the
status becomes `stopped` (told through `onStatus`). A throw in it still reopens, and is raised again. `useChatSocket`
forwards every callback the socket calls from one list (`SOCKET_HANDLERS`), so a new callback reaches React apps
without the hook naming it; a test fails when the socket reads a callback that list lacks.

Asked for by scriob's release review.

## Consumer note
New: the `onClose` handler and the `SocketClose` type. An app that wraps the WebSocket constructor to see close codes
can drop the wrapper and return `false` from `onClose` for its final codes.
