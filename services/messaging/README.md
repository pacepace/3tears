# The messaging service's image and how to run it

[`deployment.yaml`](deployment.yaml) is an example for Kubernetes: copy it and fill in what is marked. Without Kubernetes, one
container beside a database and NATS is enough ([below](#without-kubernetes)).
[`docs/messaging-api.md`](../../docs/messaging-api.md) has every call and every setting.

## What it needs

- PostgreSQL or YugabyteDB, and a user that may create a schema. Everything worth keeping is there.
- NATS with JetStream that may use memory, one server or several.
- Something in front that ends TLS. It may speak HTTP/2 to callers and HTTP/1.1 to the service.

It writes to no disk.

## What it keeps in NATS

Nothing that matters is only there. All of it may be lost at any moment, in a restart of every server too: each bucket is made again and
no message is lost. Each pod then [ends once and has to be started again](#a-pod-that-ends-by-itself). For about a minute afterwards no new token is given, because a proof used before could not be told from a new one.
Tokens that were given go on working.

`<ns>` is `THREETEARS_NATS_SUBJECT_NAMESPACE`. Each bucket is one stream, kept in memory, on 1 server or as many as
`THREETEARS_MESSAGING_NATS_REPLICAS` says.

| Bucket | Its stream | Limit in bytes | Setting `THREETEARS_MESSAGING_NATS_..._BYTES` | What it is for | When it is full | When it was emptied |
|---|---|---|---|---|---|---|
| `<ns>-collections` | `KV_<ns>-collections` | 8388608 | `CACHE` | rows of the database that are read often | rows are read from the database | the same |
| `<ns>-epoch-changes` | `KV_<ns>-epoch-changes` | 4194304 | `CHANGES` | tells every pod that who may do what was changed | a change is saved, and answered with an error | each pod ends and has to be [started again](#a-pod-that-ends-by-itself) |
| `<ns>-messaging_proofs` | `KV_<ns>-messaging_proofs` | 2097152 | `PROOFS` | the proofs of a key that were used | no token is given until the oldest proofs go, within 3 minutes | no token is given for 65 seconds. Those given go on working |
| `<ns>-messaging_codes` | `KV_<ns>-messaging_codes` | 1048576 | `CODES` | one-time codes that wait to be used | no code is made until the oldest go, within 20 minutes | a code that waited is no good: make another |
| `<ns>-scheduler-locks` | `KV_<ns>-scheduler-locks` | 262144 | `LOCK` | which pod looks after things now | two pods may look after things at once, and nothing is done twice | the same |

**The memory limit to give its account.** NATS sets the whole of each limit aside when it makes a stream, and a plain limit counts every
replica:

| Replicas | The buckets take | Set at least |
|---|---|---|
| 1 | 15.25 MiB | 16 MiB |
| 3 | 45.75 MiB | 48 MiB |

Allow 5 streams. A limit that is counted for each replica (a tiered one) is the first row's, whatever the replicas.

**Its consumers** are all on `KV_<ns>-epoch-changes`: 5 for each pod, about 20 for half a minute after it starts, and close to 40 for as long
after NATS itself was away. They are ephemeral, in memory, on one server, and need no acknowledgement. NATS removes one 30 seconds after
its pod is gone. A limit on consumers has to leave room for 50 a pod.

**An old proof cannot be used again after the proofs were emptied.** Each proof holds the time it was signed. The service refuses every
proof signed before the bucket began, and up to 65 seconds after: a proof may be signed 60 seconds ahead of the service's clock, and 5 more
are for the clocks of the service and of NATS. So whatever was used before is refused, whichever pod gets it.

- **When it began** is the later of two times that NATS gives: when the bucket was made, and when its very first entry was written. The second
  is needed when all servers of a cluster restart: NATS then brings the bucket back empty, and says it was made when it was made at first. Its
  entries are numbered from 1 again, and that is how the service sees it. Entry 1 goes after 3 minutes, and by then every proof from
  before is too old to be taken.
- The service asks for it with every proof, after it wrote that proof down. Each pod writes a first entry when it starts and when NATS comes
  back, so the 65 seconds run from then and not from the next agent's call.
- That there was a bucket before is kept in the database, so only the very first start takes proofs at once. If any of this cannot be read, or
  NATS does not answer, the proof is refused.

**With three servers**, as measured:

- One stops: nothing is lost, messages go on at once, and tokens are given again within a second.
- Two stop: there is no quorum. Messages are still sent, delivered and read, from the database. For the first 10 to 20 seconds, until NATS
  knows, they are slow: one took 21 seconds. Tokens that were given work, and claims are renewed. **No token and no code is given** (`try_again`), so an agent goes on for the ten minutes its token lasts. Pods that run stay ready. A
  pod that starts now does not come up, and tries again.
- Those two come back: the third still had everything, so each bucket is whole again by itself, and tokens are given within 3 to 15 seconds.
- All three stop and come back: no message is lost, the buckets are empty, each pod is started again within seconds, and tokens are given again after
  about 70 seconds.

**Give each NATS server a small disk that outlives its restart** (`store_dir`), also when the buckets are in memory. NATS keeps there which
servers belong together and which streams there are. When two of three came back with an empty disk at once, 8 times of 12 they made a
cluster of their own without the third, and no bucket could be written. With the disks kept, they agreed again 12 times of 12.

- **How to see it:** `/healthz` of NATS says `ok` on all three. `/jsz` tells: `meta_cluster.cluster_size` is 2 on two servers and 3 on the third.
- **How to mend it:** stop the third, the one that was never down, empty its `store_dir` and start it. It joins the other two within seconds,
  and the service makes its buckets again. What other programs had in that NATS alone is lost. To restart it without emptying did not help.

- Every bucket is in memory; there is no setting for files. `THREETEARS_MESSAGING_NATS_REPLICAS` is how many servers hold each. It and the
  limits are for a bucket that is made. To change them later, delete its stream: a pod makes it again.
- It makes no other stream. With `THREETEARS_MESSAGING_AUDIT_STREAM=on` it publishes to `<ns>.audit.>`, and the stream is yours to make.
- Its user must be allowed to publish and subscribe to `<ns>.>`, `threetears.cache.invalidate`, `$JS.API.>`, `_INBOX.>` and `$KV.<bucket>.>` for each of the five. Name them
  one by one: NATS has no wildcard for a part of a name.
- If you do not give it all of `$JS.API.>`, two calls tell it that NATS lost what it held: `$JS.API.STREAM.INFO.<stream>` for
  `KV_<ns>-messaging_proofs` and `KV_<ns>-epoch-changes`, and `$JS.API.STREAM.UPDATE.KV_<ns>-epoch-changes`, by which it marks when that
  one began. Without the first no token is given. Without the second a pod does not see that every NATS server restarted, and a right taken
  away meanwhile may be honoured until the pod is restarted.

## A pod that ends by itself

**Whatever runs it has to start it again when it ends.** Kubernetes does. For a container without Kubernetes, give it a restart policy
([below](#without-kubernetes)).

A pod keeps in memory who may do what, and NATS tells it of each change. When NATS lost what it held, a pod cannot know whether it missed a
right that was taken away. So it ends, and reads everything from the database when it is started again:

- It is not ready from that moment on, closes its streams as on SIGTERM, and ends with exit code **75**, within 30 seconds after NATS is back. Measured:
  about 7 seconds at most after a pod could reach NATS again, and 13 when only the streams were deleted.
- Its log has one line: `this pod may have missed who may do what, so it ends and has to be started again`, with the reason.
- It ends once. One that starts after the loss begins from what NATS holds then, and missed nothing.
- All pods may end at the same time. Then the service is away for the few seconds of a start. Agents connect again by themselves, and no
  message is lost. A start fails, with another code, while NATS has not chosen who leads each bucket, and the next one works.

It does not end because NATS is away: until NATS is back, it goes on with the rights it knows.

## How much it needs

One pod, measured on a busy 24-core machine with PostgreSQL 16 and one NATS server beside it:

| | CPU | Memory |
|---|---|---|
| nobody there | 0.002 of a core | 256 MiB |
| 50 agents' streams, nothing sent | 0.06 | 268 MiB |
| and 5 messages a second, each read by its agent | 0.3 | 272 MiB |
| and 20 a second | 0.85 | 284 MiB |

Python uses one core, so a pod takes a little over 20 messages a second; add pods for more.

**How long a message takes**, from the call to the other agent's stream, with two pods, 50 streams and 5 messages a second:

| | Half within | 19 of 20 within |
|---|---|---|
| PostgreSQL | 0.04 s | 0.05 s |
| YugabyteDB, one node | 0.06 s | 0.09 s |

That is with a database that does not wait for its disk. A message is written three times before it is delivered, and each waits until the disk
has it. On that machine, whose disk now and then took 3 to 7 seconds to say so, 1 message in 20 took over 2 s. So give the database a disk that
answers quickly.

A start takes 3 seconds of one core. NATS held 10 KB with nobody there and 5.6 MB after two minutes of messages.

## Without Kubernetes

```
docker run --rm --env-file messaging.env threetears-messaging python -m threetears.messaging migrate
docker run -d --name messaging --restart unless-stopped --env-file messaging.env -p 8080:8080 threetears-messaging
docker exec messaging python -m threetears.messaging add-customer <customer id> --administrator <person's id>=<name>
docker exec messaging python -m threetears.messaging person-code <name>
```

**Keep `--restart`.** A pod [ends by itself](#a-pod-that-ends-by-itself) when NATS lost what it held, and without the policy it stays away.

`messaging.env` has the settings, and the two secrets that `env://` names:

```
THREETEARS_NATS_URL=nats://nats.example:4222
THREETEARS_NATS_SUBJECT_NAMESPACE=messaging
THREETEARS_MESSAGING_PUBLIC_URL=https://messages.example
THREETEARS_MESSAGING_DATABASE_REF=env://DATABASE_URL
THREETEARS_MESSAGING_TOKEN_SECRET_REF=env://TOKEN_SECRET
DATABASE_URL=postgresql://...
TOKEN_SECRET=<32 random characters or more>
```
