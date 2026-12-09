/** `s` without the specification's white space at its two ends. @param {string} s */
export function trimmed(s: string): string;
/** Why these may not be a question, or null: the first that is so. @param {string} text @param {unknown} limit @param {unknown} context */
export function refusal(text: string, limit?: unknown, context?: unknown): "invalid" | "too_long" | "limit" | "context" | null;
/**
 * A suggest question. Throws a `RangeError` whose message holds a code and never the text.
 * @param {string} text @param {{limit?: number, context?: object}} [options]
 */
export function suggestQuestion(text: string, options?: {
    limit?: number;
    context?: object;
}): {
    v: number;
    ask: string;
    text: string;
    limit: number;
    context: object;
};
/** @param {string} text @param {{kinds?: string[], context?: object}} [options] */
export function resolveQuestion(text: string, options?: {
    kinds?: string[];
    context?: object;
}): {
    v: number;
    ask: string;
    text: string;
    context: object;
    kinds?: undefined;
} | {
    v: number;
    ask: string;
    text: string;
    kinds: string[];
    context: object;
};
/**
 * What a client reads of a suggest answer: the answer, or a failure.
 * @param {number | null} status @param {string | Uint8Array} sent the body, as bytes
 * @returns {{answer: Suggested} | {failure: Failure}}
 */
export function readSuggest(status: number | null, sent: string | Uint8Array): {
    answer: Suggested;
} | {
    failure: Failure;
};
/** @param {number | null} status @param {string | Uint8Array} sent @returns {{answer: Resolved} | {failure: Failure}} */
export function readResolve(status: number | null, sent: string | Uint8Array): {
    answer: Resolved;
} | {
    failure: Failure;
};
/**
 * Section 4: what a client may do with a resolve answer. Only `act` acts, on its one row; `offer` is shown.
 * @param {Resolved} answer @param {string[]} [hows] the hows the app acts on
 * @returns {{do: "act", row: Row} | {do: "offer" | "none" | "unsure", rows: Row[]}}
 */
export function decide(answer: Resolved, hows?: string[]): {
    do: "act";
    row: Row;
} | {
    do: "offer" | "none" | "unsure";
    rows: Row[];
};
/** How much of a body a client reads. */
export const MAX_BODY_BYTES: 262144;
export function codePoints(s: string): number;
export type Raw = ReturnType<typeof textOfBody>;
export type Piece = [string, boolean];
export type Row = {
    id: string;
    label: Piece[];
    match: "exact" | "approximate";
    kind?: string;
    detail?: string;
    via?: Piece[];
    data?: unknown;
};
export type Suggested = {
    rows: Row[];
    searched: "all" | "some" | "skipped";
    more: "yes" | "no" | "unknown";
    reason?: string;
    as_of?: string;
    total?: number;
    data?: unknown;
};
export type Resolved = {
    outcome: "one" | "several" | "none" | "unsure";
    rows: Row[];
    how?: string;
    reason?: string;
};
export type Failure = {
    code: string;
    retry_after_ms?: number;
};
/**
 * A body as section 1 reads it: its text, or that it is too large, or null where it is not UTF-8 and so not JSON. Bytes are
 * what a response has; a string is for a caller whose transport has decoded them already, strictly.
 * @param {string | Uint8Array} body
 */
declare function textOfBody(body: string | Uint8Array): string | typeof TOO_LARGE | null;
declare const TOO_LARGE: unique symbol;
export {};
