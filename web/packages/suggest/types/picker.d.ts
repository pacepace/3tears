/**
 * A source's `ask` that POSTs to `url`. No question is ever in an address, and no more of a body is read than may count.
 * @param {string} url @param {RequestInit} [init] headers and credentials of the app's own
 * @returns {Ask}
 */
export function post(url: string, init?: RequestInit): Ask;
/**
 * Take over `input`. @param {HTMLInputElement} input @param {Options} options
 * @returns {{open: () => void, forget: () => void, facts: () => Facts, close: () => void}}
 */
export function attach(input: HTMLInputElement, options: Options): {
    open: () => void;
    forget: () => void;
    facts: () => Facts;
    close: () => void;
};
export type Row = import("./contract.js").Row;
export type Piece = import("./contract.js").Piece;
export type Shown = Row & {
    source: string;
    old: boolean;
};
export type Response = {
    status: number | null;
    body: string | Uint8Array;
};
export type Ask = (question: object, signal: AbortSignal) => Promise<Response>;
export type PickerSource = Partial<Omit<import("./session.js").Source, "name" | "quiet">> & {
    name: string;
    ask: Ask;
    quiet?: number | null;
};
export type Facts = ReturnType<typeof snapshot>;
export type Options = {
    /**
     * in the order their rows are shown
     */
    sources: PickerSource[];
    /**
     * what a choice does. The app's own check is what refuses a row that has gone.
     */
    onChoose: (row: Shown) => void;
    /**
     * the list's name, for a screen reader
     */
    label: string;
    /**
     * the words to announce; none of them are the picker's own
     */
    say?: ((facts: Facts, rows: Shown[]) => string) | undefined;
    /**
     * a row's name, for a screen reader; its label, and its detail, unless given
     */
    name?: ((row: Shown) => string) | undefined;
    context?: (() => object) | undefined;
    limit?: number | undefined;
    /**
     * whether text being composed is asked (default true)
     */
    composing?: boolean | undefined;
    /**
     * whether the first row is highlighted when rows are drawn (default false)
     */
    first?: boolean | undefined;
    /**
     * whether an arrow past an end goes to the other (default: to the box)
     */
    wrap?: boolean | undefined;
    /**
     * whether focus opens the list (default false)
     */
    openOnFocus?: boolean | undefined;
    /**
     * whether Tab chooses the highlighted row (default false)
     */
    tabChooses?: boolean | undefined;
    /**
     * called after every change: what there is, and what failed, for the app's words
     */
    onFacts?: ((facts: Facts) => void) | undefined;
};
import { snapshot } from "./session.js";
