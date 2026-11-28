/**
 * A thin React hook over the framework-free core, for React apps. React is a peer dependency of this
 * entry only.
 */
import { useCallback, useState } from "react";
import { addLocal, applyEvent, parseEvent, settle } from "./turns.js";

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
export function useChatTurns(initial = []) {
  const [parts, setParts] = useState(initial);
  const apply = useCallback((/** @type {unknown} */ raw) => {
    const ev = parseEvent(raw);
    if (!ev) return false;
    setParts((p) => applyEvent(p, ev));
    return true;
  }, []);
  const local = useCallback(
    (/** @type {NewPart} */ part) => setParts((p) => addLocal(p, part)),
    [],
  );
  const settleOn = useCallback((/** @type {Part[]} */ saved) => setParts((p) => settle(p, saved)), []);
  const reset = useCallback((/** @type {Part[]} */ saved = []) => setParts(saved), []);
  return { parts, apply, addLocal: local, settle: settleOn, reset };
}
