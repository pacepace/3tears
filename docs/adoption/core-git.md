# 3tears: the git backend

`threetears.core.backends.git` -- a git working tree as the durable tier (L3): rows as files, every change
set one commit, one writer per repository. Part of [`core`](core.md), an L3 beside
`threetears.core.backends.sql`, `threetears.core.backends.nats_proxy` and the SQLite file
([core-sqlite.md](core-sqlite.md) compares the three); import it by its own path (`threetears.core.backends` does not
load it). It keeps the first tier of the L3 contract every store keeps (`packages/core/tests/l3_contract.py`).

## Problem

Some data is authored rather than generated -- stories, characters, recipes -- and wants git's
history, diffs and reverts, and hand edits in a text editor. Kept in git beside a database copy, the
two drift, and a save from a stale copy silently drops newer work. Kept only in git, many processes
writing one working tree race each other and every cache goes stale.

## What it does

- `GitDurableStore` implements the structured durable-store contract (`DurableStore`,
  `BulkDurableStore`, `BulkDeletingStore`), so a `DurableStoreCollection` runs on git with L1 and L2
  in front, unchanged.
- A product brings a `RowCodec` (`JsonCodec` ships) and a `Layout` (`TemplateLayout` places rows by
  path templates; a product can write its own).
- `GitRepo.change()` gathers collection saves into ONE commit; `GitDurableStore.transaction()` opens the same
  change set the way a database store opens a transaction, so a write-buffered flush (`flush_pending`) is one
  commit, not one per row. On a process that is not the writer the set is forwarded as one NATS request, which the
  broker's `max_payload` caps (1 MB untuned): a larger set is refused before it is sent (`ForwardTooLargeError`)
  and the flush writes its rows one by one. A forwarded set whose reply times out may already be committed; a flush
  then writes its rows again one by one (no change on an `update` table; on a `raise` table each landed row is
  refused as present, retried and dropped with an error logged, the row itself stored). A save carries the version it read;
  a row changed since refuses the whole set (`ChangeConflictError`). A hand edit in the way is never
  written over (`HandEditPendingError`); `commit_paths` adopts hand edits, and `commit_files` adopts edits sent
  as bytes from another tree. An adopted row gets a new version (`date_updated`: now, or just past the version the
  store held), so a copy loaded before the edit fails its compare-and-swap instead of saving over it. Stamping it
  rewrites the file through the layout's codec: the content stays, the formatting becomes the codec's. A row file
  the codec cannot read refuses the commit, naming the file. A commit made
  with git itself, outside the store (a person's `git commit`, a pulled commit), keeps the version it wrote: such
  an edit is only safe from stale copies when it changes `date_updated` too.
- One writer per repository holds a NATS lease (`KVLease.hold`); other processes forward change
  sets to it and get the commit or the same typed refusal back.
- Pushes are plain, never forced. Clones that are not the writer follow origin on the writer's
  broadcast. A crash mid-change is put back by the next writer.
- A `DurableStoreCollection` cached under a name of its own reads and writes the store's table by
  `store_table=` (many story-scoped collections over one layout table), and a writer that owns its L3 write (a
  file written and staged for its own crash recovery) makes every cache say what L3 holds with
  `collection.adopt_stored_row(row)`: L1, L2 and every peer drop the row (it is never put, so an older row cannot
  land over a newer save) and the next read takes it from L3; a switched-on collection advances its generation.
- A layout names the format its files are written in (`TemplateLayout(format_version=, migrate_format=)`, or any
  layout that is a `FormatVersioned`); the repository records it in `.threetears/layout-format`. The writer, taking
  the repository over, migrates one recorded under an older format in ONE commit, while it takes over and before it
  serves a change; a new repository (no format recorded, no row) is stamped with the layout's format and not
  migrated. A repository under a newer format than the layout reads -- a newer release migrated it -- is refused
  (`NewerLayoutFormatError`) wherever this process meets it: on opening, on a takeover (the lease is let go), and
  on a clone that follows origin onto it, which then refuses every read until a release that reads it runs.
- `collection.delete(key, conn=change_set)` deletes inside a change set, as a save joins one. A collection whose
  direct delete does what a caller's transaction cannot (cache absences, commit L2 first or defer its L3 write,
  delete its own way through an overridden `delete_from_store`) refuses `conn` with `ValueError`; the delete is
  announced once the change set commits.
- `bind_collections` drops every row any commit changed -- hand commits and pulled commits
  included -- from the collections' caches. `GitRepos` / `RoutedGitStore` keep many repositories. A table maps to
  one collection and a changed row does not name its repository, so `store_table` collections (one per story over
  one layout table) are each bound on their own repository (`bind_collections(story_repo, {"scenes": ...})`), not
  once over `GitRepos`.

## Use

```python
from threetears.core.backends.git import (
    GitDurableStore, GitRepo, GitRepoConfig, JsonCodec, TableLayout, TemplateLayout, bind_collections,
)

layout = TemplateLayout([
    TableLayout("keepers", "{character}/keepers/{batch}/{tile}.json", ("character", "batch", "tile"), JsonCodec()),
    TableLayout("recipes", "{character}/recipe.json", ("character",), JsonCodec()),
])
repo = GitRepo(GitRepoConfig(key="characters", work_tree=path, remote_url=origin), layout, nats=nats)
bind_collections(repo, {"keepers": keepers, "recipes": recipes})
await repo.open()
store = GitDurableStore(repo)            # a DurableStore: DurableStoreCollection runs on it

async with repo.change("aria: bank 3 keepers") as cs:   # ONE commit
    await keepers.save_entity(k1, conn=cs)
    await recipes.save_entity(recipe, conn=cs)
```

- **Forwarded changes are sealed.** A request forwarded to the writer carries 3tears' service
  envelope, signed with the deployment's `forward_signing_seed` (required with NATS;
  `new_signing_seed()` makes one) and spent once in a `ReplayGuard`; the writer refuses anything else
  (`ForwardRefusedError`). Every process of a deployment shares the seed; grant the principal the
  `envelope_bucket` KV bucket alongside the lease bucket.
- **Saved now, committed later.** A product that commits only when the user means it gives a folder
  a `PendingTail`; `OpLogTail` keeps the saved edits in a NATS `OpLog`:

  ```python
  tail = OpLogTail(oplog, scope="stories/one", decode=decode_op, apply=rebuild_from_head)
  await repo.add_tail(tail)
  await tail.save(repo, payload=op_bytes, op_id=op_id)        # on the writer: logged + written, no commit
  await repo.commit_intent("stories/one", "edit")              # one commit, trailers "Op-Seq: <n>", "Op-Seq-Hash: <digest>"
  ```

  The ops after the folder's newest `Op-Seq` trailer are uncommitted; a new writer rebuilds them on
  HEAD, so a pod that dies before the commit loses nothing. `Op-Seq-Hash` is a digest of the id and
  bytes of the op `<n>` names: the trailer counts only while the log holds that op at that number, so
  a log made again (its stream deleted or wiped by a memory-only broker's restart, numbering from 1)
  never reads as already committed, and is replayed whole. A trailer from before the digest
  (`Op-Seq` alone) is stale when the stream stored the op at its number more than 60 seconds after
  that commit's committer time (`OpRecord.stored_at`, JetStream's own timestamp), so keep the broker's
  and the pods' clocks within that. Keep the op the newest trailer names in the log, with every op
  after it. A trim of a folder's op-log must never pass the newest trailer's op: keep seq N and above
  for `Op-Seq: N` (a JetStream purge with `keep`/`seq` up to N, so `first_seq` is N). A purge that
  keeps the stream's numbering and removes that op is refused on every save, commit and sweep of the
  folder (`OpLogError`, "purged or trimmed"; the sweep logs it and goes on to the other folders). To
  recover, delete the stream: the next `OpLog.open` makes it again, the tail reads it as a log made
  again, and the ops the purged stream still held (saved, never committed) are lost.

Two things to get right when wiring it:

- **Bind before you open.** `bind_collections(repo, ...)` (or `on_rows_changed`) before
  `await repo.open()`: opening reports the commits made while no store was running.
- **Give new rows a `date_updated` key** (`None` is enough; the save stamps it). A row saved
  without one has no version, so later saves of it cannot be compare-and-swapped.

The NATS wire and disk names keep the name `git-store`: the forward family `git-store`, the subject
`{ns}.git-store.advanced`, the KV buckets `git-store-writers` and `git-store-envelopes`, and the
crash journal `.git/git-store/inflight.json`.

## Design philosophy

Git is the one copy of the truth; caches only ever evict, never guess. Every guard is a refusal
that writes nothing. The lease picks a writer cheaply; the fences that hold are git's own (the
index lock, the compare-and-swap check, the fast-forward-only push).

## When to adopt

Adopt it for human-authored data that should live in git and still be read through collections.
Not for high-rate machine data: every change set is a commit.

## Composes with

- [`core`](core.md) -- it is part of core: `DurableStoreCollection`, `CallerTransaction`, `KVLease`.
- [`nats`](nats.md) -- the writer lease, owner-routed forwarding, the advanced broadcast.
- [`observe`](observe.md) -- logging and the background loops.

## Install

```bash
pip install '3tears[nats]'
```

It ships with core; the `nats` extra brings the NATS client its writer lease, forwarding and
broadcast run over. Needs the `git` program on the path (no pygit2).
