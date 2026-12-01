/**
 * One event. @param {State} state @param {Event} event @param {number} time the driver's
 * @returns {[State, Effect[]]}
 */
export function step(state: State, event: Event, time: number): [State, Effect[]];
/** @param {State} state */
export function snapshot(state: State): {
    text: string | null;
    sources: {
        data?: unknown;
        searched?: "all" | "some" | "skipped" | undefined;
        more?: "yes" | "no" | "unknown" | undefined;
        reason?: string;
        as_of?: string;
        total?: number;
        name: string;
        asking: boolean;
        rows: import("./contract.js").Row[];
        old: boolean;
        failed: string | null;
    }[];
};
export function createState(sources: Source[]): State;
export type Suggested = import("./contract.js").Suggested;
export type Source = {
    name: string;
    wait: number;
    least: number;
    give_up: number;
    empty?: boolean;
    keep?: boolean;
    quiet?: number;
    remember?: number;
    fresh?: number;
};
export type Remembered = {
    text: string;
    limit: number;
    answer: Suggested;
    until: number;
};
export type Held = {
    due: number | null;
    out: number | null;
    ends: number | null;
    not_before: number | null;
    rows: Suggested["rows"] | null;
    said: Omit<Suggested, "rows"> | null;
    old: boolean;
    failed: string | null;
    remembered: Remembered[];
    forgets: boolean;
};
export type State = {
    sources: Source[];
    held: Held[];
    question: {
        text: string;
        context: object;
        limit: number;
    } | null;
    number: number;
    offset: number;
    last: number | null;
    changed: number | null;
    closed: boolean;
};
export type Effect = {
    do: "send";
    source: string;
    number: number;
    question: object;
} | {
    do: "cancel";
    source: string;
    number: number;
} | {
    do: "wake_in";
    ms: number;
};
export type Event = {
    type: "ask";
    text: string;
    context?: object;
    limit?: number;
} | {
    type: "wake" | "open" | "stop" | "forget" | "close";
} | {
    type: "answered";
    source: string;
    number: number;
    answer: Suggested;
} | {
    type: "failed";
    source: string;
    number: number;
    code: string;
    retry_after_ms?: number;
} | {
    type: "retry";
    source: string;
};
