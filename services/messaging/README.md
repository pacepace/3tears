# The messaging service's image and how to run it

[`deployment.yaml`](deployment.yaml) is an example for Kubernetes: copy it and fill in what is marked. Without Kubernetes, one
container beside a database and NATS is enough ([below](#without-kubernetes)).
[`docs/messaging-api.md`](../../docs/messaging-api.md) has every call and every setting.

## What it needs

- PostgreSQL or YugabyteDB, and a user that may create a schema. Everything worth keeping is there.
- NATS with JetStream, one server or several, in memory or on disk.
- Something in front that ends TLS. It may speak HTTP/2 to callers and HTTP/1.1 to the service.

It writes to no disk.

## What it keeps in NATS

Nothing that matters is only there. All of it may be lost at any moment, in a restart of every server too: each bucket is made again and
no message is lost. For about a minute afterwards no new token is given, because a proof used before could not be told from a new one.
Tokens that were given go on working.

`<ns>` is `THREETEARS_NATS_SUBJECT_NAMESPACE`. NATS sets the whole limit aside when it makes a stream, once for each replica: 15.25 MiB
in all with one.

| Bucket | Its stream | Limit in bytes | Setting `THREETEARS_MESSAGING_NATS_..._BYTES` | When it is full |
|---|---|---|---|---|
| `<ns>-collections` | `KV_<ns>-collections` | 8388608 | `CACHE` | rows are read from the database |
| `<ns>-epoch-changes` | `KV_<ns>-epoch-changes` | 4194304 | `CHANGES` | a change of who may do what is saved, and answered with an error |
| `<ns>-messaging_proofs` | `KV_<ns>-messaging_proofs` | 2097152 | `PROOFS` | no token is given until the oldest proofs go, within 3 minutes |
| `<ns>-messaging_codes` | `KV_<ns>-messaging_codes` | 1048576 | `CODES` | no code is made until the oldest go, within 20 minutes |
| `<ns>-scheduler-locks` | `KV_<ns>-scheduler-locks` | 262144 | `LOCK` | two pods may look after things at once, and nothing is done twice |

- `THREETEARS_MESSAGING_NATS_STORAGE` is `memory` or `file`, `THREETEARS_MESSAGING_NATS_REPLICAS` how many servers hold each. Both, and the
  limits, are for a bucket that is made. To change them later, delete its stream: a pod makes it again.
- It makes no other stream. With `THREETEARS_MESSAGING_AUDIT_STREAM=on` it publishes to `<ns>.audit.>`, and the stream is yours to make.
- Its user must be allowed to publish and subscribe to `<ns>.>`, `threetears.cache.invalidate`, `$JS.API.>`, `_INBOX.>` and `$KV.<bucket>.>` for each of the five. Name them
  one by one: NATS has no wildcard for a part of a name.

## Without Kubernetes

```
docker run --rm --env-file messaging.env threetears-messaging python -m threetears.messaging migrate
docker run -d --name messaging --env-file messaging.env -p 8080:8080 threetears-messaging
docker exec messaging python -m threetears.messaging add-customer <customer id> --administrator <person's id>=<name>
docker exec messaging python -m threetears.messaging person-code <name>
```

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
