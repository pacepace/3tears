---
schema: 1
type: chore
scope: cancel-closed-ci
date: 2026-12-22
title: Closing a pull request cancels its CI
---

Merging or closing a pull request into `develop` or `main` cancels its CI runs still in progress. `cancel-closed.yml` runs
on the `closed` event in the concurrency group `ci.yml` gave that pull request. Before, two merged pull requests'
YugabyteDB suites held the testament pool for up to 100 minutes, slowing every other run.

## Consumer note

none: only this repo's CI changes.
