"""what the service is told, from the environment.

A secret is never in a setting: the setting names where it is (``k8s://messaging/token`` or ``env://NAME``,
:func:`~threetears.core.security.secret_refs.resolve_secret`). Everything else is the value itself. A setting that is missing or
wrong stops the start, and the error names the setting and not its value.
"""

from __future__ import annotations

import json
import os
import re
from collections.abc import Mapping
from dataclasses import dataclass, field
from datetime import timedelta
from typing import Any, Final, Self

from pydantic import SecretStr

from threetears.core.security.secret_refs import resolve_secret
from threetears.iam.trusted_issuers import TrustedIssuer

__all__ = ["ServiceSettings", "SettingRefused"]

#: what every setting of this service's own starts with
_OWN: Final[str] = "THREETEARS_MESSAGING_"

#: a schema's name, which is written into statements
_SCHEMA: Final[re.Pattern[str]] = re.compile(r"[a-z_][a-z0-9_]{0,62}")


class SettingRefused(ValueError):
    """a setting that is missing or wrong, by its name."""


class _Environment:
    """reads settings by name, and says which one is wrong."""

    def __init__(self, environ: Mapping[str, str]) -> None:
        """read from an environment.

        :param environ: the environment
        :ptype environ: Mapping[str, str]
        """
        self._environ = environ

    def text(self, name: str, default: str | None = None) -> str:
        """a setting's text.

        :param name: the part of its name after ``THREETEARS_MESSAGING_``
        :ptype name: str
        :param default: what it is when it is not set; ``None`` when it must be
        :ptype default: str | None
        :return: the text
        :rtype: str
        :raises SettingRefused: when it must be set and is not
        """
        value = self._environ.get(f"{_OWN}{name}", "").strip() or default
        if value is None:
            raise SettingRefused(f"{_OWN}{name} is not set")
        return value

    def number(self, name: str, default: float, *, least: float) -> float:
        """a setting that is a number.

        :param name: the part of its name after ``THREETEARS_MESSAGING_``
        :ptype name: str
        :param default: what it is when it is not set
        :ptype default: float
        :param least: the smallest it may be
        :ptype least: float
        :return: the number
        :rtype: float
        :raises SettingRefused: when it is no number, or too small
        """
        try:
            value = float(self.text(name, f"{default}"))
        except ValueError:
            raise SettingRefused(f"{_OWN}{name} is not a number") from None
        if not value >= least:
            raise SettingRefused(f"{_OWN}{name} must be {least:g} or more")
        return value

    def secret(self, name: str) -> SecretStr:
        """the secret a setting says where to find.

        :param name: the part of its name after ``THREETEARS_MESSAGING_``
        :ptype name: str
        :return: the secret
        :rtype: SecretStr
        :raises SettingRefused: when it is not set
        """
        return resolve_secret(self.text(name))

    def switch(self, name: str, default: bool) -> bool:
        """a setting that is on or off.

        :param name: the part of its name after ``THREETEARS_MESSAGING_``
        :ptype name: str
        :param default: what it is when it is not set
        :ptype default: bool
        :return: whether it is on
        :rtype: bool
        :raises SettingRefused: when it is neither
        """
        value = self.text(name, "on" if default else "off")
        if value not in {"on", "off"}:
            raise SettingRefused(f"{_OWN}{name} is on or off")
        return value == "on"

    def issuers(self) -> tuple[TrustedIssuer, ...]:
        """who signs people in beside this service, and for which customers. Nobody else has to.

        :return: the issuers
        :rtype: tuple[TrustedIssuer, ...]
        :raises SettingRefused: when the list is not one, or an entry of it is wrong
        """
        name = f"{_OWN}TRUSTED_ISSUERS"
        try:
            listed: Any = json.loads(self.text("TRUSTED_ISSUERS", "[]"))
            return tuple(TrustedIssuer(one["issuer"], one["jwks_url"], frozenset(one["customers"])) for one in listed)
        except (KeyError, TypeError, ValueError) as exc:
            raise SettingRefused(
                f'{name} is a JSON list of {{"issuer": "...", "jwks_url": "https://...", "customers": ["<id>"]}}: '
                f"{type(exc).__name__}"
            ) from None


@dataclass(frozen=True, slots=True)
class ServiceSettings:
    """everything the service is told.

    :ivar database: the database's address, its password included. A secret
    :ivar schema: the schema its tables are in
    :ivar pool_size: the most database connections a pod holds
    :ivar nats_url: where NATS is
    :ivar nats_namespace: what every subject and bucket of this deployment starts with
    :ivar nats_user: the NATS user, or ``None`` for none
    :ivar nats_password: its password, or ``None``. A secret
    :ivar public_url: the address people and agents call, with no slash at its end. Proofs of a key are made for it
    :ivar audience: what a person's token of a trusted issuer must be made out to
    :ivar issuers: who signs people in beside this service, and for which customers
    :ivar token_secret: what the tokens this service gives are signed with, the same on every pod. A secret
    :ivar host: the interface to listen on
    :ivar port: the port to listen on
    :ivar max_text: the most characters one text may have. A longer one is refused
    :ivar claim_lasts: how long a session is its agent without renewing
    :ivar heartbeat: how long a stream is silent at most
    :ivar look_every: how often a stream looks for messages when nothing told it to
    :ivar confirm_within: how long a handed-over message waits for its confirmation before it is sent again
    :ivar inbox_unread: how many unread messages an agent has from one inbox before it is given no more
    :ivar audit: whether every act is recorded. When it is, the service does not start without the stream that keeps them
    :ivar audit_kept: how long the stream keeps them
    :ivar stops_within: how long a stopping pod waits for calls it is answering
    """

    database: SecretStr
    schema: str
    pool_size: int
    nats_url: str
    nats_namespace: str
    nats_user: str | None
    nats_password: SecretStr | None
    public_url: str
    audience: str
    issuers: tuple[TrustedIssuer, ...]
    token_secret: SecretStr
    host: str = "0.0.0.0"  # noqa: S104 - a container's port is reached from outside it
    port: int = 8080
    max_text: int = 32_000
    claim_lasts: timedelta = field(default=timedelta(seconds=90))
    heartbeat: float = 15.0
    look_every: float = 15.0
    confirm_within: timedelta = field(default=timedelta(seconds=30))
    inbox_unread: int = 1
    audit: bool = True
    audit_kept: timedelta = field(default=timedelta(days=90))
    stops_within: int = 5

    @classmethod
    def read(cls, environ: Mapping[str, str] = os.environ) -> Self:
        """the settings of an environment.

        :param environ: the environment
        :ptype environ: Mapping[str, str]
        :return: the settings
        :rtype: Self
        :raises SettingRefused: when one is missing or wrong
        """
        own = _Environment(environ)
        nats_url = environ.get("THREETEARS_NATS_URL", "").strip()
        namespace = environ.get("THREETEARS_NATS_SUBJECT_NAMESPACE", "").strip()
        if not nats_url or not namespace:
            raise SettingRefused("THREETEARS_NATS_URL and THREETEARS_NATS_SUBJECT_NAMESPACE must both be set")
        public_url = own.text("PUBLIC_URL").rstrip("/")
        if not public_url.startswith(("https://", "http://")):
            raise SettingRefused(f"{_OWN}PUBLIC_URL is the full address the service is called at")
        schema = own.text("DATABASE_SCHEMA", "messaging")
        if _SCHEMA.fullmatch(schema) is None:
            raise SettingRefused(f"{_OWN}DATABASE_SCHEMA is lower-case letters, digits and underscores")
        nats_user = environ.get("THREETEARS_NATS_USER", "").strip() or None
        nats_password = None if nats_user is None else SecretStr(environ.get("THREETEARS_NATS_PASSWORD", ""))
        return cls(
            database=own.secret("DATABASE_REF"),
            schema=schema,
            pool_size=int(own.number("DATABASE_POOL", 10, least=2)),
            nats_url=nats_url,
            nats_namespace=namespace,
            nats_user=nats_user,
            nats_password=nats_password,
            public_url=public_url,
            audience=own.text("AUDIENCE", public_url),
            issuers=own.issuers(),
            token_secret=own.secret("TOKEN_SECRET_REF"),
            host=own.text("HOST", "0.0.0.0"),  # noqa: S104 - a container's port is reached from outside it
            port=int(own.number("PORT", 8080, least=0)),
            max_text=int(own.number("MAX_TEXT", 32_000, least=1)),
            claim_lasts=timedelta(seconds=own.number("CLAIM_SECONDS", 90, least=1)),
            heartbeat=own.number("HEARTBEAT_SECONDS", 15, least=0.1),
            look_every=own.number("LOOK_SECONDS", 15, least=0.1),
            confirm_within=timedelta(seconds=own.number("CONFIRM_SECONDS", 30, least=1)),
            inbox_unread=int(own.number("INBOX_UNREAD", 1, least=1)),
            audit=own.switch("AUDIT", True),
            audit_kept=timedelta(days=own.number("AUDIT_DAYS", 90, least=1)),
        )
