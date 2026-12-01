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
/** Section 5. @param {number | null} status @param {string} raw @returns {Failure} */
export function readFailure(status: number | null, raw: string): Failure;
/**
 * What a client reads of a suggest answer: the answer, or a failure. @param {number | null} status @param {string} raw
 * @returns {{answer: Suggested} | {failure: Failure}}
 */
export function readSuggest(status: number | null, raw: string): {
    answer: Suggested;
} | {
    failure: Failure;
};
/** @param {number | null} status @param {string} raw @returns {{answer: Resolved} | {failure: Failure}} */
export function readResolve(status: number | null, raw: string): {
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
/**
 * Contract 1, as a client reads and writes it. `spec/spec.txt` sections 1 to 5 are what this does; the cases in
 * `spec/cases/contract.jsonl` hold it to them. It imports nothing and touches no DOM.
 */
/** @typedef {[string, boolean]} Piece */
/** @typedef {{id: string, label: Piece[], match: "exact" | "approximate", kind?: string, detail?: string, via?: Piece[], data?: unknown}} Row */
/** @typedef {{rows: Row[], searched: "all" | "some" | "skipped", more: "yes" | "no" | "unknown", reason?: string, as_of?: string, total?: number, data?: unknown}} Suggested */
/** @typedef {{outcome: "one" | "several" | "none" | "unsure", rows: Row[], how?: string, reason?: string}} Resolved */
/** @typedef {{code: string, retry_after_ms?: number}} Failure */
export const MAX_TEXT: 256;
/** How much of a body a client reads. */
export const MAX_BODY_BYTES: 262144;
export function codePoints(s: string): number;
export function isBroken(s: string): boolean;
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
