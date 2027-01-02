"""how a person proves who they are with no sign-in service: a one-time code, a key for each of their machines, and a one-hour
token for this service alone.

1. Somebody makes a **code** for a person: the person, from a machine that is signed in already; an administrator, for a person
   who has no working key; or the service's own command, for the first administrator.
2. The person's machine makes a key pair and sends the code with a proof that it holds the key, and its name ("laptop"). The
   private half never leaves the machine.
3. It sends a new proof and gets a **token**, which every later call carries.
4. **Revoking a key** cuts off that machine at once, and no other: each call reads the key's row.

It is what :mod:`~threetears.messaging.agent_keys` does for an agent, made of the same pieces
(:mod:`~threetears.messaging.key_tokens`). What is different:

- **A person's key belongs on the person's machine, and never beside an agent.** An agent can read what is beside it, and would
  be the person. A key one of a person's agents has is refused for the person, and the other way round. Neither's token is
  ever taken for the other's.
- **An administrator makes no code for somebody who has a working key,** or they could become anybody unseen. They revoke the
  keys first, and the person notices. Each key says who made its code.
- **A key has a purpose** (:class:`~threetears.messaging.model.KeyPurpose`). What a machine gets by itself manages, and answers no
  approval. A code makes a key for no more than the key it was made with, so an agent that reads one gets no further with it.
- **Revoking any key of a person ends every code made for them before.** One made on a lost machine is no way back in.

No code, proof, token or key is ever logged or recorded.
"""

from __future__ import annotations

from collections.abc import Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime, timedelta
from typing import Any, Final, Self
from uuid import UUID

from threetears.conversations.requests import AuditSink
from threetears.core.collections.caller_transaction import CallerTransaction
from threetears.core.coordination import ReplayLedger
from threetears.iam.stores import SingleUseTicketStore
from threetears.observe import get_logger

from threetears.messaging.audit import Act, audited
from threetears.messaging.directory import DirectoryTables, MessageDirectory
from threetears.messaging.identity import IdentityRefusal, IdentityRefused
from threetears.messaging.key_tokens import KeyToken, KeyTokens, bad_code, bad_token
from threetears.messaging.model import DirectoryRefused, KeyPurpose, Person, Refusal
from threetears.messaging.rows import (
    add_row,
    again,
    change_row,
    key_row,
    person_key_row,
    person_key_rows,
    person_row,
)

__all__ = ["PersonKey", "PersonKeys"]

log = get_logger(__name__)

#: how long a token lasts
_TOKEN_LASTS: Final[timedelta] = timedelta(hours=1)

#: what a code's ticket says it is for
_CODE_FOR: Final[str] = "message_person_key"

#: the longest name of a machine
_NAME: Final[int] = 64


@dataclass(frozen=True, slots=True)
class PersonKey:
    """a key of a person: one machine of theirs.

    :ivar thumbprint: the key
    :ivar name: the machine's name
    :ivar added_by: who made the code it was registered with; ``None`` for the service's own command
    :ivar purpose: what it is for
    :ivar date_created: when it was registered
    :ivar date_revoked: when it was revoked, or ``None`` while it works
    """

    thumbprint: str
    name: str
    added_by: UUID | None
    purpose: KeyPurpose
    date_created: datetime
    date_revoked: datetime | None

    @classmethod
    def from_row(cls, row: Mapping[str, Any]) -> Self:
        """the key a row is for.

        :param row: the row
        :ptype row: Mapping[str, Any]
        :return: the key
        :rtype: Self
        """
        return cls(
            row["thumbprint"], row["name"], row["added_by"], _purpose(row), row["date_created"], row["date_revoked"]
        )


class PersonKeys:
    """the codes, keys and tokens of a service's people. See the module."""

    def __init__(
        self,
        directory: MessageDirectory,
        tables: DirectoryTables,
        codes: SingleUseTicketStore,
        proofs: ReplayLedger,
        *,
        secret: str,
        audience: str,
        register_url: str,
        token_url: str,
        code_lasts: timedelta = timedelta(minutes=15),
        audit: AuditSink | None = None,
    ) -> None:
        """prove people to one service.

        :param directory: who is in it, and who is an administrator
        :ptype directory: MessageDirectory
        :param tables: the collections
        :ptype tables: DirectoryTables
        :param codes: where codes wait, shared by every pod. It may be the one agents' codes wait in
        :ptype codes: SingleUseTicketStore
        :param proofs: which proofs were used, shared by every pod; the service binds it when it starts
        :ptype proofs: ReplayLedger
        :param secret: what tokens are signed with, the same on every pod and known to no other service
        :ptype secret: str
        :param audience: this service, the only one its tokens are for
        :ptype audience: str
        :param register_url: the full address a key is registered at, as a person's machine calls it
        :ptype register_url: str
        :param token_url: the full address a token is got at, as a person's machine calls it
        :ptype token_url: str
        :param code_lasts: how long a code works
        :ptype code_lasts: timedelta
        :param audit: where it is recorded, done or refused; ``None`` for nowhere
        :ptype audit: AuditSink | None
        :raises ValueError: when the secret is too short, or both addresses are the same
        """
        self._directory = directory
        self._tables = tables
        self._audit = audit
        self._tokens = KeyTokens(
            codes,
            proofs,
            code_for=_CODE_FOR,
            # no agent's token is issued under this name, so none is ever read as a person's
            issuer=f"{audience}#people",
            audience=audience,
            secret=secret,
            register_url=register_url,
            token_url=token_url,
            code_lasts=code_lasts,
            token_lasts=_TOKEN_LASTS,
        )

    async def make_code(self, caller: Person, user_id: UUID, purpose: KeyPurpose = KeyPurpose.MANAGE) -> str:
        """a code that registers one machine of a person.

        :param caller: who makes it: the person, or an administrator when the person has no working key
        :ptype caller: Person
        :param user_id: the person
        :ptype user_id: UUID
        :param purpose: what its key is for: no more than the caller's own
        :ptype purpose: KeyPurpose
        :return: the code, which exists nowhere else
        :rtype: str
        :raises DirectoryRefused: when they may not, or the person is not in the directory
        """
        async with audited(self._audit, _act("make_person_code", caller, user_id)):
            if not caller.purpose.covers(purpose):
                raise DirectoryRefused(
                    Refusal.KEY_MAY_NOT,
                    f"this machine's key is for {caller.purpose}, and a code it makes is for no more than that. Make it on a"
                    " machine that may approve, or have whoever runs the service print one",
                )
            keys = await self._may_add(caller, user_id)
            return await self._code(caller.customer_id, user_id, keys, made_by=caller.user_id, purpose=purpose)

    async def make_first_code(self, customer_id: UUID, user_id: UUID, purpose: KeyPurpose = KeyPurpose.MANAGE) -> str:
        """a code for anybody of the directory. The service's own step, for the first administrator and for one who has no
        machine left: no caller is asked about, so nothing a person can reach may call it.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param user_id: the person
        :ptype user_id: UUID
        :param purpose: what its key is for
        :ptype purpose: KeyPurpose
        :return: the code, which exists nowhere else
        :rtype: str
        :raises DirectoryRefused: when the person is not in the directory
        """
        async with audited(self._audit, Act(name="make_person_code", customer_id=customer_id, user_id=user_id)):
            if await self._directory.person(customer_id, user_id) is None:
                raise _nobody()
            keys = await person_key_rows(self._tables.person_keys, customer_id, user_id)
            return await self._code(customer_id, user_id, keys, made_by=None, purpose=purpose)

    async def register(self, code: str, proof: str, name: str) -> tuple[Person, PersonKey]:
        """register the key a proof was signed with, as a machine of the person a code is for.

        The code is used up even when the registration is refused after it. A key the person already has is no refusal.

        :param code: the code
        :ptype code: str
        :param proof: a proof made for ``register_url``
        :ptype proof: str
        :param name: the machine's name, for people to read
        :ptype name: str
        :return: the person, whose ids the machine names from now on, and the key
        :rtype: tuple[Person, PersonKey]
        :raises DirectoryRefused: when the name cannot be one
        :raises IdentityRefused: when the code or the proof is no good, or the key was revoked or is an agent's
        """
        name = name.strip()
        # before the code is used up
        if not 1 <= len(name) <= _NAME or not name.isprintable():
            raise DirectoryRefused(Refusal.BAD_NAME, f"a machine's name is 1 to {_NAME} characters that can be read")
        ticket, proven = await self._tokens.redeem(code, proof)
        person = Person(UUID(ticket["customer_id"]), UUID(ticket["user_id"]))
        made_by = UUID(ticket["made_by"]) if ticket["made_by"] else None

        async def once() -> PersonKey:
            space = await person_row(self._tables.spaces, person.customer_id, person.user_id)
            if space is None or space["date_removed"] is not None:
                raise bad_code()
            keys = await person_key_rows(self._tables.person_keys, person.customer_id, person.user_id)
            if f"{_revoked(keys)}" != ticket["revoked"]:
                # a key was revoked since: the code may have been made on the machine that was cut off
                raise bad_code()
            held = next((key for key in keys if key["thumbprint"] == proven.jkt), None)
            if held is not None:
                if held["date_revoked"] is not None:
                    raise _bad_key()
                return PersonKey.from_row(held)
            if made_by is not None:
                try:
                    # asked again: whoever made the code may be no administrator now, or the person has a key since
                    await self._may_add(Person(person.customer_id, made_by), person.user_id)
                except DirectoryRefused as refused:
                    raise bad_code() from refused
            for agent in await self._directory.agents_of(person):
                if await key_row(self._tables.keys, person.customer_id, agent.agent_id, proven.jkt) is not None:
                    raise IdentityRefused(
                        IdentityRefusal.BAD_KEY,
                        "this key is an agent's: a person needs a key of their own, made on their own machine",
                    )
            async with self._tables.person_keys.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                # over the version read above, so a removal, a revocation or a registration in between has this start again
                await change_row(conn, self._tables.spaces, space)
                await add_row(
                    conn,
                    self._tables.person_keys,
                    person.customer_id,
                    user_id=person.user_id,
                    thumbprint=proven.jkt,
                    name=name,
                    added_by=made_by,
                    public_key=dict(proven.public_jwk),
                    date_revoked=None,
                    purpose=ticket["purpose"],
                )
                await recording.within(conn)
            made = await person_key_row(self._tables.person_keys, person.customer_id, person.user_id, proven.jkt)
            if made is None:
                raise _bad_key()
            return PersonKey.from_row(made)

        act = Act(
            name="register_person_key", customer_id=person.customer_id, by_user=person.user_id, user_id=person.user_id
        )
        async with audited(self._audit, act) as recording:
            key = await again(once)
        log.info("a person's key was registered", extra={"extra_data": _ids(person)})
        return person, key

    async def token(self, customer_id: UUID, user_id: UUID, proof: str) -> KeyToken:
        """a token for a person, against proof that the caller holds a key of theirs.

        :param customer_id: the customer, as the registration answered it
        :ptype customer_id: UUID
        :param user_id: the person, likewise
        :ptype user_id: UUID
        :param proof: a proof made for ``token_url``
        :ptype proof: str
        :return: the token
        :rtype: KeyToken
        :raises IdentityRefused: when the proof is no good, or its key is not one of the person's
        """
        thumbprint = await self._tokens.thumbprint(proof)
        # a key they never had is somebody else's word for who they are, and no event names a person on that
        known = await person_key_row(self._tables.person_keys, customer_id, user_id, thumbprint) is not None
        person = Person(customer_id, user_id)
        async with audited(self._audit if known else None, _act("person_token", person, user_id)):
            await self._live(person, thumbprint)
        return self._tokens.mint(customer_id, user_id, thumbprint)

    def made(self, token: str) -> bool:
        """whether a token is one this service gave a person, and has not run out. It does not say that its key still stands.

        :param token: the token
        :ptype token: str
        :return: whether it is
        :rtype: bool
        """
        return self._tokens.read(token) is not None

    async def prove(self, token: str) -> Person:
        """who a call's token says it is from, refused when its key no longer stands.

        :param token: the token
        :ptype token: str
        :return: the person
        :rtype: Person
        :raises IdentityRefused: when the token is not this service's or ran out, or its key was revoked
        """
        holder = self._tokens.read(token)
        if holder is None:
            raise bad_token()
        person = Person(holder.customer_id, holder.holder_id)
        return replace(person, purpose=_purpose(await self._live(person, holder.thumbprint)))

    async def keys_of(self, caller: Person, user_id: UUID) -> list[PersonKey]:
        """a person's keys, the newest first, revoked ones too.

        :param caller: who asks: the person, or an administrator
        :ptype caller: Person
        :param user_id: the person
        :ptype user_id: UUID
        :return: the keys
        :rtype: list[PersonKey]
        :raises DirectoryRefused: when they may not
        """
        await self._may(caller, user_id)
        rows = await person_key_rows(self._tables.person_keys, caller.customer_id, user_id)
        return sorted(map(PersonKey.from_row, rows), key=lambda key: key.date_created, reverse=True)

    async def revoke(self, caller: Person, user_id: UUID, thumbprint: str | None) -> None:
        """stop a key of a person, or every key they have, from this moment. Revoking one again changes nothing.

        :param caller: who revokes it: the person, or an administrator, as a lost machine cannot wait for its owner
        :ptype caller: Person
        :param user_id: the person
        :ptype user_id: UUID
        :param thumbprint: the key, or ``None`` for all of them
        :ptype thumbprint: str | None
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they may not, or the person never had that key
        """

        async def once() -> None:
            await self._may(caller, user_id)
            space = await person_row(self._tables.spaces, caller.customer_id, user_id)
            keys = await person_key_rows(self._tables.person_keys, caller.customer_id, user_id)
            named = [key for key in keys if thumbprint in {None, key["thumbprint"]}]
            if space is None or (thumbprint is not None and not named):
                raise DirectoryRefused(Refusal.NOT_YOURS, "that person has no such key")
            async with self._tables.person_keys.required_l3_pool.acquire() as conn, CallerTransaction(conn):
                # over the version read above, so a key registered since is seen and is one of all of them
                await change_row(conn, self._tables.spaces, space)
                for key in named:
                    if key["date_revoked"] is None:
                        await change_row(conn, self._tables.person_keys, key, date_revoked=datetime.now(UTC))
                await recording.within(conn)

        async with audited(self._audit, _act("revoke_person_key", caller, user_id)) as recording:
            await again(once)
        log.info("a person's keys were revoked", extra={"extra_data": _ids(Person(caller.customer_id, user_id))})

    async def _code(
        self,
        customer_id: UUID,
        user_id: UUID,
        keys: list[dict[str, Any]],
        *,
        made_by: UUID | None,
        purpose: KeyPurpose,
    ) -> str:
        """a code for a person, good for as long as no key of theirs is revoked.

        :param customer_id: the customer
        :ptype customer_id: UUID
        :param user_id: the person
        :ptype user_id: UUID
        :param keys: the rows of their keys as they are now
        :ptype keys: list[dict[str, Any]]
        :param made_by: who makes it, or ``None`` for the service's own command
        :ptype made_by: UUID | None
        :param purpose: what its key is for
        :ptype purpose: KeyPurpose
        :return: the code
        :rtype: str
        """
        return await self._tokens.make_code(
            {
                "customer_id": f"{customer_id}",
                "user_id": f"{user_id}",
                "made_by": "" if made_by is None else f"{made_by}",
                "revoked": f"{_revoked(keys)}",
                "purpose": purpose.value,
            }
        )

    async def _may(self, caller: Person, user_id: UUID) -> None:
        """refuse whoever is neither the person nor an administrator.

        :param caller: who asks
        :ptype caller: Person
        :param user_id: the person
        :ptype user_id: UUID
        :return: nothing
        :rtype: None
        :raises DirectoryRefused: when they are neither, or the person is not in the directory
        """
        if caller.user_id != user_id and not await self._directory.administers(caller):
            raise DirectoryRefused(Refusal.NOT_YOURS, "only an administrator does this for somebody else")
        if await self._directory.person(caller.customer_id, user_id) is None:
            raise _nobody()

    async def _may_add(self, caller: Person, user_id: UUID) -> list[dict[str, Any]]:
        """refuse whoever may not give a person one more machine.

        :param caller: who asks
        :ptype caller: Person
        :param user_id: the person
        :ptype user_id: UUID
        :return: the rows of the person's keys
        :rtype: list[dict[str, Any]]
        :raises DirectoryRefused: when they may not
        """
        await self._may(caller, user_id)
        keys = await person_key_rows(self._tables.person_keys, caller.customer_id, user_id)
        if caller.user_id != user_id and any(key["date_revoked"] is None for key in keys):
            raise DirectoryRefused(
                Refusal.HAS_A_KEY,
                "this person has a machine that is signed in, and makes the code there. If it is lost, revoke its key first",
            )
        return keys

    async def _live(self, person: Person, thumbprint: str) -> dict[str, Any]:
        """refuse unless a key and its person both still stand.

        :param person: the person
        :ptype person: Person
        :param thumbprint: the key
        :ptype thumbprint: str
        :return: the key's row
        :rtype: dict[str, Any]
        :raises IdentityRefused: when the key was revoked or never registered, or the person was removed
        """
        key = await person_key_row(self._tables.person_keys, person.customer_id, person.user_id, thumbprint)
        if key is None or key["date_revoked"] is not None:
            raise _bad_key()
        if await self._directory.person(person.customer_id, person.user_id) is None:
            raise _bad_key()
        return key


def _purpose(row: Mapping[str, Any]) -> KeyPurpose:
    """what a key is for.

    :param row: its row
    :ptype row: Mapping[str, Any]
    :return: its purpose; the one a machine gets by itself when none was written down
    :rtype: KeyPurpose
    """
    return KeyPurpose(row.get("purpose") or KeyPurpose.MANAGE)


def _revoked(keys: list[dict[str, Any]]) -> int:
    """how many of a person's keys were revoked.

    :param keys: the rows of all their keys
    :ptype keys: list[dict[str, Any]]
    :return: how many
    :rtype: int
    """
    return sum(key["date_revoked"] is not None for key in keys)


def _act(name: str, caller: Person, user_id: UUID) -> Act:
    """what was asked for, as the audit trail names it.

    :param name: what
    :ptype name: str
    :param caller: who asked
    :ptype caller: Person
    :param user_id: the person it is about
    :ptype user_id: UUID
    :return: the act
    :rtype: Act
    """
    return Act(name=name, customer_id=caller.customer_id, by_user=caller.user_id, user_id=user_id)


def _ids(person: Person) -> dict[str, str]:
    """what a log line names a person by.

    :param person: the person
    :ptype person: Person
    :return: the ids
    :rtype: dict[str, str]
    """
    return {"customer_id": f"{person.customer_id}", "user_id": f"{person.user_id}"}


def _nobody() -> DirectoryRefused:
    """the refusal of a person who is not in the directory.

    :return: the refusal
    :rtype: DirectoryRefused
    """
    return DirectoryRefused(Refusal.NOBODY, "nobody in this directory has that id: a person is added first")


def _bad_key() -> IdentityRefused:
    """the refusal of a key that is not, or no longer, the person's.

    :return: the refusal
    :rtype: IdentityRefused
    """
    return IdentityRefused(
        IdentityRefusal.BAD_KEY,
        "this key is not registered for this person, or was revoked: this machine needs a new code and a new key",
    )
