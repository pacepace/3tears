export type Part = import("./turns.js").Part;
export type NewPart = import("./turns.js").NewPart;
export type TurnEvent = import("./turns.js").TurnEvent;
export { PART_KINDS, TOOL_STATUSES, addLocal, applyEvent, applyEvents, parseEvent, settle } from "./turns.js";
