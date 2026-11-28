// The package @3tears/web-chat: a conversation as ordered parts, and its turn line (a turn running, the
// messages waiting for the next one); a conversation as ordered parts (reasoning, answer text, tool calls, the
// app's own parts), from the server's stream events and its stored history, with stable ids so nothing
// shown is replaced or moved. No framework and no styling: the app draws every part. React hooks are
// in "/react".
/** @typedef {import("./turns.js").Part} Part */
/** @typedef {import("./turns.js").NewPart} NewPart */
/** @typedef {import("./turns.js").TurnEvent} TurnEvent */
/** @typedef {import("./line.js").Waiting} Waiting */
/** @typedef {import("./line.js").LineState} LineState */
/** @typedef {import("./line.js").LineFrame} LineFrame */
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
