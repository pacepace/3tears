/** @typedef {import("./turns.js").Part} Part */
/** @typedef {import("./turns.js").NewPart} NewPart */
/**
 * The conversation's parts and what changes them, for a chat the app draws:
 * - `apply(event)`: a stream event (an object, or its JSON text); returns false when it was none.
 * - `addLocal(part)`: a part the page shows itself (the person's message as sent, an error).
 * - `settle(saved)`: the stored history arrived; what is shown settles onto it (nothing jumps).
 * - `reset(saved)`: another conversation: show `saved` as it is.
 * @param {Part[]} [initial]
 * @returns {{ parts: Part[], apply: (event: unknown) => boolean,
 *   addLocal: (part: NewPart) => void,
 *   settle: (saved: Part[]) => void, reset: (saved?: Part[]) => void }}
 */
export function useChatTurns(initial?: Part[]): {
    parts: Part[];
    apply: (event: unknown) => boolean;
    addLocal: (part: NewPart) => void;
    settle: (saved: Part[]) => void;
    reset: (saved?: Part[]) => void;
};
export type Part = import("./turns.js").Part;
export type NewPart = import("./turns.js").NewPart;
