// The package @3tears/web-chat: a conversation as ordered parts (reasoning, answer text, tool calls, the
// app's own parts), from the server's stream events and its stored history, with stable ids so nothing
// shown is replaced or moved. No framework and no styling: the app draws every part. React hooks are
// in "/react".
export { PART_KINDS, TOOL_STATUSES, addLocal, applyEvent, applyEvents, parseEvent, settle } from "./turns.js";
