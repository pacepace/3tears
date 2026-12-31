---
schema: 1
type: refactor
scope: manifest-off-the-root-import
date: 2026-12-31
title: "The startup loader is imported from its own module, so collection modules stop being inputs of every test"
---

`threetears.core.collections` no longer re-exports `load_declared_collections` and `declared_collections_loaded`;
both are imported from `threetears.core.collections.manifest`. The root `conftest.py` loads that package, and the
manifest imports every package's collection modules by name, so testament counted those modules and all they import as
inputs of every unit test. `tests/enforcement/test_test_processes_do_not_load_the_manifest.py` holds the root conftest
and its plugins off the manifest.

A lazy re-export was not taken: from reading testament's recorder, the edge it would learn is the same one.

## Consumer note

Breaking. Import both names from `threetears.core.collections.manifest`. The path exists in the releases consumers pin
now, so the change can land there first. To change: the 14-eng-ai-bot hub, the SDK (14-eng-ai-bot-agents) and scriob.
It ships in a minor: the released registry and agent-tools import the old path, and their bound accepts any patch of
their own minor.
