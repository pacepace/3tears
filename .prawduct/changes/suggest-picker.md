---
schema: 1
type: feature
scope: suggest-picker
date: 2026-12-01
title: Suggestions while typing: a contract, a session, a picker and a route checker
---

`@3tears/web-suggest` is the first step of #1357: a specification with recorded cases (Chunk 01), a dependency-free
picker a page takes as one file (Chunk 02), and a checker that runs the recorded questions against a host's own route
(Chunk 03). The text rule, local lists, React, native and the Python package are later steps, so #1357 stays open.

## Consumer note

`@3tears/web-suggest` is a pre-release: it may change until a second, different app uses it. A host vendors
`picker.bundle.js` from one commit and records that commit and the file's hash. The package is not on npm yet, so the
release that carries it needs the steps in `docs/releasing.md` for a release that adds a web package.
