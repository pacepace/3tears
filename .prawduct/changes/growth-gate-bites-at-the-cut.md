---
schema: 1
type: fix
scope: growth-gate-bites-at-the-cut
date: 2026-12-31
title: New API on develop between releases no longer holds the API-growth gate red; a republish still refuses it
---

`ApiGrowthConfig.judge_released_version` (new, default True) says whether growth under the latest tag's own version,
with no local label, is a finding. 3tears sets it False everywhere but a republish: `develop` declares that version
between releases, and its growth is the next bump's to answer. A patch cut over the growth is refused and names `minor`,
as before. Before, the first new public name on `develop` turned every branch's release suite red until the release was
cut, and only the release could clear it.

A republish (`release.yml` by dispatch) publishes the tag's own version again from main's tree, so its build job runs the
gate with `THREETEARS_REPUBLISH=1`, which judges that version: a tree carrying public API the tag lacks is refused there,
in the build job, which a dispatch cannot waive.

Still refused at the tagged version in every mode: a baseline the clone cannot read, and a module unreadable at the tag.
A version with a local label (`0.102.0+line.1`) is a build of its own and is always judged.
`packages/enforcement/tests/release/test_growth.py` holds each side, including the real bump tool's patch over that
growth.

## Consumer note

none required: the default judges exactly as before. A repository that keeps its latest released version declared
between releases can set `judge_released_version=False` for those runs, and must keep it True on any run that publishes
that version again.
