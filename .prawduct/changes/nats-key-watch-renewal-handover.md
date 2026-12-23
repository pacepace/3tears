---
schema: 1
type: fix
scope: nats-key-watch-renewal-handover
date: 2026-12-23
title: A key watch moves to the successor at a credential renewal, with no moment unwatched
---

Production (scriob on 0.74.0, the same code on develop): at every 1 h credential renewal each of five key watches a
pod held logged that it "lost its connection to a credential renewal" only once the replaced connection had closed,
about 13-14 s after the handover, because nats-py reports the close only when the watch's wait for a frame runs out
(three heartbeats). For that time the watch's consumer had no listener, so the ACL cache invalidations it carries
arrived late, and its unsubscribe on the closed connection logged a contained WARNING with a traceback.

The renewal now carries each key watch to the successor as it carries a plain subscription: it subscribes the watch's
inbox on the successor before the successor becomes current, and after the same hold the watch takes what the old
inbox holds and reads the successor's, so the same consumer keeps delivering and each delivery is taken once by its
delivery number. The old replace-when-it-notices path stays for a watch lost any other way. An unsubscribe refused for
a closed or draining connection is DEBUG; other failures are still contained. A watch cancelled while waiting on a
closed connection now ends instead of replacing its consumer and running on.

Live tests (`packages/nats/tests/integration/test_key_watch_renewal_handover_live.py`): a write right after the old
connection closed arrives at once with no WARNING; every write across the handover arrives once and in order; a write
just before the renewal is neither lost nor doubled; a consumer lost another way is replaced by one whose first
delivery is the key's latest message, not yielded twice.

Unit tests (`packages/nats/tests/unit/test_kv_watch_key.py`, `TestAMoveAcrossARenewal` and
`TestARenewalThatFailsGivesTheInboxUp`): a delivery numbered past the next one after a move, and a heartbeat naming
an untaken delivery, each replace the consumer; a move while the caller holds the last update drops the old inbox at
once; a watch whose move is pending is not subscribed again; a watch closed while its inbox is subscribed, or with a
move pending, leaves nothing subscribed; a renewal that fails after subscribing the inbox gives it up, and the next
renewal moves the watch and logs `key_watches_moved=1`.

## Consumer note

None: no public name changes. A host that matched the INFO line "lost its connection to a credential renewal" on
every renewal no longer sees it then; the handover's INFO line counts `key_watches_moved`.
