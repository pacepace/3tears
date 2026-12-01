# @3tears/web-suggest

Suggestions while typing: what a page asks, what an answerer says, when to ask, and a list to choose from. An answerer
may be in any language and match by any rule. A page takes the whole of it as one file, with no bundler and no
dependency.

**A pre-release**: it may still change until a second, different app uses it.

| Part | What it is |
|---|---|
| [`spec/spec.txt`](spec/spec.txt) | the contract and the session, and what an answerer sends over HTTP: the specification |
| `spec/schema/`, `spec/cases/` | JSON Schemas of what is sent; cases that say what is read, and the questions a route is asked |
| [`spec/check.py`](spec/check.py) | asks your route those questions and says where an answer breaks the contract |
| `@3tears/web-suggest/contract` | makes a question, reads an answer |
| `@3tears/web-suggest/session` | when to ask, as a pure step: no timer, socket or screen |
| `@3tears/web-suggest/picker` | the listbox: takes over an input in a form |
| `picker.bundle.js` | the three modules above in one file that imports nothing |

Why it is as it is: [requirements](../../../docs/suggest-requirements.md) and [design](../../../docs/suggest-design.md).

## Use the picker

Take `picker.bundle.js` from one commit, and keep its hash beside it, so that what the page serves is what was looked at:

```bash
sha256sum picker.bundle.js > picker.bundle.js.sha256   # when you take it; write the commit it is from beside it
sha256sum -c picker.bundle.js.sha256                   # in your own CI
```

Take `spec/` from the same commit if you check your route with it. The file is not minified. Serve it from your own origin;
it needs no inline script and no other origin.

```html
<form action="/artists" method="post">
  <label for="artist">Artist</label>
  <input id="artist" name="artist">
  <button>Find</button>
</form>
<script type="module" src="/static/artist-picker.js"></script>
```

```js
import { attach, post } from "./picker.bundle.js";

attach(document.querySelector("#artist"), {
  label: "Artists",
  sources: [{ name: "artists", ask: post("/suggest/artists") }],
  onChoose: (row) => { location.href = `/artists/${encodeURIComponent(row.id)}`; },
  say: (facts, rows) => {
    if (facts.sources.some((source) => source.failed !== null)) return "The search did not work";
    if (rows.length > 0) return `${rows.length} artists`;
    return facts.sources.every((source) => source.searched === "all") ? "No artists found" : "Not every artist was looked at";
  },
});
```

Where the script does not load, the input and the form are what they were. A row's `id` is the app's: check on the server
that the person may have what they chose, as for any other request. The other options are typed and described in
`types/picker.d.ts`; the picker's own words are none, so give it `say`.

Style it by `[data-suggest=list]`, `option`, `label`, `hit`, `detail` and `via`. A row kept from an earlier text has
`aria-disabled="true"`, and the highlighted one `aria-selected="true"`.

## Answer its questions

A route takes `POST` with the question as its body, and answers `application/json` with `Cache-Control: no-store`:

```json
{"v": 1, "searched": "all", "rows": [{"id": "artist:31", "label": [["Henri ", false], ["Matisse", true]]}]}
```

- Decide access on the server. `searched: "all"` with no rows is read as "there is none", so say it only when every row
  the person may see was looked at; otherwise `some`.
- Never log the text, and never put it in an error. A framework's own validation error often holds it.
- Refuse what is not a question with a code and its status; section 12 of the specification has the table.

## Check your route

```bash
python3 spec/check.py route suggest https://localhost:8000/suggest/artists --texts texts.txt --headers headers.txt
python3 spec/check.py answer suggest 200 recorded-answer.json     # one body you have, asking nothing
```

`texts.txt` holds texts your data answers with rows, one on a line, and `headers.txt` the headers that say who is asking.
Both are files because a command line is in the process list and the shell's history. It needs Python 3.12 or later and
nothing else. What it prints is a case, a place and a rule, never what was typed or sent back.

| Exit | Means |
|---|---|
| 0 | everything was checked, and nothing breaks |
| 1 | something breaks the contract |
| 2 | nothing broke, and something could not be checked: the route failed, or no row ever came. Not a pass |
| 3 | it could not run |

It asks every recorded question of its kind, more than half of them not questions at all, of whatever route it is given. A route that is
throttled is asked once more when it says to come back. It can't tell that access is right, that rows match, or that
`searched` is true.

## Develop

```bash
cd web && npm ci
npm test -w @3tears/web-suggest                # the cases and the bundle
npm run test:browser -w @3tears/web-suggest    # the picker, in Chromium
npm run types && npm run bundle -w @3tears/web-suggest
./scripts/test.sh tests/test_suggest_checker.py tests/test_suggest_contract_schemas.py   # from the repository's root
```
