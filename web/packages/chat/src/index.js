// The package @3tears/web-chat: a conversation as ordered parts, its turn line (a turn running, the messages
// waiting for the next one), and the chat's WebSocket. A conversation as ordered parts (reasoning, answer
// text, tool calls, the app's own parts), from the server's stream events and its stored history, with
// stable ids so nothing shown is replaced or moved. The socket reopens when it drops, answers the server's
// heartbeat, hands each frame to the app by type, and reloads a page left open across a deploy once the
// app says it is safe. No framework and no styling: the app draws everything. React hooks are in "/react".
/** @typedef {import("./turns.js").Part} Part */
/** @typedef {import("./turns.js").NewPart} NewPart */
/** @typedef {import("./turns.js").TurnEvent} TurnEvent */
/** @typedef {import("./line.js").Waiting} Waiting */
/** @typedef {import("./line.js").LineState} LineState */
/** @typedef {import("./line.js").LineFrame} LineFrame */
/** @typedef {import("./socket.js").SocketStatus} SocketStatus */
/** @typedef {import("./socket.js").SocketHandlers} SocketHandlers */
/** @typedef {import("./socket.js").SocketOptions} SocketOptions */
/** @typedef {import("./socket.js").ReloadOptions} ReloadOptions */
/** @typedef {import("./socket.js").BuildCheck} BuildCheck */
/** @typedef {import("./socket.js").ChatSocket} ChatSocket */
/** @typedef {import("./socket.js").Frame} Frame */
/** @typedef {import("./socket.js").SocketClose} SocketClose */
export { PART_KINDS, TOOL_STATUSES, addLocal, applyEvent, applyEvents, parseEvent, settle } from "./turns.js";
export {
  IDLE,
  LINE_FRAME,
  LINE_KINDS,
  applyLineFrame,
  markStopping,
  parseLineFrame,
  stopFrame,
  takeBackFrame,
  waitingFrame,
} from "./line.js";
export {
  PING,
  PONG,
  RELOADED_FOR_KEY,
  RETRY_FIRST_MS,
  RETRY_MAX_MS,
  STALE_RETRY_MS,
  buildOf,
  openChatSocket,
  pageBuild,
  parseFrame,
  retryDelay,
  socketUrl,
} from "./socket.js";
