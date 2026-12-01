# @3tears/web-suggest

`@3tears/web-suggest` adds suggestions while someone types: a picker for the page, a contract for the route that answers
it, and a checker for that route. The route can be in any language and match by any rule. The page loads one file, with
no bundler and no dependencies.

**This is a pre-release.** It may change until a second, different app uses it.

## Use the picker

1. Take `picker.bundle.js` from one commit. If you check your route, take `spec/` from the same commit.
2. Write that commit and the file's hash beside it, and check the hash in CI, so the page serves the file you reviewed:

```bash
sha256sum picker.bundle.js > picker.bundle.js.sha256   # when you take it; write the commit it is from beside it
sha256sum -c picker.bundle.js.sha256                   # in your own CI
```

3. Serve the file from your own origin. It isn't minified, and it needs no inline script and no other origin.
4. Attach it to an input in a form:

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

- Give it `say`. The picker has no words of its own to announce.
- Check on the server that the person may have the row they chose, as for any other request. A row's `id` belongs to the
  app.
- If the script doesn't load, the input and form work as they did without it.

Style it with `[data-suggest=...]`:

- `list`
- `option`
- `label`
- `hit`
- `detail`
- `via`

A row kept from an earlier text has `aria-disabled="true"`. The highlighted row has `aria-selected="true"`.

`types/picker.d.ts` describes the other options.

## Answer its questions

A route takes a `POST` with the question as its body, and answers `application/json` with `Cache-Control: no-store`:

```json
{"v": 1, "searched": "all", "rows": [{"id": "artist:31", "label": [["Henri ", false], ["Matisse", true]]}]}
```

- Decide access on the server.
- Send `searched: "all"` only when every row the person may see was looked at, and `some` otherwise. With no rows, `all`
  is read as "there is none".
- Never log the typed text or put it in an error. A framework's own validation errors often contain it.
- Refuse a body that isn't a question with a code and its status. [Section 12 of the specification](spec/spec.txt) has
  the table.

## Check your route

The checker sends every recorded question of its kind to the URL you give it, and over half of them are bodies the route
must refuse. It needs Python 3.12 or later and nothing else.

1. Put texts that your data answers with rows in `texts.txt`, one per line.
2. Put the headers that say who is asking in `headers.txt`, one per line. Both are files because a command line shows up
   in the process list and the shell's history.
3. Run it:

```bash
python3 spec/check.py route suggest https://localhost:8000/suggest/artists --texts texts.txt --headers headers.txt
python3 spec/check.py answer suggest 200 recorded-answer.json     # one body you have, asking nothing
```

4. If a sign-in gate stands in front of the route, run it once more without `--headers`. For that run, exit 2 is right
   when every question's line says `not checked` and `unauthenticated`. The `the whole run` lines after them are
   expected. Exit 1 means the gate breaks section 12.

| Exit | Means |
|---|---|
| 0 | Everything was checked, and nothing breaks |
| 1 | Something breaks the contract |
| 2 | Not a pass, except in step 4: nothing broke, but something couldn't be checked because the route failed or no row came |
| 3 | It couldn't run |

It prints a case, a place, and a rule, and never what was typed or sent back. If a throttled route says when to come
back, it asks once more.

It can't tell whether:

- access is right
- rows match
- `searched` is true

## Parts

| Part | Use |
|---|---|
| [`spec/spec.txt`](spec/spec.txt) | Specification: the contract, the session, and what an answerer sends over HTTP |
| `spec/schema/` | JSON Schemas of what is sent |
| `spec/cases/` | Cases for what is read, and the questions a route is asked |
| [`spec/check.py`](spec/check.py) | Asks your route those questions and reports where an answer breaks the contract |
| `@3tears/web-suggest/contract` | Makes a question and reads an answer |
| `@3tears/web-suggest/session` | Decides when to ask, as a pure step: no timer, socket, or screen |
| `@3tears/web-suggest/picker` | Listbox that takes over an input in a form |
| `picker.bundle.js` | The contract, session, and picker in one file that imports nothing |

The reasons behind them are in the [requirements](../../../docs/suggest-requirements.md) and
[design](../../../docs/suggest-design.md).

## Develop

```bash
cd web && npm ci
npm test -w @3tears/web-suggest                # the cases and the bundle
npm run test:browser -w @3tears/web-suggest    # the picker, in Chromium
npm run types && npm run bundle -w @3tears/web-suggest
./scripts/test.sh tests/test_suggest_checker.py tests/test_suggest_contract_schemas.py   # from the repository's root
```
