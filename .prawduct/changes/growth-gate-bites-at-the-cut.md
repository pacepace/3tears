---
schema: 1
type: fix
scope: growth-gate-bites-at-the-cut
date: 2026-12-31
title: The API-growth gate judges the version a tree would ship as, so new API between releases is not red
---

`api_growth_findings` no longer counts growth as a finding while the declared version is the latest tag's own, with no
local label. That version has shipped and cannot ship again (`threetears-release release` refuses a tagged version), so
the growth is the next bump's to answer. The gate judges that bump as soon as it is declared: a patch cut over the
growth is refused and names `minor`, as before. Before, the first new public name on `develop` turned every branch's
release suite red until the release was cut, and only the release could clear it.

Still refused at the tagged version: a baseline the clone cannot read, and a module unreadable at the tag. A version
with a local label (`0.102.0+line.1`) is a build of its own and is still judged on its line.
`packages/enforcement/tests/release/test_growth.py` holds both sides: growth under the tagged version passes, and the
real bump tool's patch over that growth is refused.

## Consumer note

A repository that runs the gate stops failing on new public API while it still declares its latest released version;
it is refused instead when it cuts a patch over that API. Nothing it configures changes, and a repo that declares its
next version before the release is judged exactly as before.
