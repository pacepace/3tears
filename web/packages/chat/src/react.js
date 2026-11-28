/**
 * A thin React hook over the framework-free core, for React apps. React is a peer dependency of this
 * entry only.
 */
import { useCallback, useState } from "react";
import { IDLE, applyLineFrame, markStopping, parseLineFrame, stopFrame, takeBackFrame, waitingFrame } from "./line.js";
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

/** @typedef {import("./line.js").Waiting} Waiting */
/** @typedef {import("./line.js").LineState} LineState */

/**
 * The shown conversation's turn line and what the person can do to it, for a page the app draws:
 * - `busy`, `stopping`, `waiting`: a turn runs, a stop is on its way, the messages waiting (oldest first)
 * - `apply(frame)`: a frame from the server (an object, or its JSON text); returns false when it was no line frame
 * - `stop()`: stop the running turn (what waits stays, and runs next)
 * - `takeBack(messageId)`: take a waiting message back before its turn
 * - `refresh()`: ask what waits now (on opening the conversation, after a reconnect)
 * - `reset()`: another conversation: nothing known yet
 * `send` puts a frame (an object) on the app's transport. A new conversationId starts from nothing known.
 * @param {string} conversationId
 * @param {(frame: Record<string, unknown>) => void} send
 * @returns {LineState & { apply: (frame: unknown) => boolean, stop: () => void,
 *   takeBack: (messageId: string) => void, refresh: () => void, reset: () => void }}
 */
export function useTurnLine(conversationId, send) {
  const [line, setLine] = useState(/** @type {{ id: string, state: LineState }} */ ({ id: conversationId, state: IDLE }));
  const state = line.id === conversationId ? line.state : IDLE;
  const apply = useCallback(
    (/** @type {unknown} */ raw) => {
      const f = parseLineFrame(raw);
      if (!f) return false;
      setLine((l) => {
        const base = l.id === conversationId ? l.state : IDLE;
        return { id: conversationId, state: applyLineFrame(base, f, conversationId) };
      });
      return true;
    },
    [conversationId],
  );
  const stop = useCallback(() => {
    send(stopFrame(conversationId));
    setLine((l) => (l.id === conversationId ? { id: l.id, state: markStopping(l.state) } : l));
  }, [conversationId, send]);
  const takeBack = useCallback(
    (/** @type {string} */ messageId) => send(takeBackFrame(conversationId, messageId)),
    [conversationId, send],
  );
  const refresh = useCallback(() => send(waitingFrame(conversationId)), [conversationId, send]);
  const reset = useCallback(() => setLine({ id: conversationId, state: IDLE }), [conversationId]);
  return { ...state, apply, stop, takeBack, refresh, reset };
}
